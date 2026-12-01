"""Private pool socket transport and Codex approval wire responses."""

from contextlib import contextmanager, suppress
import json
import os
from pathlib import Path
import socket
import stat
import tempfile

from contracts.guard_contract import RpcApprovalDecision


MESSAGE_LIMIT = 16 * 1024 * 1024
CONTROL_TIMEOUT = 2.0
STATE = "pool-state.json"
LOCK = "pool.lock"
SOCKET_NAME = "pool.sock"
SOCKET_PREFIX = "bbx-runner-"
SHORT_SOCKET_ROOT = Path("/tmp")

PERMISSIONS = "item/permissions/requestApproval"
LEGACY_METHODS = frozenset({"execCommandApproval", "applyPatchApproval"})
APPROVAL_METHODS = LEGACY_METHODS | {"item/commandExecution/requestApproval", "item/fileChange/requestApproval", PERMISSIONS}


class PoolProtocolError(ConnectionError):
    pass


def encode(message: dict) -> bytes:
    payload = json.dumps(message, ensure_ascii=False, allow_nan=False).encode() + b"\n"
    if len(payload) > MESSAGE_LIMIT:
        raise PoolProtocolError("Pool message exceeds the size limit")
    return payload


def decode(line: bytes) -> dict:
    if not line or len(line) > MESSAGE_LIMIT or not line.endswith(b"\n"):
        raise PoolProtocolError("Pool stream closed or returned an incomplete message")
    message = json.loads(line)
    if not isinstance(message, dict):
        raise PoolProtocolError("Expected a JSON object")
    return message


def approval_payload(method: str, params: dict, decision: RpcApprovalDecision | None = None) -> dict:
    accepted = decision is not None and decision.accept is True
    if accepted and decision.wire_payload:
        return dict(decision.wire_payload)
    if method == PERMISSIONS:
        return {"permissions": (params.get("permissions") or {}) if accepted else {}, "scope": "turn"}
    if method in LEGACY_METHODS:
        return {"decision": "approved" if accepted else {"denied": {"rejection": "BBX approval policy"}}}
    return {"decision": "accept" if accepted else "decline"}


def _socket_path(config: Path, path: Path) -> bool:
    if path == config / SOCKET_NAME:
        return True
    if not (path.name == SOCKET_NAME and path.parent.name.startswith(SOCKET_PREFIX)
            and path.parent.parent == SHORT_SOCKET_ROOT):
        return False
    info = path.parent.lstat()
    return info.st_uid == os.getuid() and stat.S_ISDIR(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o700


def new_socket_path(config: Path) -> Path:
    path = config / SOCKET_NAME
    if len(os.fsencode(path)) <= 100:
        return path
    return Path(tempfile.mkdtemp(prefix=SOCKET_PREFIX, dir=SHORT_SOCKET_ROOT)) / SOCKET_NAME


def remove_socket(config: Path, path: Path) -> None:
    with suppress(FileNotFoundError):
        if _socket_path(config, path):
            if stat.S_ISSOCK(path.lstat().st_mode):
                path.unlink()
    if path.parent != config:
        with suppress(FileNotFoundError):
            if _socket_path(config, path):
                path.parent.rmdir()


def read_state(config: Path) -> dict:
    # The worker cannot redirect control requests through a symlink or a public state file.
    fd = os.open(config / STATE, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if info.st_uid != os.getuid() or not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600:
            raise PoolProtocolError("Invalid pool state file")
        return decode(stream.readline(MESSAGE_LIMIT + 1))


@contextmanager
def exchange(config: Path, request: dict, timeout: float = CONTROL_TIMEOUT):
    state = read_state(config)
    path = Path(state["socket_path"])
    if not _socket_path(config, path):
        raise PoolProtocolError("Invalid pool socket path")
    info = path.lstat()
    if info.st_uid != os.getuid() or not stat.S_ISSOCK(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600:
        raise PoolProtocolError("Invalid pool socket permissions")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(timeout)
        conn.connect(str(path))
        conn.sendall(encode({**request, "token": state["token"]}))
        with conn.makefile("rb") as stream:
            yield conn, stream


def control(config: Path, action: str, timeout: float = CONTROL_TIMEOUT) -> dict:
    try:
        with exchange(config, {"action": action}, min(CONTROL_TIMEOUT, timeout)) as (_, stream):
            return decode(stream.readline(MESSAGE_LIMIT + 1))
    except (OSError, ValueError, TypeError, KeyError):
        return {"running": False}
