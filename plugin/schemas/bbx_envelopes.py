"""Inter-agent dispatch and receipt validation with frozen Git context references."""

from __future__ import annotations

import subprocess
from typing import Any, Dict, List, Optional, Sequence

from bbx_schema_primitives import (
    HARD_PROTECTED_EXACT,
    HARD_PROTECTED_PREFIXES,
    HEX40_RE,
    MODULE_ID_RE,
    UUID_RE,
    SchemaError,
    normalize_rel_repo_path,
)


def validate_and_resolve_context_refs(repo_dir: str, base_sha: str, context_refs: Sequence[str]) -> List[Dict[str, str]]:
    """Resolve context_refs strictly from frozen git tree BASE_SHA:<path> (zero live worktree TOCTOU!)."""
    resolved: List[Dict[str, str]] = []
    for ref in context_refs:
        norm = normalize_rel_repo_path(ref)
        if norm in HARD_PROTECTED_EXACT or any(norm.startswith(p) for p in HARD_PROTECTED_PREFIXES):
            raise SchemaError("FORBIDDEN_CONTEXT_REF", f"context_ref cannot target protected dir: {norm}", 68)
        # Check mode in BASE_SHA tree (must be regular file 100644/100755, NOT symlink 120000!)
        ls_out = subprocess.check_output(
            ["git", "-C", repo_dir, "ls-tree", base_sha, "--", norm], text=True
        ).strip()
        if not ls_out:
            raise SchemaError("MISSING_CONTEXT_REF", f"context_ref '{norm}' does not exist in frozen base {base_sha[:10]}", 68)
        mode = ls_out.split()[0]
        if mode not in ("100644", "100755"):
            raise SchemaError("SYMLINK_CONTEXT_REF", f"context_ref '{norm}' has non-regular git mode {mode} in {base_sha[:10]}", 68)
        blob_sha = ls_out.split()[2]
        resolved.append({"path": norm, "blob_sha": blob_sha})
    return resolved


def validate_dispatch_envelope(
    payload: Any,
    *,
    repo_dir: str = "",
    expected_session_id: Optional[str] = None,
) -> Dict[str, Any]:
    if not isinstance(payload, dict):
        raise SchemaError("BAD_DISPATCH", "Dispatch payload must be a JSON object", 64)
    req_keys = {
        "schema",
        "dispatch_id",
        "task_id",
        "codex_session_id",
        "mode",
        "kind",
        "module_id",
        "base_sha",
        "expected_head_sha",
        "scope",
        "context_refs",
        "acceptance_checks",
        "findings",
    }
    optional_keys = {"objective", "intent", "verify_cmd", "disambiguation", "tradeoff_bias"}
    extra = payload.keys() - req_keys - optional_keys
    missing = req_keys - payload.keys()
    if missing or extra:
        raise SchemaError("BAD_DISPATCH_KEYS", f"Dispatch keys mismatch: missing={sorted(missing)} extra={sorted(extra)}", 64)
    if payload["schema"] != "bbx.dispatch.v1":
        raise SchemaError("BAD_DISPATCH_SCHEMA", f"Unsupported dispatch schema: {payload['schema']!r}", 64)
    if not UUID_RE.match(str(payload["dispatch_id"])):
        raise SchemaError("BAD_DISPATCH_ID", "dispatch_id must be a canonical UUID", 64)
    if not isinstance(payload["task_id"], str) or not payload["task_id"].strip():
        raise SchemaError("BAD_TASK_ID", "task_id must be a non-empty string", 64)
    if payload["mode"] not in ("agile", "strict"):
        raise SchemaError("BAD_DISPATCH_MODE", f"Invalid mode: {payload['mode']!r}", 64)
    kind = payload["kind"]
    if kind not in ("initial", "continuation", "review_delta"):
        raise SchemaError("BAD_DISPATCH_KIND", f"Invalid kind: {payload['kind']!r}", 64)
    if not MODULE_ID_RE.match(str(payload["module_id"])):
        raise SchemaError("BAD_MODULE_ID", f"Invalid module_id: {payload['module_id']!r}", 64)
    if not HEX40_RE.match(str(payload["base_sha"])) or not HEX40_RE.match(str(payload["expected_head_sha"])):
        raise SchemaError("BAD_DISPATCH_SHA", "base_sha and expected_head_sha must be 40-char hex SHAs", 64)

    csid = payload["codex_session_id"]
    if kind == "initial":
        if csid is not None:
            raise SchemaError("BAD_INITIAL_SESSION", "initial dispatch must have codex_session_id=null", 64)
    else:
        if not isinstance(csid, str) or not UUID_RE.fullmatch(csid):
            raise SchemaError("BAD_RESUME_SESSION", f"{kind} dispatch requires valid UUID codex_session_id", 64)
        if expected_session_id and csid.lower() != expected_session_id.lower():
            raise SchemaError(
                "SESSION_MISMATCH",
                f"Dispatch codex_session_id ({csid}) does not match bound clone session ({expected_session_id})",
                64,
            )

    scope = payload["scope"]
    if not isinstance(scope, dict) or set(scope.keys()) != {"allowed", "protected"}:
        raise SchemaError("BAD_DISPATCH_SCOPE", "scope must contain exact keys {'allowed', 'protected'}", 64)
    if not isinstance(scope["allowed"], list) or not scope["allowed"] or not all(isinstance(x, str) and x.strip() for x in scope["allowed"]):
        raise SchemaError("BAD_DISPATCH_SCOPE", "scope.allowed must be a non-empty string array", 64)
    if not isinstance(scope["protected"], list) or not all(isinstance(x, str) and x.strip() for x in scope["protected"]):
        raise SchemaError("BAD_DISPATCH_SCOPE", "scope.protected must be a string array", 64)

    if "objective" in payload:
        objective = payload["objective"]
        if not isinstance(objective, str) or not objective.strip():
            raise SchemaError("BAD_OBJECTIVE", "objective must be a non-empty string", 64)
    if "intent" in payload:
        intent = payload["intent"]
        if not isinstance(intent, str) or not intent.strip() or len(intent) > 500:
            raise SchemaError("BAD_INTENT", "intent must be a non-empty string of at most 500 characters", 64)
    elif "objective" not in payload:
        raise SchemaError("BAD_DISPATCH_KEYS", "Dispatch requires intent or objective", 64)
    if "verify_cmd" in payload and not isinstance(payload["verify_cmd"], str):
        raise SchemaError("BAD_VERIFY_CMD", "verify_cmd must be a string", 64)
    for key, max_chars in (("disambiguation", 500), ("tradeoff_bias", 200)):
        value = payload.get(key)
        if value is not None and (not isinstance(value, str) or len(value) > max_chars):
            raise SchemaError(
                "BAD_DISPATCH_HINT", f"{key} must be null or a string of at most {max_chars} characters", 64
            )
    if not isinstance(payload["context_refs"], list) or not all(isinstance(x, str) for x in payload["context_refs"]):
        raise SchemaError("BAD_CONTEXT_REFS", "context_refs must be an array of paths", 64)

    seen_check_ids: set[str] = set()
    if not isinstance(payload["acceptance_checks"], list):
        raise SchemaError("BAD_CHECKS", "acceptance_checks must be an array", 64)
    for chk in payload["acceptance_checks"]:
        if not isinstance(chk, dict) or set(chk.keys()) != {"id", "criterion", "expected"}:
            raise SchemaError("BAD_CHECKS", f"Invalid acceptance_check item: {chk!r}", 64)
        cid = str(chk["id"]).strip()
        if not cid or cid in seen_check_ids:
            raise SchemaError("DUPLICATE_CHECK_ID", f"Empty or duplicate acceptance_check id: {cid!r}", 64)
        seen_check_ids.add(cid)

    if not isinstance(payload["findings"], list):
        raise SchemaError("BAD_FINDINGS", "findings must be an array", 64)
    if kind == "review_delta" and not payload["findings"]:
        raise SchemaError("EMPTY_DELTA_FINDINGS", "review_delta dispatch must specify at least 1 finding", 64)
    for fd_item in payload["findings"]:
        if not isinstance(fd_item, dict) or set(fd_item.keys()) != {"id", "file", "expected", "actual"}:
            raise SchemaError("BAD_FINDINGS", f"Invalid finding item: {fd_item!r}", 64)

    if repo_dir:
        validate_and_resolve_context_refs(repo_dir, payload["base_sha"], payload["context_refs"])

    return {
        **payload,
        "intent": payload.get("intent", payload.get("objective")),
        "objective": payload.get("objective", payload.get("intent")),
    }


def validate_receipt_envelope(
    payload: Any,
    *,
    expected_dispatch: Optional[Dict[str, Any]] = None,
    pinned_tip_oid: str = "",
    actual_new_commits: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    if not isinstance(payload, dict):
        raise SchemaError("BAD_RECEIPT", "Receipt must be a JSON object", 70)
    req_keys = {
        "schema",
        "dispatch_id",
        "module_id",
        "base_sha",
        "head_sha",
        "state",
        "reason_code",
        "commits",
        "regression_tests",
        "verification",
        "risks",
    }
    optional_keys = {"diff_summary", "evidence", "assumptions"}
    missing = req_keys - payload.keys()
    extra = payload.keys() - req_keys - optional_keys
    if missing or extra:
        raise SchemaError(
            "BAD_RECEIPT_KEYS",
            f"Receipt keys mismatch: missing={sorted(missing)} extra={sorted(extra)}",
            70,
        )
    if payload["schema"] != "bbx.receipt.v1":
        raise SchemaError("BAD_RECEIPT_SCHEMA", f"Unsupported receipt schema: {payload['schema']!r}", 70)
    if payload["state"] not in ("completed", "input-required", "rejected", "failed"):
        raise SchemaError("BAD_RECEIPT_STATE", f"Invalid state: {payload['state']!r}", 70)
    if payload["reason_code"] not in (
        "NONE",
        "BLOCKED_ON_DEPENDENCY",
        "SCOPE_CONFLICT",
        "VERIFICATION_FAILED",
        "INTERNAL_ERROR",
    ):
        raise SchemaError("BAD_REASON_CODE", f"Invalid reason_code: {payload['reason_code']!r}", 70)

    diff_summary = payload.get("diff_summary", "")
    evidence = payload.get("evidence", "")
    assumptions = payload.get("assumptions", [])
    if not isinstance(diff_summary, str) or len(diff_summary) > 800:
        raise SchemaError("BAD_DIFF_SUMMARY", "diff_summary must be a string of at most 800 characters", 70)
    if not isinstance(evidence, str) or len(evidence) > 600:
        raise SchemaError("BAD_EVIDENCE", "evidence must be a string of at most 600 characters", 70)
    if "Traceback (most recent call last):" in evidence:
        raise SchemaError("BAD_EVIDENCE", "evidence must omit raw Python tracebacks", 70)
    if not isinstance(assumptions, list) or not all(isinstance(x, str) and len(x) <= 300 for x in assumptions):
        raise SchemaError("BAD_ASSUMPTIONS", "assumptions must be a list of strings of at most 300 characters each", 70)

    ver = payload["verification"]
    if not isinstance(ver, dict) or set(ver.keys()) != {"executed", "command", "exit_code", "checks"}:
        raise SchemaError("BAD_RECEIPT_VERIFICATION", "Invalid verification block in receipt", 70)
    if not isinstance(ver["executed"], bool) or not isinstance(ver["exit_code"], int) or not isinstance(ver["checks"], list):
        raise SchemaError("BAD_RECEIPT_VERIFICATION", "Invalid types in receipt.verification", 70)

    if not isinstance(payload["commits"], list) or not isinstance(payload["regression_tests"], list) or not isinstance(payload["risks"], list):
        raise SchemaError("BAD_RECEIPT_ARRAYS", "commits, regression_tests, and risks must be arrays", 70)

    for rt in payload["regression_tests"]:
        if not isinstance(rt, dict) or set(rt.keys()) != {"test_file", "caught_failure"}:
            raise SchemaError("BAD_REGRESSION_ENTRY", f"Invalid regression_tests entry: {rt!r}", 70)
        norm_tf = normalize_rel_repo_path(str(rt["test_file"]))
        if norm_tf.startswith(".task-tmp/") or not str(rt["caught_failure"]).strip():
            raise SchemaError("BAD_REGRESSION_ENTRY", f"Regression test must be outside .task-tmp and describe caught failure: {rt!r}", 70)

    if expected_dispatch is not None:
        for k in ("dispatch_id", "module_id", "base_sha"):
            if str(payload[k]) != str(expected_dispatch[k]):
                raise SchemaError(
                    "RECEIPT_BINDING_MISMATCH",
                    f"Receipt {k}={payload[k]!r} != expected {expected_dispatch[k]!r}",
                    71,
                )
        if payload["state"] == "completed":
            req_ids = [str(c["id"]) for c in expected_dispatch.get("acceptance_checks") or []]
            got_ids = [str(c.get("id")) for c in ver["checks"] if isinstance(c, dict)]
            if sorted(got_ids) != sorted(req_ids) or len(got_ids) != len(set(got_ids)):
                raise SchemaError(
                    "ACCEPTANCE_ID_MISMATCH",
                    f"Receipt check IDs {got_ids} do not match required unique IDs {req_ids}",
                    72,
                )
            if not all(bool(c.get("passed")) for c in ver["checks"]):
                raise SchemaError("ACCEPTANCE_CHECK_FAILED", "Completed receipt contains failed acceptance check", 72)

    if payload["state"] == "completed":
        if not HEX40_RE.match(str(payload["head_sha"])):
            raise SchemaError("BAD_HEAD_SHA", f"Completed receipt requires 40-char head_sha, got {payload['head_sha']!r}", 71)
        if pinned_tip_oid and payload["head_sha"] != pinned_tip_oid:
            raise SchemaError(
                "HEAD_OID_MISMATCH",
                f"Receipt head_sha ({payload['head_sha']}) != quarantined imported tip OID ({pinned_tip_oid})",
                71,
            )
        if actual_new_commits is not None:
            rec_shas = [str(c.get("sha")) for c in payload["commits"] if isinstance(c, dict)]
            if rec_shas != list(actual_new_commits):
                raise SchemaError(
                    "COMMIT_SEQUENCE_MISMATCH",
                    f"Receipt commits {rec_shas} != actual single-parent chain from expected_head_sha {list(actual_new_commits)}",
                    71,
                )

    return {**payload, "diff_summary": diff_summary, "evidence": evidence, "assumptions": assumptions}
