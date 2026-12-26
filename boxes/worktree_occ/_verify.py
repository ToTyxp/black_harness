"""Materialize committed objects and run frozen checks in a clean temporary checkout."""

from dataclasses import replace
import os
from pathlib import Path
import re
import signal
import subprocess
import tempfile
from threading import current_thread, main_thread

from contracts.ports.worktree_contract import VERIFY_OUTPUT_TAIL_BYTES, VERIFY_TIMEOUT_SEC, VerifyResult
from contracts.primitives.runtime_env import expand_host_user, resolve_cache_dir, resolve_host_home
from contracts.primitives.text_budget import clip_utf8, clip_utf8_edges
from vocab import TURN_TIMEOUT_EXIT_CODE, BbxError

from . import _git as g
from ._candidate_tree import check_tree
from ._clones import cow_sandbox_at

_CACHES = {
    "CARGO_TARGET_DIR": "cargo-target",
    "UV_CACHE_DIR": "uv",
    "PIP_CACHE_DIR": "pip",
    "GOCACHE": "go",
    "npm_config_cache": "npm",
    "pnpm_config_store_dir": "pnpm-store",
    "npm_config_store_dir": "pnpm-store",
    "YARN_CACHE_FOLDER": "yarn",
    "YARN_GLOBAL_FOLDER": "yarn-global",
}


def _checkout(repo, oid, target):
    check_tree(repo, oid)
    links = []
    entries = g.output(repo, "ls-tree", "-r", "-z", oid).split(b"\0")[:-1]
    with subprocess.Popen(g.git_command(repo, "cat-file", "--batch"), env=g.git_env(),
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE) as reader:
        for entry in entries:
            metadata, name = entry.split(b"\t", 1)
            mode, _, blob = metadata.split()
            file = target / os.fsdecode(name)
            file.parent.mkdir(parents=True, exist_ok=True)
            if mode == b"160000":
                file.mkdir()
                continue
            reader.stdin.write(blob + b"\n")
            reader.stdin.flush()
            reply = reader.stdout.readline().split()
            if len(reply) != 3 or reply[:2] != [blob, b"blob"]:
                raise ValueError(f"Missing Git blob for {name!r}")
            size = int(reply[2])
            if mode == b"120000":
                file.symlink_to(os.fsdecode(reader.stdout.read(size)))
                links.append(file)
            else:
                with file.open("xb") as stream:
                    while size:
                        chunk = reader.stdout.read(min(size, 64 * 1024))
                        if not chunk:
                            raise ValueError(f"Incomplete Git blob for {name!r}")
                        stream.write(chunk)
                        size -= len(chunk)
                if mode == b"100755":
                    file.chmod(0o755)
            if reader.stdout.read(1) != b"\n":
                raise ValueError(f"Invalid Git blob for {name!r}")
        reader.stdin.close()
    if reader.returncode:
        raise ValueError("Git blob reader failed")
    for link in links:
        if not link.resolve().is_relative_to(target):
            raise ValueError(f"Verification symlink escapes the checkout: {link.relative_to(target)}")


def _execute(checkout, writable, command, log):
    home = resolve_host_home()
    paths = os.environ.get("PATH", os.defpath).split(os.pathsep)
    for entry in ("/opt/homebrew/bin", "/usr/local/bin", "~/.local/bin", "~/.cargo/bin"):
        path = expand_host_user(entry, home)
        if path not in paths:
            paths.append(path)
    env = {"PATH": os.pathsep.join(paths), "LANG": os.environ.get("LANG", "en_US.UTF-8"), "PORT": "0",
           "HOME": str(writable), "TMPDIR": str(writable), "PYTHONDONTWRITEBYTECODE": "1",
           "GIT_CEILING_DIRECTORIES": str(checkout.parent)}
    for name, directory in (("RUSTUP_HOME", ".rustup"), ("CARGO_HOME", ".cargo")):
        if name in os.environ:
            env[name] = os.environ[name]
        elif (home / directory).is_dir():
            env[name] = str(home / directory)
    try:
        _cache_dirs(env, resolve_cache_dir("bbx-verify"))
    except OSError:
        _cache_dirs(env, writable / "cache")

    # Defer SIGTERM during launch until the process group is available for cleanup.
    terminated = False
    waiting = False

    def on_sigterm(signum, _frame):
        nonlocal terminated
        if not terminated:
            terminated = True
            if waiting:
                raise SystemExit(128 + signum)

    previous_sigterm = None
    if current_thread() is main_thread():
        previous_sigterm = signal.signal(signal.SIGTERM, on_sigterm)
    try:
        with subprocess.Popen(["/bin/sh", "-c", command], cwd=checkout, env=env,
                              stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                              start_new_session=True) as process:
            try:
                waiting = True
                if terminated:
                    raise SystemExit(128 + signal.SIGTERM)
                return process.wait(timeout=VERIFY_TIMEOUT_SEC)
            except subprocess.TimeoutExpired:
                return TURN_TIMEOUT_EXIT_CODE
            except (KeyboardInterrupt, SystemExit):
                waiting = False
                try:
                    _signal_group(process.pid, signal.SIGTERM)
                    process.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    pass
                raise
            finally:
                waiting = False
                # The shell may exit successfully while descendants still hold the checkout.
                _signal_group(process.pid, signal.SIGKILL)
                if process.returncode is None:
                    process.wait()
    finally:
        if previous_sigterm is not None:
            signal.signal(signal.SIGTERM, previous_sigterm)


def _signal_group(pid, sig):
    try:
        os.killpg(pid, sig)
    except ProcessLookupError:
        pass


def _cache_dirs(env, cache):
    for directory in dict.fromkeys(_CACHES.values()):
        path = cache / directory
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=path, prefix=".write-check-") as probe:
            probe.write(b"\0")
            probe.flush()
    env.update({name: str(cache / directory) for name, directory in _CACHES.items()})


_LOG_PATH = re.compile(r"""["']([\w./@+~ -]+)["']|[\w./@+~-]+""")


def _log_facts(log, checkout):
    cargo_empty = cargo_nonempty = False
    empty = False
    paths = set()
    roots = set(os.listdir(checkout)) - {".git", ".jj"}
    seen = set()
    newlines = 0
    for raw in log:
        newlines += raw.endswith(b"\n")
        line = re.sub(rb"\x1b\[[0-9;]*m", b"", raw).strip()
        for match in _LOG_PATH.finditer(os.fsdecode(line)):
            token = (match[1] or match[0]).removeprefix("./").rstrip(".")
            if (not token or len(token) > 4096 or token in seen
                    or (not token.startswith("/") and token.partition("/")[0] not in roots)):
                continue
            seen.add(token)
            path = checkout / token
            if not path.is_relative_to(checkout):
                continue
            relative = path.relative_to(checkout)
            if ".." in relative.parts or ".git" in relative.parts:
                continue
            try:
                if path.is_file() and path.resolve().is_relative_to(checkout):
                    paths.add(relative.as_posix())
            except (OSError, RuntimeError):
                continue
        if (re.match(rb"Ran 0 tests(?: in |$)", line)
                or re.search(rb"\b(?:collected 0 items|no tests ran|No test files found)\b", line)):
            empty = True
        cargo_empty |= bool(re.match(rb"running 0 tests?$", line))
        cargo_nonempty |= bool(re.search(rb"^running [1-9]\d* tests?$|\b[1-9]\d* passed\b", line))
    return empty or (cargo_empty and not cargo_nonempty), tuple(sorted(paths)), newlines


def verify(repo, oid, command) -> VerifyResult:
    try:
        with tempfile.TemporaryDirectory(prefix="bbx-verify-") as scratch:
            root = Path(scratch).resolve()
            checkout = root / "checkout"
            checkout.mkdir()
            _checkout(repo, oid, checkout)
            return _run_check(checkout, command, root)
    except (BbxError, OSError, RuntimeError, ValueError) as exc:
        return _setup_failed(command, exc)


def verify_checkout(checkout: Path, command: str) -> VerifyResult:
    try:
        head = g.head(checkout)
        main = g.ref_oid(checkout, g.MAIN_REF)
        return verify_at(checkout, command, head, g.MAIN_REF, main)
    except (BbxError, OSError, RuntimeError, ValueError) as exc:
        return _setup_failed(command, exc)


def verify_at(checkout, command, head, base_ref, base_sha) -> VerifyResult:
    try:
        with cow_sandbox_at(checkout, head, base_sha, base_ref=base_ref) as handle:
            gate_checkout = handle.checkout
            main = base_sha if base_ref == g.MAIN_REF else g.ref_oid(gate_checkout, g.MAIN_REF)
            result = _run_check(gate_checkout, command, gate_checkout.parent)
            handle.mark_stopped()
            try:
                _check_pinned_checkout(gate_checkout, head, main)
                if base_ref != g.MAIN_REF and g.ref_oid(gate_checkout, base_ref) != base_sha:
                    raise ValueError(f"Gate changed the pinned {base_ref}.")
            except (BbxError, ValueError) as exc:
                result = replace(result, ok=False, exit_code=result.exit_code or 1, reason="VERIFY_CHECKOUT_CHANGED",
                                 output_tail=clip_utf8(f"{result.output_tail}\n{exc}".lstrip("\n"),
                                                       VERIFY_OUTPUT_TAIL_BYTES))
            return result
    except (BbxError, OSError, RuntimeError, ValueError) as exc:
        return _setup_failed(command, exc)


def _check_pinned_checkout(checkout, head, main):
    if (g.head(checkout) != head or g.git(checkout, "symbolic-ref", "-q", "HEAD", check=False).returncode == 0):
        raise ValueError("Gate changed the pinned HEAD.")
    if g.ref_oid(checkout, g.MAIN_REF) != main:
        raise ValueError(f"Gate changed the pinned {g.MAIN_REF}.")
    # Build outputs can stay in the disposable copy. Check tracked paths and the index.
    if next(g.hidden_tracked(checkout), None) is not None or g.output(
        checkout, "status", "--porcelain=v1", "-z", "--untracked-files=no", "--ignore-submodules=none", "--no-renames",
    ):
        raise ValueError("Gate changed the tracked checkout or index.")


def _setup_failed(command, exc):
    return VerifyResult(False, 1, command, str(exc), "VERIFY_SETUP_FAILED", False)


def _run_check(checkout, command, root):
    writable = root / "tmp"
    writable.mkdir(mode=0o700)
    with (root / "output").open("w+b") as log:
        rc = _execute(checkout, writable, command, log)
        log.seek(0)
        empty, paths, newlines = _log_facts(log, checkout)
        vacuous = rc == 0 and empty
        length = log.seek(0, os.SEEK_END)
        log.seek(0)
        first = log.read(VERIFY_OUTPUT_TAIL_BYTES)
        log.seek(max(length - VERIFY_OUTPUT_TAIL_BYTES, 0))
        tail = clip_utf8_edges(first, log.read(VERIFY_OUTPUT_TAIL_BYTES), length, newlines, VERIFY_OUTPUT_TAIL_BYTES)
    if rc == TURN_TIMEOUT_EXIT_CODE:
        reason = "VERIFY_TIMEOUT"
    elif rc:
        reason = "VERIFY_NONZERO_EXIT"
    else:
        reason = "VERIFY_VACUOUS" if vacuous else ""
    return VerifyResult(not reason, rc, command, tail, reason, vacuous, paths)
