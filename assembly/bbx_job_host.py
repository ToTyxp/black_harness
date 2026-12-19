"""Run one persisted OCC job independently of the submitting CLI and MCP session."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Any, Iterator, Mapping, Sequence, TextIO

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from assembly.container import RuntimeContainer, build_runtime, occ_writer
from contracts.primitives.json_strict import dumps_strict
from vocab import BbxError


@contextmanager
def _open_diag_stderr(log_dir: Path) -> Iterator[tuple[TextIO | int, str | None]]:
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        stream = open(log_dir / "job-host.stderr.log", "a", encoding="utf-8",
                      opener=lambda path, flags: os.open(path, flags | os.O_NOFOLLOW, 0o600))
    except OSError:
        yield subprocess.DEVNULL, "JOB_HOST_DIAG_UNAVAILABLE"
        return
    with stream:
        yield stream, None


def launch_jobs(rt: RuntimeContainer, repo: Path, receipt: Mapping[str, Any]) -> str | None:
    """Only a fresh WAL registration grants launch authority. Never infer it from lease state."""
    if receipt.get("ok") is False or receipt.get("replayed") is True:
        return None
    tickets = receipt.get("tickets")
    if receipt.get("replayed") is not False or not isinstance(tickets, (list, tuple)) or not tickets:
        raise BbxError("submit", "INVALID_JOB_RECEIPT")
    jobs = {}
    for ticket in tickets:
        if not isinstance(ticket, Mapping):
            raise BbxError("submit", "INVALID_JOB_RECEIPT")
        lease, generation = ticket.get("lease_id"), ticket.get("generation")
        if (not isinstance(lease, str) or not lease.strip() or lease in jobs
                or type(generation) is not int or generation < 1):
            raise BbxError("submit", "INVALID_JOB_RECEIPT")
        jobs[lease] = generation

    # Resolve against the submitting snapshot, never against a later releases/current.
    host = Path(__file__).resolve()
    env = {**os.environ, "BBX_CONFIG_DIR": str(rt.config_dir), "BBX_LOG_DIR": str(rt.log_dir)}
    # Inherit only the release lock so cutover cannot race the child's Python startup.
    with occ_writer(rt.config_dir) as writer_fd, _open_diag_stderr(rt.log_dir) as (stderr, warning):
        for lease, generation in jobs.items():
            try:
                subprocess.Popen(
                    [sys.executable, "-B", str(host), "--", str(repo), lease, str(generation)],
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=stderr,
                    start_new_session=True, close_fds=True, env=env,
                    pass_fds=() if writer_fd is None else (writer_fd,),
                )
            except (OSError, ValueError) as exc:
                # The WAL remains authoritative, including jobs whose launch is uncertain.
                raise BbxError("submit", "JOB_HOST_START_FAILED", str(exc),
                               details={"lease_id": lease, "tickets": tickets}) from exc
    return warning


def _diagnose(lease_id: str, code: str) -> None:
    # Exception messages and details can contain workspace paths or worker inputs.
    if not re.fullmatch(r"[A-Z][A-Z0-9_]{0,95}", code):
        code = "INTERNAL_ERROR"
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", lease_id):
        lease_id = "REDACTED"
    print(dumps_strict({"code": code, "lease_id": lease_id}), file=sys.stderr, flush=True)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repo", type=Path)
    parser.add_argument("lease_id")
    parser.add_argument("generation", type=int)
    args = parser.parse_args(argv)
    if not args.repo.is_absolute() or not args.lease_id.strip() or args.generation < 1:
        parser.error("Expected absolute repo, lease ID and positive generation")
    # OCC claims this generation and owns candidate export, settlement and crash recovery.
    try:
        rt = build_runtime()
        with occ_writer(rt.config_dir):
            rt.occ.run_job(args.repo, lease_id=args.lease_id, generation=args.generation)
    except BbxError as exc:
        _diagnose(args.lease_id, exc.code)
        return exc.exit_code or 1
    except Exception:
        _diagnose(args.lease_id, "INTERNAL_ERROR")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
