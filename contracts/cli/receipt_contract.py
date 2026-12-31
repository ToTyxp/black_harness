"""Strict CLI frames, command-specific MCP projections and job-host ticket IPC."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, fields, is_dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from contracts.primitives.json_strict import dumps_bytes_strict
from contracts.primitives.runtime_env import OutputProfile
from contracts.primitives.text_budget import clip_utf8

if TYPE_CHECKING:
    from contracts.ports.worktree_contract import LeaseTicket, SubmitResult, TicketBinding

MCP_OUTPUT_LIMIT_BYTES = 1_048_576
MCP_PREVIEW_BYTES = 16_384
CONSULT_INLINE_TEXT_BYTES = MCP_PREVIEW_BYTES
OUTPUT_FAMILIES = ("observe", "control", "delivery", "turn", "error")
SEMANTIC_BOOLEANS = frozenset({
    "ok", "intent_aligned", "staged", "partial", "advanced", "proxy_ok", "running", "reachable", "vacuous",
})
_COMMIT_FIELDS = ("landed_oid", "verified_sha", "parent_after")


@dataclass(frozen=True)
class ReceiptSpec:
    family: str
    fields: Mapping[str, Any]
    failure_fields: Mapping[str, Any]
    cli_only: bool = False


@dataclass(frozen=True)
class _ById:
    """Keys in this mapping are user identifiers, never receipt field names."""
    values: Mapping[str, Any]


def _keys(names: str = "", **children: Any) -> Mapping[str, Any]:
    """A leaf carries a JSON value. Nested rules apply to records or lists of records."""
    return MappingProxyType({**dict.fromkeys(names.split()), **children})


_VERIFY = _keys("ok exit_code command output_tail reason vacuous matched_repo_paths")
_ATTRIBUTION = _keys("failure_class tree_oid failed_cmd contributing_slices",
                     probe_failure=_keys("tree_oid failed_cmd", verify=_VERIFY))
_TICKET = _keys("lease_id slice_id branch instance_id state")
_FAILED_TICKET = _keys("request_id run_id generation", **_TICKET)
_LEASE = _keys("detail pool_instance_id thread_id turn_id", **_FAILED_TICKET)
_ERROR = _keys("ok phase code error exit_code preflight_event_id evidence_incomplete truncated request_id output "
               "overlap_files", tickets=_FAILED_TICKET, open_child_leases=_LEASE, gate_result=_VERIFY,
               output_error=_keys("ok phase code error exit_code"))
ERROR_SPEC = ReceiptSpec("error", _ERROR, _ERROR)


def _spec(family: str, fields: Mapping[str, Any], *, failure: Mapping[str, Any] | None = None,
          cli_only: bool = False) -> ReceiptSpec:
    if family not in OUTPUT_FAMILIES:
        raise ValueError(f"Unknown output family: {family}")
    public = MappingProxyType({**fields, "ok": None, "preflight_event_id": None})
    # BbxError expands details into the envelope. Error ticket identities take precedence.
    failed = MappingProxyType({**public, **(failure or {}), **_ERROR})
    return ReceiptSpec(family, public, failed, cli_only)


_CONTRACT = _keys("base_ref plan goal gate protect frozen_model max_effort max_attempts max_parallel deadline_ts "
                  "delegation_id delegation_depth allowed_scope")
_LATEST_REVIEW = _keys("round verdict intent_aligned reviewed_sha out_path")
_DELEGATION = _keys("delegation_id generation parent_branch child_branch state write_scope frozen_draft_sha "
                    "merged_oid takeover_oid open_child_leases unknown_child_leases")
_BRANCH = _keys("branch target_ref instance_id contract_version coordinator head_sha base_ref base_sha configured "
                "plan goal gate protect review_status delegation_id delegation_state frozen_model max_effort "
                "max_attempts max_parallel deadline_ts", open_leases=_LEASE, delegations=_DELEGATION,
                latest_review=_LATEST_REVIEW)
_POOL = _keys("running reachable stopping active_turns recent_tok_per_sec cache_hit_rate",
              live_turns=_keys("session_id turn_id step_count elapsed_sec last_tool_kind effort subagent_spawns "
                               "tok_per_sec"))
_STATS = _keys("total_events anomaly_count avg_tok_per_sec cache_hit_rate",
               recent_anomalies=_keys("event_id ts_minute repo_hash component action exit_code duration_ms "
                                      "anomaly_type provider"))
_LANDING = _keys("run_id target_ref current_tip landed_oid mode partial advanced slice_heads shared_paths_merged "
                 "pending_slices conflicted_slices lease_id lease_ids",
                 conflict_diagnostics=_ById(_keys("ok phase code error reason", verify=_VERIFY)),
                 first_failure=_keys("slice_id lease_id reason", join_verify=_VERIFY,
                                     failure_attribution=_ATTRIBUTION))
_ROUND = _keys("ok run_id slice_id round_id state spec_version base_sha expected_head_sha head_sha pinned_oid "
               "candidate_round_id staged staged_oid staged_ref resumed_pending_stage worker_state summary reason "
               "missing_context_refs lease_id group_lease_ids group_landed_oid session_id preflight_event_id",
               local_verify=_VERIFY, join_verify=_VERIFY, failure_attribution=_ATTRIBUTION,
               failure=_ERROR, stage_error=_ERROR, recovery_error=_ERROR,
               turn=_keys("ok exit_code session_id assumptions phase reason detail preflight_event_id"))
_SLICE = _keys("slice_id spec_version base_sha head_sha ready generation staged_oid staged_round_id session_id",
               lease=_LEASE, rounds=_ROUND)
_RUN = _keys("run_id target_ref instance_id contract_version base_sha child_wt goal planned_slices "
             "delegation_generation merged_verified_sha", slices=_ById(_SLICE), landed=_LANDING,
             partial_landed=_LANDING, branch_contract=_CONTRACT)
_STATUS = _keys(branches=_BRANCH, ok=None, contract_version=None, run=_RUN,
                runs=_keys("run_id target_ref branch child_wt base_sha goal state planned_slices total_slices "
                           "ready_slices staged_slices landed_oid merged_verified_sha"),
                total_runs=None, merges=_keys("verified_sha target_ref dest_ref main_after merged_at runs"),
                total_merges=None, proxy_ok=None, codex_bin=None, detail=None, pool=_POOL, ledger_stats=_STATS)
_GC_KINDS = "clones graphs refs branches children directories locks leases archives cows reviews consults probes"
_SETTLEMENT = _keys("state lease_id run_id slice_id branch instance_id generation landed_oid group_lease_ids "
                    "group_landed_oid worker_state summary missing_context_refs")
_LEASE_FAILURE = _keys("reason detail candidate_oid pool_instance_id thread_id turn_id request_id",
                       local_verify=_VERIFY, join_verify=_VERIFY, failure_attribution=_ATTRIBUTION)
_MERGE = _keys("target_ref instance_id main_before main_after verified_sha run_ids dest_ref merge_record "
               "parent_instance_id parent_after delegation_id delegation_generation takeover hotspot_advisories",
               merged_child=_keys("child_ref instance_id verified_sha parent_before parent_after merge_parents"))
_REVIEW = _keys("verdict intent_aligned round contract_version instance_id reviewed_sha base_ref base_sha diff_stat "
                "summary out review_mode skipped_llm gate_only_refresh hotspot_advisories")
_REVIEW_FAILURE = _keys("reason repo_head_sha violations conflict_markers whitespace_warnings whitespace_warning_count "
                        "whitespace_warnings_truncated detail session_id", gate_result=_VERIFY,
                        child_attribution=_keys("status", candidates=_keys("child_ref verified_sha matched_paths match_count")))
_TURN = _keys("sandbox repo_head_sha head_drifted session_id out raw_text")
_TURN_FAILURE = _keys("reason detail partial_out partial_output_bytes idle_for_sec")

# The command grammar loads model policy. Coverage against BBX_SUBCOMMANDS is checked outside the codec.
RECEIPT_SPECS = MappingProxyType({
    "status": _spec("observe", _STATUS),
    "gc": _spec("observe", _keys("sealed_instances historical_worktrees warnings orphan_ref_buckets",
                                **{prefix + key: None for key in _GC_KINDS.split() for prefix in ("", "removed_")}),
                cli_only=True),
    "branch": _spec("control", _keys("branch target_ref child_wt instance_id contract_version coordinator",
                                     contract=_CONTRACT)),
    "delegate": _spec("control", _keys("delegation_id parent_instance_id child_instance_id parent_branch child_branch "
                                       "parent_contract_version generation state base_sha write_scope protect gate goal "
                                       "lock_header child_wt frozen_draft_sha dirty_paths takeover_oid merged_oid reason",
                                       open_child_leases=_LEASE)),
    "submit": _spec("control", _keys("request_id run_id replayed lease_index_warning job_host_diag_warning",
                                     tickets=_TICKET)),
    "abort": _spec("control", _keys("detail", **_SETTLEMENT), failure=_LEASE_FAILURE),
    "update-spec": _spec("control", _keys("run_id slice_id spec_version missing")),
    "recast": _spec("control", _keys("run_id slice_id head_sha archive reason previous_head_sha previous_head_source "
                                     "old_staged_oid old_staged_round_id abandoned_imported_oid"), cli_only=True),
    "wait": _spec("delivery", _keys("pending timed_out", **_SETTLEMENT), failure=_LEASE_FAILURE),
    "run": _spec("delivery", _ROUND),
    "reverify": _spec("delivery", _ROUND),
    "land-batch": _spec("delivery", _LANDING),
    "merge-branch": _spec("delivery", _MERGE),
    "merge-main": _spec("delivery", _MERGE),
    "review": _spec("turn", _REVIEW, failure=_REVIEW_FAILURE),
    "exec": _spec("turn", _keys("summary", **_TURN), failure=_TURN_FAILURE),
    "consult": _spec("turn", _keys("raw_text_truncated", **_TURN), failure=_TURN_FAILURE),
    "lead": _spec("turn", _keys("branch instance_id contract_version conversation recipient tier verified_sha report",
                                review=_LATEST_REVIEW), cli_only=True),
    "error": ERROR_SPEC,
})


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


def _binding_identity(ticket_type: type, binding_type: type) -> frozenset[str]:
    return frozenset(f.name for f in fields(ticket_type)).intersection(f.name for f in fields(binding_type))


def compact_submit_result(result: SubmitResult) -> dict[str, Any]:
    """Store request/run once and derive binding identity from each validated IPC ticket."""
    from contracts.ports.worktree_contract import LeaseTicket, TicketBinding

    identity = _binding_identity(LeaseTicket, TicketBinding)
    data = _plain(result)
    tickets = data["tickets"]
    shared = {key: tickets[0][key] for key in ("branch", "instance_id")
              if all(ticket[key] == tickets[0][key] for ticket in tickets)}
    for ticket in tickets:
        for key in identity:
            del ticket["binding"][key]
        for key in ("request_id", "run_id", *shared):
            del ticket[key]
    return {**data, "ticket_defaults": shared}


def restore_submit_result(receipt: Mapping[str, Any]) -> SubmitResult:
    """Rebuild and validate a compact ticket set using the public handoff types."""
    from contracts.ports.worktree_contract import LeaseTicket, SubmitResult, TicketBinding

    identity = _binding_identity(LeaseTicket, TicketBinding)
    defaults = receipt["ticket_defaults"]
    if not isinstance(defaults, dict) or defaults.keys() - {"branch", "instance_id"}:
        raise ValueError("Invalid ticket defaults")
    shared = dict(defaults, request_id=receipt["request_id"], run_id=receipt["run_id"])
    tickets = []
    for row in receipt["tickets"]:
        ticket = dict(row)
        binding = ticket.pop("binding")
        if shared.keys() & ticket.keys() or identity.intersection(binding):
            raise ValueError("Duplicate compact ticket identity")
        ticket.update(shared)
        binding = {**binding, **{key: ticket[key] for key in identity}}
        tickets.append(LeaseTicket(**ticket, binding=TicketBinding(**binding)))
    values = {f.name: receipt[f.name] for f in fields(SubmitResult) if f.name != "tickets" and f.name in receipt}
    return SubmitResult(**values, tickets=tuple(tickets))


def _read(record: Any, key: str) -> Any:
    return record.get(key) if isinstance(record, Mapping) else getattr(record, key, None)


def _project(value: Any, rule: Any, *, command: str = "") -> Any:
    if rule is None:
        return _plain(value)
    if isinstance(rule, _ById):
        result = {}
        for identifier, row in value.items():
            if not isinstance(identifier, str):
                raise ValueError("Receipt keys must be strings")
            result[identifier] = _project(row, rule.values)
        return result
    if isinstance(value, (tuple, list)):
        return [_project(row, rule) for row in value]

    result = {}
    saved = command == "exec" and _read(value, "ok") is True and _read(value, "out")
    for key, child in rule.items():
        if key in ("raw_text", "summary") and isinstance(saved, str) and saved.strip():
            continue
        if ((rule is _LEASE or command in ("wait", "abort"))
                and key in ("pool_instance_id", "thread_id", "turn_id") and _read(value, "state") != "UNKNOWN"):
            continue
        item = _read(value, key)
        if item is None or (item is False and key not in SEMANTIC_BOOLEANS):
            continue
        if key == "summary" and command == "exec" and item == _read(value, "raw_text"):
            continue
        if rule is _CONTRACT and not item:
            continue
        if key in ("delegations", "dirty_paths", "hotspot_advisories", "protect", "assumptions",
                   "reason", "detail", "goal", "gate") and not item:
            continue
        if key == "raw_text" and command == "consult":
            item = clip_utf8(item, CONSULT_INLINE_TEXT_BYTES)
        result[key] = _project(item, child)
    return result


def _frame(data: dict[str, Any]) -> bytes:
    return dumps_bytes_strict(data, ensure_ascii=False, separators=(",", ":")) + b"\n"


def _incomplete(data: dict[str, Any], *, body: str) -> bytes:
    committed = data.get("ok") is True and any(data.get(key) for key in _COMMIT_FIELDS)
    failure = {"ok": committed, "truncated": True, "evidence_incomplete": True}
    for key in (*_COMMIT_FIELDS, "verdict", "intent_aligned", "reviewed_sha", "instance_id", "round",
                "contract_version", "base_ref", "base_sha", "preflight_event_id", "code", "exit_code", "phase",
                "lease_id", "run_id", "slice_id", "branch", "state", "generation", "delegation_id",
                "parent_instance_id", "child_instance_id", "session_id", "partial_output_bytes", "idle_for_sec",
                "out", "partial_out", "reason", "request_id", "omitted_fields"):
        if key in data and len(_frame({**failure, key: data[key]})) <= MCP_OUTPUT_LIMIT_BYTES:
            failure[key] = data[key]
    if body:
        failure["hint"] = "Use --out to save the complete exec output."
        failure["raw_preview"] = clip_utf8(body, MCP_PREVIEW_BYTES)
        if len(_frame(failure)) > MCP_OUTPUT_LIMIT_BYTES:
            del failure["raw_preview"]
        if len(_frame(failure)) > MCP_OUTPUT_LIMIT_BYTES:
            del failure["hint"]
    return _frame(failure)


def _collection_groups(data: dict[str, Any]):
    """Group repeated paths under one omission marker, retaining candidate identities and counts."""
    for path in ("local_verify.matched_repo_paths", "join_verify.matched_repo_paths",
                 "gate_result.matched_repo_paths", "failure_attribution.probe_failure.verify.matched_repo_paths",
                 "violations", "conflict_markers", "whitespace_warnings"):
        *parents, key = path.split(".")
        owner = data
        for parent in parents:
            owner = owner.get(parent)
            if not isinstance(owner, dict):
                break
        if isinstance(owner, dict) and isinstance(owner.get(key), list) and owner[key]:
            yield path, key, [owner]
    attribution = data.get("child_attribution")
    if isinstance(attribution, dict) and isinstance(rows := attribution.get("candidates"), list):
        owners = [row for row in rows if isinstance(row, dict) and isinstance(row.get("matched_paths"), list)]
        if owners:
            yield "child_attribution.candidates[*].matched_paths", "matched_paths", owners


def _reserve_controls(data: dict[str, Any]) -> bytes:
    """Remove the largest remaining collection first, only while the frame is oversized."""
    frame = _frame(data)
    if len(frame) <= MCP_OUTPUT_LIMIT_BYTES:
        return frame

    def encoded_size(group):
        _, key, owners = group
        return sum(len(dumps_bytes_strict(row[key], ensure_ascii=False, separators=(",", ":")))
                   for row in owners)

    for path, key, owners in sorted(_collection_groups(data), key=encoded_size, reverse=True):
        for row in owners:
            del row[key]
        data.setdefault("omitted_fields", []).append(path)
        frame = _frame(data)
        if len(frame) <= MCP_OUTPUT_LIMIT_BYTES:
            break
    return frame


def _reduce_receipt(data: dict[str, Any], command: str) -> bytes:
    """Only an oversized projection reaches this path. Its containers are private."""
    data["truncated"] = True
    if data.get("verdict") == "ISSUES_FOUND" or data.get("intent_aligned") is False:
        data.update(ok=False, evidence_incomplete=True)

    # An unsaved exec body must remain complete or be explicitly reported as missing.
    body_key = None
    if command == "exec" and not (data.get("out") or data.get("partial_out")):
        body_key = "raw_text" if data.get("raw_text") else "summary"
    previews = {key: data[key] for key in ("error", "detail", "summary", "raw_text")
                if key != body_key and isinstance(data.get(key), str)}
    data.update(dict.fromkeys(previews, ""))
    frame = _reserve_controls(data)
    if len(frame) > MCP_OUTPUT_LIMIT_BYTES:
        body = data.get(body_key) if body_key else None
        return _incomplete(data, body=body if isinstance(body, str) else "")

    # Each UTF-8 byte can require up to six bytes in a JSON string escape.
    remaining = MCP_OUTPUT_LIMIT_BYTES - len(frame)
    for key, value in previews.items():
        preview = clip_utf8(value, MCP_PREVIEW_BYTES)
        cost = len(dumps_bytes_strict(preview, ensure_ascii=False)) - 2
        if cost > remaining:
            preview = clip_utf8(value, remaining // 6)
            cost = len(dumps_bytes_strict(preview, ensure_ascii=False)) - 2
        data[key] = preview
        remaining -= cost
    return _frame(data)


def encode_cli_receipt(payload: Mapping[str, Any] | SubmitResult, profile: OutputProfile = "cli", *,
                       command: str) -> bytes:
    """Encode one complete UTF-8 frame, counting the newline against the MCP budget."""
    if command not in RECEIPT_SPECS:
        raise ValueError(f"Unknown receipt command: {command}")
    if profile == "cli":
        return _frame(_plain(payload))
    if profile != "mcp":
        raise ValueError("Invalid output profile")
    spec = RECEIPT_SPECS[command]
    rule = spec.failure_fields if _read(payload, "ok") is False else spec.fields
    data = _project(payload, rule, command=command)
    frame = _frame(data)
    if len(frame) <= MCP_OUTPUT_LIMIT_BYTES:
        return frame
    return _reduce_receipt(data, command)
