"""Build and audit a single runtime-owned commit from a worker manifest."""

from contextlib import contextmanager
from dataclasses import asdict
import os
from pathlib import Path
import tempfile

from contracts.ports.runner_contract import parse_deliverables
from contracts.primitives.batch_edits import check_python_syntax_batch, parse_batch_edits
from contracts.primitives.path_rules import fold, is_metadata_path, repo_path
from vocab import BbxError

from . import _edits, _git as g
from ._spec import edits_stripped, slice_base
from .hooks.rules import (
    BLOB_LIMIT, F3_FORMAT, MAX_BLOB_BYTES, TRAILERS, body_lines, check_changes, check_path, raw_changes,
    read_blob_sizes,
)

_DIFF = ("--no-renames", "--no-ext-diff", "--no-textconv")


def changes(repo, parent, commit):
    return list(raw_changes(g.output(repo, "diff-tree", "-r", "--raw", "--no-commit-id", "--no-abbrev",
                                     "-z", *_DIFF, parent, commit)))


def check_changed_links(repo, parent, tip, scope):
    links = (entry for entry in changes(repo, parent, tip) if entry[1] == b"120000")
    check_changes(links, scope, lambda *args, **kwargs: g.output(repo, *args, **kwargs), tree_oid=tip)


def check_tree(repo, tip):
    spellings = {}
    paths = g.output(repo, "ls-tree", "-r", "-t", "--name-only", "-z", tip).split(b"\0")[:-1]
    for name in paths:
        path = repo_path(os.fsdecode(name))
        key = fold(path)
        if key in spellings or is_metadata_path(path):
            raise BbxError("audit", "UNSAFE_TREE", path)
        spellings[key] = path


def _operations(manifest, scope, *, phase="audit", legacy=False):
    try:
        items = parse_deliverables(manifest)
        if not legacy and manifest != [asdict(entry) for entry in items]:
            raise ValueError("Noncanonical deliverables")
    except ValueError as exc:
        raise BbxError("audit", "DELIVERABLES_INVALID", str(exc)) from exc
    operations = {}
    for entry in items:
        paths = [(entry.path, entry.op)] if entry.op != "rename" else [(entry.from_path, "delete"), (entry.path, "add")]
        for path, op in paths:
            if path in operations:
                raise BbxError("audit", "DELIVERABLES_INVALID", f"Repeated endpoint: {path}")
            try:
                check_path(path, scope)
            except ValueError as exc:
                code = "PROTECTED_PATH" if str(exc).startswith("Protected path:") else "GIT_FENCE_DENY"
                raise BbxError(phase, code, str(exc)) from exc
            operations[path] = op
    return operations


@contextmanager
def temporary_index(repo, seed, *, work_tree=None):
    with tempfile.TemporaryDirectory(prefix="bbx-index-") as temp:
        env = {"GIT_INDEX_FILE": str(Path(temp) / "index")}
        if work_tree is not None:
            env["GIT_WORK_TREE"] = str(work_tree)
        g.git(repo, "read-tree", seed, env=env)
        yield env


def _check_python(files, phase, code):
    try:
        check_python_syntax_batch(files)
    except (SyntaxError, ValueError, OverflowError) as exc:
        raise BbxError(phase, code, str(exc)) from exc


def check_merged_python(repo, source, delta, *, rebase, unresolved=()):
    """Check only new regular Python blobs, never unresolved merge markers."""
    paths = {path: oid for path, mode, oid in delta
             if path.endswith(".py") and path not in unresolved and mode.decode() in _edits.REGULAR}
    if not paths:
        return
    original = _edits.entries(repo, source, sorted(paths))
    merged = {path: oid for path, oid in paths.items()
              if path not in original or original[path].oid != oid.decode()}
    if not merged:
        return
    # Mixed replay returns before the normal merged-tree blob fence.
    if unresolved:
        blobs = {oid: path for path, oid in merged.items()}
        try:
            sizes = read_blob_sizes(blobs, lambda *args, **kwargs: g.output(repo, *args, **kwargs))
        except ValueError as exc:
            raise BbxError("rebase", "GIT_FENCE_DENY", str(exc)) from exc
        for oid, size in sizes.items():
            if size > MAX_BLOB_BYTES:
                raise BbxError("rebase", "GIT_FENCE_DENY", f"Git blob exceeds {BLOB_LIMIT}: {blobs[oid]}")
    files = {path: g.output(repo, "cat-file", "blob", oid.decode()) for path, oid in merged.items()}
    if rebase:
        _check_python(files, "rebase", "INVALID_EDITS")
    else:
        _check_python(files, "land", "BATCH_CONFLICT")


def _tree(repo, base, edits, scope, seed):
    removed, updated = _edits.apply(repo, base, edits, scope)
    for path, (_, data) in updated.items():
        if len(data) > MAX_BLOB_BYTES:
            raise ValueError(f"Git blob exceeds {BLOB_LIMIT}: {path}")
    _check_python({e.path: updated[e.path][1] for e in edits if e.op in ("create", "replace", "edit")},
                  "audit", "INVALID_EDITS")
    with temporary_index(repo, seed) as env:
        entries = [os.fsencode(f"0 {'0' * len(base)}\t{path}\0") for path in sorted(removed)]
        for path, (mode, data) in updated.items():
            oid = g.line(repo, "hash-object", "-w", "--stdin", input=data)
            entries.append(os.fsencode(f"{mode} {oid}\t{path}\0"))
        g.git(repo, "update-index", "-z", "--index-info", input=b"".join(entries), env=env)
        return g.line(repo, "write-tree", env=env)


def _raw_delta(repo, base, tree):
    raw = g.output(repo, "diff-tree", "-r", "--raw", "--no-commit-id", "--no-abbrev", "-z", *_DIFF, base, tree)
    fields = iter(raw.removesuffix(b"\0").split(b"\0") if raw else ())
    delta = {}
    for header in fields:
        path = os.fsdecode(next(fields))
        old, new, source, oid, status = header[1:].decode().split()
        op = {"A": "add", "M": "modify", "D": "delete"}.get(status)
        if (not op or any(
                mode != "000000" and mode not in _edits.REGULAR for mode in (old, new))
                or op == "modify" and old != new):
            raise ValueError(f"Unexpected operation or mode: {path}")
        delta[path] = dict(old_mode=old, new_mode=new, op=op, source_oid=source, oid=oid)
    return delta


def replay_manifest(repo, target, tree, manifest, conflicts, scope):
    """Use actual target-relative paths, preserving explicit rename pairs that survive replay."""
    try:
        delta = _raw_delta(repo, target, tree)
        for path in conflicts:
            delta.pop(path, None)
        result = []
        for entry in manifest:
            if entry["op"] != "rename":
                continue
            source, dest = entry["from_path"], entry["path"]
            if source in delta and dest in delta and delta[source]["op"] == "delete" and delta[dest]["op"] == "add":
                result.append(entry)
                del delta[source], delta[dest]
        result.extend(dict(path=path, op=row["op"], from_path=None) for path, row in delta.items())
        if result:
            _operations(result, scope, phase="rebase")
        return result
    except ValueError as exc:
        raise BbxError("rebase", "GIT_FENCE_DENY", str(exc)) from exc


def _delta(repo, base, tree, manifest, scope):
    declared = _operations(manifest, scope)
    delta = _raw_delta(repo, base, tree)
    if not delta or {path: row["op"] for path, row in delta.items()} != declared:
        raise ValueError("Empty delta or candidate paths differ from manifest")
    for item in manifest:
        dest = delta[item["path"]]
        if item["op"] == "rename":
            src = delta[item["from_path"]]
            if src["source_oid"] != dest["oid"] or src["old_mode"] != dest["new_mode"]:
                raise ValueError("Rename must preserve the source blob and mode")
            dest.update(op="rename", source_oid=src["source_oid"], from_path=item["from_path"])
        elif item["op"] == "add" and dest["new_mode"] != "100644":
            raise ValueError("Unexpected create mode")
    return delta


def export(repo, run, item, attempt, edits, *, tree=None):
    manifest = attempt["turn"]["deliverables"]
    if not manifest:
        raise BbxError("audit", "DELIVERABLES_MISSING", "Completed work requires a nonempty manifest")
    base, sid = attempt["base_sha"], item["slice_id"]
    scope = attempt["spec"]["scope"]
    try:
        if tree is None:
            tree = _tree(repo, base, edits, scope, attempt.get("conflict_tree", base))
        attempt["candidate_delta"] = _delta(repo, base, tree, manifest, scope)
        identity = run["run_id"], sid, attempt["round_id"]
        sources = (attempt["spec"].get("intent"), attempt["spec"].get("goal"), run["goal"], sid)
        intent = next(" ".join(value.split()) for value in sources if value and value.strip())
        title = intent[:90]
        message = (f"feat({sid}): {title}\n\nIntent: {intent}\n"
                   f"Approach: Export {len(manifest)} declared changes against {base}\n"
                   f"Verify: Run the frozen slice check on this candidate\n{F3_FORMAT}")
        stamped = "\n".join(body_lines(message, identity, stamp=True)) + "\n"
        return g.line(repo, "-c", f"user.name={g.IDENTITY_CONFIG['user.name']}",
                      "-c", f"user.email={g.IDENTITY_CONFIG['user.email']}", "commit-tree", "--no-gpg-sign",
                      tree, "-p", base, input=stamped.encode())
    except (OSError, ValueError) as exc:
        raise BbxError("audit", "GIT_FENCE_DENY", str(exc)) from exc


def require_pins(attempt):
    if "dynamic_read_pins" not in attempt:
        raise BbxError("audit", "CANDIDATE_REBUILD_REQUIRED", "Run a fresh worker on the frozen base")
    return attempt["dynamic_read_pins"]


def inherit_pins(attempt, source, *, resolved=()):
    pins = attempt["dynamic_read_pins"]
    for pin in require_pins(source):
        if pin["path"] not in resolved and pin not in pins:
            pins.append(pin)


def exporter(item, attempt):
    original = next((row for row in item["rounds"] if row["round_id"] == attempt["candidate_round_id"]), None)
    if (not original or original.get("pinned_oid") != attempt["pinned_oid"]
            or original["base_sha"] != attempt["base_sha"] or original["dispatch_kind"] != "worker"):
        raise BbxError("audit", "GIT_FENCE_DENY", "Candidate round binding mismatch")
    return original


def edits_changed(frozen, current):
    if "edits" not in frozen or "edits" not in current:
        return ("edits" in frozen) != ("edits" in current)
    try:
        return parse_batch_edits(frozen["edits"]) != parse_batch_edits(current["edits"])
    except ValueError as exc:
        raise BbxError("audit", "CANDIDATE_REBUILD_REQUIRED", str(exc)) from exc


def owner(item, attempt, *, run=None):
    """Bind every reuse to the worker that exported the commit, including after reverify."""
    require_pins(attempt)
    original = exporter(item, attempt)
    require_pins(original)
    if ("candidate_delta" not in original or edits_stripped(run, item)
            or edits_changed(original["spec"], item["spec"])):
        raise BbxError("audit", "CANDIDATE_REBUILD_REQUIRED", "Run the current specification again")
    return original


def reuse(item, attempt):
    """Reuse the audited worker receipt, including any extra reads from a blocked turn."""
    for row in reversed(item["rounds"]):
        if (row["dispatch_kind"] == "worker" and row.get("fence_ok")
                and row.get("pinned_oid") == item["head_sha"] and row["base_sha"] == attempt["base_sha"]
                and row.get("candidate_round_id")):
            original = owner(item, row)
            inherit_pins(attempt, original)
            if row is not original:
                inherit_pins(attempt, row)
            attempt.update(pinned_oid=original["pinned_oid"], candidate_round_id=original["round_id"])
            return
    if attempt["dispatch_kind"] == "reverify":
        raise BbxError("reverify", "NO_COMPLETED_CANDIDATE")


def check_origin(repo, run, item, attempt, *, legacy=False):
    """Prove ownership even for a retired format that cannot be published."""
    base, tip = attempt["base_sha"], attempt["pinned_oid"]
    if g.line(repo, "rev-list", "-1", "--parents", tip).split() != [tip, base]:
        raise BbxError("audit", "NON_LINEAR_HISTORY", tip)
    identity = run["run_id"], item["slice_id"], attempt["candidate_round_id"]
    try:
        check_tree(repo, tip)
        raw = g.output(repo, "cat-file", "commit", tip)
        body_lines(raw.partition(b"\n\n")[2].decode(), identity, legacy=legacy)
        expected = f"{g.IDENTITY_CONFIG['user.name']} <{g.IDENTITY_CONFIG['user.email']}>".encode()
        authors = [line.split(b" ", 1)[1].rsplit(b" ", 2)[0] for line in raw.partition(b"\n\n")[0].splitlines()
                   if line.startswith((b"author ", b"committer "))]
        if authors != [expected, expected]:
            raise ValueError("Unexpected candidate identity")
    except ValueError as exc:
        raise BbxError("audit", "GIT_FENCE_DENY", str(exc)) from exc


def _audit_delta(repo, attempt, original):
    base, tip = attempt["base_sha"], attempt["pinned_oid"]
    scope = attempt["spec"]["scope"]
    try:
        delta = _delta(repo, base, tip, original["turn"]["deliverables"], scope)
        if delta != original.get("candidate_delta"):
            raise ValueError("Candidate differs from the frozen delta")
        entries = [(path, row["new_mode"].encode(), row["oid"].encode()) for path, row in delta.items()]
        check_changes(entries, scope, lambda *args, **kwargs: g.output(repo, *args, **kwargs), tree_oid=tip)
    except ValueError as exc:
        raise BbxError("audit", "GIT_FENCE_DENY", str(exc)) from exc
    return entries


def is_export(row):
    if row["dispatch_kind"] != "worker" or row.get("candidate_round_id") != row["round_id"]:
        return False
    turn = row["turn"]
    # A physical worker can also export partial work with a blocked receipt.
    partial = turn["worker_state"] == "blocked" and "dynamic_read_pins" not in row and turn["deliverables"]
    return turn["ok"] is True and (turn["worker_state"] == "completed" or bool(partial))


def check_inline_export(repo, original):
    """A replay uses a merged tree. A direct inline export must reproduce its frozen edits."""
    spec = original["spec"]
    if "edits" not in spec or "prior_deliverables" in original:
        return
    try:
        edits = parse_batch_edits(spec["edits"])
        if _edits.manifest(edits) != original["turn"]["deliverables"]:
            raise ValueError("Inline edits differ from the frozen manifest")
        _, updated = _edits.apply(repo, original["base_sha"], edits, spec["scope"])
        for path, (_, data) in updated.items():
            if g.line(repo, "hash-object", "--stdin", input=data) != original["candidate_delta"][path]["oid"]:
                raise ValueError(f"Inline edits differ from the exported blob: {path}")
    except ValueError as exc:
        raise BbxError("audit", "GIT_FENCE_DENY", str(exc)) from exc


def _audit_legacy_export(repo, run, item, original):
    """Physical exports bind paths to a manifest but have no frozen blob delta or read set."""
    if "candidate_delta" in original:
        raise BbxError("recast", "STAGED_CHAIN_MISMATCH", item["slice_id"])
    check_origin(repo, run, item, original, legacy=True)
    scope = original["spec"]["scope"]
    declared = _operations(original["turn"]["deliverables"], scope, legacy=True)
    tip = original["pinned_oid"]
    entries = changes(repo, original["base_sha"], tip)
    try:
        if {path for path, _, _ in entries} != declared.keys():
            raise ValueError("Candidate paths differ from the worker manifest")
        check_changes(entries, scope, lambda *args, **kwargs: g.output(repo, *args, **kwargs), tree_oid=tip)
    except ValueError as exc:
        raise BbxError("audit", "GIT_FENCE_DENY", str(exc)) from exc


def audit_export_retirement(repo, run, item, original):
    """Prove a worker's own export under its frozen scope, without authorizing reuse."""
    if not is_export(original):
        raise BbxError("audit", "GIT_FENCE_DENY", "Candidate round binding mismatch")
    if "dynamic_read_pins" not in original:
        return _audit_legacy_export(repo, run, item, original)
    check_origin(repo, run, item, original)
    _audit_delta(repo, original, original)
    check_inline_export(repo, original)


def unpinned_legacy_export(item, row):
    """Only a physical worker receipt can bind an unpinned import by its own commit trailers."""
    return ("retired_workspace" in item and not row.keys() & {"pinned_oid", "dynamic_read_pins", "candidate_delta"}
            and row["dispatch_kind"] == "worker" and row.get("turn", {}).get("deliverables")
            and ("candidate_round_id" not in row or row["candidate_round_id"] == row["round_id"]))


def _interrupted(row, *, unpinned=False, reset=False):
    if (row["fence_ok"] is not None or row["ok"] is not False or row["staged"] is not False
            or row["head_sha"] != row["expected_head_sha"]):
        return False
    if row["state"] == "started":
        return True
    if row["state"] != "finished" or "owner_pid" in row:
        return False
    if reset and row["reason"] in ("SLICE_RECAST", "SLICE_REBASED"):
        return True
    return (row["reason"] == "ROUND_INTERRUPTED" and (unpinned or bool(row.get("recovery_error")))
            and bool(row.get("ended_at")))


def audit_interrupted_export(repo, run, item, attempt, *, phase):
    """Collection of an aborted lease requires its own current, persisted candidate."""
    if (not _interrupted(attempt) or type(attempt["generation"]) is not int
            or not 0 < attempt["generation"] <= item["generation"]
            or attempt["base_sha"] != slice_base(run, item) or attempt["head_sha"] != item["head_sha"]):
        raise BbxError(phase, "CANDIDATE_MISMATCH", item["slice_id"])
    audit_export_retirement(repo, run, item, attempt)
    return attempt["pinned_oid"]


def _reset_export(repo, run, item, row):
    """Bind the old ledger HEAD to a workspace reset without making the export reusable."""
    base = slice_base(run, item)
    if item["head_sha"] != base or row["generation"] >= item["generation"]:
        return False
    old = row["base_sha"]
    if old != base and not g.ancestor(repo, old, base):
        return False
    # Later resets can only move between bare bases without another publication.
    head = base
    for entry in reversed(item.get("rebases", ())):
        if base == old:
            break
        if entry.get("target_tip") != base or head != base:
            return False
        base, head = entry.get("old_base_sha"), entry.get("old_head_sha")
        if base == old and head == row["head_sha"]:
            return True
    if base != old or head != base:
        return False
    return any(entry.get("previous_head_sha") == row["head_sha"] and entry.get("previous_head_source") == "ledger"
               for entry in item.get("recasts", ()))


def claim_retired_import(repo, run, item, row, imported):
    """Prove the original export only. Reuses and unrelated interruptions leave the search open."""
    unpinned = "pinned_oid" not in row
    if unpinned:
        if not unpinned_legacy_export(item, row):
            return None
        trailer = f"{TRAILERS[-1]}: {row['round_id']}".encode()
        if trailer not in g.output(repo, "cat-file", "commit", imported).splitlines():
            return None
        # Supply the missing binding for this audit only. Never backfill the ledger.
        row = dict(row, pinned_oid=imported, candidate_round_id=row["round_id"])
    elif row["pinned_oid"] != imported or row["candidate_round_id"] != row["round_id"]:
        return None
    reset = _reset_export(repo, run, item, row)
    if row["fence_ok"] is True:
        valid = (reset and not unpinned and row["state"] == "finished" and row.get("ended_at")
                 and "owner_pid" not in row and row["head_sha"] == imported and row["full_commits"] == [imported])
    else:
        current = row["base_sha"] == slice_base(run, item) and row["head_sha"] == item["head_sha"]
        valid = (current or reset) and _interrupted(row, unpinned=unpinned, reset=reset)
    if not valid:
        raise BbxError("recast", "CANDIDATE_MISMATCH", item["slice_id"])
    audit_export_retirement(repo, run, item, row)
    return imported


def retired_imports(item):
    yield from item.get("retired_imports", ())
    for row in item.get("recasts", ()):
        if row.get("abandoned_imported_oid"):
            yield row["abandoned_imported_oid"]
        if row.get("previous_head_source") == "imported_ref":
            yield row["previous_head_sha"]


def audit_retirement(repo, run, item, attempt):
    """Missing pins exclude publication. Withdrawal still checks all available export evidence."""
    if "dynamic_read_pins" in attempt:
        audit(repo, run, item, attempt)
        return
    original = exporter(item, attempt)
    if "dynamic_read_pins" in original or "candidate_delta" in attempt:
        raise BbxError("recast", "STAGED_CHAIN_MISMATCH", item["slice_id"])
    if original["round_id"] != attempt["round_id"] and (
            attempt["dispatch_kind"] != "reverify" or "runner_authority" in attempt
            or original.get("fence_ok") is not True or original["state"] != "finished"):
        raise BbxError("recast", "STAGED_CHAIN_MISMATCH", item["slice_id"])
    audit_export_retirement(repo, run, item, original)


def audit(repo, run, item, attempt):
    """Validate the persisted OID and original round identity independently of the draft."""
    check_origin(repo, run, item, attempt)
    tip = attempt["pinned_oid"]
    entries = _audit_delta(repo, attempt, owner(item, attempt, run=run))
    return {"head_sha": tip, "full_commits": [tip], "delta_commits": [] if tip == attempt["expected_head_sha"] else [tip],
            "touched_paths": sorted(path for path, _, _ in entries), "fence_ok": True, "clean": True}
