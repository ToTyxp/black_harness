"""Private pool receipts for leased turns, independent of pool lifetime."""

from collections.abc import Callable
from dataclasses import asdict
from hashlib import sha256
import os
from pathlib import Path
import stat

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
    private_directory(path.parent)
    write_private(path, encode(_unstarted_record(identity, pool)))
    return StopConfirmation(True, "not_started", pool, unstarted=identity)


def record_stop(config: Path, request_id: str, attempt_id: str, binding: PoolBinding) -> None:
    path = _path(config, AttemptIdentity(request_id, attempt_id, binding.lease_id, binding.generation))
    private_directory(path.parent)
    write_private(path, encode(dict(request_id=request_id, attempt_id=attempt_id, **asdict(binding))))


def remove_start(config: Path, identity: AttemptIdentity) -> None:
    (config / "turn-starts" / _path(config, identity).name).unlink(missing_ok=True)


def record_start(config: Path, request_id: str, attempt_id: str, binding: PoolBinding, app_pid: int) -> None:
    identity = AttemptIdentity(request_id, attempt_id, binding.lease_id, binding.generation)
    path = config / "turn-starts" / _path(config, identity).name
    private_directory(path.parent)
    write_private(path, encode(dict(request_id=request_id, attempt_id=attempt_id, **asdict(binding),
                                    pool_pid=os.getpid(), app_pid=app_pid)))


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


def _exited(pid) -> bool:
    if type(pid) is not int or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


def read_stop(config: Path, request_id: str, attempt_id: str, binding: PoolBinding,
              pool_released: Callable[[str], bool]) -> StopConfirmation:
    unknown = StopConfirmation(False, "binding_unknown")
    try:
        identity = AttemptIdentity(request_id, attempt_id, binding.lease_id, binding.generation)
        path = _path(config, identity)
        start = config / "turn-starts" / path.name
        # A damaged receipt is ambiguous. Only absence permits a separate exit proof.
        try:
            data = _read(path)
            check_exit = False
        except FileNotFoundError:
            try:
                data = _read(start)
                check_exit = True
            except FileNotFoundError:
                data = _read(path)
                check_exit = False
        if not isinstance(data, dict) or not valid_lease(data.get("lease_id"), data.get("generation")):
            return unknown
        if data.get("not_started") is True:
            pool = data.get("pool_instance_id")
            if (not isinstance(pool, str) or not pool.strip() or binding.pool_instance_id not in (None, pool)
                    or binding.thread_id is not None or binding.turn_id is not None
                    or data != _unstarted_record(identity, pool) or check_exit or _present(start)):
                return unknown
            return StopConfirmation(True, "not_started", pool, unstarted=identity)
    except (OSError, ValueError):
        return unknown
    expected = dict(request_id=request_id, attempt_id=attempt_id, **asdict(binding))
    for key in ("pool_instance_id", "thread_id", "turn_id"):
        value = data.get(key)
        if not isinstance(value, str) or not value.strip():
            return unknown
        if expected[key] is None:
            expected[key] = value
    if check_exit:
        pool_pid, app_pid = data.pop("pool_pid", None), data.pop("app_pid", None)
    if data != expected:
        return unknown
    if check_exit:
        try:
            if not (_exited(pool_pid) and _exited(app_pid) and pool_released(data["pool_instance_id"])):
                return unknown
        except (OSError, OverflowError):
            return unknown
    return StopConfirmation(True, "pool_exited" if check_exit else "stopped",
                            data["pool_instance_id"], data["thread_id"], data["turn_id"])
