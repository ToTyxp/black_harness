"""Run one persisted OCC job independently of the submitting CLI and MCP session."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import subprocess
import sys
from typing import Any, Mapping, Sequence

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from assembly.container import RuntimeContainer, build_runtime, occ_writer
from vocab import BbxError


def launch_jobs(rt: RuntimeContainer, repo: Path, receipt: Mapping[str, Any]) -> None:
    """Only a fresh WAL registration grants launch authority. Never infer it from lease state."""
    if receipt.get("ok") is False or receipt.get("replayed") is True:
        return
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
    with occ_writer(rt.config_dir) as writer_fd:
        for lease, generation in jobs.items():
            try:
                subprocess.Popen(
                    [sys.executable, "-B", str(host), "--", str(repo), lease, str(generation)],
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    start_new_session=True, close_fds=True, env=env,
                    pass_fds=() if writer_fd is None else (writer_fd,),
                )
            except (OSError, ValueError) as exc:
                # The WAL remains authoritative, including jobs whose launch is uncertain.
                raise BbxError("submit", "JOB_HOST_START_FAILED", str(exc),
                               details={"lease_id": lease, "tickets": tickets}) from exc


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repo", type=Path)
    parser.add_argument("lease_id")
    parser.add_argument("generation", type=int)
    args = parser.parse_args(argv)
    if not args.repo.is_absolute() or not args.lease_id.strip() or args.generation < 1:
        parser.error("Expected absolute repo, lease ID and positive generation")
    rt = build_runtime()
    # OCC claims this generation and owns candidate export, settlement and crash recovery.
    try:
        with occ_writer(rt.config_dir):
            rt.occ.run_job(args.repo, lease_id=args.lease_id, generation=args.generation)
    except BbxError as exc:
        return exc.exit_code or 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
