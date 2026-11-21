#!/usr/bin/env python3
"""Map host lifecycle tool outcomes to telemetry classifications."""

from pathlib import Path
import re
import shlex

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


SCRIPT_COMPONENTS = {
    "codex-bridge.sh": "codex_bridge",
    "worktree.sh": "worktree",
    "verify-module.sh": "verify_module",
    "assemble-candidate.sh": "assemble_candidate",
    "prepare-candidate.sh": "prepare_candidate",
    "promote-candidate.sh": "promote_candidate",
    "codex_net_gateway.py": "codex_net_gateway",
    "publish-plugin-release.sh": "publish_release",
}
BENIGN_TOOL_ERRORS = (
    "file does not exist", "target content not found", "greater than endline", "is mid-turn",
)


def _python_script(words: list[str]) -> list[str]:
    """Skip interpreter flags until a script, an inline command, or a module."""
    index = 0
    while index < len(words):
        arg = words[index]
        index += 1
        if arg == "--":
            return words[index:]
        if arg == "-":
            return []
        if not arg.startswith("-"):
            return words[index - 1:]
        if arg == "--check-hash-based-pycs":
            index += 1
            continue
        if arg.startswith("--check-hash-based-pycs="):
            continue
        for offset, option in enumerate(arg[1:], start=2):
            if option in "WX":
                if offset == len(arg):
                    index += 1
                break
            if option not in "BEIOSsuvq":
                return []
    return []


def _script_command(cmd):
    lexer = shlex.shlex(cmd.strip(), posix=True, punctuation_chars='();<>|&\n`')
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        words = list(lexer)
    except ValueError:
        return []
    if any(word and set(word) <= set(lexer.punctuation_chars) for word in words):
        return []

    while words:
        target = words[0]
        name = Path(target).name
        if re.match(r"[a-zA-Z_][a-zA-Z0-9_]*=", target):
            words = words[1:]
        elif name == "env":
            words = words[1:]
            while words:
                option = words[0]
                if option in ("-u", "--unset"):
                    words = words[2:]
                elif option in ("-i", "--ignore-environment") or option.startswith("--unset="):
                    words = words[1:]
                else:
                    break
            if words[:1] == ["--"]:
                words = words[1:]
        elif name in ("sh", "bash", "zsh"):
            words = words[1:]
            while words and re.fullmatch(r"-[eluvx]+", words[0]):
                words = words[1:]
            if words[:1] == ["--"]:
                words = words[1:]
            break
        elif re.fullmatch(r"python(?:\d+(?:\.\d+)?)?", name):
            words = _python_script(words[1:])
            break
        else:
            break
    name = Path(words[0]).name if words else ""
    return [name, *words[1:]] if name in SCRIPT_COMPONENTS else []


def classify_bridge_outcome(rc, err_str="") -> tuple[bool, str]:
    if rc == 0:
        return False, "NONE"
    if rc == 73:
        return True, "APPROVAL_GRAYZONE_ESCALATION"
    if rc == 79:
        return True, "SOL_COMPACTION_ESCALATION"
    if rc == 75 or "CODEX_UPSTREAM_TIMEOUT" in (err_str or ""):
        return True, "CODEX_UPSTREAM_TIMEOUT"
    return True, "GATE_NONZERO_EXIT"


def post_tool_exit(response, payload_exit):
    return response.get("exitCode", payload_exit) if isinstance(response, dict) else payload_exit


def post_tool_diagnostic(response):
    values = (response.get(key) for key in ("stderr", "error", "output", "message")) if isinstance(
        response, dict
    ) else (response,)
    return next((text[:4096] for value in values if isinstance(value, str) and (text := value.strip())), "")


def classify_post_tool(tool_name: str, args: dict, err_str: str, reported_exit=None) -> tuple[str, str, int, bool, str]:
    err_str = err_str or ""
    if type(reported_exit) is int:
        rc = reported_exit
    else:
        match = re.search(r"exit (?:status |code )?(\d+)", err_str, re.I)
        rc = int(match.group(1)) if match else 0
        if not rc and err_str:
            rc = 1

    comp = "other"
    act = _map_tool_to_enum_action(tool_name)
    if tool_name == "invoke_subagent" and args.get("TypeName") == "bbx-squad-lead":
        act = "squad_lead_run"

    if tool_name == "run_command":
        argv = _script_command(str(args.get("CommandLine") or ""))
        if argv:
            comp = SCRIPT_COMPONENTS[argv[0]]
            subcommand = argv[1] if len(argv) > 1 else ""
            if comp == "codex_bridge":
                if subcommand in ("run-worker", "resume-worker") and argv[2:3] in (["sol"], ["astra"]):
                    act = f"{argv[2]}_worker_run"
                elif subcommand in ("run-reviewer", "resume-reviewer"):
                    act = "reviewer_run"
                elif subcommand == "run-plan-audit":
                    act = "plan_audit_run"
                elif subcommand == "probe":
                    act = "pool_probe"
            elif comp == "worktree":
                act = {
                    "child-create": "child_create", "stage-agile": "stage_agile", "land-batch": "land_batch",
                    "child-merge": "child_merge", "salvage-steps": "salvage_steps",
                    "recast": "recast_worktree", "land-agile": "agile_land",
                }.get(subcommand, act)

    if rc == 0 and tool_name in DIRECT_EDIT_TOOLS:
        path_arg = str(args.get("Path") or args.get("TargetFile") or "")
        if path_arg.endswith("recast-notes.md"):
            comp, act = "worktree", "recast_notes_written"

    if comp == "codex_bridge":
        anomaly, kind = classify_bridge_outcome(rc, err_str)
    elif rc == 0 or (comp == "other" and any(text in err_str.lower() for text in BENIGN_TOOL_ERRORS)):
        anomaly, kind = False, "NONE"
    else:
        anomaly, kind = True, "TOOL_EXEC_ERROR" if comp == "other" else "GATE_NONZERO_EXIT"
    return comp, act, rc, anomaly, kind
