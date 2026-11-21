#!/usr/bin/env sh
# Manage child branches and import isolated worker commits through a quarantined bundle.
set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
exec python3 -B - "$SCRIPT_DIR" "$@" <<'PY'
import argparse
from contextlib import contextmanager, ExitStack, nullcontext
import datetime as dt
import errno
import fcntl
from functools import cache
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile

script_dir = Path(sys.argv[1])
schema_path = script_dir.parent / "scripts" / "bbx_schema.py"
sys.path[:0] = [str(schema_path.parent), str(script_dir)]
import bbx_schema as schema
from bbx_pool_home import write_private

MAIN = schema.MAIN_REF
RUNS = (Path.home() / ".gemini-codex-runs").resolve()
CHILD_SLUG_LIMIT = 80
CHILD_SLUG_PREFIX = "child-"


def reject(code, message, status=64):
    raise schema.SchemaError(code, message, status)


def git(repo, *args, **kwargs):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, **kwargs)


def git_text(repo, *args):
    return git(repo, *args, stdout=subprocess.PIPE, text=True).stdout.removesuffix("\n")


def require_oid(oid):
    if not schema.HEX40_RE.fullmatch(oid):
        reject("BAD_SHA", "Expected a 40-character lowercase commit SHA")
    return oid


def branch_ref(repo, name):
    short = name.removeprefix("refs/heads/")
    if short.casefold() == "main":
        reject("MAIN_BRANCH_DENY", "A child or worker target must be a branch other than main")
    if not short or short.startswith(("-", "refs/")) or short == "HEAD":
        reject("BAD_BRANCH", f"Invalid branch name: {name!r}")
    ref = f"refs/heads/{short}"
    if subprocess.call(["git", "-C", str(repo), "check-ref-format", ref]) != 0:
        reject("BAD_BRANCH", f"Invalid branch name: {name!r}")
    return ref


def managed_path(path, repo):
    if path.resolve() != path or not path.is_relative_to(RUNS) or path == RUNS:
        reject("MANAGED_PATH_DENY", f"Unsafe managed path: {path}", 69)
    if repo.is_relative_to(path):
        reject("MANAGED_PATH_DENY", f"Managed path contains the primary repository: {path}", 69)
    return path


def repo_runs(repo):
    key = hashlib.sha1(os.fsencode(repo)).hexdigest()[:8]
    return RUNS / f"{repo.name}-{key}"


def metadata_path(repo, wt):
    key = hashlib.sha1(os.fsencode(wt)).hexdigest()
    return Path(schema._repo_common_git(str(repo))) / "gate-receipts" / "worktrees" / f"{key}.json"


def read_json(path):
    with open(path, encoding="utf-8") as stream:
        return json.load(stream)


def read_receipt(path):
    raw = Path(path).read_bytes()
    return json.loads(raw.decode("utf-8")), raw


def archive_receipt(path, raw):
    path.parent.mkdir(parents=True, exist_ok=True)
    write_private(path, raw)


def registration(repo, wt, base=None):
    managed_path(wt, repo)
    path = metadata_path(repo, wt)
    if not path.is_file():
        reject("WT_VERIFY_REJECT", f"No registered worker clone at {wt}", 69)
    meta = read_json(path)
    if meta.get("wt_real") != str(wt) or meta.get("repo_real") != str(repo) or (
        base is not None and meta.get("k_sha") != base
    ):
        reject("WT_VERIFY_REJECT", "Worker registration does not match the supplied repository or base", 69)
    return meta


def worker_context(meta, ticket=None):
    ticket = ticket or {}
    session = ticket.get("codex_session_id")
    return {
        "goal": ticket.get("goal") or meta.get("goal") or "",
        "codex_session_id": session if session is not None else meta.get("codex_session_id"),
    }


def save_registration(repo, wt, meta):
    path = metadata_path(repo, wt)
    schema._atomic_write_json(str(path), meta)
    schema._atomic_write_json(str(index_path(path)), meta)


def index_path(path):
    return Path(schema.get_config_dir()) / "wt-index" / path.name


def ensure_commit(repo, source, base):
    if not schema._git_ref_oid(str(repo), f"{base}^{{commit}}"):
        git(repo, "fetch", "--quiet", "--no-tags", "--no-write-fetch-head", "--", str(source), base)


def clone_step_objects(wt, step_git, base):
    source = wt / ".git" / "objects"
    git(wt, "init", "--bare", "--quiet", "--template=", str(step_git))
    objects = step_git / "objects"
    if source.is_symlink() or source.stat().st_dev != objects.stat().st_dev:
        raise OSError("Step object clone requires a local object directory on the same volume")

    def walk_error(exc):
        raise exc

    for directory, _, files in os.walk(source, onerror=walk_error):
        for name in files:
            src = Path(directory) / name
            relative = src.relative_to(source)
            if relative == Path("info/alternates") or not stat.S_ISREG(src.lstat().st_mode):
                continue
            dest = objects / relative
            dest.parent.mkdir(parents=True, exist_ok=True)
            subprocess.run(["/bin/cp", "-c", src, dest], check=True, stderr=subprocess.PIPE)
            copied = dest.lstat()
            if not stat.S_ISREG(copied.st_mode) or copied.st_nlink != 1:
                raise OSError("Step objects must be independent regular files")
    if os.path.lexists(objects / "info" / "alternates"):
        raise OSError("Step objects must be self-contained")
    git(step_git, f"--git-dir={step_git}", "rev-list", "--objects", "-n", "1", base,
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)


def init_step_repo(repo, wt, base, module):
    task_tmp = wt / ".task-tmp"
    step_git = task_tmp / "step-repo.git"
    cloned = False
    if sys.platform == "darwin":
        try:
            clone_step_objects(wt, step_git, base)
            cloned = True
        except (OSError, subprocess.CalledProcessError):
            if step_git.exists():
                shutil.rmtree(step_git)
    if not cloned:
        git(repo, "clone", "--bare", "--no-local", "--quiet", str(repo), str(step_git))
        ensure_commit(step_git, repo, base)
    git(step_git, "update-ref", "refs/heads/step", base)
    git(step_git, "symbolic-ref", "HEAD", "refs/heads/step")
    git(step_git, f"--work-tree={wt}", "read-tree", base)
    config = {
        **worker_config(),
        "core.hooksPath": str((script_dir / "hooks").resolve()),
        "bbx.moduleId": module,
        "bbx.mode": "agile",
        "gc.auto": "0",
    }
    for key, value in config.items():
        git(step_git, "config", key, value)
    wrapper = task_tmp / "bbx-step-git"
    shutil.copyfile(script_dir / "bbx-step-git.sh", wrapper)
    wrapper.chmod(0o755)


def worker_config():
    return {
        "user.name": os.environ.get("BBX_WORKER_GIT_NAME", schema.DEFAULT_WORKER_NAME),
        "user.email": os.environ.get("BBX_WORKER_GIT_EMAIL", schema.DEFAULT_WORKER_EMAIL),
        "commit.gpgsign": "false",
        "maintenance.auto": "false",
    }


@contextmanager
def file_lock(path, *, blocking=True, create=True):
    flags = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
    try:
        fd = os.open(path, flags | (os.O_CREAT if create else 0), 0o600)
    except FileNotFoundError:
        if create:
            raise
        yield
        return
    try:
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode):
            raise OSError("Lock must be a regular file")
        fcntl.flock(fd, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        if not os.path.samestat(opened, path.lstat()):
            raise OSError("Lock path changed while waiting")
        yield
    finally:
        os.close(fd)


class StepRepoUnavailable(schema.SchemaError):
    def __init__(self, wt):
        super().__init__("IMPORT_REJECT", f"Busy, missing or unsafe step-repo.git in {wt}", 70)


@contextmanager
def locked_step_repo(wt, *, blocking=True, create=True):
    step_git = wt / ".task-tmp" / "step-repo.git"
    if step_git.parent.is_symlink() or step_git.is_symlink() or not step_git.is_dir():
        raise StepRepoUnavailable(wt)
    with ExitStack() as locks:
        try:
            locks.enter_context(file_lock(step_git / ".bbx-step.lock", blocking=blocking, create=create))
        except OSError as exc:
            raise StepRepoUnavailable(wt) from exc
        yield step_git


def step_tip(step_git):
    tip = schema._git_ref_oid(str(step_git), "refs/heads/step^{commit}", is_bare=True)
    if not tip:
        reject("IMPORT_REJECT", "Missing refs/heads/step commit", 70)
    return require_oid(tip)


def quarantine_step_bundle(repo, step_git, expected, pinned):
    return schema.quarantine_step_bundle(str(repo), step_git, expected, pinned, "/usr/bin/sandbox-exec")


def fetch_pinned_bundle(repo, receiver, pinned, ref_dest=None):
    q_bare, env = receiver
    refspec = f"+{pinned}:{ref_dest}" if ref_dest else pinned
    git(repo, "fetch", "--quiet", "--no-tags", "--no-write-fetch-head", q_bare, refspec,
        env=env, capture_output=True)


def quarantine_import_step_repo(repo, step_git, expected, ref_dest, *, pinned, skip_empty=False):
    if pinned == expected:
        if skip_empty:
            return
        reject("EMPTY_STEP_DELTA", "Step tip equals the expected base", 66)
    with quarantine_step_bundle(repo, step_git, expected, pinned) as receiver:
        fetch_pinned_bundle(repo, receiver, pinned, ref_dest)
    return pinned


def child_path(repo, ref):
    short = ref.removeprefix("refs/heads/")
    slug = short[5:] if short.startswith("feat/") else ""
    if (
        len(slug) > CHILD_SLUG_LIMIT
        or not re.fullmatch(r"[A-Za-z0-9._-]+", slug)
        or slug.casefold().startswith(CHILD_SLUG_PREFIX)
    ):
        stem = re.sub(r"[^A-Za-z0-9._-]+", "-", short).strip("._-") or "branch"
        suffix = "-" + hashlib.sha256(os.fsencode(ref)).hexdigest()[:16]
        stem_limit = CHILD_SLUG_LIMIT - len(CHILD_SLUG_PREFIX) - len(suffix)
        slug = f"{CHILD_SLUG_PREFIX}{stem[:stem_limit]}{suffix}"
    return managed_path(repo_runs(repo) / "children" / slug, repo)


def registered_child(repo, ref, path):
    records = schema._worktree_records(str(repo))
    if path.exists():
        if (str(path), ref) not in records:
            reject("CHILD_PATH_OCCUPIED", f"Managed child path belongs to a different checkout: {path}", 69)
        return path
    for checkout, branch in records:
        existing = Path(checkout)
        if branch == ref and existing.parent == path.parent and existing.is_dir():
            return managed_path(existing, repo)
    return None


def child_create(repo, args):
    ref = branch_ref(repo, args.branch)
    path = child_path(repo, ref)
    short = ref.removeprefix("refs/heads/")
    with schema.acquire_shared_locks(str(repo)):
        schema.require_direct_branch(str(repo), ref)
        git(repo, "worktree", "prune", "--expire", "now")
        existing = registered_child(repo, ref, path)
        if existing:
            if existing != path:
                git(repo, "worktree", "move", "--", str(existing), str(path))
            print(path)
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        if schema._git_ref_oid(str(repo), ref):
            git(repo, "worktree", "add", "--quiet", "--", str(path), short)
        else:
            base = require_oid(args.base_sha) if args.base_sha else MAIN
            git(repo, "worktree", "add", "--quiet", "-b", short, "--", str(path), base)
    print(path)


def remove_child(repo, ref):
    schema.require_direct_branch(str(repo), ref)
    path = registered_child(repo, ref, child_path(repo, ref))
    if path:
        git(repo, "worktree", "remove", "--", str(path))
    git(repo, "worktree", "prune", "--expire", "now")
    git(repo, "branch", "-D", "--", ref.removeprefix("refs/heads/"), stdout=subprocess.DEVNULL)


def child_cleanup(repo, args):
    ref = branch_ref(repo, args.branch)
    with schema.acquire_shared_locks(str(repo)):
        remove_child(repo, ref)


def child_merge(repo, args):
    ref = branch_ref(repo, args.branch)
    verified = require_oid(args.verified_sha)
    with schema.acquire_shared_locks(str(repo)):
        schema.require_direct_branch(str(repo), ref)
        if schema._git_ref_oid(str(repo), ref) != verified:
            reject("CHILD_SHA_MISMATCH", f"{ref} no longer points to {verified}. Verify the current child tip.", 77)
        current = schema._git_ref_oid(str(repo), MAIN)
        if not current or not schema._is_ancestor(str(repo), current, verified):
            reject("CHILD_MERGE_CONFLICT", "main is not an ancestor of the verified tip. Rebase and verify again.", 77)
        schema.advance_branch(str(repo), MAIN, current, verified)
        merge = Path(schema._repo_common_git(str(repo))) / "gate-receipts" / "merges" / f"{verified}.json"
        if current != verified or not merge.is_file():
            schema._atomic_write_json(str(merge), {
                "branch_ref": ref, "base_sha": current, "verified_sha": verified,
                "merged_at": dt.datetime.now(dt.timezone.utc).isoformat(),
            })
        if args.cleanup:
            remove_child(repo, ref)
    print(f"MERGED_MAIN={verified}")


def create(repo, args):
    base = require_oid(args.base_sha)
    ref = branch_ref(repo, args.target_branch)
    for part in (args.run_id, args.module_id):
        if not schema.MODULE_ID_RE.fullmatch(part) or part in (".", ".."):
            reject("BAD_WORK_REF", f"Invalid path component: {part!r}")
    branch = f"work/{args.run_id}/{args.module_id}"
    if subprocess.call(["git", "-C", str(repo), "check-ref-format", f"refs/heads/{branch}"]) != 0:
        reject("BAD_WORK_REF", f"Invalid work branch: {branch}")
    wt = managed_path(repo_runs(repo) / args.run_id / f"wt-{args.module_id}", repo)
    if git_text(repo, "cat-file", "-t", base) != "commit":
        reject("BAD_SHA", f"Worker base does not name a commit: {base}")
    with schema.acquire_shared_locks(str(repo)):
        schema.require_direct_branch(str(repo), ref)
        if wt.exists():
            reject("WT_ALREADY_EXISTS", f"Worker clone already exists at {wt}", 65)
        if not schema._git_ref_oid(str(repo), ref):
            git(repo, "update-ref", "--no-deref", ref, base, "")
        wt.parent.mkdir(parents=True, exist_ok=True)
        try:
            git(repo, "clone", "--no-local", "--no-checkout", "--quiet",
                *(f"--config={key}={value}" for key, value in worker_config().items()), str(repo), str(wt))
            ensure_commit(wt, repo, base)
            git(wt, "checkout", "--quiet", "-B", branch, base)
            task_tmp = wt / ".task-tmp"
            task_tmp.mkdir(mode=0o700)
            schema._atomic_write_json(str(task_tmp / "scope.json"), {"allowed": ["**"], "protected": []})
            init_step_repo(repo, wt, base, args.module_id)
            save_registration(repo, wt, {
                "wt_real": str(wt),
                "repo_real": str(repo),
                "common_git": schema._repo_common_git(str(repo)),
                "k_sha": base,
                "expected_head_sha": base,
                "module_id": args.module_id,
                "run_id": args.run_id,
                "mode": "agile",
                "target_ref": ref,
                "goal": args.goal.replace("\r", "").replace("\n", "")[:240],
                "codex_session_id": None,
                "active_dispatch_id": None,
                "created_at": dt.datetime.now(dt.timezone.utc).isoformat(),
            })
        except Exception:
            if wt.is_dir():
                shutil.rmtree(wt)
            raise
    print(wt)


def import_steps(repo, args):
    wt = Path(args.wt_dir).resolve()
    with schema.acquire_shared_locks(str(repo)):
        meta = registration(repo, wt)
        expected = require_oid(args.expected_base_sha or meta["k_sha"])
        with locked_step_repo(wt) as step_git:
            print(quarantine_import_step_repo(
                repo, step_git, expected, imported_ref(meta), pinned=step_tip(step_git),
            ))


def imported_ref(meta):
    return f"refs/bbx/imported/{meta['run_id']}/{meta['module_id']}"


def require_frozen_dispatch(ledger, dispatch, *, reject_code="DISPATCH_MISMATCH"):
    frozen = ledger / "dispatches" / f"{dispatch['dispatch_id']}.json"
    if frozen.is_file() and schema.validate_dispatch_envelope(read_json(frozen)) != dispatch:
        reject(reject_code, "Dispatch differs from its frozen host record", 70)
    return frozen


def publish_salvage(repo, wt, meta, pinned, receiver):
    ref = imported_ref(meta)
    previous = schema._git_ref_oid(str(repo), ref)
    fetch_pinned_bundle(repo, receiver, pinned)
    path = metadata_path(repo, wt)
    updated = {**meta, "expected_head_sha": pinned}
    missing = object()
    with ExitStack() as rollback:
        for target in (index_path(path), path):
            try:
                original = read_json(target)
            except FileNotFoundError:
                original = missing
            schema._atomic_write_json(str(target), updated)
            if original is missing:
                rollback.callback(target.unlink, missing_ok=True)
            else:
                rollback.callback(schema._atomic_write_json, str(target), original)
        git(repo, "update-ref", "--no-deref", ref, pinned, previous, capture_output=True)
        rollback.pop_all()


def salvage_steps(repo, args):
    expected = ""
    reason = ""
    salvaged = ""
    count = 0
    try:
        wt = Path(args.wt_dir).resolve()
        try:
            payload = read_json(args.dispatch_file)
        except (OSError, ValueError):
            reject("BAD_DISPATCH", "Could not read dispatch JSON")
        if not isinstance(payload, dict):
            reject("BAD_DISPATCH", "Dispatch must be a JSON object")
        head = payload.get("expected_head_sha")
        if not isinstance(head, str) or not schema.HEX40_RE.fullmatch(head):
            reject("BAD_DISPATCH_SHA", "Expected head must be a commit SHA")
        expected = head
        dispatch = schema.validate_dispatch_envelope(payload, repo_dir=str(repo))
        base = dispatch["base_sha"]
        with schema.acquire_shared_locks(str(repo)):
            meta = registration(repo, wt, base)
            if meta.get("module_id") != dispatch["module_id"] or meta.get("expected_head_sha") != expected:
                reject("WT_VERIFY_REJECT", "Dispatch module or expected head differs from the worker registration", 69)
            require_frozen_dispatch(metadata_path(repo, wt).parent.parent, dispatch)
            with locked_step_repo(wt, blocking=False) as step_git:
                pinned = step_tip(step_git)
                if pinned != expected:
                    with quarantine_step_bundle(repo, step_git, expected, pinned) as receiver:
                        q_bare, _ = receiver
                        delta = schema.verify_single_parent_chain(q_bare, expected, pinned)
                        full = schema.verify_single_parent_chain(q_bare, base, pinned)
                        audit_delivery(q_bare, dispatch, base, pinned, full, reject_code="SCOPE_AUDIT_REJECT")
                        publish_salvage(repo, wt, meta, pinned, receiver)
                    count, salvaged = len(delta), pinned
    except StepRepoUnavailable:
        reason = "step_repo_busy_or_missing"
    except schema.SchemaError as exc:
        reason = exc.code
    except (OSError, ValueError, subprocess.CalledProcessError):
        reason = "IMPORT_REJECT"
    print(json.dumps({
        "salvaged_count": count, "previous_head_sha": expected,
        "salvaged_head_sha": salvaged or expected, "rejected_reason": reason,
    }))


def validate_note_destinations(wt, base, notes):
    if not notes:
        return
    tree = git(wt, "ls-tree", "-r", "-t", "-z", base, stdout=subprocess.PIPE).stdout
    tracked = {}
    for entry in tree.rstrip(b"\0").split(b"\0"):
        if entry:
            meta, path = entry.split(b"\t", 1)
            tracked[Path(os.fsdecode(path))] = meta.split()[1]
    for _, dest in notes:
        rel = dest.relative_to(wt)
        if tracked.get(rel) == b"tree" or any(tracked.get(parent, b"tree") != b"tree" for parent in rel.parents):
            reject("RECAST_NOTES_DENY", f"Baseline tree prevents restoring notes at {rel}", 66)


def recast(repo, args):
    wt = Path(args.wt_dir).resolve()
    base = require_oid(args.base_sha)
    with schema.acquire_shared_locks(str(repo)):
        meta = registration(repo, wt, base)
        task_tmp = wt / ".task-tmp"
        scope_path = task_tmp / "scope.json"
        if task_tmp.is_symlink() or scope_path.is_symlink():
            reject("RECAST_SCOPE_DENY", "Worker scope must be a regular file inside .task-tmp", 66)
        scope_bytes = scope_path.read_bytes()
        scope = json.loads(scope_bytes)
        if isinstance(scope, dict):
            scope.setdefault("protected", [])
        schema.validate_scope(scope)
        module = meta["module_id"]
        step_git = task_tmp / "step-repo.git"
        lock = locked_step_repo(wt) if step_git.exists() or step_git.is_symlink() else nullcontext()
        with lock as locked:
            if locked:
                stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
                quarantine_import_step_repo(
                    repo, locked, base, f"refs/bbx/recast-archive/{module}/{stamp}",
                    pinned=step_tip(locked), skip_empty=True,
                )

            with tempfile.TemporaryDirectory(prefix="bbx-recast-notes-") as scratch:
                backup = Path(scratch)
                notes = []
                for directory, subdirs, files in os.walk(wt):
                    parent = Path(directory)
                    subdirs[:] = [name for name in subdirs if name != ".git" and parent / name != step_git]
                    if "recast-notes.md" in files:
                        rel = (parent / "recast-notes.md").relative_to(wt)
                        saved = backup / str(len(notes))
                        shutil.copy2(wt / rel, saved, follow_symlinks=False)
                        notes.append((saved, wt / rel))
                validate_note_destinations(wt, base, notes)
                shutil.rmtree(task_tmp)
                git(wt, "reset", "--hard", "--quiet", base)
                git(wt, "clean", "-fd", "--quiet")
                task_tmp.mkdir(mode=0o700)
                scope_path.write_bytes(scope_bytes)
                scope_path.chmod(0o600)
                for saved, dest in notes:
                    if dest.parent.resolve() != dest.parent:
                        reject("RECAST_NOTES_DENY", f"Cannot restore notes through a symlink: {dest}", 66)
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.unlink(missing_ok=True)
                    shutil.copy2(saved, dest, follow_symlinks=False)
            init_step_repo(repo, wt, base, module)
            meta.update(expected_head_sha=base, codex_session_id=None, active_dispatch_id=None)
            save_registration(repo, wt, meta)
    print(f"[PLUGIN_EVENT:RECAST_ROUND] Reset {wt} to {base}")


def landing_conflict(ref, reason):
    reject("LAND_AGILE_CONFLICT", f"Overlapping files with advanced {ref}: {reason}", 77)


def replay_landing_chain(repo, ref, base, current, commits, touched_paths):
    command = ["git", "-C", str(repo)]
    if not schema._is_ancestor(str(repo), base, current):
        landing_conflict(ref, f"base {base} is not an ancestor of {current}")
    current_paths = {path for _, _, path in schema._diff_trees_all_entries(str(repo), base, current)}
    overlap = sorted(current_paths & set(touched_paths))
    if overlap:
        landing_conflict(ref, ", ".join(overlap))

    tip = current
    source_parent = base
    replayed = []
    for commit in commits:
        merged = subprocess.run(
            [*command, "merge-tree", "--write-tree", f"--merge-base={source_parent}", "--name-only",
             "--no-messages", "-z", tip, commit],
            stdout=subprocess.PIPE,
        )
        tree, _, conflicts = merged.stdout.partition(b"\0")
        if merged.returncode == 1:
            paths = sorted(os.fsdecode(path) for path in conflicts.split(b"\0") if path)
            landing_conflict(ref, ", ".join(paths) or f"merge-tree conflict replaying {commit}")
        merged.check_returncode()
        headers, _, message = subprocess.check_output([*command, "cat-file", "commit", commit]).partition(b"\n\n")
        fields = dict(line.split(b" ", 1) for line in headers.split(b"\n") if not line.startswith(b" "))
        author_name, author_ident = fields[b"author"].rsplit(b" <", 1)
        author_email, author_date = author_ident.rsplit(b"> ", 1)
        encoding = os.fsdecode(fields.get(b"encoding", b"UTF-8"))
        env = {
            **os.environ,
            "GIT_AUTHOR_NAME": os.fsdecode(author_name),
            "GIT_AUTHOR_EMAIL": os.fsdecode(author_email),
            "GIT_AUTHOR_DATE": os.fsdecode(author_date),
            "GIT_COMMITTER_NAME": os.environ.get("BBX_WORKER_GIT_NAME", schema.DEFAULT_WORKER_NAME),
            "GIT_COMMITTER_EMAIL": os.environ.get("BBX_WORKER_GIT_EMAIL", schema.DEFAULT_WORKER_EMAIL),
            "GIT_COMMITTER_DATE": os.fsdecode(fields[b"committer"].rsplit(b"> ", 1)[1]),
        }
        tip = subprocess.check_output(
            [*command, "-c", f"i18n.commitEncoding={encoding}", "commit-tree", "--no-gpg-sign",
             tree.decode("ascii"), "-p", tip],
            input=message, env=env,
        ).decode("ascii").strip()
        replayed.append(tip)
        source_parent = commit
    return tip, replayed


def audit_delivery(repo, dispatch, base, tip, commits, *, reject_code="LAND_AGILE_REJECT"):
    scope = dispatch["scope"]
    result = schema.audit_commit_chain(
        str(repo), base, tip, scope["allowed"], scope["protected"],
        fail_on_smells=True, allow_root_files=scope.get("allow_root_files", False), commits=commits,
    )
    if not result["ok"]:
        reject(reject_code, "Scope or stub audit failed:\n  " + "\n  ".join(result["violations"]), 74)
    schema.validate_commit_range_schema(
        str(repo), commits, expected_module=dispatch["module_id"], expected_mode="agile", require_agent_author=True,
    )
    return result["touched_paths"]


def review_landing(repo, ledger, dispatch, base, tip, commits):
    touched = audit_delivery(repo, dispatch, base, tip, commits)
    schema._atomic_write_json(str(ledger / "reviews" / f"{tip}.json"), {
        "schema_version": 3, "mode": "agile", "module_id": dispatch["module_id"],
        "dispatch_id": dispatch["dispatch_id"], "b0_sha": base, "module_sha": tip,
        "commits": commits, "verdict": "PASS", "verified_at": dt.datetime.now(dt.timezone.utc).isoformat(),
    })
    return touched


def check_landing(repo, dispatch, receipt, pinned):
    base = dispatch["base_sha"]
    if receipt.get("state") != "completed":
        reject("LAND_AGILE_REJECT", "Only a completed receipt can land", 72)
    expected = dispatch["expected_head_sha"]
    zero_delta = schema.is_zero_delta_continuation(dispatch, receipt, pinned)
    delta = schema.verify_single_parent_chain(str(repo), expected, pinned, allow_empty=zero_delta)
    full = delta
    if expected != base or zero_delta:
        full = schema.verify_single_parent_chain(str(repo), base, pinned, allow_empty=False)
    schema.validate_receipt_envelope(
        receipt, expected_dispatch=dispatch, pinned_tip_oid=pinned, actual_new_commits=delta,
    )
    for test in receipt.get("regression_tests", []):
        path = schema.normalize_rel_repo_path(test["test_file"])
        if not schema._git_ref_oid(str(repo), f"{pinned}:{path}"):
            reject("LAND_AGILE_REJECT", f"Declared regression test is missing from the commit: {path}", 73)
    return full


def can_reuse_landing_head(repo, dispatch, receipt, pinned):
    return (
        schema.is_zero_delta_continuation(dispatch, receipt, pinned)
        and schema._git_ref_oid(str(repo), f"{pinned}^{{commit}}") == pinned
        and schema._is_ancestor(str(repo), dispatch["base_sha"], pinned)
    )


def delete_ref_at(repo, ref, oid):
    if schema._git_ref_oid(str(repo), ref) != oid:
        return False
    result = subprocess.run(
        ["git", "-C", str(repo), "update-ref", "--no-deref", "-d", ref, oid], capture_output=True,
    )
    if result.returncode and schema._git_ref_oid(str(repo), ref) == oid:
        result.check_returncode()
    return result.returncode == 0


def worker_landing_target(repo, meta, dispatch):
    ref = meta.get("target_ref")
    if not isinstance(ref, str) or not ref.startswith("refs/heads/") or branch_ref(repo, ref) != ref:
        reject("LAND_AGILE_REJECT", "Worker registration requires a frozen non-main target_ref", 69)
    if meta.get("module_id") != dispatch["module_id"]:
        reject("LAND_AGILE_REJECT", "Dispatch module differs from the worker registration", 69)
    return ref


def require_landing_target(repo, ref):
    schema.require_direct_branch(str(repo), ref)
    if schema._workspace_state_unlocked(str(repo), persist_migration=False)["paused"]:
        reject("LAND_AGILE_REJECT", "Workspace is paused", 76)


def import_landing_head(repo, step_git, dispatch, receipt, pinned, ref_dest):
    if not can_reuse_landing_head(repo, dispatch, receipt, pinned):
        quarantine_import_step_repo(repo, step_git, dispatch["expected_head_sha"], ref_dest, pinned=pinned)


def advance_landing(repo, ref, current, tip):
    try:
        schema.advance_branch(str(repo), ref, current, tip)
    except (schema.SchemaError, subprocess.CalledProcessError) as exc:
        ready = f"refs/bbx/ready/{tip}"
        git(repo, "update-ref", "--no-deref", ready, tip)
        reject("LAND_AGILE_STAGED", f"Could not fast-forward {ref} ({error_detail(exc)}); staged at {ready}", 78)


def prepare_landing(repo, ledger, ref, dispatch, receipt, pinned):
    base = dispatch["base_sha"]
    current = schema._git_ref_oid(str(repo), ref)
    if not current:
        reject("LAND_AGILE_REJECT", f"Frozen target branch is missing: {ref}", 69)
    commits = check_landing(repo, dispatch, receipt, pinned)
    touched = review_landing(repo, ledger, dispatch, base, pinned, commits)
    landed = pinned
    if current != base:
        landed, replayed = replay_landing_chain(repo, ref, base, current, commits, touched)
        review_landing(repo, ledger, dispatch, current, landed, replayed)
    return current, landed


def land(repo, args):
    wt = Path(args.wt_dir).resolve()
    dispatch = schema.validate_dispatch_envelope(read_json(args.dispatch_file), repo_dir=str(repo))
    base = dispatch["base_sha"]
    dispatch_id = dispatch["dispatch_id"]
    ledger = metadata_path(repo, wt).parent.parent
    marker_path = ledger / "landed" / f"{dispatch_id}.json"
    with schema.acquire_shared_locks(str(repo)):
        meta = registration(repo, wt, base)
        ref = worker_landing_target(repo, meta, dispatch)
        require_landing_target(repo, ref)
        require_frozen_dispatch(ledger, dispatch, reject_code="LAND_AGILE_REJECT")
        candidate = f"refs/bbx/candidates/{dispatch_id}"
        with locked_step_repo(wt) as step_git:
            pinned = step_tip(step_git)
            if not marker_path.is_file():
                receipt, raw = read_receipt(args.receipt_file)
                import_landing_head(repo, step_git, dispatch, receipt, pinned, candidate)
        if marker_path.is_file():
            marker = read_json(marker_path)
            if marker.get("target_ref") != ref or pinned not in (marker.get("source_oid"), marker.get("landed_oid")):
                reject("LAND_AGILE_REJECT", "Dispatch ID already landed with a different tip or target", 71)
            landed = marker["landed_oid"]
        else:
            current, landed = prepare_landing(repo, ledger, ref, dispatch, receipt, pinned)
            archive_receipt(ledger / "receipts" / marker_path.name, raw)
            advance_landing(repo, ref, current, landed)
            marker = {
                "dispatch_id": dispatch_id, "landed_oid": landed, "base_sha": base, "target_ref": ref,
                "module_id": meta.get("module_id"), **worker_context(meta),
            }
            if current != base:
                marker.update(source_oid=pinned, rebased_onto=current)
            schema._atomic_write_json(str(marker_path), marker)
        for obsolete in (imported_ref(meta), candidate):
            delete_ref_at(repo, obsolete, pinned)
        if args.cleanup:
            remove_worker(repo, wt)
    print(f"LANDED_AGILE={landed}")


def remove_worker(repo, wt, *, drop_registration=False, prune=True):
    if wt.exists():
        registration(repo, wt)
        shutil.rmtree(wt)
    path = metadata_path(repo, wt)
    index_path(path).unlink(missing_ok=True)
    if wt.parent.parent == repo_runs(repo):
        try:
            wt.parent.rmdir()
        except OSError as exc:
            if exc.errno not in (errno.ENOENT, errno.ENOTEMPTY, errno.EEXIST):
                raise
    if drop_registration:
        path.unlink(missing_ok=True)
    elif prune:
        git(repo, "worktree", "prune")


def cleanup(repo, args):
    wt = managed_path(Path(args.wt_dir).resolve(), repo)
    with schema.acquire_shared_locks(str(repo)):
        remove_worker(repo, wt)


def staged_ref(dispatch_id):
    return f"refs/bbx/staged/{dispatch_id}"


def stage_marker_mismatch():
    reject("LAND_AGILE_REJECT", "Dispatch ID already staged or landed with a different tip, target or base", 71)


def stage(repo, args):
    wt = Path(args.wt_dir).resolve()
    dispatch = schema.validate_dispatch_envelope(read_json(args.dispatch_file), repo_dir=str(repo))
    base, dispatch_id = dispatch["base_sha"], dispatch["dispatch_id"]
    registered = metadata_path(repo, wt)
    ledger = registered.parent.parent
    ticket_path = ledger / "staged" / f"{dispatch_id}.json"
    landed_path = ledger / "landed" / ticket_path.name
    with schema.acquire_shared_locks(str(repo)):
        landed = landed_path.is_file()
        marker_path = landed_path if landed else ticket_path
        marker = read_json(marker_path) if marker_path.is_file() else None
        missing_clone = not wt.exists()
        if landed and missing_clone and not registered.exists() and marker.get("wt_real") == str(wt):
            # A completed batch may have already removed the registration.
            managed_path(wt, repo)
            meta = {**marker, "k_sha": marker["base_sha"]}
        else:
            meta = registration(repo, wt)
        ref = worker_landing_target(repo, meta, dispatch)
        if marker is not None and (marker.get("target_ref"), marker.get("base_sha")) != (ref, base):
            stage_marker_mismatch()
        if meta.get("k_sha") != base:
            reject("WT_VERIFY_REJECT", "Worker registration does not match the supplied base", 69)
        require_landing_target(repo, ref)
        frozen = require_frozen_dispatch(ledger, dispatch, reject_code="LAND_AGILE_REJECT")

        lock = nullcontext() if marker is not None and missing_clone else locked_step_repo(wt)
        with lock as step_git:
            ticket = None
            if marker is None or missing_clone:
                receipt, raw = read_receipt(args.receipt_file)
            if step_git is None:
                schema.validate_receipt_envelope(receipt, expected_dispatch=dispatch)
                if receipt["state"] != "completed":
                    reject("LAND_AGILE_REJECT", "Only a completed receipt can stage", 72)
                pinned = receipt["head_sha"]
            else:
                pinned = step_tip(step_git)
            if marker is not None:
                pins = (marker.get("source_oid"), marker.get("landed_oid")) if landed else (marker.get("pinned_oid"),)
                if pinned not in pins:
                    stage_marker_mismatch()
            else:
                if not schema._git_ref_oid(str(repo), ref):
                    reject("LAND_AGILE_REJECT", f"Frozen target branch is missing: {ref}", 69)
                import_landing_head(repo, step_git, dispatch, receipt, pinned, None)
                commits = check_landing(repo, dispatch, receipt, pinned)
                touched = review_landing(repo, ledger, dispatch, base, pinned, commits)
                ticket = {
                    "dispatch_id": dispatch_id, "run_id": meta["run_id"], "module_id": meta["module_id"],
                    "wt_real": str(wt), "wt_key": registered.stem, "base_sha": base, "target_ref": ref,
                    "pinned_oid": pinned, "commits": commits, "touched_paths": touched,
                    "staged_at": dt.datetime.now(dt.timezone.utc).isoformat(),
                    **worker_context(meta),
                }
            archive = ledger / "receipts" / ticket_path.name
            if ticket is not None or (step_git is None and not archive.is_file()):
                archive_receipt(archive, raw)
            if not frozen.is_file():
                schema._atomic_write_json(str(frozen), dispatch)
            if ticket is not None:
                git(repo, "update-ref", "--no-deref", staged_ref(dispatch_id), pinned)
                schema._atomic_write_json(str(ticket_path), ticket)

            obsolete = imported_ref(meta)
            imported = schema._git_ref_oid(str(repo), obsolete)
            if imported and schema._is_ancestor(str(repo), imported, pinned):
                delete_ref_at(repo, obsolete, imported)
            if args.cleanup:
                remove_worker(repo, wt, prune=False)
    print(f"STAGED_AGILE={pinned}")


def registered_workers(repo, ledger):
    for path in sorted((ledger / "worktrees").glob("*.json")):
        if path.is_symlink() or not path.is_file():
            continue
        try:
            meta = read_json(path)
            wt = managed_path(Path(meta["wt_real"]), repo)
            if (
                wt.parent.parent == repo_runs(repo) and wt.parent.name == meta["run_id"]
                and wt.name == f"wt-{meta['module_id']}" and meta["repo_real"] == str(repo)
                and path == metadata_path(repo, wt)
            ):
                yield wt, meta, path.stem
        except (schema.SchemaError, OSError, ValueError, KeyError, TypeError):
            continue


def batch_incomplete(message):
    reject("BATCH_INCOMPLETE", message, 76)


def batch_tickets(repo, ledger, ref, run_id):
    workers = {
        meta["module_id"]: (str(wt), key, meta)
        for wt, meta, key in registered_workers(repo, ledger)
        if meta.get("target_ref") == ref and meta.get("run_id") == run_id
        and isinstance(meta["module_id"], str) and schema.MODULE_ID_RE.fullmatch(meta["module_id"])
    }
    base = next((meta.get("k_sha") for _, _, meta in workers.values()), None)
    if (
        not isinstance(base, str) or not schema.HEX40_RE.fullmatch(base)
        or any(meta.get("k_sha") != base for _, _, meta in workers.values())
    ):
        reject("BATCH_REGISTRATION_REJECT", f"Run {run_id} requires registrations at one common base for {ref}", 69)
    tickets = {}
    for path in (ledger / "staged").glob("*.json"):
        if path.is_symlink() or not path.is_file() or not schema.UUID_RE.fullmatch(path.stem):
            continue
        try:
            ticket = read_json(path)
            module = ticket["module_id"]
            wt, key, meta = workers[module]
            pinned, commits, paths = ticket["pinned_oid"], ticket["commits"], ticket["touched_paths"]
            if (
                (ticket["target_ref"], ticket["run_id"], ticket["dispatch_id"]) != (ref, run_id, path.stem)
                or (wt, key, base) != (ticket["wt_real"], ticket["wt_key"], ticket["base_sha"])
                or not schema.HEX40_RE.fullmatch(pinned)
                or not isinstance(commits, list) or not commits or commits[-1] != pinned
                or not all(schema.HEX40_RE.fullmatch(oid) for oid in commits)
                or not isinstance(paths, list) or not all(isinstance(item, str) for item in paths)
                or schema._git_ref_oid(str(repo), staged_ref(path.stem)) != pinned
            ):
                continue
            frozen = ledger / "dispatches" / path.name
            dispatch = schema.validate_dispatch_envelope(read_json(frozen))
            if (dispatch["dispatch_id"], dispatch["module_id"], dispatch["base_sha"]) != (path.stem, module, base):
                continue
        except (schema.SchemaError, OSError, ValueError, KeyError, TypeError):
            continue
        if module in tickets:
            batch_incomplete(f"Multiple valid staged tickets for {module} in run {run_id}")
        ticket.update(worker_context(meta, ticket))
        tickets[module] = (ticket, dispatch)
    missing = sorted(workers.keys() - tickets.keys())
    if missing:
        batch_incomplete(f"Missing valid staged tickets in run {run_id}: {', '.join(missing)}")
    return base, [tickets[module] for module in sorted(workers)]


def folds_paths(repo, ref):
    checkouts = [Path(path) for path, branch in schema._worktree_records(str(repo)) if branch == ref]
    for directory in dict.fromkeys([repo, *checkouts]):
        if not directory.is_dir():
            continue
        configured = subprocess.run(
            ["git", "-C", str(directory), "config", "--type=bool", "--get", "core.ignorecase"],
            capture_output=True, text=True,
        )
        if configured.stdout.strip() == "true":
            return True
        # Probe each checkout on its own volume, even when Git's setting is false.
        with tempfile.TemporaryDirectory(prefix=".bbx-case-", dir=directory) as probe:
            path = Path(probe)
            if path.with_name(path.name.upper()).exists():
                return True
    return False


def check_batch_paths(repo, ref, base, current, tickets, casefold):
    path_key = str.casefold if casefold else str
    used = set()
    if current != base:
        used.update(path_key(path) for _, _, path in schema._diff_trees_all_entries(str(repo), base, current))
    for ticket, _ in tickets:
        paths = ticket["touched_paths"]
        overlap = sorted(path for path in paths if path_key(path) in used)
        if overlap:
            landing_conflict(ref, ", ".join(overlap))
        used.update(map(path_key, paths))


def check_batch_tree(repo, ref, tip):
    paths = git(repo, "ls-tree", "-r", "-t", "--name-only", "-z", tip, stdout=subprocess.PIPE).stdout
    seen = {}
    for raw in paths.split(b"\0"):
        if not raw:
            continue
        path = os.fsdecode(raw)
        key = path.casefold()
        if key in seen:
            landing_conflict(ref, f"{seen[key]}, {path}")
        seen[key] = path


def compose_batch(repo, ledger, ref, base, current, tickets):
    if not schema._is_ancestor(str(repo), base, current):
        landing_conflict(ref, f"base {base} is not an ancestor of {current}")
    casefold = folds_paths(repo, ref)
    check_batch_paths(repo, ref, base, current, tickets, casefold)
    tip = current
    members = []
    for ticket, dispatch in tickets:
        pinned = ticket["pinned_oid"]
        member = {key: ticket[key] for key in (
            "dispatch_id", "module_id", "wt_real", "wt_key", "goal", "codex_session_id",
        )}
        member.update(source_oid=pinned)
        seg_tip = pinned
        if tip != base:
            seg_tip, replayed = replay_landing_chain(repo, ref, base, tip, ticket["commits"], ticket["touched_paths"])
            review_landing(repo, ledger, dispatch, tip, seg_tip, replayed)
            member["rebased_onto"] = tip
        member["landed_oid"] = seg_tip
        members.append(member)
        tip = seg_tip
    if casefold:
        check_batch_tree(repo, ref, tip)
    return tip, members


def read_bound_record(path, expected):
    try:
        if not path.is_symlink() and path.is_file():
            record = read_json(path)
            if isinstance(record, dict) and all(record.get(key) == value for key, value in expected.items()):
                return record
    except (OSError, ValueError):
        pass
    return {}


def recover_batch_context(repo, ledger, member, binding):
    wt = managed_path(Path(member["wt_real"]), repo)
    identity = {key: member[key] for key in ("wt_real", "module_id")}
    meta = read_bound_record(metadata_path(repo, wt), {
        **identity, "repo_real": str(repo), "k_sha": binding["base_sha"],
        "target_ref": binding["target_ref"], "run_id": binding["run_id"],
    })
    dispatch_id = member["dispatch_id"]
    name = f"{dispatch_id}.json"
    expected = {**binding, **identity, "dispatch_id": dispatch_id}
    ticket = read_bound_record(ledger / "staged" / name, {**expected, "pinned_oid": member["source_oid"]})
    landed = read_bound_record(ledger / "landed" / name, {**expected, "landed_oid": member["landed_oid"]})
    return worker_context(worker_context(meta, landed), ticket)


def finish_batch(repo, ledger, batch_path, batch, cleanup):
    binding = {key: batch[key] for key in ("run_id", "base_sha", "target_ref")}
    legacy_members = [member for member in batch["members"] if not {"goal", "codex_session_id"} <= member.keys()]
    if legacy_members:
        for member in legacy_members:
            for key, value in recover_batch_context(repo, ledger, member, binding).items():
                member.setdefault(key, value)
        schema._atomic_write_json(str(batch_path), batch)
    for member in batch["members"]:
        name = f"{member['dispatch_id']}.json"
        schema._atomic_write_json(str(ledger / "landed" / name), {**member, **binding})
    for member in batch["members"]:
        dispatch_id = member["dispatch_id"]
        delete_ref_at(repo, staged_ref(dispatch_id), member["source_oid"])
        (ledger / "staged" / f"{dispatch_id}.json").unlink(missing_ok=True)
        wt = managed_path(Path(member["wt_real"]), repo)
        if cleanup or not wt.exists():
            path = metadata_path(repo, wt)
            if path.is_file():
                meta = registration(repo, wt)
                if (meta.get("k_sha"), meta.get("target_ref")) != (batch["base_sha"], batch["target_ref"]):
                    continue
            elif wt.exists():
                continue
            remove_worker(repo, wt, drop_registration=True)


def land_batch(repo, args):
    run_id = args.run_id
    if not schema.MODULE_ID_RE.fullmatch(run_id) or run_id in (".", ".."):
        reject("BAD_WORK_REF", f"Invalid run ID: {run_id!r}")
    ref = branch_ref(repo, args.target_branch)
    ledger = Path(schema._repo_common_git(str(repo))) / "gate-receipts"
    ref_hash = hashlib.sha256(os.fsencode(ref)).hexdigest()
    batch_path = ledger / "batches" / f"{run_id}__{ref_hash}.json"
    with schema.acquire_shared_locks(str(repo)):
        require_landing_target(repo, ref)
        current = schema._git_ref_oid(str(repo), ref)
        if not current:
            reject("LAND_AGILE_REJECT", f"Target branch is missing: {ref}", 69)
        batch = read_json(batch_path) if batch_path.is_file() else None
        if batch is not None and (batch.get("run_id"), batch.get("target_ref")) != (run_id, ref):
            reject("BATCH_REGISTRATION_REJECT", f"Batch intent does not match run {run_id} and {ref}", 69)
        if batch is None or batch.get("final_tip") != current:
            base, tickets = batch_tickets(repo, ledger, ref, run_id)
            tip, members = compose_batch(repo, ledger, ref, base, current, tickets)
            batch = {
                "run_id": run_id, "target_ref": ref, "base_sha": base,
                "previous_head": current, "final_tip": tip, "members": members,
            }
            # If advancement succeeds before the landed receipts are written, the ref is the completion marker.
            schema._atomic_write_json(str(batch_path), batch)
            advance_landing(repo, ref, current, tip)
        finish_batch(repo, ledger, batch_path, batch, args.cleanup)
    print(f"LANDED_BATCH={batch['final_tip']}")


def landed_tips(ledger, is_live):
    tips = set()
    for path in (ledger / "landed").glob("*.json"):
        if path.is_symlink() or not path.is_file():
            continue
        try:
            marker = read_json(path)
            landed = marker["landed_oid"]
            if schema.HEX40_RE.fullmatch(landed) and is_live(landed):
                tips.add(landed)
                source = marker.get("source_oid")
                if isinstance(source, str) and schema.HEX40_RE.fullmatch(source):
                    tips.add(source)
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return tips


def clean_landed_worker(wt, meta, step_git, landed, is_live):
    pinned = step_tip(step_git)
    git_dir = wt / ".git"
    if pinned == meta["k_sha"] or pinned not in landed or git_dir.is_symlink() or not git_dir.is_dir():
        return False
    clone_head = schema._git_ref_oid(str(wt), "HEAD^{commit}")
    if not clone_head or clone_head not in (meta["k_sha"], pinned):
        return False
    if schema._git_ref_oid(str(step_git), "HEAD^{commit}", is_bare=True) != pinned:
        return False
    for ref in git_text(step_git, "for-each-ref", "--format=%(refname)").splitlines():
        if ref == "refs/heads/step":
            continue
        oid = schema._git_ref_oid(str(step_git), f"{ref}^{{commit}}", is_bare=True)
        if oid and oid != pinned and not is_live(oid) and not schema._is_ancestor(str(step_git), oid, pinned):
            return False

    base = ["git", "--no-optional-locks", "-c", "core.fsmonitor=false"]
    clone = [*base, "-C", str(wt)]
    step = [*base, f"--git-dir={step_git}", f"--work-tree={wt}"]
    staged = [*clone, "diff", "--cached", "--name-only", "--no-ext-diff", "--ignore-submodules=none", "-z", "HEAD", "--"]
    if subprocess.check_output(staged):
        return False
    # Sparse or assume-unchanged entries can hide worktree edits from Git status.
    flags = subprocess.check_output([*step, "ls-files", "-v", "-z"]).split(b"\0")
    if any(entry[:1] == b"S" or entry[:1].islower() for entry in flags):
        return False
    return not (
        subprocess.check_output([*step, "status", "--porcelain", "--untracked-files=no", "--ignore-submodules=none"])
        or subprocess.check_output([*step, "ls-files", "--others", "-z", "--", ".", ":(top,exclude).task-tmp"], cwd=wt)
    )


def gc_workers(repo, ledger, landed, is_live, apply, inventory):
    locks_dir = Path(schema.get_config_dir()) / "wt-locks"
    for wt, meta, key in registered_workers(repo, ledger):
        if not wt.is_dir():
            continue
        entry = {"wt_real": str(wt), "reclaimable": False}
        inventory["clones"].append(entry)
        if locks_dir.is_symlink():
            continue
        with ExitStack() as locks:
            try:
                if apply:
                    locks_dir.mkdir(exist_ok=True)
                locks.enter_context(file_lock(locks_dir / f"{key}.lock", blocking=False, create=apply))
                step_git = locks.enter_context(locked_step_repo(wt, blocking=False, create=apply))
                entry["reclaimable"] = clean_landed_worker(wt, meta, step_git, landed, is_live)
            except (schema.SchemaError, OSError, subprocess.CalledProcessError, KeyError):
                continue
            if apply and entry["reclaimable"]:
                remove_worker(repo, wt, drop_registration=True)
                inventory["removed_clones"].append(str(wt))


def gc(repo, args):
    inventory = {"clones": [], "refs": [], "removed_clones": [], "removed_refs": []}
    with schema.acquire_shared_locks(str(repo)):
        ledger = Path(schema._repo_common_git(str(repo))) / "gate-receipts"
        branch_rows = git_text(repo, "for-each-ref", "--format=%(objectname) %(symref)", "refs/heads/").splitlines()
        heads = {oid for oid, symref in (row.split(" ", 1) for row in branch_rows) if not symref}

        @cache
        def is_live(oid):
            return any(subprocess.run(
                ["git", "--no-replace-objects", "-C", str(repo), "merge-base", "--is-ancestor", oid, head],
                capture_output=True,
            ).returncode == 0 for head in heads)

        landed = landed_tips(ledger, is_live)
        gc_workers(repo, ledger, landed, is_live, args.apply, inventory)
        refs = git_text(repo, "for-each-ref", "--format=%(refname) %(objectname)", "refs/bbx/").splitlines()
        for row in refs:
            ref, oid = row.split(" ", 1)
            eligible = ref.startswith(("refs/bbx/imported/", "refs/bbx/candidates/"))
            if ref.startswith("refs/bbx/staged/"):
                dispatch_id = ref.removeprefix("refs/bbx/staged/")
                eligible = not (ledger / "staged" / f"{dispatch_id}.json").exists()
            reclaimable = eligible and (oid in landed or is_live(oid))
            inventory["refs"].append({"ref": ref, "oid": oid, "reclaimable": reclaimable})
            if args.apply and reclaimable and delete_ref_at(repo, ref, oid):
                inventory["removed_refs"].append(ref)
    print(json.dumps(inventory))


def error_detail(exc):
    if isinstance(exc, subprocess.CalledProcessError) and exc.stderr:
        return os.fsdecode(exc.stderr).strip()
    return str(exc)


class Parser(argparse.ArgumentParser):
    def error(self, message):
        reject("USAGE", message)


def parse_args():
    parser = Parser(prog="worktree.sh")
    actions = parser.add_subparsers(dest="action", required=True)
    for name, handler, operands in (
        ("child-create", child_create, ("branch", "base_sha?")),
        ("child-merge", child_merge, ("branch", "verified_sha")),
        ("child-cleanup", child_cleanup, ("branch",)),
        ("create", create, ("run_id", "module_id", "base_sha")),
        ("import-steps", import_steps, ("wt_dir", "expected_base_sha?")),
        ("salvage-steps", salvage_steps, ("wt_dir", "dispatch_file")),
        ("recast", recast, ("wt_dir", "base_sha")),
        ("land-agile", land, ("wt_dir", "dispatch_file", "receipt_file")),
        ("stage-agile", stage, ("wt_dir", "dispatch_file", "receipt_file")),
        ("land-batch", land_batch, ("target_branch",)),
        ("cleanup", cleanup, ("wt_dir",)),
        ("gc", gc, ()),
    ):
        command = actions.add_parser(name)
        command.add_argument("repo_dir")
        command.set_defaults(handler=handler)
        for operand in operands:
            if operand.endswith("?"):
                command.add_argument(operand[:-1], nargs="?")
            else:
                command.add_argument(operand)
        if name in ("child-merge", "land-agile", "stage-agile", "land-batch"):
            command.add_argument("--cleanup", action="store_true")
        if name == "land-batch":
            command.add_argument("--run-id", required=True)
        if name == "gc":
            command.add_argument("--apply", action="store_true")
        if name == "create":
            command.add_argument("--target-branch")
            command.add_argument("--goal", default="")
            command.add_argument("--mode", choices=("agile",), default="agile")
    return parser.parse_args(sys.argv[2:])


try:
    args = parse_args()
    caller = Path(args.repo_dir).resolve()
    if not caller.is_dir() or not schema._repo_common_git(str(caller)):
        reject("NO_REPO", f"Not a Git checkout: {caller}")
    if args.action == "create" and args.target_branch is None:
        args.target_branch = subprocess.run(
            ["git", "-C", str(caller), "symbolic-ref", "-q", "HEAD"], capture_output=True, text=True,
        ).stdout.strip()
    args.handler(Path(schema.workspace_root(str(caller))), args)
except schema.SchemaError as exc:
    print(f"{exc.code}: {exc.message}", file=sys.stderr)
    sys.exit(exc.exit_code)
except (OSError, subprocess.CalledProcessError, ValueError) as exc:
    print(f"WORKTREE_ERROR: {error_detail(exc)}", file=sys.stderr)
    sys.exit(1)
PY
