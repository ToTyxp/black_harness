"""Serialize inbox changes and atomically persist the cursor, tickets and alert outbox."""

from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import stat
from uuid import uuid4


def default_state_dir() -> Path:
    return Path.home() / ".local" / "state" / "bbx" / "triage"


@contextmanager
def _open_file(dir_fd: int, name: str, flags: int) -> Iterator[int]:
    fd = os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=dir_fd)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise OSError(f"Expected a regular triage file with one link: {name}")
        if stat.S_IMODE(info.st_mode) != 0o600:
            os.fchmod(fd, 0o600)
        yield fd
    finally:
        os.close(fd)


def _enter_lock_file(stack: ExitStack, dir_fd: int) -> int:
    name = ".triage.lock"
    try:
        return stack.enter_context(_open_file(dir_fd, name, os.O_RDWR))
    except FileNotFoundError:
        try:
            return stack.enter_context(_open_file(dir_fd, name, os.O_CREAT | os.O_EXCL | os.O_RDWR))
        except FileExistsError:
            return stack.enter_context(_open_file(dir_fd, name, os.O_RDWR))


@contextmanager
def locked_state_dir(state_dir: Path) -> Iterator[int]:
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    dir_fd = os.open(state_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if stat.S_IMODE(os.fstat(dir_fd).st_mode) != 0o700:
            os.fchmod(dir_fd, 0o700)
        with ExitStack() as stack:
            lock_fd = _enter_lock_file(stack, dir_fd)
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            yield dir_fd
    finally:
        os.close(dir_fd)


def read_state(dir_fd: int) -> dict:
    try:
        with _open_file(dir_fd, "inbox.json", os.O_RDONLY) as fd:
            with os.fdopen(fd, encoding="utf-8", closefd=False) as stream:
                return json.load(stream)
    except FileNotFoundError:
        return {"cursor": "", "tickets": {}, "pending_alerts": {}}


def write_state(dir_fd: int, state: dict) -> None:
    pending = f".inbox-{uuid4().hex}.tmp"
    with _open_file(dir_fd, pending, os.O_CREAT | os.O_EXCL | os.O_WRONLY) as fd:
        try:
            with os.fdopen(fd, "w", encoding="utf-8", closefd=False) as stream:
                json.dump(state, stream, allow_nan=False, separators=(",", ":"))
                stream.flush()
                os.fsync(fd)
            os.replace(pending, "inbox.json", src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        finally:
            try:
                os.unlink(pending, dir_fd=dir_fd)
            except FileNotFoundError:
                pass
    os.fsync(dir_fd)


def list_open_tickets(state_dir: Path) -> tuple[dict, ...]:
    with locked_state_dir(state_dir) as dir_fd:
        return tuple(ticket for ticket in read_state(dir_fd)["tickets"].values() if ticket["status"] == "OPEN")


def resolve_ticket(state_dir: Path, ticket_id: str, commit_sha: str = "manual", note: str = "") -> dict:
    with locked_state_dir(state_dir) as dir_fd:
        state = read_state(dir_fd)
        ticket = state["tickets"].get(ticket_id)
        if ticket is None or ticket["status"] != "OPEN":
            raise ValueError(f"No open ticket with ID {ticket_id!r}")
        resolution = {
            "ticket_id": ticket_id,
            "status": "RESOLVED",
            "resolved_by_commit": commit_sha,
            "resolved_at": datetime.now(timezone.utc).isoformat(),
            "note": note,
        }
        ticket.update(resolution)
        state["pending_alerts"].pop(ticket_id, None)
        write_state(dir_fd, state)
        return resolution
