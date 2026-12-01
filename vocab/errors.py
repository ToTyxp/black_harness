"""Canonical domain error vocabulary shared across contracts and boxes (stdlib only)."""

from __future__ import annotations

from typing import Any, Dict, Mapping, Optional


class BbxError(Exception):
    """Structured domain failure carrying phase, machine code, human message, and pure details."""

    def __init__(
        self,
        phase: str,
        code: str,
        message: str = "",
        *,
        exit_code: int = 1,
        details: Optional[Mapping[str, Any]] = None,
    ) -> None:
        super().__init__(message or code)
        self.phase = str(phase or "bbx")
        self.code = str(code or "INTERNAL_ERROR")
        self.message = str(message or self.code)
        self.exit_code = int(exit_code)
        self.details: Dict[str, Any] = dict(details or {})

    def to_payload(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "ok": False,
            "phase": self.phase,
            "code": self.code,
            "error": self.message,
        }
        for key, value in self.details.items():
            if key not in payload:
                payload[key] = value
        return payload
