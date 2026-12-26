"""Private pool receipts for leased turns, independent of pool lifetime."""

from collections.abc import Callable
from dataclasses import asdict
from hashlib import sha256
import os
from pathlib import Path
import stat

from contracts.primitives.atomic_io import sync_directory
from contracts.primitives.json_strict import loads_strict
from contracts.ports.runner_contract import AttemptIdentity, PoolBinding, StopConfirmation

from .home import private_directory, write_private
from .wire import MESSAGE_LIMIT, encode, valid_lease


def _path(config: Path, identity: AttemptIdentity) -> Path:
    return config / "turn-stops" / (sha256(encode(asdict(identity))).hexdigest() + ".json")


def _present(path: Path) -> bool:
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def has_record(config: Path, identity: AttemptIdentity) -> bool:
    """A replay cannot start an attempt that already has durable evidence."""
    path = _path(config, identity)
    return _present(path) or _present(config / "turn-starts" / path.name)


def _unstarted_record(identity: AttemptIdentity, pool: str) -> dict:
    return {**asdict(identity), "pool_instance_id": pool, "not_started": True}


def record_unstarted(config: Path, identity: AttemptIdentity, pool: str) -> StopConfirmation:
    path = _path(config, identity)
    # A retry may follow an atomic rename or encounter a conflicting start.
    if _present(path):
        binding = PoolBinding(pool, lease_id=identity.lease_id, generation=identity.generation)
        proof = read_stop(config, identity.request_id, identity.attempt_id, binding, lambda _: False)
        if not proof.proves_unstarted(identity):
            raise OSError("Conflicting stop receipt")
        sync_directory(path.parent)
        return proof
    if not _compatible_start(config / "turn-starts" / path.name, identity, pool):
        raise OSError("Conflicting start receipt")
    private_directory(path.parent)
    write_private(path, encode(_unstarted_record(identity, pool)))
    return StopConfirmation(True, "not_started", pool, unstarted=identity)


def record_stop(config: Path, request_id: str, attempt_id: str, binding: PoolBinding) -> None:
    path = _path(config, AttemptIdentity(request_id, attempt_id, binding.lease_id, binding.generation))
    private_directory(path.parent)
    write_private(path, encode(dict(request_id=request_id, attempt_id=attempt_id, **asdict(binding))))


def remove_start(config: Path, identity: AttemptIdentity) -> None:
    path = config / "turn-starts" / _path(config, identity).name
    try:
        path.unlink()
    except FileNotFoundError:
        return
    sync_directory(path.parent)


def record_start(config: Path, request_id: str, attempt_id: str, binding: PoolBinding, app_pid: int) -> None:
    identity = AttemptIdentity(request_id, attempt_id, binding.lease_id, binding.generation)
    _write_start(config, identity, {**asdict(identity), **asdict(binding)}, app_pid)


def record_detaching_unstarted(config: Path, identity: AttemptIdentity, pool: str, app_pid: int) -> None:
    """Fence replay without certifying that the thread has detached."""
    if has_record(config, identity):
        raise OSError("Conflicting attempt receipt")
    _write_start(config, identity, _unstarted_record(identity, pool), app_pid)


def _write_start(config: Path, identity: AttemptIdentity, data: dict, app_pid: int) -> None:
    path = config / "turn-starts" / _path(config, identity).name
    private_directory(path.parent)
    write_private(path, encode(dict(data, pool_pid=os.getpid(), app_pid=app_pid)))


def _read(path: Path):
    directory = path.parent.lstat()
    if (not stat.S_ISDIR(directory.st_mode) or directory.st_uid != os.getuid()
            or stat.S_IMODE(directory.st_mode) != 0o700):
        return None
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_size > MESSAGE_LIMIT):
            return None
        data = loads_strict(stream.read(MESSAGE_LIMIT + 1))
    return data


def _read_start(path: Path) -> tuple[dict, tuple[int, int]]:
    data = _read(path)
    if not isinstance(data, dict):
        raise ValueError("Invalid start")
    pids = data.pop("pool_pid"), data.pop("app_pid")
    if any(type(pid) is not int or pid <= 0 for pid in pids):
        raise ValueError("Invalid process")
    return data, pids


def _start_binding(data: dict) -> tuple[AttemptIdentity, PoolBinding]:
    identity = AttemptIdentity(data.pop("request_id"), data.pop("attempt_id"), data["lease_id"], data["generation"])
    binding = PoolBinding(**data)
    if not all(isinstance(v, str) and v.strip() for v in
               (binding.pool_instance_id, binding.thread_id, binding.turn_id)):
        raise ValueError("Incomplete start")
    return identity, binding


def _compatible_start(path: Path, identity: AttemptIdentity, pool: str) -> bool:
    try:
        data, _ = _read_start(path)
        if data.get("not_started") is True:
            return type(data.get("generation")) is int and data == _unstarted_record(identity, pool)
        other, provisional = _start_binding(data)
    except FileNotFoundError:
        return True
    except (KeyError, TypeError, ValueError):
        return False
    return (other == identity and provisional.pool_instance_id == pool
            and provisional.turn_id.startswith("pending-"))


def covered_starts(config: Path, *, apply: bool) -> list[str]:
    covered = []
    directory = config / "turn-starts"
    if directory.is_symlink():
        return covered
    for path in directory.glob("*.json"):
        try:
            start, _ = _read_start(path)
            identity, binding = _start_binding(start)
            stop = _path(config, identity)
            if stop.name != path.name:
                continue
            data = _read(stop)
            if (not isinstance(data, dict) or type(data.get("generation")) is not int
                    or data != {**asdict(identity), **asdict(binding)}):
                continue
        except (KeyError, TypeError, ValueError, OSError):
            continue
        if apply:
            remove_start(config, identity)
        covered.append(str(path))
    return covered


def _exited(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


def _evidence(stop: Path, start: Path) -> tuple[dict | None, tuple[int, int] | None]:
    # Only absence permits an exit proof. Settlement publishes the stop before unlinking the start.
    try:
        return _read(stop), None
    except FileNotFoundError:
        try:
            return _read_start(start)
        except FileNotFoundError:
            return _read(stop), None


def read_stop(config: Path, request_id: str, attempt_id: str, binding: PoolBinding,
              pool_released: Callable[[str], bool]) -> StopConfirmation:
    unknown = StopConfirmation(False, "binding_unknown")
    try:
        identity = AttemptIdentity(request_id, attempt_id, binding.lease_id, binding.generation)
        path = _path(config, identity)
        start = config / "turn-starts" / path.name
        data, pids = _evidence(path, start)
        if not isinstance(data, dict) or not valid_lease(data.get("lease_id"), data.get("generation")):
            return unknown
        pool = data.get("pool_instance_id")
        if not isinstance(pool, str) or not pool.strip() or binding.pool_instance_id not in (None, pool):
            return unknown
        if data.get("not_started") is True:
            if (binding.thread_id is not None or binding.turn_id is not None
                    or data != _unstarted_record(identity, pool)):
                return unknown
            if pids is None and not _compatible_start(start, identity, pool):
                return unknown
            proof = StopConfirmation(True, "not_started", pool, unstarted=identity)
        else:
            other, actual = _start_binding(data)
            if (other != identity or binding.thread_id not in (None, actual.thread_id)
                    or binding.turn_id not in (None, actual.turn_id)):
                return unknown
            proof = StopConfirmation(True, "pool_exited" if pids else "stopped", pool, actual.thread_id, actual.turn_id)
        if pids and not (all(_exited(pid) for pid in pids) and pool_released(pool)):
            return unknown
        return proof
    except (OSError, ValueError, TypeError, KeyError, OverflowError):
        return unknown
