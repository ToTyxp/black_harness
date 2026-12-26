"""Materialize committed objects and run frozen checks in a clean temporary checkout."""

import logging
import os
from pathlib import Path
import re
import signal
import subprocess
import tempfile
from threading import current_thread, main_thread

from contracts.ports.worktree_contract import VERIFY_OUTPUT_TAIL_BYTES, VERIFY_TIMEOUT_SEC, VerifyResult
from contracts.primitives.runtime_env import expand_host_user, resolve_cache_dir, resolve_host_home, toolchain_env
from contracts.primitives.text_budget import clip_utf8_edges
from vocab import TURN_TIMEOUT_EXIT_CODE, BbxError

from . import _git as g
from ._candidate_tree import check_tree
from ._clones import cow_sandbox_at


def _pin_git(repo, oid, target, entries):
    # Explicit object names exclude parent commits, other refs and gitlinks.
    objects = [oid.encode(), g.output(repo, "rev-parse", f"{oid}^{{tree}}").strip()]
    for entry in entries:
        _, kind, name = entry.split(b"\t", 1)[0].split()
        if kind != b"commit":
            objects.append(name)
    fmt = g.line(repo, "rev-parse", "--show-object-format")
    g.git(target, "init", "--quiet", "--template=", f"--object-format={fmt}")
    with tempfile.TemporaryFile() as pack:
        subprocess.run(g.git_command(repo, "pack-objects", "--stdout"), env=g.git_env(),
                       input=b"\n".join(objects) + b"\n", stdout=pack, check=True)
        pack.seek(0)
        subprocess.run(g.git_command(target, "index-pack", "--stdin"), env=g.git_env(),
                       stdin=pack, stdout=subprocess.DEVNULL, check=True)
    (target / ".git/shallow").write_text(oid + "\n", encoding="ascii")
    g.git(target, "update-ref", "--no-deref", "HEAD", oid)
    g.git(target, "read-tree", oid)


def _checkout(repo, oid, target):
    check_tree(repo, oid)
    links = []
    entries = g.output(repo, "ls-tree", "-r", "-t", "-z", oid).split(b"\0")[:-1]
    _pin_git(repo, oid, target, entries)
    with subprocess.Popen(g.git_command(target, "cat-file", "--batch"), env=g.git_env(),
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE) as reader:
        for entry in entries:
            metadata, name = entry.split(b"\t", 1)
            mode, _, blob = metadata.split()
            file = target / os.fsdecode(name)
            file.parent.mkdir(parents=True, exist_ok=True)
            if mode in (b"160000", b"040000"):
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
    env = {"LANG": os.environ.get("LANG", "en_US.UTF-8"), "PORT": "0",
           "HOME": str(writable), "TMPDIR": str(writable), "PYTHONDONTWRITEBYTECODE": "1",
           "GIT_CEILING_DIRECTORIES": str(checkout.parent)}
    for name, directory in (("RUSTUP_HOME", ".rustup"), ("CARGO_HOME", ".cargo")):
        if name in os.environ:
            env[name] = expand_host_user(os.environ[name], home)
        elif (home / directory).is_dir():
            env[name] = str(home / directory)
    try:
        _cache_dirs(env, resolve_cache_dir("bbx-verify"), writable)
    except OSError:
        _cache_dirs(env, writable / "cache", writable)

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


def _cache_dirs(env, cache, writable):
    overrides = toolchain_env(cache)
    overrides["CARGO_TARGET_DIR"] = toolchain_env(writable / "cache")["CARGO_TARGET_DIR"]
    for path in {Path(value) for key, value in overrides.items() if key != "PATH"}:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=path, prefix=".write-check-") as probe:
            probe.write(b"\0")
            probe.flush()
    env.update(overrides)


_LOG_PATH = re.compile(r"""["']([\w./@+~\[\] -]+)["']|[\w./@+~\[\]-]+""")


def _matched_paths(line, checkout, roots, continued, more):
    text = os.fsdecode(line)
    for match in _LOG_PATH.finditer(text):
        if (continued and not match.start()) or (more and match.end() == len(text)):
            continue
        token = (match[1] or match[0]).removeprefix("./").rstrip(".")
        if (not token or len(token) > 4096
                or (not token.startswith("/") and token.partition("/")[0] not in roots)):
            continue
        path = checkout / token
        if not path.is_relative_to(checkout):
            continue
        relative = path.relative_to(checkout)
        if ".." in relative.parts or ".git" in relative.parts:
            continue
        try:
            if path.is_file() and path.resolve().is_relative_to(checkout):
                yield relative.as_posix()
        except (OSError, RuntimeError):
            continue


def _log_facts(log, checkout):
    positive_test_evidence = zero_test_evidence = False
    paths = set()
    roots = set()
    if not checkout.is_symlink() and checkout.is_dir():
        roots = set(os.listdir(checkout)) - {".git", ".jj"}
    newlines = 0
    overlap = b""
    raw = log.readline(64 * 1024)
    while raw:
        newlines += raw.endswith(b"\n")
        more = not raw.endswith(b"\n")
        window = overlap + raw
        raw = log.readline(64 * 1024)
        more = more and bool(raw)
        line = re.sub(rb"\x1b\[[0-9;]*m", b"", window)
        paths.update(_matched_paths(line, checkout, roots, bool(overlap), more))
        zero_test_evidence |= bool(re.search(
            rb"\[no test files\]|\b(?:collected 0 items|no tests ran|No test files found|Ran 0 tests?)\b", line))
        positive_test_evidence |= bool(re.search(rb"\b[1-9]\d* passed\b|\bRan [1-9]\d* tests?\b", line))
        if not overlap:
            positive_test_evidence |= bool(re.match(rb"^\s*ok\s+\S+", line))
            if not more:
                zero_test_evidence |= bool(re.fullmatch(rb"running 0 tests?", line.strip()))
                positive_test_evidence |= bool(re.fullmatch(rb"running [1-9]\d* tests?", line.strip()))
        # Retain one maximum-length UTF-8 path across reads of a long line.
        overlap = window[-(4096 * 4 + 2):] if more else b""
    return zero_test_evidence and not positive_test_evidence, tuple(sorted(paths)), newlines


def verify(repo, oid, command) -> VerifyResult:
    result = None
    try:
        with tempfile.TemporaryDirectory(prefix="bbx-verify-") as scratch:
            root = Path(scratch).resolve()
            checkout = root / "checkout"
            checkout.mkdir()
            _checkout(repo, oid, checkout)
            result = _run_check(checkout, command, root, oid, None)
    except (BbxError, OSError, RuntimeError, ValueError, subprocess.CalledProcessError) as exc:
        if result is None:
            return _setup_failed(command, exc)
        logging.warning("Verification cleanup failed: %s", exc)
    return result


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
            result = _run_check(gate_checkout, command, gate_checkout.parent, head, main, base_ref, base_sha)
            handle.mark_stopped()
            return result
    except (BbxError, OSError, RuntimeError, ValueError) as exc:
        return _setup_failed(command, exc)


def _check_pinned_checkout(checkout, head, main):
    marker = checkout / ".git"
    if (checkout.is_symlink() or marker.is_symlink() or not marker.is_dir()
            or (marker / "HEAD").is_symlink() or not (marker / "HEAD").is_file()
            or (marker / "index").is_symlink() or not (marker / "index").is_file()):
        raise ValueError("Gate replaced the checkout or its Git metadata.")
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


def _budget_utf8_stream(log, newlines):
    length = log.seek(0, os.SEEK_END)
    log.seek(0)
    first = log.read(VERIFY_OUTPUT_TAIL_BYTES)
    log.seek(max(length - VERIFY_OUTPUT_TAIL_BYTES, 0))
    return clip_utf8_edges(first, log.read(VERIFY_OUTPUT_TAIL_BYTES), length, newlines, VERIFY_OUTPUT_TAIL_BYTES)


def _run_check(checkout, command, root, head, main, base_ref=g.MAIN_REF, base_sha=None):
    writable = root / "tmp"
    writable.mkdir(mode=0o700)
    changed = False
    with (root / "output").open("w+b") as log:
        rc = _execute(checkout, writable, command, log)
        try:
            _check_pinned_checkout(checkout, head, main)
            if base_ref != g.MAIN_REF and g.ref_oid(checkout, base_ref) != base_sha:
                raise ValueError(f"Gate changed the pinned {base_ref}.")
        except (BbxError, OSError, RuntimeError, ValueError) as exc:
            changed = True
            log.seek(0, os.SEEK_END)
            log.write(f"\n{exc}".encode("utf-8", "replace"))
        log.seek(0)
        empty, paths, newlines = _log_facts(log, checkout)
        tail = _budget_utf8_stream(log, newlines)
    if changed:
        return VerifyResult(False, rc or 1, command, tail, "VERIFY_CHECKOUT_CHANGED", False, paths)
    vacuous = rc == 0 and empty
    if rc == TURN_TIMEOUT_EXIT_CODE:
        reason = "VERIFY_TIMEOUT"
    elif rc:
        reason = "VERIFY_NONZERO_EXIT"
    else:
        reason = "VERIFY_VACUOUS" if vacuous else ""
    return VerifyResult(not reason, rc, command, tail, reason, vacuous, paths)
