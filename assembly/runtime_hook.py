#!/usr/bin/env python3
"""Split-event Fail-Closed host hook for bbx-runtime (PreToolUse | PostToolUse | Stop)."""

from __future__ import annotations

import argparse
from contextlib import ExitStack
from dataclasses import replace
from hashlib import sha256
import os
from pathlib import Path
import re
import stat
import sys
from typing import Any, Literal, Mapping, Sequence

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from assembly.egress import emit_hook_json
from contracts.primitives.json_strict import load_json_strict, loads_strict
from vocab import BbxError

_BOOT_ERROR: str | None = None
try:
    from assembly.container import (
        AGY_SESSION_ID_RE, RuntimeContainer, build_runtime, find_agy_session, merge_receipt_key,
        record_hook_verdict, record_merge_session, safe_append_event, safe_append_events,
    )
    from boxes.fact_ledger import iter_agy_events
    from contracts.cli.cli_contract import (
        MCP_OUTPUT_LIMIT_BYTES, bind_mcp_workspace, mcp_tool_name, normalize_host_mcp_tool,
    )
    from contracts.ports.guard_contract import HostToolRequest
    from contracts.ports.ledger_contract import FactEventInput
except Exception as exc:
    _BOOT_ERROR = f"runtime import failed ({type(exc).__name__})"

HookEvent = Literal["PreToolUse", "PostToolUse", "Stop"]

_COMMAND_OUTPUT_MARKER_RE = re.compile(r"(?:^|\r?\n)Command output:\r?\n", re.MULTILINE)
_EXIT_CODE_RE = re.compile(r"(?:^|\r?\n)Command exited with code (-?\d+)\.", re.MULTILINE)
_PLAN_SLASH_RE = re.compile(r"(?:^|\s)/(?:grill-me|plan|bbx-plan-max)\b")
_NON_PLAN_ARTIFACTS = frozenset({"walkthrough.md", "task.md"})
_AGY_TRANSCRIPT_NAMES = frozenset({"transcript.jsonl", "transcript_full.jsonl"})


def unwrap_host_command_output(raw: str) -> tuple[str, int | None]:
    """Strip Antigravity's run_command wrapper header to expose the raw stdout JSON."""
    if not isinstance(raw, str) or not raw:
        return "", None
    exit_match = _EXIT_CODE_RE.search(raw)
    parsed_code = int(exit_match.group(1)) if exit_match else None
    marker = _COMMAND_OUTPUT_MARKER_RE.search(raw)
    body = raw[marker.end() :] if marker else raw
    return body.strip(), parsed_code


def decode_bbx_result_json(raw: str) -> tuple[dict[str, Any] | None, int | None]:
    body, exit_code = unwrap_host_command_output(raw)
    if not body:
        return None, exit_code
    # Only the final line can be a receipt after progress records.
    candidates = (body, body.rsplit("\n", 1)[-1]) if "\n" in body else (body,)
    for candidate in candidates:
        try:
            obj = loads_strict(candidate)
        except ValueError:
            continue
        if isinstance(obj, dict):
            return obj, exit_code
    return None, exit_code


def _opt_str(payload: Mapping[str, Any], key: str) -> str:
    value = payload.get(key)
    if value is None:
        return ""
    if type(value) is not str:
        raise ValueError(f"Field {key!r} must be a string when provided")
    return value


def _extract_workspace(payload: Mapping[str, Any], *, strict: bool = False) -> str:
    for list_key in ("workspacePaths", "workspaces"):
        workspaces = payload.get(list_key)
        if workspaces is not None:
            if not isinstance(workspaces, list) or any(type(item) is not str for item in workspaces):
                if strict:
                    raise ValueError(f"Field {list_key!r} must be a list of strings")
                continue
            if workspaces:
                return workspaces[0]
    if strict:
        return _opt_str(payload, "workspace")
    ws = payload.get("workspace")
    return ws if type(ws) is str else ""


def _canon_path_if_exists(raw: str) -> str:
    if not raw:
        return ""
    try:
        return os.path.realpath(raw) if os.path.exists(raw) else raw
    except OSError:
        return raw


def _infer_artifact_dir(payload: Mapping[str, Any], conv_id: str, transcript_path: str) -> str:
    explicit = payload.get("artifactDirectoryPath")
    if type(explicit) is str and explicit.strip():
        return explicit.strip()
    if transcript_path:
        t_obj = Path(transcript_path)
        if len(t_obj.parts) >= 4 and t_obj.parts[-3:-1] == (".system_generated", "logs"):
            return str(t_obj.parents[2])
    if AGY_SESSION_ID_RE.fullmatch(conv_id):
        if candidate := find_agy_session(conv_id):
            return str(candidate)
    return ""


def _has_plan_artifact(artifact_dir: str) -> bool:
    if not artifact_dir or os.path.islink(artifact_dir) or not os.path.isdir(artifact_dir):
        return False
    try:
        with os.scandir(artifact_dir) as entries:
            for entry in entries:
                lower = entry.name.lower()
                if lower.endswith(".md") and lower not in _NON_PLAN_ARTIFACTS and entry.is_file(follow_symlinks=False):
                    return True
    except OSError:
        return False
    return False


def _extract_agy_subagent(payload: Mapping[str, Any], conversation_id: str) -> bool:
    root = payload.get("rootConversationId")
    if root is None:
        return False
    if type(root) is not str or not root.strip():
        raise ValueError("Field 'rootConversationId' must be a nonblank string")
    if not conversation_id.strip():
        raise ValueError("Field 'rootConversationId' requires a nonblank 'conversationId'")
    return root != conversation_id


def _build_host_request(payload: Mapping[str, Any]) -> HostToolRequest:
    tool_call = payload.get("toolCall")
    if not isinstance(tool_call, Mapping):
        raise ValueError("Missing toolCall object")
    raw_name = tool_call.get("name")
    if type(raw_name) is not str or not raw_name.strip():
        raise ValueError("Missing or non-string toolCall.name")
    tool_name = raw_name.strip()
    raw_args = tool_call.get("args")
    if raw_args is None:
        args_map: Mapping[str, Any] = {}
    elif isinstance(raw_args, Mapping):
        if any(type(k) is not str for k in raw_args.keys()):
            raise ValueError("Malformed toolCall.args keys")
        args_map = raw_args
    else:
        raise ValueError("Malformed toolCall.args")
    ws = _extract_workspace(payload, strict=True)
    cwd = _opt_str(payload, "cwd") or ws
    if normalized := normalize_host_mcp_tool(tool_name, args_map):
        subcommand, arguments = normalized
        bound = bind_mcp_workspace(subcommand, arguments, ws or cwd)
        if bound is not arguments:
            tool_name, args_map = mcp_tool_name(subcommand), bound
    transcript_path = _opt_str(payload, "transcriptPath")
    last_user_input = _opt_str(payload, "lastUserInput")
    conversation_id = _opt_str(payload, "conversationId")
    return HostToolRequest(
        tool_name=tool_name,
        args=args_map,
        cwd=cwd,
        workspace=ws,
        transcript_path=transcript_path,
        last_user_input=last_user_input,
        conversation_id=conversation_id,
        subagent=_extract_agy_subagent(payload, conversation_id),
    )


def handle_pre_tool_use(raw_stdin: str, rt: RuntimeContainer) -> dict[str, Any]:
    try:
        if not raw_stdin or not raw_stdin.strip():
            raise ValueError("Empty PreToolUse stdin")
        payload = load_json_strict(raw_stdin, phase="hook")
        if not isinstance(payload, dict):
            raise ValueError("PreToolUse stdin must be a JSON object")
        req = _build_host_request(payload)
    except Exception as exc:
        safe_append_event(
            rt.ledger,
            FactEventInput(
                component="runtime_hook",
                action="pre_tool_deny",
                exit_code=1,
                is_anomaly=True,
                anomaly_type="HOOK_FAIL_CLOSED",
                raw_diag=f"PreToolUse fail-closed: {exc}",
            ),
        )
        return {"decision": "deny", "reason": f"HOOK_FAIL_CLOSED: {exc}"}

    verdict = rt.guard.evaluate_host_tool(req, branch_binding=rt.branch_binding)
    if verdict.action in ("deny", "ask", "force_ask"):
        reason = record_hook_verdict(
            rt.ledger, replace(req, workspace=_canon_path_if_exists(req.workspace)), verdict,
            provider="agy", fallback="Denied by BBX Slot-2 security guard." if verdict.action == "deny" else "",
        )
        return {"decision": verdict.action, "reason": reason}
    return {"decision": "allow"}


def _post_tool_target(
    payload: Mapping[str, Any], ws: str, rt: RuntimeContainer,
) -> tuple[str, str, str, str] | None:
    tool_call = payload.get("toolCall")
    if not isinstance(tool_call, Mapping) or not isinstance(name := tool_call.get("name"), str):
        return None
    args = tool_call.get("args") if isinstance(tool_call.get("args"), Mapping) else {}
    branch = verified_sha = ""
    if name == "run_command":
        command = next((val for key, val in args.items()
                        if key.lower() in {"commandline", "command_line", "command"} and isinstance(val, str)), "")
        if not command:
            return None
        classified = rt.guard.classify_bbx_command(command, str(payload.get("cwd") or ws or "."))
        if classified is None:
            return None
        subcommand, repo = classified.subcommand, classified.repo_path
        if subcommand == "merge-main" and len(classified.positionals) >= 3:
            branch, verified_sha = classified.positionals[1:3]
    else:
        try:
            normalized = normalize_host_mcp_tool(name, args)
            if normalized is None:
                return None
            subcommand, arguments = normalized
            arguments = bind_mcp_workspace(subcommand, arguments, ws or _opt_str(payload, "cwd"))
        except ValueError:
            return None
        repo = arguments["repo"] if isinstance(arguments.get("repo"), str) else ""
        branch = arguments["branch"] if isinstance(arguments.get("branch"), str) else ""
        verified_sha = arguments["verified_sha"] if isinstance(arguments.get("verified_sha"), str) else ""
    return subcommand, repo, branch, verified_sha


def _overflow_receipt(raw: str, artifact_dir: str, conv_id: str) -> tuple[dict[str, Any] | None, int | None]:
    if not artifact_dir or not AGY_SESSION_ID_RE.fullmatch(conv_id):
        return None, None
    root = Path(artifact_dir)
    if not root.is_absolute() or root.name != conv_id or find_agy_session(artifact_dir) != root:
        return None, None
    prefix = re.escape(str(root / ".system_generated" / "steps"))
    matches = re.findall(r"""(?:^|[\s'"`(])""" + prefix + r"""/([0-9]+)/output\.txt(?=\.?(?:$|[\s'"`),]))""", raw)
    if len(matches) != 1:
        return None, None
    try:
        with ExitStack() as stack:
            directory = None
            for part in (root, ".system_generated", "steps", matches[0]):
                directory = os.open(part, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW, dir_fd=directory)
                stack.callback(os.close, directory)
            fd = os.open("output.txt", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_size > MCP_OUTPUT_LIMIT_BYTES:
                    return None, None
                data = stream.read(MCP_OUTPUT_LIMIT_BYTES + 1)
        if len(data) == info.st_size:
            return decode_bbx_result_json(data.decode("utf-8"))
    except (OSError, ValueError):
        return None, None
    return None, None


def public_receipt_exit_code(receipt: Mapping[str, Any], process_exit: int | None) -> int:
    """Preserve nonzero exits and require explicit success with complete evidence."""
    if process_exit:
        return process_exit
    reported = receipt.get("exit_code")
    if type(reported) is int and reported:
        return reported
    return 0 if receipt.get("ok") is True and receipt.get("evidence_incomplete") is not True else 1


def _post_tool_result(payload: Mapping[str, Any], artifact_dir: str, conv_id: str) -> tuple[dict[str, Any], int, bool]:
    failed = bool(payload.get("error"))
    raw_output = next((payload[key] for key in ("toolResult", "output", "result")
                       if payload.get(key) not in (None, "")), None)
    has_output = raw_output is not None
    if isinstance(raw_output, Mapping):
        failed |= bool(raw_output.get("isError") or raw_output.get("error"))
        raw_output = raw_output.get("output") or raw_output.get("content")
    if isinstance(raw_output, list):
        raw_output = "\n".join(item["text"] for item in raw_output
                               if isinstance(item, Mapping) and item.get("type") == "text"
                               and isinstance(item.get("text"), str))

    decoded, wrapper_exit = decode_bbx_result_json(raw_output)
    if decoded is None and isinstance(raw_output, str):
        decoded, file_exit = _overflow_receipt(raw_output, artifact_dir, conv_id)
        wrapper_exit = wrapper_exit or file_exit
    if decoded is None:
        return {}, wrapper_exit or int(failed or has_output), has_output
    exit_code = public_receipt_exit_code(decoded, wrapper_exit)
    return decoded, exit_code or int(failed), has_output


def _record_session_pointer(rt: RuntimeContainer, event: FactEventInput) -> None:
    repo_digest = sha256(event.repo.encode("utf-8", "surrogateescape")).hexdigest()[:12]
    key = f"sess_ptr_{event.conversation_id}_{repo_digest}"
    safe_append_event(rt.ledger, replace(event, idempotency_key=key, preflight_event_id=None, merge_telemetry=None))


def _post_receipt(rt: RuntimeContainer, payload: Mapping[str, Any], subcommand: str,
                  repo: str, branch: str, verified_sha: str,
                  artifact_dir: str, conv_id: str) -> tuple[bool, int, str, bool]:
    decoded, failed_exit, has_output = _post_tool_result(payload, artifact_dir, conv_id)
    ok = has_output and failed_exit == 0
    receipt_id = ""
    if not has_output and not failed_exit and subcommand == "merge-main" and repo:
        candidate = merge_receipt_key(repo, branch, verified_sha)
        if candidate and rt.ledger.has_preflight_event(candidate):
            receipt_id = candidate
            ok = True

    preflight_id = decoded.get("preflight_event_id")
    preflight_id = preflight_id if isinstance(preflight_id, str) else receipt_id
    # A complete explicit failure already identifies the CLI's error event.
    if not ok and preflight_id and (
        decoded.get("truncated") or decoded.get("evidence_incomplete") or decoded.get("ok") is not False
    ):
        preflight_id = f"post_error_{preflight_id}"
    reuse = bool(receipt_id) or bool(preflight_id and rt.ledger.has_preflight_event(preflight_id))
    return ok, failed_exit, preflight_id, reuse


def _hook_payload(raw_stdin: str) -> dict[str, Any] | None:
    if not raw_stdin or not raw_stdin.strip():
        return None
    try:
        payload = load_json_strict(raw_stdin, phase="hook")
    except BbxError:
        return None
    return payload if isinstance(payload, dict) else None


def handle_post_tool_use(raw_stdin: str, rt: RuntimeContainer) -> None:
    payload = _hook_payload(raw_stdin)
    if payload is None:
        return
    ws = _extract_workspace(payload)
    target = _post_tool_target(payload, ws, rt)
    if target is None:
        return
    subcommand, repo, branch, verified_sha = target
    if subcommand in {"status", "help"}:
        return

    canon_ws = _canon_path_if_exists(ws)
    canon_repo = _canon_path_if_exists(repo or ws)
    conv_id = str(payload.get("conversationId") or "").strip()
    transcript_path = str(payload.get("transcriptPath") or "").strip()
    artifact_dir = _infer_artifact_dir(payload, conv_id, transcript_path)
    ok, failed_exit, preflight_id, reuse = _post_receipt(
        rt, payload, subcommand, canon_repo if repo else "", branch, verified_sha, artifact_dir, conv_id,
    )
    merge_tel = None
    if ok and subcommand == "merge-main":
        merge_tel = {"subcommand": subcommand, "verified_sha": verified_sha}
    error_key = preflight_id.startswith("post_error_")
    event = FactEventInput(
        component="runtime_hook",
        action="post_tool_bbx",
        exit_code=0 if ok else (failed_exit or 1),
        is_anomaly=not ok,
        anomaly_type="NONE" if ok else "TOOL_EXEC_ERROR",
        workspace=canon_ws,
        repo=canon_repo,
        conversation_id=conv_id,
        transcript_path=transcript_path,
        raw_diag=artifact_dir if ok else f"bbx {subcommand} failed",
        idempotency_key=preflight_id if error_key else None,
        preflight_event_id=None if error_key else preflight_id or None,
        merge_telemetry=merge_tel,
    )

    valid_session = AGY_SESSION_ID_RE.fullmatch(conv_id) is not None
    if subcommand == "merge-main" and ok and verified_sha and valid_session:
        record_merge_session(rt.ledger, event, verified_sha)
    if reuse:
        if ok and canon_repo and transcript_path and valid_session:
            _record_session_pointer(rt, event)
        return
    safe_append_event(rt.ledger, event)


def handle_stop(raw_stdin: str, rt: RuntimeContainer) -> None:
    payload = _hook_payload(raw_stdin)
    if payload is None:
        return
    conv_id = _opt_str(payload, "conversationId").strip()
    if not AGY_SESSION_ID_RE.fullmatch(conv_id):
        return
    transcript_path = _opt_str(payload, "transcriptPath").strip()
    if not transcript_path:
        return
    ws = _extract_workspace(payload) or str(payload.get("cwd") or "").strip()
    canon_ws = _canon_path_if_exists(ws)
    # Planner usage is independent of plan artifacts and session pointer deduplication.
    if Path(transcript_path).name in _AGY_TRANSCRIPT_NAMES:
        def warn_meter(detail: str) -> None:
            safe_append_event(rt.ledger, FactEventInput(
                component="runtime_hook", action="stop_check", provider="agy",
                exit_code=1, is_anomaly=True, anomaly_type="TOOL_EXEC_ERROR",
                workspace=canon_ws, repo=canon_ws, conversation_id=conv_id,
                transcript_path=transcript_path, raw_diag=f"agy_meter {detail}",
            ))

        try:
            corrupt = []
            events = list(iter_agy_events(
                transcript_path, session_id=conv_id, workspace=canon_ws,
                on_corrupt=corrupt.append,
            ))
            if events and not safe_append_events(rt.ledger, events):
                warn_meter("batch append failed")
            if corrupt:
                warn_meter(f"corrupt_records={sum(corrupt)}")
        except Exception as exc:
            warn_meter(f"failed: {type(exc).__name__}")
    if not canon_ws:
        return
    last_input = str(payload.get("lastUserInput") or "")
    artifact_dir = _infer_artifact_dir(payload, conv_id, transcript_path)
    if not (_PLAN_SLASH_RE.search(last_input) or _has_plan_artifact(artifact_dir)):
        return
    sess_key = f"plan_sess_{conv_id}"
    safe_append_event(
        rt.ledger,
        FactEventInput(
            component="runtime_hook",
            action="stop_check",
            exit_code=0,
            is_anomaly=False,
            anomaly_type="NONE",
            workspace=canon_ws,
            repo=canon_ws,
            conversation_id=conv_id,
            transcript_path=transcript_path,
            raw_diag=artifact_dir,
            idempotency_key=sess_key,
        ),
    )


class _HookParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise ValueError(message)


def _deny(reason: str) -> int:
    emit_hook_json({"decision": "deny", "reason": f"HOOK_FAIL_CLOSED: {reason}"}, ensure_ascii=True)
    return 0


def main(argv: Sequence[str] | None = None, *, stdin_text: str | None = None, container: RuntimeContainer | None = None) -> int:
    parser = _HookParser(description=__doc__, add_help=False, allow_abbrev=False)
    parser.add_argument("--event", required=True, choices=("PreToolUse", "PostToolUse", "Stop"))
    try:
        args = parser.parse_args(argv)
    except ValueError as exc:
        return _deny(str(exc))

    if _BOOT_ERROR is not None:
        return _deny(_BOOT_ERROR)
    event: HookEvent = args.event
    try:
        rt = container or build_runtime()
        raw = sys.stdin.read() if stdin_text is None else stdin_text
        if event == "PostToolUse":
            handle_post_tool_use(raw, rt)
            return 0
        if event == "Stop":
            handle_stop(raw, rt)
            return 0
        decision = handle_pre_tool_use(raw, rt)
    except Exception as exc:
        if event == "Stop":
            return 0
        if event == "PostToolUse":
            raise
        return _deny(f"{event} failed ({type(exc).__name__})")
    emit_hook_json(decision, ensure_ascii=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
