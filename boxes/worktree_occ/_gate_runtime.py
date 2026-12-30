"""Host-wide branch gate admission and command deadlines."""

from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
import os
from pathlib import Path
import stat
import subprocess
from time import monotonic, sleep

from contracts.policies.review_policy import GateExecutionPolicy, validate_gate_execution_policy
from contracts.ports.worktree_contract import VERIFY_TIMEOUT_SEC
from contracts.primitives import atomic_io
from vocab import GATE_SLOTS_SUBDIR, TURN_TIMEOUT_EXIT_CODE


class GateQueueTimeout(TimeoutError):
    """All host gate slots remained occupied until the queue deadline."""


def validate_gate_policy(gate_policy: GateExecutionPolicy | None) -> None:
    if gate_policy is not None:
        validate_gate_execution_policy(gate_policy)


@contextmanager
def acquire_gate_slot(config_dir: Path, gate_policy: GateExecutionPolicy, *, poll_sec=0.1) -> Iterator[int]:
    validate_gate_execution_policy(gate_policy)
    started = monotonic()
    deadline = started + gate_policy.queue_timeout_sec
    slots_dir = config_dir / GATE_SLOTS_SUBDIR
    slots_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory = slots_dir.lstat()
    if not stat.S_ISDIR(directory.st_mode):
        raise ValueError(f"Expected a real gate slots directory: {slots_dir}")
    with ExitStack() as locks:
        while monotonic() < deadline:
            for index in range(gate_policy.max_host_slots):
                if monotonic() >= deadline:
                    break
                if not os.path.samestat(directory, slots_dir.lstat()):
                    raise ValueError(f"Gate slots directory replaced: {slots_dir}")
                path = slots_dir / f"slot-{index}.lock"
                try:
                    locks.enter_context(atomic_io.file_lock(path, blocking=False))
                except BlockingIOError:
                    continue
                if not os.path.samestat(directory, slots_dir.lstat()):
                    raise ValueError(f"Gate slots directory replaced: {slots_dir}")
                acquired = monotonic()
                if acquired >= deadline:
                    break
                yield int((acquired - started) * 1000)
                return
            remaining = deadline - monotonic()
            if remaining <= 0:
                break
            sleep(min(poll_sec, remaining))
    raise GateQueueTimeout(f"Gate queue timeout after {gate_policy.queue_timeout_sec}s waiting for a host slot")


def _log_size(log) -> int:
    info = os.fstat(log.fileno())
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("Gate activity requires a regular output log")
    return info.st_size


def wait_process(process, log, gate_policy: GateExecutionPolicy | None, *, poll_sec=0.2) -> tuple[int, str]:
    """Wait for completion. The caller owns process-group termination and reaping."""
    if gate_policy is None:
        try:
            return process.wait(timeout=VERIFY_TIMEOUT_SEC), ""
        except subprocess.TimeoutExpired:
            return TURN_TIMEOUT_EXIT_CODE, ""

    started = last_activity = monotonic()
    last_size = _log_size(log)
    while True:
        size = _log_size(log)
        now = monotonic()
        if size > last_size:
            last_activity = now
        last_size = size
        wall = gate_policy.wall_timeout_sec - (now - started)
        idle = gate_policy.idle_timeout_sec - (now - last_activity)
        if wall <= 0:
            return TURN_TIMEOUT_EXIT_CODE, f"Gate wall timeout after {gate_policy.wall_timeout_sec}s"
        if idle <= 0:
            return TURN_TIMEOUT_EXIT_CODE, f"Gate idle timeout after {gate_policy.idle_timeout_sec}s without output"
        try:
            return process.wait(timeout=min(poll_sec, idle, wall)), ""
        except subprocess.TimeoutExpired:
            continue
