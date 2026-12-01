"""Structured failures shared by the BBX CLI and its command handlers."""

from __future__ import annotations


def failure_payload(phase, reason, detail="", **fields):
    return {"ok": False, "phase": phase, "reason": reason, "detail": detail, **fields}


class CommandError(Exception):
    def __init__(self, phase, reason, detail="", **fields):
        super().__init__(detail)
        self.result = failure_payload(phase, reason, detail, **fields)
