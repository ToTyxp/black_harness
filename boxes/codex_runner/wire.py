"""Pool framing, private state, and Codex approval responses."""

import json
import os
from pathlib import Path
import stat

from contracts.guard_contract import RpcApprovalDecision


MESSAGE_LIMIT = 16 * 1024 * 1024
STATE = "pool-state.json"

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


def read_state(config: Path) -> dict:
    # The worker cannot redirect control requests through a symlink or a public state file.
    fd = os.open(config / STATE, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if info.st_uid != os.getuid() or not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600:
            raise PoolProtocolError("Invalid pool state file")
        return decode(stream.readline(MESSAGE_LIMIT + 1))
