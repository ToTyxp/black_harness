"""Replay staged candidates and publish with a checked reference transaction."""

from dataclasses import asdict
import os
from pathlib import Path

from contracts.policies.model_policy import get_worker_context_policy
from contracts.primitives.path_rules import fold
from vocab import BbxError

from . import _context_pack, _edits, _git as g, _lease_state as leases, _records, _verify
from ._candidate_tree import audit, changes, check_tree
from ._stage import check_pins, check_protection
from ._spec import staged_round
from .hooks.rules import check_changes
from ._snapshots import load_branch_snapshot, registered_child


def _check_instance(state, target, expected):
    _records.require_active_branch(state, target)
    snapshot = load_branch_snapshot(state, target)
    if snapshot is None or snapshot.instance_id != expected:
        raise BbxError("land", "BRANCH_INSTANCE_MISMATCH", target)
    if snapshot.merged_verified_sha:
        raise BbxError("land", "RUN_CLOSED", target)
    return snapshot


def publication_protection(run, snapshot):
    """A submitted batch stays bound to its original contract through manual recovery."""
    if "request" in run and snapshot.contract_version != run["contract_version"]:
        raise BbxError("lease", "BRANCH_CONTRACT_CHANGED", run["run_id"])
    return snapshot.contract.protect


def _path_group(used, paths):
    files = {fold(path): path for path in paths}
    dirs = {fold(str(parent)): str(parent) for path in paths
            for parent in Path(path).parents if parent != Path(".")}
    for key, path in files.items():
        if key in used and used[key][0] == "directory":
            raise BbxError("land", "BATCH_CONFLICT", f"{path} overlaps {used[key][1]}")
    for key, path in dirs.items():
        if key in used and used[key] != ("directory", path):
            raise BbxError("land", "BATCH_CONFLICT", f"{path} overlaps {used[key][1]}")
    used.update((key, ("directory", path)) for key, path in dirs.items())
    used.update((key, ("file", path)) for key, path in files.items())


def _text_conflicts(repo, raw, parent, tip, commit, manifest):
    """Accept only content conflicts at unchanged regular-file paths."""
    stages = {}
    for row in raw.split(b"\0")[1:]:
        if not row:
            break
        header, name = row.split(b"\t", 1)
        mode, oid, stage = header.decode().split()
        stages.setdefault(os.fsdecode(name), {})[int(stage)] = (mode, oid)
    paths = sorted(stages)
    trees = [_edits.entries(repo, rev, paths) for rev in (parent, tip, commit)]
    edits = {item["path"] for item in manifest if item["op"] in ("add", "modify")}
    conflicts = []
    for path, rows in stages.items():
        entries = [tree.get(path) for tree in trees]
        actual = {i: (e.mode, e.oid) for i, e in enumerate(entries, 1) if e}
        if (path not in edits or rows != actual or not {2, 3} <= rows.keys()
                or len({mode for mode, _ in rows.values()}) != 1):
            raise BbxError("rebase", "REBASE_NON_TEXT_CONFLICT", path)
        conflict = {"path": path}
        for side, entry in zip(("base", "target", "candidate"), entries):
            text = _context_pack.text_blob(repo, entry) if entry else ""
            if text is None:
                raise BbxError("rebase", "REBASE_NON_TEXT_CONFLICT", path)
            conflict[side] = text
        conflicts.append(conflict)
    if not conflicts:
        raise BbxError("rebase", "REBASE_NON_TEXT_CONFLICT", commit)
    _context_pack.encode(conflicts, get_worker_context_policy().max_initial_bytes)
    return conflicts


def _replay(repo, tip, parent, commit, scope, *, rebase_manifest=None):
    """Replay an audited linear candidate. Only a merge creates a new tree to audit."""
    if tip == parent:
        return commit
    options = ("-z",) if rebase_manifest is not None else ()
    merged = g.merge_tree(repo, *options, f"--merge-base={parent}", tip, commit, replay=True)
    if merged.returncode == 1:
        if rebase_manifest is not None:
            conflicts = _text_conflicts(repo, merged.stdout, parent, tip, commit, rebase_manifest)
            return merged.stdout.partition(b"\0")[0].decode(), conflicts
        raise BbxError("land", "BATCH_CONFLICT", os.fsdecode(merged.stderr).strip() or
                       f"Replay of {commit} conflicts with {tip}")
    if merged.returncode:
        raise BbxError("git", "GIT_FAILED", os.fsdecode(merged.stderr).strip() or "merge-tree",
                       exit_code=merged.returncode)
    tree = os.fsdecode(merged.stdout.partition(b"\0")[0]).splitlines()[0]
    delta = changes(repo, tip, tree)
    if not delta:
        raise BbxError("land", "EMPTY_DELTA", commit)
    try:
        check_changes(delta, scope, lambda *args, **kwargs: g.output(repo, *args, **kwargs),
                      tree_oid=tree)
        check_tree(repo, tree)
    except ValueError as exc:
        raise BbxError("land", "GIT_FENCE_DENY", str(exc)) from exc
    if rebase_manifest is not None:
        return tree, []
    raw = g.output(repo, "cat-file", "commit", commit)
    headers, _, message = raw.partition(b"\n\n")
    fields = dict(row.split(b" ", 1) for row in headers.splitlines() if not row.startswith(b" "))
    author, ident = fields[b"author"].rsplit(b" <", 1)
    email, date = ident.rsplit(b"> ", 1)
    env = {"GIT_AUTHOR_NAME": os.fsdecode(author), "GIT_AUTHOR_EMAIL": os.fsdecode(email),
           "GIT_AUTHOR_DATE": os.fsdecode(date), "GIT_COMMITTER_NAME": g.IDENTITY_CONFIG["user.name"],
           "GIT_COMMITTER_EMAIL": g.IDENTITY_CONFIG["user.email"],
           "GIT_COMMITTER_DATE": os.fsdecode(fields[b"committer"].rsplit(b"> ", 1)[1])}
    encoding = os.fsdecode(fields.get(b"encoding", b"UTF-8"))
    return g.line(repo, "-c", f"i18n.commitEncoding={encoding}", "commit-tree",
                  "--no-gpg-sign", tree, "-p", tip, input=message, env=env)


def _staged_attempt(run, sid):
    item = run["slices"][sid]
    if item.get("lease", {}).get("state") == "ABSORBED":
        return item["rounds"][-1]
    try:
        return staged_round(item)
    except StopIteration as exc:
        raise BbxError("land", "STAGED_CHAIN_MISMATCH", sid) from exc


def _shared_owners(shared, path_owners):
    return {sid for path in shared for sid in path_owners.get(fold(path), ())}


def _shared_failure(repo, tip, run, owners):
    commands = {}
    for sid in sorted(owners):
        cmd = _staged_attempt(run, sid)["spec"]["verify_cmd"]
        commands.setdefault(cmd, []).append(sid)
    for cmd in sorted(commands):
        result = _verify.verify(repo, tip, cmd)
        if not result.ok:
            return {"code": "SHARED_MERGE_VERIFY_FAILED", "verify": asdict(result), "owners": commands[cmd]}
    return None


def record_join_failure(item, attempt, target, result, peers, *, landed_owner=None):
    """Keep the verification on its round across reverify of the same export."""
    attempt["join_verify"] = result
    item["join_failure"] = dict(target_tip=target, staged_oid=attempt["pinned_oid"],
                                round_id=attempt["round_id"], peers=peers)
    if landed_owner:
        item["join_failure"]["landed_owner"] = landed_owner


def _matches_landed_command(run, owner, command):
    prior = run["partial_landed"]
    sid = owner["slice_id"]
    if (not prior or owner not in prior["commit_map"]
            or prior["slice_heads"].get(sid) != owner["landed_oid"]):
        return False
    source = _staged_attempt(run, sid)
    return source["pinned_oid"] == owner["source_oid"] and source["spec"]["verify_cmd"] == command


def failed_join(run, item, attempt, target):
    binding = item.get("join_failure")
    if not binding or binding["target_tip"] != target or binding["staged_oid"] != attempt["pinned_oid"]:
        return False
    for sid, oid in binding["peers"].items():
        peer = run["slices"][sid]
        if not leases.publishable(peer) or peer["staged_oid"] != oid:
            return False
    row = next((a for a in reversed(item["rounds"]) if a["round_id"] == binding["round_id"]), None)
    if (not row or row.get("pinned_oid") != binding["staged_oid"]
            or row.get("candidate_round_id") != attempt["candidate_round_id"]):
        return False
    result = row.get("join_verify")
    if (not result or result["ok"] is not False or not result["reason"]
            or row["spec"]["verify_cmd"] != attempt["spec"]["verify_cmd"]):
        return False
    if owner := binding.get("landed_owner"):
        return _matches_landed_command(run, owner, result["command"])
    return result["command"] == row["spec"]["verify_cmd"]


def _prepare(repo, run, current, *, handoff):
    planned = run["planned_slices"]
    prepared, _ = _prepare_pass(repo, run, current, planned, handoff=handoff)
    if not handoff or "join_failure" not in prepared:
        return prepared
    # Submitted commands can interact even when no paths overlap.
    replay_shared = set(map(fold, prepared["shared_paths_merged"]))
    while True:
        prepared, discovered = _prepare_pass(repo, run, current, planned, handoff=True, replay_shared=replay_shared)
        if not discovered:
            return prepared
        replay_shared.update(discovered)


def _candidate(repo, run, sid, tip):
    pinned = run["slices"][sid]["staged_oid"]
    ref = g.staged_ref(run["run_id"], sid)
    if g.ref_oid(repo, ref) != pinned:
        raise BbxError("land", "STAGE_SHA_MISMATCH", ref)
    attempt = _staged_attempt(run, sid)
    item = run["slices"][sid]
    if (attempt.get("pinned_oid") != pinned or attempt.get("full_commits") != [pinned]
            or attempt.get("base_sha") != item["base_sha"] or not attempt.get("ok")):
        raise BbxError("land", "STAGED_CHAIN_MISMATCH", sid)
    paths = set(audit(repo, run, item, attempt)["touched_paths"])
    check_pins(repo, tip, item, attempt)
    return ref, pinned, item, paths, attempt["spec"]["scope"]


def _replay_candidate(repo, tip, used, item, paths, pinned, scope):
    candidate_paths = dict(used)
    _path_group(candidate_paths, paths)
    return _replay(repo, tip, item["base_sha"], pinned, scope), candidate_paths


def _check_increment(repo, candidate, paths, path_owners, run, heads, sid, replay_shared):
    overlapping = {path for path in paths if fold(path) in path_owners}
    if replay_shared is None:
        return overlapping, None, None
    if "request" in run:
        return overlapping, None, _shared_failure(repo, candidate, run, {*heads, sid})
    # Text conflicts can hide shared paths until the next replay.
    discovered = {fold(path) for path in overlapping} - replay_shared
    if discovered:
        return overlapping, discovered, None
    owners = _shared_owners(replay_shared, path_owners)
    if replay_shared.intersection(map(fold, paths)):
        owners.add(sid)
    return overlapping, None, _shared_failure(repo, candidate, run, owners)


def _prepare_pass(repo, run, current, planned, *, handoff, replay_shared=None):
    base = run["base_sha"]
    prior = run.get("partial_landed") or {}
    if not g.ancestor(repo, prior.get("landed_oid", base), current):
        raise BbxError("land", "BATCH_CONFLICT", "Target no longer contains the batch base or prior landing")
    heads = dict(prior.get("slice_heads", {}))
    commit_map = list(prior.get("commit_map", []))
    pending = [sid for sid in planned if sid not in heads and not leases.publishable(run["slices"][sid])]
    if pending and not handoff:
        raise BbxError("land", "SLICES_NOT_STAGED", ", ".join(pending))
    used, path_owners, checks, conflicts, diagnostics = {}, {}, [], [], {}
    shared = set(prior.get("shared_paths_merged", []))
    if base != current:
        _path_group(used, {path for path, _, _ in changes(repo, base, current)})
    for row in commit_map:
        source = row["source_oid"]
        for path, _, _ in changes(repo, source + "^", source):
            path_owners.setdefault(fold(path), set()).add(row["slice_id"])
    tip = current
    for sid in planned:
        if sid in heads or sid in pending:
            continue
        try:
            ref, pinned, item, paths, scope = _candidate(repo, run, sid, tip)
            candidate, candidate_paths = _replay_candidate(repo, tip, used, item, paths, pinned, scope)
        except BbxError as exc:
            if not handoff or exc.code not in ("BATCH_CONFLICT", "API_PIN_DRIFT", "EMPTY_DELTA"):
                raise
            conflicts.append(sid)
            diagnostics[sid] = exc.to_payload()
            continue
        overlapping, discovered, failure = _check_increment(
            repo, candidate, paths, path_owners, run, heads, sid, replay_shared)
        if discovered:
            return None, discovered
        if failure:
            conflicts.append(sid)
            diagnostics[sid] = dict(failure, target_tip=tip)
            continue
        # Publish the mapping only after all shared checks pass.
        tip, used = candidate, candidate_paths
        heads[sid] = tip
        commit_map.append({"slice_id": sid, "source_oid": pinned, "landed_oid": candidate})
        checks.append([ref, pinned])
        shared.update(overlapping)
        for path in paths:
            path_owners.setdefault(fold(path), set()).add(sid)
    partial = bool(pending or conflicts)
    advanced = tip != current
    failure = None
    if advanced and replay_shared is None:
        owners = heads if "request" in run else _shared_owners(shared, path_owners)
        failure = _shared_failure(repo, tip, run, owners)
    return {"target_ref": run["target_ref"], "current_tip": current, "landed_oid": tip if advanced else None,
            "mode": "handoff" if handoff else "full", "commit_map": commit_map, "slice_heads": heads,
            "shared_paths_merged": sorted(shared), "partial": partial, "advanced": advanced,
            "pending_slices": pending, "conflicted_slices": conflicts, "staged_checks": checks,
            **({"join_failure": failure} if failure else {}),
            **({"conflict_diagnostics": diagnostics} if diagnostics else {})}, None


def prepared_ref(run):
    return f"{g.REF_ROOT}/prepared/{run['run_id']}"


def prepared_oid(run):
    last = run["landed"] or run.get("partial_landed") or {}
    return run.get("prepared_oid") or last.get("landed_oid")


def _clear_prepared(repo, run):
    ref, oid = prepared_ref(run), prepared_oid(run)
    if oid and g.ref_oid(repo, ref) == oid:
        g.git(repo, "update-ref", "--no-deref", "-d", ref, oid)


def reconcile_landing(repo, state, run):
    """Return true for a published WAL entry. Cancel only a provably unpublished checkout."""
    pending = run["pending_landing"]
    target, landed = run["target_ref"], pending["landed_oid"]
    prior = (run.get("partial_landed") or {}).get("landed_oid")
    anchor = g.ref_oid(repo, prepared_ref(run))
    if (pending["target_ref"] != target or run["prepared_oid"] != landed
            or anchor not in (None, landed, prior)):
        raise BbxError("lease", "LEASE_MISMATCH", run["run_id"])
    checkout = registered_child(repo, state, target)
    if not checkout or str(checkout) != run["child_wt"]:
        raise BbxError("lease", "WORKTREE_MISMATCH", target)
    tip = g.ref_oid(repo, target)
    if (not tip or not g.ancestor(repo, pending["current_tip"], tip)
            or not g.ancestor(repo, pending["current_tip"], landed)):
        raise BbxError("lease", "BRANCH_CAS_FAILED", target)
    published = g.ancestor(repo, landed, tip)
    if published:
        g.needs_checkout_update(checkout, target, tip, tip, recovering=False)
    else:
        g.restore_checkout(repo, checkout, target, tip, landed if tip == pending["current_tip"] else tip)
    if anchor and anchor == prior and prior != landed:
        g.git(repo, "update-ref", "--no-deref", "-d", prepared_ref(run), prior)
    if published:
        return True
    _clear_prepared(repo, run)
    run["pending_landing"] = None
    run.pop("prepared_oid")
    run.pop("publication_leases", None)
    leases.save_run(state, run)
    return False


def _finish_landing(repo, state, run, prepared):
    if prepared.get("partial"):
        run["partial_landed"] = prepared
        _record_handoff_failures(run, prepared)
    else:
        run.update(landed=prepared, partial_landed=None)
    run["pending_landing"] = None
    run.pop("prepared_oid", None)
    run.pop("publication_leases", None)
    leases.save_run(state, run)
    _clear_prepared(repo, run)


def _check_landing_protection(repo, run, prepared, protect):
    prior_count = len((run.get("partial_landed") or {}).get("commit_map", ()))
    for row in prepared["commit_map"][prior_count:]:
        for oid in dict.fromkeys((row["source_oid"], row["landed_oid"])):
            check_protection(repo, row["slice_id"], oid + "^", oid, protect)


def _isolate_join(repo, run, prepared):
    """Replay each candidate against the target with only previously landed owners."""
    failure = prepared["join_failure"]
    prior = (run["partial_landed"] or {}).get("slice_heads", {})
    sources = {row["slice_id"]: row["source_oid"] for row in prepared["commit_map"] if row["slice_id"] not in prior}
    if len(sources) == 1:
        return sources, {next(iter(sources)): failure}
    isolated = {}
    for sid in sources:
        # A previously landed command runs on every submitted candidate in isolation.
        if "request" in run and not prior and sid not in failure["owners"]:
            continue
        single, _ = _prepare_pass(repo, run, prepared["current_tip"], (sid,), handoff=True)
        isolated[sid] = single.get("join_failure")
    return sources, isolated


def _check_sources(repo, run, sources):
    for sid, oid in sources.items():
        ref = g.staged_ref(run["run_id"], sid)
        if g.ref_oid(repo, ref) != oid:
            raise BbxError("land", "STAGE_SHA_MISMATCH", ref)


def _record_failed_join(run, target, sources, isolated):
    prior = (run["partial_landed"] or {}).get("commit_map", ())
    for sid, failure in isolated.items():
        if not failure:
            run["slices"][sid].pop("join_failure", None)
            continue
        owners = failure["owners"]
        landed_owner = next((row for row in prior if row["slice_id"] in owners), None)
        if sid not in owners and not landed_owner:
            continue
        peers = {key: value for key, value in sources.items() if key != sid}
        record_join_failure(run["slices"][sid], _staged_attempt(run, sid), target, failure["verify"], peers,
                            landed_owner=None if sid in owners else landed_owner)


def _record_handoff_failures(run, prepared):
    # A later accepted slice invalidates evidence against an intermediate prefix.
    target = prepared["landed_oid"] or prepared["current_tip"]
    for sid, diagnostic in prepared.get("conflict_diagnostics", {}).items():
        if "target_tip" not in diagnostic:
            continue
        failure = diagnostic if diagnostic.pop("target_tip") == target else None
        _record_failed_join(run, target, {}, {sid: failure})
        diagnostic.pop("owners")


def _reject_join(repo, state, run, prepared, sources, isolated):
    failure = prepared["join_failure"]
    result = failure["verify"]
    _check_sources(repo, run, sources)
    _record_failed_join(run, prepared["current_tip"], sources, isolated)
    leases.save_run(state, run)
    if "request" in run:
        raise BbxError("land", result["reason"], result["output_tail"])
    raise BbxError("land", failure["code"], f"{result['command']}: {result['reason']}\n{result['output_tail']}")


def land(repo, state, run_id, *, handoff=False):
    for _ in range(3):
        with state.policy_lock(), state.run_lock(run_id):
            run = state.run(run_id)
            _records.require_active_branch(state, run["target_ref"], run=run)
            leases.require_manual_publication(run)
            if run["landed"] is not None:
                _clear_prepared(repo, run)
                return run["landed"]
            if run.get("merged_verified_sha"):
                raise BbxError("land", "RUN_CLOSED", run_id)
            leases.check_publication(state, run)
            target = run["target_ref"]
            snapshot = _check_instance(state, target, run["instance_id"])
            if pending := run["pending_landing"]:
                handoff = pending.get("mode") == "handoff"
                if reconcile_landing(repo, state, run):
                    _finish_landing(repo, state, run, pending)
                    return pending
            protect = publication_protection(run, snapshot)
            current = g.ref_oid(repo, target)
            if current is None:
                raise BbxError("land", "TARGET_BRANCH_MISSING", target)

        # Replay and shared verify commands consume a snapshot without holding any locks.
        prepared = _prepare(repo, run, current, handoff=handoff)
        _check_landing_protection(repo, run, prepared, protect)
        if "join_failure" in prepared:
            sources, isolated = _isolate_join(repo, run, prepared)

        def record():
            _clear_prepared(repo, run)
            for sid in prepared["slice_heads"]:
                run["slices"][sid].pop("join_failure", None)
            run["publication_leases"] = [asdict(row) for sid, row in reservations.items()
                                         if sid in prepared["slice_heads"]]
            run.update(pending_landing=prepared, prepared_oid=prepared["landed_oid"])
            leases.save_run(state, run)
            g.publish_ref(repo, prepared_ref(run), prepared["landed_oid"])

        try:
            with state.policy_lock(), state.run_lock(run_id):
                # Never replace concurrent staging, recovery or another landing with the old snapshot.
                if state.run(run_id) != run:
                    continue
                reservations = leases.check_publication(state, run)
                latest = _check_instance(state, target, run["instance_id"])
                if latest.contract.protect != protect or latest.contract_version != snapshot.contract_version:
                    continue
                if g.ref_oid(repo, target) != current:
                    raise BbxError("land", "BRANCH_CAS_FAILED", target)
                if "join_failure" in prepared:
                    _reject_join(repo, state, run, prepared, sources, isolated)
                failed = {sid: run["slices"][sid]["staged_oid"]
                          for sid, diagnostic in prepared.get("conflict_diagnostics", {}).items()
                          if "target_tip" in diagnostic}
                _check_sources(repo, run, failed)
                if prepared["landed_oid"] is None:
                    if failed:
                        _record_handoff_failures(run, prepared)
                        leases.save_run(state, run)
                    _clear_prepared(repo, run)
                    return prepared
                g.advance(repo, target, current, prepared["landed_oid"],
                          verify=prepared["staged_checks"], record=record)
                _finish_landing(repo, state, run, prepared)
                return prepared
        except BbxError as exc:
            if exc.code != "BRANCH_CAS_FAILED" or g.ref_oid(repo, target) == current:
                raise
    raise BbxError("land", "BRANCH_CAS_FAILED", target)
