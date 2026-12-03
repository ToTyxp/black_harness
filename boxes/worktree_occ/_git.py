"""Git plumbing for shared repositories and checked-out compare-and-swap."""

from hashlib import sha256
import os
from pathlib import Path
import subprocess

from vocab import BbxError, parse_commit_oid

from ._state import State

MAIN_REF = "refs/heads/main"
REF_ROOT = "refs/bbx/v10"
IDENTITY_CONFIG = {
    "user.name": "BBX Worker",
    "user.email": "bbx-worker@localhost",
    "commit.gpgsign": "false",
    "maintenance.auto": "false",
    "gc.auto": "0",
}


def git_env(extra=None):
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_GRAFT_FILE=os.devnull,
               GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0")
    env.update(extra or {})
    return env


def git_command(repo, *args):
    return ["git", "--no-replace-objects", "-C", str(repo), "-c", f"core.hooksPath={os.devnull}",
            "-c", "core.fsmonitor=false", *args]


def git(repo, *args, input=None, check=True, env=None):
    try:
        result = subprocess.run(git_command(repo, *args), input=input, capture_output=True, env=git_env(env))
    except OSError as exc:
        raise BbxError("git", "GIT_FAILED", str(exc)) from exc
    if check and result.returncode:
        raise BbxError("git", "GIT_FAILED", os.fsdecode(result.stderr).strip() or args[0],
                       exit_code=result.returncode)
    return result


def output(repo, *args, **kwargs):
    return git(repo, *args, **kwargs).stdout


def line(repo, *args, **kwargs):
    return os.fsdecode(output(repo, *args, **kwargs)).removesuffix("\n")


def ref_oid(repo, ref):
    if git(repo, "symbolic-ref", "--no-recurse", "-q", ref, check=False).returncode == 0:
        raise BbxError("git", "SYMBOLIC_REF_DENY", ref)
    result = git(repo, "rev-parse", "--verify", "--quiet", "--end-of-options", ref, check=False)
    if result.returncode:
        return None
    return parse_commit_oid(os.fsdecode(result.stdout).strip(), phase="git")


def head(repo):
    return parse_commit_oid(line(repo, "rev-parse", "--verify", "HEAD^{commit}"), phase="git")


def ancestor(repo, older, newer):
    return git(repo, "merge-base", "--is-ancestor", older, newer, check=False).returncode == 0


def worktrees(repo):
    records = output(repo, "worktree", "list", "--porcelain", "-z").split(b"\0\0")
    for record in records:
        fields = dict(field.split(b" ", 1) for field in record.split(b"\0") if b" " in field)
        if b"worktree" in fields:
            yield Path(os.fsdecode(fields[b"worktree"])).resolve(), os.fsdecode(fields.get(b"branch", b""))


def repository(repo):
    repo = Path(repo).resolve()
    common = Path(line(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")).resolve()
    primary = next(path for path, _ in worktrees(repo))
    suffix = sha256(os.fsencode(common)).hexdigest()[:16]
    return primary, State(common, primary.parent / f".bbx-worktrees-{suffix}")


def staged_ref(run_id, slice_id):
    return f"{REF_ROOT}/staged/{run_id}/{slice_id}"


def imported_ref(run_id, slice_id):
    return f"{REF_ROOT}/imported/{run_id}/{slice_id}"


def clean(repo, *, expected=None, worker=False):
    tracked = output(repo, "ls-files", "-v", "-z").split(b"\0")
    if (any(entry.startswith(b"S ") or entry[:1].islower() for entry in tracked)
            or output(repo, "ls-files", "--unmerged", "-z")):
        return False
    if expected is not None and git(repo, "diff", "--cached", "--quiet", "--no-ext-diff",
                                    "--ignore-submodules=none", expected, "--", check=False).returncode:
        return False
    if git(repo, "diff", "--quiet", "--no-ext-diff", "--ignore-submodules=none", "--", check=False).returncode:
        return False
    pathspecs = (".", ":(top,exclude).task-tmp") if worker else (".",)
    ignores = () if worker else ("--exclude-standard",)
    return not output(repo, "ls-files", "--others", *ignores, "-z", "--", *pathspecs)


def publish_ref(repo, ref, oid):
    previous = ref_oid(repo, ref)
    if previous != oid:
        git(repo, "update-ref", "--no-deref", ref, oid, previous or "0" * len(oid))


def advance(repo, ref, old, new, *, verify=(), recovering=False, require_checkout=False, record=None):
    """Prepare and hold the ref CAS while updating its linked checkout."""
    if ref_oid(repo, ref) != old:
        raise BbxError("land", "BRANCH_CAS_FAILED", ref)
    if not ancestor(repo, old, new):
        raise BbxError("land", "NON_FAST_FORWARD", ref)
    checkouts = [path for path, branch in worktrees(repo) if branch == ref]
    if len(checkouts) > 1 or (require_checkout and not checkouts):
        raise BbxError("land", "WORKTREE_MISMATCH", ref)
    checkout = checkouts[0] if checkouts else None
    with subprocess.Popen(git_command(repo, "update-ref", "--no-deref", "--stdin"),
                          env=git_env(), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, text=True) as transaction:
        def request(commands, response):
            try:
                transaction.stdin.write(commands)
                transaction.stdin.flush()
                if transaction.stdout.readline().strip() == response:
                    return
            except BrokenPipeError:
                pass
            raise BbxError("land", "BRANCH_CAS_FAILED", f"{ref}: {transaction.stderr.read().strip()}")

        try:
            request("start\n", "start: ok")
            checks = "".join(f"verify {name} {oid}\n" for name, oid in verify)
            request(f"update {ref} {new} {old}\n{checks}prepare\n", "prepare: ok")
            needs_checkout = False
            recovered_checkout = False
            if checkout is not None:
                if line(checkout, "symbolic-ref", "--no-recurse", "HEAD") != ref:
                    raise BbxError("land", "WORKTREE_MISMATCH", str(checkout))
                if clean(checkout, expected=old):
                    needs_checkout = new != old
                elif recovering and new != old and clean(checkout, expected=new):
                    recovered_checkout = True
                else:
                    raise BbxError("land", "DIRTY_WORKTREE", str(checkout))
            if record is not None:
                record()
            if needs_checkout:
                git(checkout, "read-tree", "-m", "-u", old, new)
            try:
                request("commit\n", "commit: ok")
            except BbxError:
                if (needs_checkout or recovered_checkout) and ref_oid(repo, ref) == old:
                    git(checkout, "read-tree", "-m", "-u", new, old)
                raise
        finally:
            transaction.stdin.close()
