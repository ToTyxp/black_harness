#!/usr/bin/env python3
"""Project-scoped Codex context and additive tool checks for the active BBX release."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import sys

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

_ENTRY = Path(__file__).resolve()
_CURRENT = _ENTRY.parents[3] / "current"
_ROOT_STARTS = frozenset({"startup", "resume", "compact", "clear", "fork"})


def _deny(reason: str) -> dict:
    return {"hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "permissionDecision": "deny",
        "permissionDecisionReason": reason,
    }}


def _main_checkout(repo: Path, cwd: Path) -> bool:
    """A project hook can also be loaded from a linked, nested or isolated checkout."""
    if not cwd.is_relative_to(repo):
        return False
    for directory in (cwd, *cwd.parents):
        marker = directory / ".git"
        if os.path.lexists(marker):
            return directory == repo and marker.is_dir() and not marker.is_symlink()
    return False


def _child_session(payload: dict, config: Path) -> bool:
    from contracts.primitives.runtime_env import resolve_codex_home

    markers = ("agent_id", "agent_type", "parent_session_id", "parent_thread_id")
    if payload.get("source") == "subagent" or any(payload.get(k) for k in markers):
        return True
    return resolve_codex_home().is_relative_to(config)


def _handle(event: str, repo: Path, payload: dict) -> dict:
    from assembly.codex_project import ENTRY, PROMPT, is_enabled
    from assembly.container import build_runtime, record_hook_verdict
    from contracts.ports.guard_contract import HostToolRequest

    if not isinstance(payload, dict) or payload.get("hook_event_name") != event:
        raise ValueError("Unexpected Codex hook event")
    session = payload.get("session_id")
    if not isinstance(session, str) or not session.strip():
        raise ValueError("Missing Codex session")
    cwd = Path(payload["cwd"])
    if not cwd.is_absolute() or not repo.is_absolute():
        raise ValueError("Invalid Codex project path")
    cwd, repo = cwd.resolve(strict=True), repo.resolve(strict=True)
    if not _main_checkout(repo, cwd):
        return {}
    if (_CURRENT / ENTRY).resolve(strict=True) != _ENTRY or not is_enabled(repo, _CURRENT):
        raise ValueError("Codex hook registration is missing or stale")

    runtime = build_runtime()
    child = _child_session(payload, runtime.config_dir)
    if event == "SessionStart":
        if child or payload.get("source") not in _ROOT_STARTS:
            return {}
        text = (_ENTRY.parents[2] / PROMPT).read_text(encoding="utf-8")
        if not text.strip():
            raise ValueError("Missing Codex coordinator rules")
        return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}}

    name, operands = payload["tool_name"], payload["tool_input"]
    if not isinstance(name, str) or not name.strip():
        raise ValueError("Invalid Codex tool name")
    if not isinstance(operands, dict):
        if name in {"Bash", "apply_patch"} or name.startswith(("mcp__", "bbx_")):
            return _deny("BBX requires a structured tool payload.")
        return {}
    req = HostToolRequest(name, operands, cwd=str(cwd), workspace=str(repo), conversation_id=session)
    verdict = runtime.guard.inspect_codex_tool(req, subagent=child, branch_binding=runtime.occ)
    if verdict.action == "abstain":
        return {}
    reason = record_hook_verdict(
        runtime.ledger, req, verdict, provider="codex", fallback="BBX could not verify this tool.",
    )
    if verdict.action in {"ask", "force_ask"}:
        from assembly.confirmation import confirm_operation

        detail = operands["command"] if name == "Bash" else name
        if confirm_operation(f"{repo}\n{reason}\n{detail}") is True:
            return {}
        return _deny(f"BBX did not receive confirmation. {reason}")
    return _deny(reason)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, required=True)
    parser.add_argument("--event", required=True, choices=("SessionStart", "PreToolUse"))
    args = parser.parse_args()
    try:
        from contracts.primitives.json_strict import dumps_strict, load_strict

        output = dumps_strict(_handle(args.event, args.repo, load_strict(sys.stdin.buffer)))
    except Exception:
        # Loading the codec can itself fail when snapshot policies are corrupt.
        if args.event == "PreToolUse":
            output = (
                '{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"deny",'
                '"permissionDecisionReason":"BBX could not verify the project hook. '
                'Check the active release and project registration."}}'
            )
        else:
            output = ('{"systemMessage":"BBX could not verify the project hook. '
                      'Check the active release and project registration."}')
    print(output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
