"""Build and audit a single runtime-owned commit from a worker manifest."""

from contextlib import ExitStack
from hashlib import sha256
import os
from pathlib import Path
import stat
import tempfile

from contracts.ports.runner_contract import parse_deliverables
from contracts.primitives.path_rules import fold, is_metadata_path, repo_path
from vocab import BbxError

from . import _git as g
from .hooks.rules import MAX_BLOB_BYTES, body_lines, check_changes, check_path, raw_changes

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


def _read_entry(worker, path):
    """Never traverse a draft symlink, even when testing a deletion."""
    with ExitStack() as stack:
        def opened(name, flags, parent=None):
            fd = os.open(name, flags | os.O_NOFOLLOW, dir_fd=parent)
            stack.callback(os.close, fd)
            return fd

        parent = opened(worker, os.O_RDONLY | os.O_DIRECTORY)
        *folders, name = path.split("/")
        try:
            for folder in folders:
                parent = opened(folder, os.O_RDONLY | os.O_DIRECTORY, parent)
            info = os.stat(name, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            return None
        if stat.S_ISLNK(info.st_mode):
            return "120000", os.fsencode(os.readlink(name, dir_fd=parent))
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"Expected a regular file or symlink: {path}")
        fd = opened(name, os.O_RDONLY | os.O_NONBLOCK, parent)
        if not os.path.samestat(info, os.fstat(fd)):
            raise ValueError(f"File changed during export: {path}")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            data = stream.read(MAX_BLOB_BYTES + 1)
        if len(data) > MAX_BLOB_BYTES:
            raise ValueError(f"Git blob exceeds 2 MiB: {path}")
        return ("100755" if info.st_mode & stat.S_IXUSR else "100644"), data


def draft_entries(worker, base):
    """Fingerprint individual draft changes, independent of the folded dirty-path preview."""
    tracked = g.output(worker, "diff", "--name-only", "-z", *_DIFF, base, "--", *g._WORKER_PATHS)
    others = g.output(worker, "ls-files", "--others", "-z", "--exclude-per-directory=.gitignore",
                      "--", *g._WORKER_PATHS)
    for path in (tracked + others).split(b"\0"):
        if not path:
            continue
        try:
            entry = _read_entry(worker, repo_path(os.fsdecode(path)))
        except (OSError, ValueError):
            # Unreadable or unsupported entries cannot establish salvageable progress.
            continue
        yield path, None if entry is None else (entry[0], sha256(entry[1]).digest())


def _operations(manifest, scope):
    try:
        items = parse_deliverables(manifest)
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
                raise BbxError("audit", code, str(exc)) from exc
            operations[path] = op
    return operations


def _tree(repo, worker, base, operations):
    with tempfile.TemporaryDirectory(prefix="bbx-index-") as temp:
        env = {"GIT_INDEX_FILE": str(Path(temp) / "index")}
        g.git(repo, "read-tree", base, env=env)
        tracked = set(map(os.fsdecode, g.output(repo, "ls-files", "-z", env=env).split(b"\0")))
        entries = []
        for path, op in operations.items():
            file = _read_entry(worker, path)
            if (path in tracked) != (op != "add") or (file is None) != (op == "delete"):
                raise BbxError("audit", "DELIVERABLE_MISMATCH", f"{op}: {path}")
            if file is None:
                mode, oid = "0", "0" * len(base)
            else:
                mode, data = file
                oid = g.line(repo, "hash-object", "-w", "--stdin", input=data)
            entries.append(os.fsencode(f"{mode} {oid}\t{path}\0"))
        g.git(repo, "update-index", "-z", "--index-info", input=b"".join(entries), env=env)
        tree = g.line(repo, "write-tree", env=env)
        if {path for path, _, _ in changes(repo, base, tree)} != operations.keys():
            raise BbxError("audit", "DELIVERABLE_MISMATCH", "Manifest differs from the frozen tree delta")
        return tree


def export(repo, worker, run, item, attempt):
    manifest = attempt["turn"]["deliverables"]
    if not manifest:
        raise BbxError("audit", "DELIVERABLES_MISSING", "Completed work requires a nonempty manifest")
    operations = _operations(manifest, attempt["spec"]["scope"])
    base, sid = attempt["base_sha"], item["slice_id"]
    try:
        tree = _tree(repo, worker, base, operations)
        identity = run["run_id"], sid, attempt["round_id"]
        intent = " ".join((attempt["spec"].get("intent") or run["goal"] or sid).split())
        title = intent[:90]
        message = (f"feat({sid}): {title}\n\nIntent: {intent}\n"
                   f"Approach: Export {len(manifest)} declared changes against {base}\n"
                   "Verify: Run the frozen slice check on this candidate")
        stamped = "\n".join(body_lines(message, identity, stamp=True)) + "\n"
        return g.line(repo, "-c", f"user.name={g.IDENTITY_CONFIG['user.name']}",
                      "-c", f"user.email={g.IDENTITY_CONFIG['user.email']}", "commit-tree", "--no-gpg-sign",
                      tree, "-p", base, input=stamped.encode())
    except (OSError, ValueError) as exc:
        raise BbxError("audit", "GIT_FENCE_DENY", str(exc)) from exc


def audit(repo, run, item, attempt):
    """Validate the persisted OID and original round identity independently of the draft."""
    base, tip = attempt["base_sha"], attempt["pinned_oid"]
    if g.line(repo, "rev-list", "-1", "--parents", tip).split() != [tip, base]:
        raise BbxError("audit", "NON_LINEAR_HISTORY", tip)
    scope = attempt["spec"]["scope"]
    identity = run["run_id"], item["slice_id"], attempt["candidate_round_id"]
    try:
        check_tree(repo, tip)
        entries = changes(repo, base, tip)
        original = next((row for row in item["rounds"] if row["round_id"] == identity[2]), None)
        if (not original or original.get("pinned_oid") != tip or original["base_sha"] != base
                or original["dispatch_kind"] != "worker"):
            raise ValueError("Candidate round binding mismatch")
        declared = _operations(original["turn"]["deliverables"], scope)
        if not entries or {path for path, _, _ in entries} != declared.keys():
            raise ValueError("Candidate paths differ from the worker manifest")
        check_changes(entries, scope, lambda *args, **kwargs: g.output(repo, *args, **kwargs), tree_oid=tip)
        raw = g.output(repo, "cat-file", "commit", tip)
        body_lines(raw.partition(b"\n\n")[2].decode(), identity)
        expected = f"{g.IDENTITY_CONFIG['user.name']} <{g.IDENTITY_CONFIG['user.email']}>".encode()
        authors = [line.split(b" ", 1)[1].rsplit(b" ", 2)[0] for line in raw.partition(b"\n\n")[0].splitlines()
                   if line.startswith((b"author ", b"committer "))]
        if authors != [expected, expected]:
            raise ValueError("Unexpected candidate identity")
    except ValueError as exc:
        raise BbxError("audit", "GIT_FENCE_DENY", str(exc)) from exc
    return {"head_sha": tip, "full_commits": [tip], "delta_commits": [] if tip == attempt["expected_head_sha"] else [tip],
            "touched_paths": sorted(path for path, _, _ in entries), "fence_ok": True, "clean": True}


def reclaimable(repo, worker, item):
    """Only collect drafts whose files still match the frozen candidate."""
    if g.head(worker) != item["base_sha"] or g.git(worker, "diff", "--quiet", "--cached", check=False).returncode:
        return False
    with tempfile.TemporaryDirectory(prefix="bbx-gc-") as temp:
        env = {"GIT_INDEX_FILE": str(Path(temp) / "index"), "GIT_WORK_TREE": str(worker)}
        tip = item["head_sha"]
        g.git(repo, "read-tree", tip, env=env)
        if g.git(repo, "diff", "--quiet", "--no-ext-diff", tip, "--", env=env, check=False).returncode:
            return False
        if next(g._untrusted_ignored(repo, tip, env=env), None) is not None:
            return False
        return not g.output(repo, "ls-files", "-z", "--others", "--exclude-per-directory=.gitignore",
                            "--", *g._WORKER_PATHS, env=env)
