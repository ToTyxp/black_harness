"""Materialize committed objects and run frozen checks in a Seatbelt profile."""

import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile

from vocab import BbxError

from . import _git as g
from ._clones import check_tree

_SANDBOX = Path("/usr/bin/sandbox-exec")
_TIMEOUT = 300
_TAIL = 8192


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


def _profile(writable, paths):
    escaped = "\n".join(f"(deny file-read* (subpath {json.dumps(str(path), ensure_ascii=False)}))"
                        for path in sorted(paths))
    temp = json.dumps(str(writable), ensure_ascii=False)
    return (
        "(version 1)\n(allow default)\n(deny network*)\n(deny file-write*)\n"
        f'(allow file-write* (subpath {temp}) (literal "/dev/null"))\n{escaped}\n'
    )


def _execute(profile, checkout, writable, command, log):
    env = {"PATH": os.environ.get("PATH", os.defpath), "LANG": os.environ.get("LANG", "en_US.UTF-8"),
           "HOME": str(writable), "TMPDIR": str(writable), "PYTHONDONTWRITEBYTECODE": "1",
           "GIT_CEILING_DIRECTORIES": str(checkout.parent)}
    with subprocess.Popen([str(_SANDBOX), "-p", profile, "/bin/sh", "-c", command], cwd=checkout, env=env,
                          stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                          start_new_session=True) as process:
        try:
            return process.wait(timeout=_TIMEOUT)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait()
            return 124


def _seatbelt_available():
    return sys.platform == "darwin" and _SANDBOX.is_file()


def verify(repo, state, oid, command, denied_paths):
    result = {"ok": False, "exit_code": 1, "command": command, "output_tail": "", "reason": "", "vacuous": False}
    if not _seatbelt_available():
        return {**result, "reason": "SEATBELT_UNAVAILABLE"}
    try:
        with tempfile.TemporaryDirectory(prefix="bbx-verify-") as scratch:
            root = Path(scratch).resolve()
            checkout, writable = root / "checkout", root / "tmp"
            checkout.mkdir()
            writable.mkdir(mode=0o700)
            _checkout(repo, oid, checkout)
            denied = {state.common, state.workspace_root, *(path for path, _ in g.worktrees(repo))}
            if denied_paths is not None:
                denied.update(Path(path).expanduser().resolve() for path in denied_paths())
            with (root / "output").open("w+b") as log:
                rc = _execute(_profile(writable, denied), checkout, writable, command, log)
                log.seek(0)
                vacuous = rc == 0 and any(line.strip() == b"Ran 0 tests" or line.startswith(b"Ran 0 tests in ")
                                          for line in log)
                length = log.seek(0, os.SEEK_END)
                log.seek(max(length - _TAIL, 0))
                tail = log.read().decode("utf-8", errors="replace")
    except (BbxError, OSError, RuntimeError, ValueError) as exc:
        return {**result, "reason": "VERIFY_SETUP_FAILED", "output_tail": str(exc)}
    if rc == 124:
        reason = "VERIFY_TIMEOUT"
    elif rc and (tail.startswith("sandbox-exec:") or "sandbox_apply:" in tail):
        reason = "SEATBELT_UNAVAILABLE"
    elif rc:
        reason = "VERIFY_NONZERO_EXIT"
    else:
        reason = "VERIFY_VACUOUS" if vacuous else ""
    return {**result, "ok": not reason, "exit_code": rc, "reason": reason, "output_tail": tail, "vacuous": vacuous}
