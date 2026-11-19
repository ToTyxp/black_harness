#!/usr/bin/env python3
"""Map host lifecycle tool outcomes to telemetry classifications."""

import re

SUBAGENT_READONLY_TOOLS = {
    "read_file",
    "view_file",
    "view_file_outline",
    "view_code_item",
    "list_dir",
    "find_by_name",
    "grep_search",
}
DIRECT_EDIT_TOOLS = {
    "write_file",
    "write_to_file",
    "edit_file",
    "replace_file_content",
    "multi_replace_file_content",
}


def _map_tool_to_enum_action(tool_name: str) -> str:
    if tool_name == "run_command":
        return "run_command"
    if tool_name in SUBAGENT_READONLY_TOOLS:
        return "read_tool"
    if tool_name in DIRECT_EDIT_TOOLS:
        return "edit_tool"
    if tool_name in ("invoke_subagent", "define_subagent", "manage_subagents", "send_message"):
        return "subagent_tool"
    return "other_tool"


def _map_stop_reason_to_enum_action(term_reason: str) -> str:
    low = (term_reason or "").strip().lower()
    mapping = {
        "no_tool_call": "stop_no_tool_call",
        "error": "stop_error",
        "user_canceled": "stop_user_canceled",
        "max_invocations": "stop_max_invocations",
    }
    return mapping.get(low, "stop_other")


def classify_post_tool(tool_name: str, args: dict, err_str: str) -> tuple[str, str, int, bool, str]:
    cmd = str(args.get("CommandLine") or "")
    path_arg = str(args.get("Path") or args.get("TargetFile") or "")

    comp = "other"
    act = _map_tool_to_enum_action(tool_name)
    if tool_name == "invoke_subagent" and str(args.get("TypeName") or "") == "bbx-squad-lead":
        act = "squad_lead_run"
    if tool_name == "run_command":
        for key, cname in (
            ("codex-bridge.sh", "codex_bridge"),
            ("worktree.sh", "worktree"),
            ("verify-module.sh", "verify_module"),
            ("assemble-candidate.sh", "assemble_candidate"),
            ("prepare-candidate.sh", "prepare_candidate"),
            ("promote-candidate.sh", "promote_candidate"),
        ):
            if key in cmd:
                comp = cname
                break

    if err_str:
        m_rc = re.search(r"exit (?:status |code )?(\d+)", err_str, re.I)
        rc = int(m_rc.group(1)) if m_rc else 1
        if comp == "codex_bridge" and (rc == 75 or "CODEX_UPSTREAM_TIMEOUT" in err_str):
            return comp, act, rc, True, "CODEX_UPSTREAM_TIMEOUT"
        atype = "GATE_NONZERO_EXIT" if comp != "other" else "TOOL_EXEC_ERROR"
        return comp, act, rc, True, atype

    # Exit 0 friction anomalies & non-anomaly telemetry counters (fixes be914786 R5 Sol blindspot!):
    if tool_name in DIRECT_EDIT_TOOLS and path_arg.endswith("recast-notes.md"):
        return "worktree", "recast_notes_written", 0, True, "RECAST_ROUND"
    if tool_name == "run_command" and "worktree.sh" in cmd and " recast " in f" {cmd} ":
        return "worktree", "recast_worktree", 0, True, "RECAST_ROUND"
    if tool_name == "run_command" and "worktree.sh" in cmd and " land-agile " in f" {cmd} ":
        return "worktree", "agile_land", 0, False, "NONE"
    if tool_name == "run_command" and "codex-bridge.sh" in cmd and ("run-worker sol" in cmd or "resume-worker sol" in cmd):
        return "codex_bridge", "sol_worker_run", 0, False, "NONE"
    if tool_name == "run_command" and "codex-bridge.sh" in cmd and ("run-worker astra" in cmd or "resume-worker astra" in cmd):
        return "codex_bridge", "astra_worker_run", 0, True, "ASTRA_ESCALATION"

    return comp, act, 0, False, "NONE"
