"""Materialize committed objects and run frozen checks in a clean temporary checkout."""

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import ExitStack
from contextvars import ContextVar
import logging
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
from threading import Lock, current_thread, main_thread
import time

from contracts.policies.model_policy import get_max_parallel_verifies
from contracts.policies.review_policy import GateExecutionPolicy
from contracts.ports.worktree_contract import VERIFY_OUTPUT_TAIL_BYTES, VerifyResult
from contracts.primitives import atomic_io
from contracts.primitives.runtime_env import (
    expand_host_user, resolve_cache_dir, resolve_config_dir, resolve_host_home, toolchain_env,
)
from contracts.primitives.text_budget import clip_utf8_edges
from vocab import TURN_TIMEOUT_EXIT_CODE, BbxError

from . import _git as g
from ._candidate_tree import check_tree
from ._clones import cow_sandbox_at
from ._gate_runtime import GateQueueTimeout, acquire_gate_slot, validate_gate_policy, wait_process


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
        subprocess.run(g.git_command(repo, "pack-objects", "-q", "--stdout"), env=g.git_env(),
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


def _cleanup_group(pid, sig):
    try:
        _signal_group(pid, sig)
    except ProcessLookupError:
        return
    except OSError as exc:
        logging.warning("Verification group %s cleanup failed for %s: %s", pid, sig.name, exc)


class _ProcessGroups:
    """Own the live sessions of one batch, including launches racing cancellation."""

    def __init__(self):
        self.lock = Lock()
        self.active = set()
        self.stopped = False

    def register(self, pid):
        with self.lock:
            if self.stopped:
                _cleanup_group(pid, signal.SIGTERM)
                _cleanup_group(pid, signal.SIGKILL)
            else:
                self.active.add(pid)

    def finish(self, pid):
        with self.lock:
            if pid in self.active:
                self.active.remove(pid)
                _cleanup_group(pid, signal.SIGKILL)

    def cancel(self):
        with self.lock:
            self.stopped = True
            try:
                for sig in (signal.SIGTERM, signal.SIGKILL):
                    for pid in self.active:
                        _cleanup_group(pid, sig)
            finally:
                self.active.clear()


_batch_groups = ContextVar("verification_groups", default=None)
_gate_policy = ContextVar[GateExecutionPolicy | None]("verification_gate_policy", default=None)
_timeout_note = ContextVar("verification_timeout_note", default="")


_VERIFY_ERRORS = (BbxError, OSError, RuntimeError, ValueError, subprocess.CalledProcessError)


class _LaunchFailed(RuntimeError):
    """No verification process was started."""


class _CheckoutChanged(ValueError):
    """A comparison established a change to the pinned checkout."""


def _execution_env(checkout, writable):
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
    return env


def _execute(checkout, writable, command, log):
    # Defer SIGTERM during launch until the process group is available for cleanup.
    terminated = False
    waiting = False

    def on_sigterm(signum, _frame):
        nonlocal terminated
        if not terminated:
            terminated = True
            if waiting:
                raise SystemExit(128 + signum)

    groups = _batch_groups.get()
    previous_sigterm = None
    try:
        try:
            env = _execution_env(checkout, writable)
            if current_thread() is main_thread():
                previous_sigterm = signal.signal(signal.SIGTERM, on_sigterm)
            process = subprocess.Popen(["/bin/sh", "-c", command], cwd=checkout, env=env,
                                       stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                       start_new_session=True)
        except _VERIFY_ERRORS as exc:
            raise _LaunchFailed(str(exc)) from exc
        with process:
            try:
                if groups is not None:
                    groups.register(process.pid)
                waiting = True
                if terminated:
                    raise SystemExit(128 + signal.SIGTERM)
                rc, note = wait_process(process, log, _gate_policy.get())
                _timeout_note.set(note)
                return rc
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
                if groups is None:
                    _signal_group(process.pid, signal.SIGKILL)
                else:
                    groups.finish(process.pid)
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


_LOG_PATH = re.compile(r""""([^"\n]*)"|'([^'\n]*)'|[\w./@+~\[\]-]+|["']""")
_LOG_CHUNK = 64 * 1024
# Keep both quotes and the preceding byte for a maximum-length UTF-8 path.
_LOG_OVERLAP = 4096 * 4 + 3
_ZERO_SUMMARY = re.compile(rb"\b(?:collected 0 items|no tests ran|No test files found|Ran 0 tests?)\b")
_POSITIVE_SUMMARY = re.compile(rb"\b(?:[1-9]\d* passed|Ran [1-9]\d* tests?)\b")


def _quote_at_overlap(window, quote):
    # Advance only through bytes that leave the window. The retained suffix
    # is scanned again with the quote state at its first byte.
    for mark in re.finditer(rb"""["']""", window[:-_LOG_OVERLAP]):
        if quote is None:
            quote = mark[0]
        elif quote == mark[0]:
            quote = None
    return quote


def _matched_paths(line, checkout, roots, continued, more, quote):
    if quote is not None:
        # The opening quote precedes the overlap. Its contents cannot start
        # a standalone path, even if the closing quote is several reads away.
        _, _, line = line.partition(quote)
        continued = False
    text = os.fsdecode(line)
    for match in _LOG_PATH.finditer(text):
        if match[0] in ('"', "'"):
            # A closing quote may be in the next read. Do not inspect the
            # fragments inside a pending quoted path as standalone filenames.
            if more:
                break
            continue
        quoted = match[1] if match[1] is not None else match[2]
        if quoted is None:
            if (continued and not match.start()) or (more and match.end() == len(text)):
                continue
            token = match[0].rstrip(".")
        else:
            token = quoted
        token = token.removeprefix("./")
        if (not token or len(token) > 4096 or "\0" in token
                or (not token.startswith("/") and token.partition("/")[0] not in roots)):
            continue
        path = checkout / token
        if not path.is_relative_to(checkout):
            continue
        relative = path.relative_to(checkout)
        if ".." in relative.parts or ".git" in relative.parts or ".jj" in relative.parts:
            continue
        try:
            if path.is_file() and path.resolve().is_relative_to(checkout):
                yield relative.as_posix()
        except (OSError, RuntimeError):
            continue


def _complete_summary(pattern, line, continued, more):
    # A regex word boundary at either artificial edge is unproven. The
    # overlapping read contains the adjacent byte for a crossing summary.
    return any((not continued or match.start() > 0) and (not more or match.end() < len(line))
               for match in pattern.finditer(line))


def _log_facts(log, checkout):
    positive_test_evidence = zero_test_evidence = False
    paths = set()
    roots = set()
    if not checkout.is_symlink() and checkout.is_dir():
        roots = set(os.listdir(checkout)) - {".git", ".jj"}
    newlines = 0
    overlap = b""
    overlap_quote = None
    go_ok = go_empty = False
    raw = log.readline(_LOG_CHUNK)
    while raw:
        newlines += raw.endswith(b"\n")
        more = not raw.endswith(b"\n")
        window = overlap + raw
        raw = log.readline(_LOG_CHUNK)
        more = more and bool(raw)
        line = re.sub(rb"\x1b\[[0-9;]*m", b"", window)
        continued = bool(overlap)
        paths.update(_matched_paths(line, checkout, roots, continued, more, overlap_quote))
        zero_test_evidence |= b"[no test files]" in line or _complete_summary(
            _ZERO_SUMMARY, line, continued, more)
        positive_test_evidence |= _complete_summary(_POSITIVE_SUMMARY, line, continued, more)
        if not continued:
            go_ok = bool(re.match(rb"^\s*ok\s+\S+", line))
            if not more:
                zero_test_evidence |= bool(re.fullmatch(rb"running 0 tests?", line.strip()))
                positive_test_evidence |= bool(re.fullmatch(rb"running [1-9]\d* tests?", line.strip()))
        go_empty |= b"[no tests to run]" in line
        if not more:
            # A Go package can report ok and still have run no tests.
            zero_test_evidence |= go_ok and go_empty
            positive_test_evidence |= go_ok and not go_empty
            go_ok = go_empty = False
        overlap_quote = _quote_at_overlap(window, overlap_quote) if more else None
        overlap = window[-_LOG_OVERLAP:] if more else b""
    return zero_test_evidence and not positive_test_evidence, tuple(sorted(paths)), newlines


def _clone_checkout(template, target):
    if sys.platform == "darwin":
        try:
            copied = subprocess.run(["/bin/cp", "-cRP", str(template), str(target)],
                                    stderr=subprocess.PIPE, check=False)
        except OSError as exc:
            logging.warning("Cannot launch checkout clone: %s", exc)
        else:
            if copied.returncode == 0:
                return
        if target.exists():
            atomic_io.rmtree_owned(target)
    shutil.copytree(template, target, symlinks=True)


def _elapsed_ms(start):
    return int((time.perf_counter() - start) * 1000)


def _private_check(template, oid, command, groups, template_ms):
    start = time.perf_counter()
    token = _batch_groups.set(groups)
    result = None
    try:
        with tempfile.TemporaryDirectory(prefix="bbx-verify-") as scratch:
            root = Path(scratch).resolve()
            checkout = root / "checkout"
            _clone_checkout(template, checkout)
            if groups.stopped:
                raise RuntimeError("Verification cancelled")
            result = _run_check(checkout, command, root, oid, None, start=start, template_ms=template_ms)
    except _VERIFY_ERRORS as exc:
        if result is None:
            return _setup_failed(command, exc, start, template_ms)
        logging.warning("Verification cleanup failed: %s", exc)
    finally:
        _batch_groups.reset(token)
    return result


def _parallel_checks(template, oid, commands, workers, template_ms):
    groups = _ProcessGroups()
    previous = {}
    interrupted = None

    def remember(signum, _frame):
        # Never raise inside executor submission, a registry lock or thread shutdown.
        nonlocal interrupted
        if interrupted is None:
            interrupted = signum

    results = None
    pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="bbx-verify")
    try:
        if current_thread() is main_thread():
            for sig in (signal.SIGTERM, signal.SIGINT):
                previous[sig] = signal.signal(sig, remember)
        futures = {}
        for cmd in commands:
            if interrupted is not None:
                break
            futures[cmd] = pool.submit(_private_check, template, oid, cmd, groups, template_ms)
        pending = set(futures.values())
        while pending and interrupted is None:
            # A recording signal handler does not interrupt a restarted condition wait.
            done, pending = wait(pending, timeout=0.05, return_when=FIRST_COMPLETED)
            for future in done:
                future.result()
        if interrupted is None:
            results = {cmd: future.result() for cmd, future in futures.items()}
    finally:
        try:
            try:
                if results is None or interrupted is not None:
                    groups.cancel()
            finally:
                pool.shutdown(wait=True, cancel_futures=True)
        finally:
            try:
                for sig, handler in previous.items():
                    signal.signal(sig, handler)
            finally:
                # The first recorded interrupt takes precedence over cleanup failures.
                if interrupted == signal.SIGTERM:
                    raise SystemExit(128 + interrupted)
                if interrupted == signal.SIGINT:
                    raise KeyboardInterrupt
    return results


def verify_many(repo, oid, commands, *, max_parallel=None):
    unique = sorted(set(commands))
    if not unique:
        return {}
    if len(unique) == 1:
        return {unique[0]: verify(repo, oid, unique[0])}
    limit = get_max_parallel_verifies() if max_parallel is None else max_parallel
    if type(limit) is not int or limit < 1:
        raise ValueError("Expected a positive verification concurrency limit")
    start = time.perf_counter()
    results = None
    try:
        with tempfile.TemporaryDirectory(prefix="bbx-verify-template-") as scratch:
            template = Path(scratch).resolve() / "checkout"
            template.mkdir()
            _checkout(repo, oid, template)
            results = _parallel_checks(template, oid, unique, min(limit, len(unique)), _elapsed_ms(start))
    except _VERIFY_ERRORS as exc:
        if results is None:
            return {cmd: _setup_failed(cmd, exc, start) for cmd in unique}
        logging.warning("Verification template cleanup failed: %s", exc)
    return results


def verify(repo, oid, command) -> VerifyResult:
    start = time.perf_counter()
    result = None
    try:
        with tempfile.TemporaryDirectory(prefix="bbx-verify-") as scratch:
            root = Path(scratch).resolve()
            checkout = root / "checkout"
            checkout.mkdir()
            _checkout(repo, oid, checkout)
            result = _run_check(checkout, command, root, oid, None, start=start)
    except _VERIFY_ERRORS as exc:
        if result is None:
            return _setup_failed(command, exc, start)
        logging.warning("Verification cleanup failed: %s", exc)
    return result


def verify_checkout(checkout: Path, command: str, *, gate_policy: GateExecutionPolicy | None = None,
                    config_dir: Path | None = None) -> VerifyResult:
    validate_gate_policy(gate_policy)
    start = time.perf_counter()
    try:
        head = g.head(checkout)
        main = g.ref_oid(checkout, g.MAIN_REF)
        return verify_at(checkout, command, head, g.MAIN_REF, main, start=start,
                         gate_policy=gate_policy, config_dir=config_dir)
    except _VERIFY_ERRORS as exc:
        return _setup_failed(command, exc, start)


def verify_at(checkout, command, head, base_ref, base_sha, *, start=None, gate_policy=None,
              config_dir=None) -> VerifyResult:
    validate_gate_policy(gate_policy)
    if start is None:
        start = time.perf_counter()
    result = None
    queue_wait_ms = 0
    try:
        with ExitStack() as stack:
            if gate_policy is not None:
                directory = resolve_config_dir() if config_dir is None else config_dir
                queued = time.perf_counter()
                try:
                    queue_wait_ms = stack.enter_context(acquire_gate_slot(directory, gate_policy))
                except GateQueueTimeout as exc:
                    return VerifyResult(False, TURN_TIMEOUT_EXIT_CODE, command, str(exc), "VERIFY_TIMEOUT", False,
                                        queue_wait_ms=_elapsed_ms(queued))
                # Preserve setup already spent resolving refs and exclude the entire admission interval.
                start += time.perf_counter() - queued
            handle = stack.enter_context(cow_sandbox_at(checkout, head, base_sha, base_ref=base_ref))
            gate_checkout = handle.checkout
            result = _run_check(gate_checkout, command, gate_checkout.parent, head, base_sha,
                                base_ref, base_sha, start=start, mark_stopped=handle.mark_stopped,
                                gate_policy=gate_policy, queue_wait_ms=queue_wait_ms)
    except _VERIFY_ERRORS as exc:
        if result is None:
            return _setup_failed(command, exc, start, queue_wait_ms=queue_wait_ms)
        logging.warning("Verification cleanup failed: %s", exc)
    return result


def _check_pinned_checkout(checkout, head, main):
    marker = checkout / ".git"
    try:
        intact = (stat.S_ISDIR(checkout.lstat().st_mode) and stat.S_ISDIR(marker.lstat().st_mode)
                  and stat.S_ISREG((marker / "HEAD").lstat().st_mode)
                  and stat.S_ISREG((marker / "index").lstat().st_mode))
    except (FileNotFoundError, NotADirectoryError):
        intact = False
    if not intact:
        raise _CheckoutChanged("Gate replaced the checkout or its Git metadata.")
    symbolic = g.git(checkout, "symbolic-ref", "-q", "HEAD", check=False)
    if symbolic.returncode == 0:
        raise _CheckoutChanged("Gate changed the pinned HEAD.")
    if symbolic.returncode != 1:
        symbolic.check_returncode()
    if g.head(checkout) != head:
        raise _CheckoutChanged("Gate changed the pinned HEAD.")
    if g.ref_oid(checkout, g.MAIN_REF) != main:
        raise _CheckoutChanged(f"Gate changed the pinned {g.MAIN_REF}.")
    # Build outputs can stay in the disposable copy. Check tracked paths and the index.
    if next(g.hidden_tracked(checkout), None) is not None or g.output(
        checkout, "status", "--porcelain=v1", "-z", "--untracked-files=no", "--ignore-submodules=none", "--no-renames",
    ):
        raise _CheckoutChanged("Gate changed the tracked checkout or index.")


def _setup_failed(command, exc, start, template_ms=0, *, queue_wait_ms=0):
    return VerifyResult(False, 1, command, str(exc), "VERIFY_SETUP_FAILED", False,
                        setup_ms=template_ms + _elapsed_ms(start), queue_wait_ms=queue_wait_ms)


def _budget_utf8_stream(log, newlines):
    length = log.seek(0, os.SEEK_END)
    log.seek(0)
    first = log.read(VERIFY_OUTPUT_TAIL_BYTES)
    log.seek(max(length - VERIFY_OUTPUT_TAIL_BYTES, 0))
    return clip_utf8_edges(first, log.read(VERIFY_OUTPUT_TAIL_BYTES), length, newlines, VERIFY_OUTPUT_TAIL_BYTES)


def _postcheck(log, checkout, head, main, base_ref, base_sha, *, timeout_note=""):
    reason = ""
    diagnostics = []
    try:
        _check_pinned_checkout(checkout, head, main)
        if base_ref != g.MAIN_REF and g.ref_oid(checkout, base_ref) != base_sha:
            raise _CheckoutChanged(f"Gate changed the pinned {base_ref}.")
    except _CheckoutChanged as exc:
        reason = "VERIFY_CHECKOUT_CHANGED"
        diagnostics.append(str(exc))
    except _VERIFY_ERRORS as exc:
        reason = "VERIFY_POSTCHECK_FAILED"
        diagnostics.append(f"Git postcheck failed: {exc}")

    try:
        log.seek(0)
        empty, paths, newlines = _log_facts(log, checkout)
    except _VERIFY_ERRORS as exc:
        reason = "VERIFY_POSTCHECK_FAILED"
        diagnostics.append(f"Log evidence collection failed: {exc}")
        empty, paths = False, ()
        # Path enumeration can fail before the log is read. The preview only
        # needs a newline count and the bounded edges of the original output.
        log.seek(0)
        newlines = sum(chunk.count(b"\n") for chunk in iter(lambda: log.read(_LOG_CHUNK), b""))
    if timeout_note:
        diagnostics.append(timeout_note)
    if diagnostics:
        data = ("\n" + "\n".join(diagnostics)).encode("utf-8", "replace")
        try:
            log.seek(0, os.SEEK_END)
            log.write(data)
            log.flush()
            newlines += data.count(b"\n")
        except _VERIFY_ERRORS as exc:
            reason = "VERIFY_POSTCHECK_FAILED"
            logging.warning("Cannot append verification diagnostics %s: %s", diagnostics, exc)
    return reason, empty, paths, _budget_utf8_stream(log, newlines)


def _run_check(checkout, command, root, head, main, base_ref=g.MAIN_REF, base_sha=None, *,
               start, template_ms=0, mark_stopped=None, gate_policy=None, queue_wait_ms=0):
    safe_to_release = True
    rc = None
    paths, tail = (), ""
    try:
        if base_ref != g.MAIN_REF:
            main = g.ref_oid(checkout, g.MAIN_REF)
        writable = root / "tmp"
        writable.mkdir(mode=0o700)
        with (root / "output").open("w+b") as log:
            executing = time.perf_counter()
            setup_ms = template_ms + int((executing - start) * 1000)
            policy_token = _gate_policy.set(gate_policy)
            note_token = _timeout_note.set("")
            safe_to_release = False
            try:
                rc = _execute(checkout, writable, command, log)
                note = _timeout_note.get()
            except _LaunchFailed:
                safe_to_release = True
                raise
            finally:
                _timeout_note.reset(note_token)
                _gate_policy.reset(policy_token)
            # A normal return includes process-group cleanup and the final wait.
            safe_to_release = True
            checking = time.perf_counter()
            exec_ms = int((checking - executing) * 1000)
            reason, empty, paths, tail = _postcheck(
                log, checkout, head, main, base_ref, base_sha,
                timeout_note=note if rc == TURN_TIMEOUT_EXIT_CODE else "",
            )
    except _VERIFY_ERRORS as exc:
        if not safe_to_release:
            return VerifyResult(False, 1, command, str(exc), "VERIFY_EXECUTION_FAILED", False,
                                setup_ms=setup_ms, exec_ms=_elapsed_ms(executing), queue_wait_ms=queue_wait_ms)
        if rc is None:
            raise
        # Even a failed read or close after execution must not erase the exit.
        logging.warning("Verification postcheck failed: %s", exc)
        return VerifyResult(False, rc, command, tail or str(exc), "VERIFY_POSTCHECK_FAILED", False,
                            paths, setup_ms, exec_ms, _elapsed_ms(checking), queue_wait_ms)
    finally:
        if safe_to_release and mark_stopped is not None:
            mark_stopped()
    postcheck_ms = _elapsed_ms(checking)
    if reason:
        code = (rc or 1) if reason == "VERIFY_CHECKOUT_CHANGED" else rc
        return VerifyResult(False, code, command, tail, reason, False, paths, setup_ms, exec_ms,
                            postcheck_ms, queue_wait_ms)
    vacuous = rc == 0 and empty
    if rc == TURN_TIMEOUT_EXIT_CODE:
        reason = "VERIFY_TIMEOUT"
    elif rc:
        reason = "VERIFY_NONZERO_EXIT"
    else:
        reason = "VERIFY_VACUOUS" if vacuous else ""
    return VerifyResult(not reason, rc, command, tail, reason, vacuous, paths, setup_ms, exec_ms,
                        postcheck_ms, queue_wait_ms)
