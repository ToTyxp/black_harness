"""Run one persisted OCC batch independently of the submitting CLI and MCP session."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
from dataclasses import asdict
import os
from pathlib import Path
import re
import select
import stat
import subprocess
import sys
from typing import Iterator, Sequence, TextIO

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from assembly import egress
from assembly.container import RuntimeContainer, build_runtime, occ_writer
from contracts.primitives.json_strict import dumps_strict, loads_strict
from contracts.cli.receipt_contract import compact_submit_result, restore_submit_result
from contracts.ports.runner_contract import JOB_HOST_GO_TIMEOUT_SEC
from contracts.ports.worktree_contract import SubmitResult
from vocab import BbxError


@contextmanager
def _open_diag_stderr(log_dir: Path) -> Iterator[tuple[TextIO | int, str | None]]:
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        log = log_dir / "job-host.stderr.log"
        if log.exists() and log.lstat().st_size >= 1 << 20:
            log.replace(log.with_suffix(".log.1"))
        stream = open(log, "a", encoding="utf-8",
                      opener=lambda path, flags: os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600))
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            stream.close()
            raise OSError("Expected a regular diagnostic log")
    except OSError:
        yield subprocess.DEVNULL, "JOB_HOST_DIAG_UNAVAILABLE"
        return
    with stream:
        yield stream, None


def launch_jobs(rt: RuntimeContainer, repo: Path, receipt: SubmitResult) -> str | None:
    """Only a fresh WAL registration grants launch authority. Never infer it from lease state."""
    if receipt.replayed:
        return None

    # Resolve against the submitting snapshot, never against a later releases/current.
    host = Path(__file__).resolve()
    env = {**os.environ, "BBX_CONFIG_DIR": str(rt.config_dir), "BBX_LOG_DIR": str(rt.log_dir)}
    # Inherit only the release lock so cutover cannot race the child's Python startup.
    with occ_writer(rt.config_dir) as writer_fd, _open_diag_stderr(rt.log_dir) as (stderr, warning):
        try:
            proc = subprocess.Popen(
                [sys.executable, "-B", str(host), "--", str(repo), dumps_strict(compact_submit_result(receipt))],
                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=stderr,
                start_new_session=True, close_fds=True, env=env,
                pass_fds=() if writer_fd is None else (writer_fd,),
            )
            with proc.stdin:
                rt.occ.handoff_camp(repo, receipt, job_pid=proc.pid)
                proc.stdin.write(b"GO\n")
                proc.stdin.flush()
        except Exception as exc:
            rt.occ.handoff_camp(repo, receipt, failure="JOB_HOST_START_FAILED")
            raise BbxError("submit", "JOB_HOST_START_FAILED", str(exc),
                           details={"tickets": [asdict(t) for t in receipt.tickets]}) from exc
    return warning


def _await_go() -> bool:
    fd = sys.stdin.fileno()
    ready, _, _ = select.select([fd], [], [], JOB_HOST_GO_TIMEOUT_SEC)
    return bool(ready) and os.read(fd, 3) == b"GO\n"


def _diagnose(lease_id: str, code: str) -> None:
    # Exception messages and details can contain workspace paths or worker inputs.
    if not re.fullmatch(r"[A-Z][A-Z0-9_]{0,95}", code):
        code = "INTERNAL_ERROR"
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", lease_id):
        lease_id = "REDACTED"
    egress.emit_diag_stderr({"code": code, "lease_id": lease_id}, flush=True)


class _JobParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        # Parser messages can contain the complete IPC receipt.
        _diagnose("REDACTED", "INVALID_ARGUMENTS")
        raise SystemExit(2)


def main(argv: Sequence[str] | None = None) -> int:
    parser = _JobParser(description=__doc__, add_help=False)
    parser.add_argument("repo", type=Path)
    parser.add_argument("receipt")
    args = parser.parse_args(argv)
    if not args.repo.is_absolute():
        parser.error("Expected absolute repo")
    if not _await_go():
        return 1
    key = "REDACTED"
    try:
        receipt = restore_submit_result(loads_strict(args.receipt))
        key = receipt.tickets[0].lease_id if len(receipt.tickets) == 1 else "REDACTED"
        rt = build_runtime()
        with occ_writer(rt.config_dir):
            rt.occ.run_camp(args.repo, receipt)
    except BbxError as exc:
        _diagnose(key, exc.code)
        return exc.exit_code or 1
    except Exception:
        _diagnose(key, "INTERNAL_ERROR")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
