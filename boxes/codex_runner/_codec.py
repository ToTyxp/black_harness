"""Encode requests and validate pool results."""

from dataclasses import asdict
import math

from contracts.policies.guard_policy import get_guard_policy
from contracts.policies.model_policy import resolve_role_turn_policy
from contracts.ports.runner_contract import TurnRequest, TurnResult, WORKER_RECEIPT_SCHEMA
from contracts.primitives.batch_edits import BatchEdit, ContextRead, parse_batch_edits, parse_context_reads
from contracts.primitives.json_strict import loads_strict
from contracts.primitives.runtime_env import resolve_canonical_path
from vocab.protocol import TEMP_FAILURE_EXIT_CODE, TURN_TIMEOUT_EXIT_CODE

from .wire import valid_lease


def _request(req: TurnRequest) -> dict:
    if req.sandbox not in get_guard_policy().rpc_roles.get(req.role, {}):
        raise ValueError("Unsupported Codex role and sandbox combination")
    if req.session_id is not None and (not isinstance(req.session_id, str) or not req.session_id):
        raise ValueError("Invalid Codex session ID")
    if (req.lease_id is not None or req.generation is not None) and not valid_lease(req.lease_id, req.generation):
        raise ValueError("Invalid lease ID or generation")
    expected = req.expected_pool_instance_id
    if expected is not None and (not isinstance(expected, str) or not expected.strip()
                                 or not req.session_id or not req.lease_id or req.role != "worker"):
        raise ValueError("Expected a leased worker session for pool-bound continuation")
    model = req.model
    if req.budget and model is None:
        model = req.budget.frozen_model
    policy = resolve_role_turn_policy(
        req.role,
        model=model, effort=req.effort, service_tier=req.service_tier,
    )
    timeout = req.timeout_sec
    if (timeout is not None
            and (type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0)):
        raise ValueError("Codex turn timeout must be finite and greater than zero")
    if not isinstance(req.prompt, str) or (req.instructions is not None and not isinstance(req.instructions, str)):
        raise ValueError("Codex prompt and instructions must be text")
    cwd, repo = resolve_canonical_path(req.cwd), resolve_canonical_path(req.repo)
    if not cwd.is_dir() or not repo.is_dir():
        raise ValueError("Codex requires working and repository directories")
    return {
        "cwd": str(cwd), "repo": str(repo), "prompt": req.prompt, "sandbox": req.sandbox,
        "role": req.role, "expected_pool_instance_id": expected,
        "model": policy.model,
        "lease_id": req.lease_id, "generation": req.generation,
        "effort": policy.effort,
        "budget": asdict(req.budget) if req.budget is not None else None,
        "service_tier": policy.service_tier_preference[0] if req.service_tier is not None else None,
        "instructions": req.instructions, "session_id": req.session_id,
        "multi_agent": bool(req.multi_agent), "timeout_sec": timeout,
        "output_schema": dict(req.output_schema) if req.output_schema is not None else None,
    }


def _result(req: TurnRequest, response: dict) -> TurnResult:
    code = response["status"]
    if type(code) is not int:
        raise ValueError("Invalid pool turn status")
    raw = response.get("final", "")
    pool_exited = response.get("pool_exited") is True
    fields = {
        "session_id": response.get("session_id") or req.session_id,
        "started_attempt_ids": tuple(response.get("started_attempt_ids", ())),
        "pool_instance_id": response.get("pool_instance_id"), "turn_id": response.get("turn_id"),
        "pool_exited": pool_exited, "stop_unconfirmed": response.get("stop_unconfirmed") is True,
        "start_unknown": pool_exited or (req.budget is not None and response.get("start_unknown") is not False),
        "raw_text": raw, "metrics": dict(response.get("metrics", {})),
    }

    def finish(status: int, **values) -> TurnResult:
        if status == 0:
            fields["metrics"].pop("partial_output_bytes", None)
            fields["metrics"].pop("idle_for_sec", None)
        return TurnResult(status == 0, status, **fields, **values)

    if code or req.output_schema is None:
        can_retry_salvage = (
            code in (TEMP_FAILURE_EXIT_CODE, TURN_TIMEOUT_EXIT_CODE)
            and not fields["stop_unconfirmed"] and response.get("can_retry_salvage", code == TEMP_FAILURE_EXIT_CODE) is True
        )
        return finish(code, reason=response.get("reason", ""), detail=response.get("detail", ""),
                      can_retry_salvage=can_retry_salvage)
    edits, reads = (), ()
    try:
        structured = loads_strict(raw)
        if req.output_schema == WORKER_RECEIPT_SCHEMA:
            edits, reads = _worker_payload(structured)
    except ValueError:
        return finish(70, phase="receipt", reason="receipt_invalid" if raw else "receipt_missing")
    values = structured if isinstance(structured, dict) else {}
    state, summary, assumptions = (values.get(key) for key in ("state", "summary", "assumptions"))
    return finish(0, edits=edits, reads=reads, worker_state=state if isinstance(state, str) else None,
                  summary=summary if isinstance(summary, str) else "",
                  assumptions=tuple(assumptions) if _strings(assumptions) else ())


def _worker_payload(receipt: object) -> tuple[tuple[BatchEdit, ...], tuple[ContextRead, ...]]:
    properties = WORKER_RECEIPT_SCHEMA["properties"]
    if (not isinstance(receipt, dict) or receipt.keys() != properties.keys()
            or receipt["state"] not in properties["state"]["enum"]
            or not isinstance(receipt["summary"], str) or not _strings(receipt["assumptions"])):
        raise ValueError("Invalid worker receipt")
    edits = parse_batch_edits(receipt["edits"], allow_empty=True)
    reads = parse_context_reads(receipt["reads"], allow_empty=True)
    # The worker schema requires explicit nulls even for unused edit fields.
    fields = properties["edits"]["items"]["properties"].keys()
    if any(row.keys() != fields for row in receipt["edits"]):
        raise ValueError("Incomplete worker edit")
    if bool(edits) != (receipt["state"] == "completed") or bool(reads) != (receipt["state"] == "need_context"):
        raise ValueError("Worker payload does not match state")
    return edits, reads


def _strings(value: object) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)
