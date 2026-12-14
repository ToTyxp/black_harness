"""Private pool receipts for terminal leased turns, independent of pool lifetime."""

from dataclasses import asdict
from hashlib import sha256
import os
from pathlib import Path
import stat

from contracts.json_strict import load_json_strict
from contracts.runner_contract import PoolBinding, StopConfirmation
from vocab import BbxError

from .home import private_directory, write_private
from .wire import MESSAGE_LIMIT, encode, valid_lease


def _path(config: Path, request_id: str, attempt_id: str, binding: PoolBinding) -> Path:
    identity = encode(dict(request_id=request_id, attempt_id=attempt_id,
                           lease_id=binding.lease_id, generation=binding.generation))
    return config / "turn-stops" / (sha256(identity).hexdigest() + ".json")


def record_stop(config: Path, request_id: str, attempt_id: str, binding: PoolBinding) -> None:
    path = _path(config, request_id, attempt_id, binding)
    private_directory(path.parent)
    write_private(path, encode(dict(request_id=request_id, attempt_id=attempt_id, **asdict(binding))))


def read_stop(config: Path, request_id: str, attempt_id: str, binding: PoolBinding) -> StopConfirmation:
    unknown = StopConfirmation(False, "binding_unknown")
    if (not valid_lease(binding.lease_id, binding.generation)
            or not all(isinstance(value, str) and value.strip() for value in (request_id, attempt_id))):
        return unknown
    try:
        path = _path(config, request_id, attempt_id, binding)
        directory = path.parent.lstat()
        if (not stat.S_ISDIR(directory.st_mode) or directory.st_uid != os.getuid()
                or stat.S_IMODE(directory.st_mode) != 0o700):
            return unknown
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or stat.S_IMODE(info.st_mode) != 0o600 or info.st_size > MESSAGE_LIMIT):
                return unknown
            data = load_json_strict(stream.read(MESSAGE_LIMIT + 1).decode())
    except (OSError, ValueError, BbxError):
        return unknown
    if not isinstance(data, dict) or not valid_lease(data.get("lease_id"), data.get("generation")):
        return unknown
    expected = dict(request_id=request_id, attempt_id=attempt_id, **asdict(binding))
    for key in ("pool_instance_id", "thread_id", "turn_id"):
        value = data.get(key)
        if not isinstance(value, str) or not value.strip():
            return unknown
        if expected[key] is None:
            expected[key] = value
    if data != expected:
        return unknown
    return StopConfirmation(True, "stopped", data["pool_instance_id"], data["thread_id"], data["turn_id"])
