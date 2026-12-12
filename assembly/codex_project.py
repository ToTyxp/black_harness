"""Project hook definitions shared by the installer and the local Codex host."""

import json
from pathlib import Path
import shlex

from assembly._defaults import CODEX_GUARD_TIMEOUT_SEC, HOOK_TIMEOUT_SEC

HOOKS = ".codex/hooks.json"
ENTRY = "bbx-runtime/assembly/codex_hook.py"
PROMPT = "bbx-conductor/prompts/CODEX.md"


def project_hooks(repo: Path, current: Path) -> dict:
    def group(event, timeout):
        command = shlex.join(["python3", "-B", str(current / ENTRY), "--event", event, "--repo", str(repo)])
        return {"hooks": [{"type": "command", "command": command, "timeout": timeout}]}

    return {
        "SessionStart": {
            "matcher": "^(startup|resume|compact|clear|fork)$",
            **group("SessionStart", HOOK_TIMEOUT_SEC),
        },
        "PreToolUse": group("PreToolUse", CODEX_GUARD_TIMEOUT_SEC),
    }


def _unique_object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("Duplicate key in hooks.json")
    return obj


def installed(hooks: dict, groups: dict) -> bool:
    found = set()
    for event, rows in hooks.items():
        if not isinstance(rows, list):
            raise ValueError(f"Invalid hook list: {event}")
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("hooks"), list):
                raise ValueError(f"Invalid hook group: {event}")
            for item in row["hooks"]:
                if not isinstance(item, dict):
                    raise ValueError(f"Invalid hook entry: {event}")
                if ENTRY not in str(item.get("command", "")):
                    continue
                if row != groups.get(event) or event in found:
                    raise ValueError(f"Conflicting BBX hook: {event}")
                found.add(event)
    if found and found != groups.keys():
        raise ValueError("Incomplete BBX hook pair")
    return bool(found)


def parse_config(raw: bytes | None) -> dict:
    config = {} if raw is None else json.loads(raw, object_pairs_hook=_unique_object)
    if not isinstance(config, dict) or not isinstance(config.get("hooks", {}), dict):
        raise ValueError("Invalid hook configuration")
    return config


def is_enabled(repo: Path, current: Path) -> bool:
    """Recognize our exact local hook pair without touching Codex's trust records."""
    path = repo / HOOKS
    try:
        if path.parent.is_symlink() or path.is_symlink() or not path.is_file():
            return False
        config = parse_config(path.read_bytes())
        return installed(config.get("hooks", {}), project_hooks(repo, current))
    except (OSError, ValueError):
        return False
