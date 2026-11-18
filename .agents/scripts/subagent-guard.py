#!/usr/bin/env python3
"""PreToolUse guard enforcing outer Worker/Reviewer Subagent write boundaries.

When a subagent session carries [SUBAGENT_LOCK role=worker ...] or
[SUBAGENT_LOCK role=reviewer ...] (in lastUserInput or its transcript),
it is strictly prohibited from calling write_file / edit_file directly,
and its run_command is restricted to the single bound codex-bridge.sh entrypoint.
"""

import json
import os
import re
import shlex
import sys

LOCK_RE = re.compile(
    r"\[SUBAGENT_LOCK\s+role=(?P<role>worker|reviewer)\s+task=(?P<task>[A-Za-z0-9_.-]+)\s+wt=(?P<wt>[^\s\]]+)\]"
)
FORBIDDEN_SHELL_CHARS = set(";&|`><\n\r")


def extract_lock(payload: dict):
    last_input = (payload.get("lastUserInput") or "").lstrip()
    if last_input.startswith("[SUBAGENT_LOCK"):
        m = LOCK_RE.search(last_input)
        if m:
            return m.groupdict()

    transcript_path = payload.get("transcriptPath") or ""
    if transcript_path and os.path.isfile(transcript_path):
        try:
            with open(transcript_path, "r", encoding="utf-8", errors="ignore") as f:
                for _ in range(15):
                    line = f.readline()
                    if not line:
                        break
                    try:
                        step = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if step.get("type") == "USER_INPUT":
                        content = (step.get("content") or "").lstrip()
                        if content.startswith("[SUBAGENT_LOCK"):
                            m = LOCK_RE.search(content)
                            if m:
                                return m.groupdict()
                        break
        except OSError:
            pass
    return None


def deny(reason: str):
    print(json.dumps({"decision": "deny", "reason": reason}))
    sys.exit(0)


def allow():
    print(json.dumps({"decision": "allow"}))
    sys.exit(0)


def main():
    raw = sys.stdin.read()
    if not raw.strip():
        allow()
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        allow()

    lock = extract_lock(payload)
    if not lock:
        # Coordinator or unlocked conversation: defer to standard permission flow
        print(json.dumps({"decision": "allow" if payload.get("toolCall", {}).get("name") in ("write_file", "edit_file") else "ask"}))
        sys.exit(0)

    tool_call = payload.get("toolCall") or {}
    tool_name = tool_call.get("name") or ""
    args = tool_call.get("args") or {}

    if tool_name in ("write_file", "edit_file"):
        deny(
            f"SUBAGENT_GUARD_DENY: Locked {lock['role']} subagent (task={lock['task']}) "
            f"is prohibited from calling {tool_name} directly."
        )

    if tool_name == "run_command":
        cmd = (args.get("CommandLine") or "").strip()
        if any(ch in cmd for ch in FORBIDDEN_SHELL_CHARS) or "$(" in cmd:
            deny("SUBAGENT_GUARD_DENY: Shell chaining, redirection, or subshells are forbidden in locked subagent.")
        try:
            tokens = shlex.split(cmd)
        except ValueError:
            deny("SUBAGENT_GUARD_DENY: Malformed command string.")

        if len(tokens) < 4:
            deny("SUBAGENT_GUARD_DENY: Locked subagent may only invoke codex-bridge.sh.")

        exe_base = os.path.basename(tokens[0])
        subcmd = tokens[1]
        expected_wt = os.path.realpath(lock["wt"])

        if exe_base != "codex-bridge.sh":
            deny(f"SUBAGENT_GUARD_DENY: Only codex-bridge.sh is permitted, got '{exe_base}'.")

        if lock["role"] == "worker":
            # Expected: <path>/codex-bridge.sh run-worker <sol|astra> <wt_dir> <prompt_file>
            if subcmd != "run-worker" or len(tokens) != 5:
                deny("SUBAGENT_GUARD_DENY: Worker must call 'codex-bridge.sh run-worker <sol|astra> <wt_dir> <prompt_file>'.")
            if tokens[2] not in ("sol", "astra"):
                deny("SUBAGENT_GUARD_DENY: Invalid worker model tier.")
            target_wt = os.path.realpath(tokens[3])
            if target_wt != expected_wt:
                deny(f"SUBAGENT_GUARD_DENY: Worker bound to '{expected_wt}', cannot target '{target_wt}'.")
            allow()

        if lock["role"] == "reviewer":
            # Expected: <path>/codex-bridge.sh run-reviewer <wt_dir> <prompt_file>
            if subcmd != "run-reviewer" or len(tokens) != 4:
                deny("SUBAGENT_GUARD_DENY: Reviewer must call 'codex-bridge.sh run-reviewer <wt_dir> <prompt_file>'.")
            target_wt = os.path.realpath(tokens[2])
            if target_wt != expected_wt:
                deny(f"SUBAGENT_GUARD_DENY: Reviewer bound to '{expected_wt}', cannot target '{target_wt}'.")
            allow()

    print(json.dumps({"decision": "allow" if payload.get("toolCall", {}).get("name") in ("write_file", "edit_file") else "ask"}))


if __name__ == "__main__":
    main()
