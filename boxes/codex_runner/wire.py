"""Pool framing, private state, and Codex approval responses."""

import os
from pathlib import Path
import stat

from contracts.ports.guard_contract import RPC_APPROVAL_METHODS as APPROVAL_METHODS
from contracts.ports.guard_contract import RPC_PERMISSIONS_APPROVAL, RpcApprovalDecision
from contracts.primitives.json_strict import StrictJsonError, dumps_bytes_strict, loads_strict


MESSAGE_LIMIT = 16 * 1024 * 1024
STATE = "pool-state.json"


class PoolProtocolError(ConnectionError):
    pass


def turn_frame_type(message: dict) -> str:
    """Validate daemon frames even while waiting for a cancellation receipt."""
    kind = message.get("frame_type")
    if kind in ("approval", "reserve_attempt"):
        if type(message.get("approval_id")) is not int or message["approval_id"] <= 0:
            raise PoolProtocolError("Invalid callback ID")
    elif kind == "result":
        if type(message.get("status")) is not int:
            raise PoolProtocolError("Invalid turn result")
    elif kind != "started_attempt":
        raise PoolProtocolError("Invalid turn frame type")
    return kind


def valid_lease(lease_id: object, generation: object) -> bool:
    return isinstance(lease_id, str) and bool(lease_id.strip()) and type(generation) is int and generation > 0


def _json_bytes(value: object) -> bytes:
    try:
        return dumps_bytes_strict(value, ensure_ascii=False)
    except StrictJsonError as exc:
        raise PoolProtocolError("Invalid pool message JSON") from exc


def _fits_result(frame: dict) -> bool:
    # The empty string already accounts for the quotes. Measure escaped content
    # in bounded chunks so an oversized answer never becomes a full JSON frame.
    final = frame["final"]
    if len(final) > MESSAGE_LIMIT:
        return False
    remaining = MESSAGE_LIMIT - len(_json_bytes({**frame, "final": ""})) - len(b"\n")
    if len(final) > remaining:
        return False
    chunk_size = 64 * 1024
    for offset in range(0, len(final), chunk_size):
        remaining -= len(_json_bytes(final[offset:offset + chunk_size])) - 2
        if remaining < 0:
            return False
    return True


def result_frame(result: dict) -> dict:
    frame = {"frame_type": "result", **result}
    if "final" not in frame or _fits_result(frame):
        return frame
    # Keep the settled attempt and stop evidence, including any uncertainty.
    return {
        **frame, "status": 70, "reason": "result_too_large", "can_retry_salvage": False,
        "detail": f"Turn result exceeds the pool frame limit of {MESSAGE_LIMIT} bytes",
        "final": "", "metrics": {**frame["metrics"], "partial_output_bytes": 0},
    }


def encode(message: dict) -> bytes:
    payload = _json_bytes(message) + b"\n"
    if len(payload) > MESSAGE_LIMIT:
        raise PoolProtocolError("Pool message exceeds the size limit")
    return payload


def decode(line: bytes) -> dict:
    if not line or len(line) > MESSAGE_LIMIT or not line.endswith(b"\n"):
        raise PoolProtocolError("Pool stream closed or returned an incomplete message")
    try:
        message = loads_strict(line)
    except StrictJsonError as exc:
        raise PoolProtocolError("Invalid pool message JSON") from exc
    if not isinstance(message, dict):
        raise PoolProtocolError("Expected a JSON object")
    return message


def approval_payload(method: str, params: dict, decision: RpcApprovalDecision | None = None) -> dict:
    accepted = method in APPROVAL_METHODS and decision is not None and decision.accept is True
    if method == RPC_PERMISSIONS_APPROVAL:
        requested = params.get("permissions") if accepted else None
        granted = {}
        if isinstance(requested, dict):
            granted = {key: requested[key] for key in ("fileSystem", "network") if key in requested}
        return {"permissions": granted, "scope": "turn"}
    return {"decision": "accept" if accepted else "decline"}


def read_state(config: Path) -> dict:
    # The worker cannot redirect control requests through a symlink or a public state file.
    fd = os.open(config / STATE, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if info.st_uid != os.getuid() or not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600:
            raise PoolProtocolError("Invalid pool state file")
        return decode(stream.readline(MESSAGE_LIMIT + 1))
