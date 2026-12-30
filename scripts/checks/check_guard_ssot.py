#!/usr/bin/env python3
"""Check guard policy, production sandbox settings and conductor confirmation lists."""

import ast
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[2]
if not __package__:
    sys.path.insert(0, str(ROOT))

from contracts.primitives.json_strict import loads_strict
from scripts.checks._common import Finding, run_repository_gate
from scripts.checks.plugin_sources import scan_sources


_POLICY_FIX = "align conductor confirmation rules with guard-policy.json host_confirmation"
_TURN = "boxes/codex_runner/turn.py"
_OWNERS = {
    "ASK_BBX": "boxes/security_guard/command_policy.py",
    "FORCE_ASK_BBX": "boxes/security_guard/command_policy.py",
    "CREDENTIAL_ROOTS": "boxes/security_guard/policy.py",
    "CODEX_SENSITIVE_PATHS": "boxes/security_guard/policy.py",
    "RELEASE_RULE_FILES": "boxes/security_guard/defaults.py",
}
_ASSIGNMENT = re.compile(r"^\s*(?:(?:export|readonly|local|const|let|var)\s+)*(\w+)\s*(?::[^=\n]+)?=(?!=)\s*(.+)")


def _finding(file, line, name):
    return Finding(
        file,
        line,
        f"{name} is defined outside boxes/security_guard",
        f"consume security_guard via contracts/assembly instead of duplicating {name} (owned by {_OWNERS[name]})",
    )


def _bound_names(target):
    if isinstance(target, ast.Name):
        yield target.id, target.lineno
    elif isinstance(target, ast.Attribute):
        yield target.attr, target.lineno
    elif isinstance(target, ast.Starred):
        yield from _bound_names(target.value)
    elif isinstance(target, (ast.Tuple, ast.List)):
        for element in target.elts:
            yield from _bound_names(element)


def _rejection_literals(tree):
    for node in ast.walk(tree):
        if not isinstance(node, ast.If):
            continue
        if not any(isinstance(stmt, ast.Raise) or (
            isinstance(stmt, ast.Return) and isinstance(stmt.value, ast.Constant) and stmt.value.value is False
        ) for stmt in node.body):
            continue
        for test in ast.walk(node.test):
            if isinstance(test, ast.Compare) and len(test.ops) == 1 and isinstance(test.ops[0], ast.Eq):
                yield test.left
                yield test.comparators[0]


def _python_findings(file, source):
    tree = ast.parse(source, filename=file)
    rejections = set(_rejection_literals(tree)) if file == _TURN else set()
    aliases = {
        (alias.asname or alias.name): alias.name
        for node in tree.body
        if isinstance(node, ast.ImportFrom)
        and (node.module or "").startswith("boxes.security_guard")
        for alias in node.names
        if alias.name in _OWNERS
    }
    for node in ast.walk(tree):
        if file.startswith(("boxes/", "assembly/")) and isinstance(node, ast.Constant) and isinstance(node.value, str):
            if "danger-full-access" in node.value or ("dangerFullAccess" in node.value and node not in rejections):
                yield Finding(file, node.lineno, f"forbidden sandbox {node.value!r}",
                              "use the frozen TurnSandboxPolicy")
        if file.startswith("boxes/security_guard/"):
            continue
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign, ast.NamedExpr)) and node.value is not None:
            targets = [node.target]
        else:
            continue
        for target in targets:
            for name, line in _bound_names(target):
                if name not in _OWNERS:
                    continue
                if not isinstance(node, ast.AugAssign) and isinstance(target, ast.Name) and (
                    isinstance(node.value, ast.Attribute) and node.value.attr == name
                    or isinstance(node.value, ast.Name) and aliases.get(node.value.id) == name
                ):
                    continue
                yield _finding(file, line, name)


def findings(file, source):
    if file.endswith(".py"):
        yield from _python_findings(file, source)
        return
    if file.startswith("boxes/security_guard/"):
        return
    for line, text in enumerate(source.splitlines(), 1):
        if (match := _ASSIGNMENT.match(text)) and match[1] in _OWNERS:
            yield _finding(file, line, match[1])


def _confirmation_lists(text):
    # A workflow bullet can name its MCP command in the heading and its level in the body.
    for line, content in enumerate(text.splitlines(), 1):
        for sentence in content.split("。"):
            levels = re.findall(r"`(ask|force_ask)`", sentence)
            if not levels:
                continue
            clauses = re.split(r"[;；]", sentence) if len(levels) > 1 else [sentence]
            for clause in clauses:
                match = re.search(r"`(ask|force_ask)`", clause)
                if not match:
                    continue
                # Prefer the local list over unrelated CLI examples earlier in a workflow bullet.
                local = clause[clause.rfind("，", 0, match.start()) + 1:]
                if re.search(r"`(?!ask`|force_ask`)[a-z]", local):
                    clause = local
                for token in re.findall(r"`([^`]+)`", clause):
                    if token in ("ask", "force_ask"):
                        continue
                    command = (token[4:].replace("_", "-") if token.startswith("bbx_")
                               else token.removeprefix("bbx "))
                    if re.fullmatch(r"[a-z][a-z0-9.-]*(?: [a-z0-9-]+)*", command):
                        yield line, match[1], command


def _confirmation_findings(file, text, policy):
    required = {
        "ask": set(policy.ask_bbx),
        "force_ask": set(policy.force_ask_bbx) | {
            f"{cmd} {flag}" for cmd, flags in policy.force_ask_bbx_flags.items() for flag in flags
        },
    }
    # The rules give examples of non-bbx commands. Push and amend have dedicated Git checks.
    examples = {
        *policy.release_scripts, *policy.host_programs, "git push", "git commit --amend",
        *(f"git {cmd}" for cmd in policy.git_force_ask_subcommands),
    }
    listed = {level: set() for level in required}
    for line, level, command in _confirmation_lists(text):
        if command in required[level]:
            listed[level].add(command)
        elif level != "force_ask" or command not in examples:
            yield Finding(file, line, f"unexpected {level} command {command!r}", _POLICY_FIX)
    for level, commands in required.items():
        if missing := commands - listed[level]:
            yield Finding(file, 1, f"missing {level} commands: {sorted(missing)}", _POLICY_FIX)


_AGENT_FLAGS = {"mainAgent", "subagent", "hidden", "excludeDefaultComponents"}
_AGENT_REQUIRED = {"name", "description", "mainAgent", "subagent", "tools"}
_AGENT_KEYS = _AGENT_REQUIRED | _AGENT_FLAGS | {"model", "mcpServers"}
_AGENT_TOOLS = {
    "read_file", "edit_file", "write_file", "run_command", "manage_task", "send_message",
    "invoke_subagent", "manage_subagents",
}


def _agent_fields(source):
    # Conductor uses one mapping entry per line and inline YAML collections only.
    lines = source.splitlines()
    if not lines or lines[0] != "---":
        raise ValueError("missing opening frontmatter delimiter")
    fields = {}
    for number, line in enumerate(lines[1:], 2):
        if line == "---":
            break
        match = re.fullmatch(r"([A-Za-z]+): +(.+)", line)
        if not match or match[1] not in _AGENT_KEYS:
            raise ValueError(f"unsupported frontmatter entry on line {number}: {line!r}")
        key, value = match[1], match[2].strip()
        if key in fields:
            raise ValueError(f"duplicate frontmatter key {key} on line {number}")
        if key in _AGENT_FLAGS and value not in ("true", "false"):
            raise ValueError(f"{key} must be a boolean on line {number}")
        fields[key] = value
    else:
        raise ValueError("missing closing frontmatter delimiter")
    if missing := _AGENT_REQUIRED - fields.keys():
        raise ValueError(f"missing agent fields {sorted(missing)}")
    return fields


def _check_agent(path):
    fields = _agent_fields(path.read_text(encoding="utf-8"))
    if fields["name"] != path.stem or not re.fullmatch(r"[a-z][a-z0-9-]*", path.stem):
        raise ValueError("agent name must match its filename")
    description = fields["description"]
    if (not re.fullmatch(r"[^\W\d_].*", description) or ": " in description
            or description.lower() in {"true", "false", "null", "yes", "no", "on", "off"}):
        raise ValueError("description must be a nonempty plain string")
    if "model" in fields and (path.stem == "bbx-relay" or fields["model"] not in {"flash", "pro", "inherit"}):
        raise ValueError(f"invalid model for {path.stem}")
    tools = fields["tools"]
    if not re.fullmatch(r"\[ *[a-z_]+(?: *, *[a-z_]+)* *\]", tools):
        raise ValueError("tools must be a nonempty inline list")
    names = [item.strip() for item in tools[1:-1].split(",")]
    if len(set(names)) != len(names) or set(names) - _AGENT_TOOLS:
        raise ValueError(f"unknown or duplicate tools in {tools}")
    # Agents either inherit runtime MCP or explicitly disable it with the sentinel.
    if "mcpServers" in fields and not re.fullmatch(
        r"\[ *\{ *name: +none *, *disabled: +true *\} *\]", fields["mcpServers"]
    ):
        raise ValueError("mcpServers must be [{name: none, disabled: true}] when specified")


def _require_keys(value, keys, label):
    if not isinstance(value, dict) or value.keys() != keys:
        raise ValueError(f"{label} must contain exactly {sorted(keys)}, got {value!r}")


def _nonempty_list(value, label):
    if not isinstance(value, list) or not value:
        raise ValueError(f"{label} must be a nonempty list")
    return value


def _require_text(value, label):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be a nonempty string")


def _check_plugin(value, name):
    keys = {"name", "displayName", "version", "description"}
    extra = {"suggestedPrompts"} if name == "bbx-conductor" else set()
    _require_keys(value, keys | extra, name)
    for key in sorted(keys):
        _require_text(value[key], key)
    if value["name"] != name or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", value["version"]):
        raise ValueError(f"expected name {name} and numeric major.minor.patch version")
    if extra:
        for prompt in _nonempty_list(value["suggestedPrompts"], "suggestedPrompts"):
            _require_text(prompt, "suggestedPrompts item")


def _check_command(command):
    _require_keys(command, {"type", "command", "timeout"}, "hook command")
    if command["type"] != "command":
        raise ValueError("hook type must be command")
    _require_text(command["command"], "command")
    if type(command["timeout"]) is not int or command["timeout"] <= 0:
        raise ValueError("hook timeout must be a positive integer")


def _check_hooks(value):
    _require_keys(value, {"bbx-runtime-lifecycle"}, "RUNTIME_HOOKS_JSON")
    events = value["bbx-runtime-lifecycle"]
    _require_keys(events, {"PreToolUse", "PostToolUse", "Stop"}, "hook events")
    for event, entries in events.items():
        for entry in _nonempty_list(entries, event):
            if event == "Stop":
                _check_command(entry)
                continue
            _require_keys(entry, {"matcher", "hooks"}, event)
            _require_text(entry["matcher"], "matcher")
            for command in _nonempty_list(entry["hooks"], "hooks"):
                _check_command(command)


def _assignment(tree, name):
    matches = [node.value for node in tree.body if isinstance(node, ast.Assign)
               for target in node.targets if isinstance(target, ast.Name) and target.id == name]
    if len(matches) != 1:
        raise ValueError(f"expected one assignment to {name}")
    return matches[0]


def _manifest_literal(node, timeout):
    # Read the candidate tree without importing or executing release code.
    if isinstance(node, ast.Name) and node.id == "HOOK_TIMEOUT_SEC":
        return timeout
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.List):
        return [_manifest_literal(item, timeout) for item in node.elts]
    if isinstance(node, ast.Dict):
        result = {}
        for key, value in zip(node.keys, node.values):
            if not isinstance(key, ast.Constant) or not isinstance(key.value, str) or key.value in result:
                raise ValueError(f"invalid or duplicate manifest key near line {value.lineno}")
            result[key.value] = _manifest_literal(value, timeout)
        return result
    raise ValueError(f"unsupported manifest expression on line {node.lineno}")


def _runtime_timeout(path):
    defaults = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    return ast.literal_eval(_assignment(defaults, "HOOK_TIMEOUT_SEC"))


def _check_runtime(path, timeout):
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    _check_plugin(_manifest_literal(_assignment(tree, "RUNTIME_PLUGIN_JSON"), timeout), "bbx-runtime")
    _check_hooks(_manifest_literal(_assignment(tree, "RUNTIME_HOOKS_JSON"), timeout))


def _check_conductor(path):
    _check_plugin(loads_strict(path.read_bytes()), "bbx-conductor")


def check_plugin_manifests(root: Path) -> list[Finding]:
    conductor = root / "boxes/conductor"
    plugin = conductor / "plugin.json"
    builder = root / "assembly/build_release.py"
    agents = conductor / "agents"
    # Policy-only source trees have no plugin assets. A repository or either bundle requires both manifests.
    if not any(path.exists() for path in (root / "repo-layout.json", plugin, builder, agents)):
        return []
    issues = []

    def report(path, exc):
        issues.append(Finding(path.relative_to(root).as_posix(), getattr(exc, "lineno", None) or 1,
                              str(exc), "repair plugin metadata against the conductor and runtime schemas"))

    def check(path, validator, *args):
        try:
            validator(path, *args)
        except (OSError, ValueError, SyntaxError, RecursionError) as exc:
            report(path, exc)

    check(plugin, _check_conductor)
    defaults = builder.with_name("_defaults.py")
    try:
        timeout = _runtime_timeout(defaults)
    except (OSError, ValueError, SyntaxError, RecursionError) as exc:
        report(defaults, exc)
    else:
        check(builder, _check_runtime, timeout)
    for path in sorted(agents.glob("*.md")):
        check(path, _check_agent)
    return issues


def scan_repository(root: Path) -> list[Finding]:
    # The contract also validates the default policy on import.
    try:
        from contracts.policies.guard_policy import load_guard_policy

        policy = load_guard_policy(root / "guard-policy.json")
    except (ValueError, TypeError) as exc:
        return [Finding("guard-policy.json", 1, str(exc), "repair guard-policy.json against the guard contract")]

    issues = []
    file = "boxes/conductor/rules/WORKFLOWS.md"
    try:
        text = (root / file).read_text(encoding="utf-8")
        issues.extend(_confirmation_findings(file, text, policy.host_confirmation))
    except (OSError, ValueError) as exc:
        issues.append(Finding(file, 1, str(exc), _POLICY_FIX))

    issues.extend(check_plugin_manifests(root))
    issues.extend(scan_sources(root, findings))
    return sorted(issues, key=lambda item: (item.file, item.line, item.invariant))


def main(argv=None):
    return run_repository_gate("guard-ssot", __doc__, scan_repository, argv)


if __name__ == "__main__":
    raise SystemExit(main())
