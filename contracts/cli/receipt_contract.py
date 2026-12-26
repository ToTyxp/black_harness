"""Strict CLI frames and lossless MCP submit ticket projection."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import fields, is_dataclass
from typing import Any

from contracts.ports.worktree_contract import LeaseTicket, SubmitResult, TicketBinding
from contracts.primitives.json_strict import dumps_bytes_strict
from contracts.primitives.runtime_env import OutputProfile
from ._cli_mcp import MCP_OUTPUT_LIMIT_BYTES, MCP_PREVIEW_BYTES

_ATTACHMENTS = frozenset({"raw_text", "details", "preflight_checks", "slice_dispositions", "findings"})
_DIAGNOSTICS = frozenset({"summary", "reason", "error", "code", "detail"})
_SUBMIT_FIELDS = {f.name for f in fields(SubmitResult)}
_IDENTITY = {f.name for f in fields(TicketBinding)} & {f.name for f in fields(LeaseTicket)}


def _plain(value: Any) -> Any:
    if is_dataclass(value):
        return {f.name: _plain(getattr(value, f.name)) for f in fields(value)}
    if isinstance(value, Mapping):
        if any(not isinstance(key, str) for key in value):
            raise ValueError("Receipt keys must be strings")
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    return value


def compact_submit_result(result: SubmitResult) -> dict[str, Any]:
    """Store request/run once and derive binding identity from each validated ticket."""
    data = _plain(result)
    tickets = data["tickets"]
    shared = {key: tickets[0][key] for key in ("branch", "instance_id")
              if all(ticket[key] == tickets[0][key] for ticket in tickets)}
    for ticket in tickets:
        for key in _IDENTITY:
            del ticket["binding"][key]
        for key in ("request_id", "run_id", *shared):
            del ticket[key]
    return {**data, "ticket_defaults": shared}


def _submit(data: Mapping[str, Any], *, compact: bool) -> SubmitResult:
    shared = {}
    if compact:
        shared = data["ticket_defaults"]
        if not isinstance(shared, dict) or shared.keys() - {"branch", "instance_id"}:
            raise ValueError("Invalid ticket defaults")
        shared = dict(shared, request_id=data["request_id"], run_id=data["run_id"])
    tickets = []
    for row in data["tickets"]:
        ticket = dict(row)
        binding = ticket.pop("binding")
        if compact:
            if shared.keys() & ticket.keys() or _IDENTITY.intersection(binding):
                raise ValueError("Duplicate compact ticket identity")
            ticket.update(shared)
            binding = {**binding, **{key: ticket[key] for key in _IDENTITY}}
        tickets.append(LeaseTicket(**ticket, binding=TicketBinding(**binding)))
    values = {key: data[key] for key in _SUBMIT_FIELDS.intersection(data) if key != "tickets"}
    return SubmitResult(**values, tickets=tuple(tickets))


def restore_submit_result(receipt: Mapping[str, Any]) -> SubmitResult:
    """Rebuild and validate a compact ticket set using the public handoff types."""
    return _submit(receipt, compact=True)


def _frame(data: dict[str, Any]) -> bytes:
    return dumps_bytes_strict(data, ensure_ascii=False, separators=(",", ":")) + b"\n"


def _preview_bytes(value: str) -> bytes:
    return value[:MCP_PREVIEW_BYTES].encode("utf-8")[:MCP_PREVIEW_BYTES]


def _failure(data: dict[str, Any], *, body: str = "") -> bytes:
    failure = {"ok": False, "truncated": True, "evidence_incomplete": True}
    for key in ("partial_out", "session_id", "partial_output_bytes", "idle_for_sec",
                "request_id", "run_id", "verdict", "out_path", "out", "exit_code"):
        if key in data and len(_frame({**failure, key: data[key]})) <= MCP_OUTPUT_LIMIT_BYTES:
            failure[key] = data[key]
    if body:
        failure["hint"] = "Use --out to save the complete exec output."
        failure["raw_preview"] = _preview_bytes(body).decode("utf-8", "ignore")
        if len(_frame(failure)) > MCP_OUTPUT_LIMIT_BYTES:
            del failure["raw_preview"]
        if len(_frame(failure)) > MCP_OUTPUT_LIMIT_BYTES:
            del failure["hint"]
    return _frame(failure)


def encode_cli_receipt(payload: Mapping[str, Any] | SubmitResult, profile: OutputProfile = "cli") -> bytes:
    """Return one complete UTF-8 frame including the newline in the MCP budget."""
    if profile == "cli":
        return _frame(_plain(payload))
    if profile != "mcp":
        raise ValueError("Invalid output profile")
    if isinstance(payload, SubmitResult):
        data = compact_submit_result(payload)
    else:
        data = _plain(payload)
        if {"tickets", "request_id", "run_id", "replayed"} <= data.keys():
            if "ticket_defaults" in data:
                raise ValueError("Reserved ticket_defaults field")
            data.update(compact_submit_result(_submit(data, compact=False)))
    frame = _frame(data)
    if len(frame) <= MCP_OUTPUT_LIMIT_BYTES:
        return frame

    if data.get("verdict") == "ISSUES_FOUND":
        return _failure(data)
    reduced = {key: value for key, value in data.items() if key not in _ATTACHMENTS}
    reduced["truncated"] = True
    # Without a written file, exec's only complete output is raw_text or its summary.
    out = data.get("out", data.get("out_path"))
    body_key = None
    if "raw_text" in data and not (isinstance(out, str) and out.strip()):
        body_key = "raw_text" if data["raw_text"] else "summary"
        if body_key in data:
            reduced[body_key] = data[body_key]
    previews = {key: value for key, value in reduced.items()
                if key in _DIAGNOSTICS and key != body_key and isinstance(value, str)}
    reduced.update(dict.fromkeys(previews, ""))
    frame = _frame(reduced)
    if len(frame) > MCP_OUTPUT_LIMIT_BYTES:
        body = reduced.get(body_key)
        return _failure(data, body=body if isinstance(body, str) else "")

    # Reserve all control evidence first. A JSON escape costs at most six bytes per input byte.
    remaining = MCP_OUTPUT_LIMIT_BYTES - len(frame)
    for key, value in previews.items():
        raw = _preview_bytes(value)
        preview = raw.decode("utf-8", "ignore")
        cost = len(dumps_bytes_strict(preview, ensure_ascii=False)) - 2
        if cost > remaining:
            preview = raw[:remaining // 6].decode("utf-8", "ignore")
            cost = len(dumps_bytes_strict(preview, ensure_ascii=False)) - 2
        reduced[key] = preview
        remaining -= cost
    return _frame(reduced)
