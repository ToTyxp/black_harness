"""Shared grammar and argument validation for the headless BBX CLI and MCP tools."""

from __future__ import annotations

from argparse import ArgumentParser
from dataclasses import dataclass
import json
from pathlib import Path
from typing import Any, Callable, Dict, Mapping, Optional, Sequence, Tuple

from .runner_contract import VALID_REASONING_EFFORTS

CLI_CONTRACT_VERSION = "10.3"


@dataclass(frozen=True)
class OptionSpec:
    flag: str
    dest: Optional[str] = None
    takes_value: bool = True
    required: bool = False
    default: Any = None
    file_operand: bool = False
    mutex_group: Optional[str] = None
    choices: Tuple[str, ...] = ()
    mcp_exposed: bool = True


@dataclass(frozen=True)
class SubcommandSpec:
    name: str
    repo: bool = True
    positionals: Tuple[Tuple[str, bool], ...] = ()
    options: Tuple[OptionSpec, ...] = ()


BBX_SUBCOMMANDS: Dict[str, SubcommandSpec] = {
    "branch": SubcommandSpec(
        "branch",
        options=(
            OptionSpec("--branch", required=True),
            OptionSpec("--plan", file_operand=True),
            OptionSpec("--goal"),
            OptionSpec("--gate", required=True),
            OptionSpec("--protect"),
            OptionSpec("--agy-session"),
            OptionSpec("--reset", takes_value=False),
        ),
    ),
    "work": SubcommandSpec(
        "work",
        options=(
            OptionSpec("--branch", required=True),
            OptionSpec("--intent"),
            OptionSpec("--slices", mutex_group="work_mode"),
            OptionSpec("--slices-file", file_operand=True, mutex_group="work_mode", mcp_exposed=False),
            OptionSpec("--goal", mcp_exposed=False),
            OptionSpec("--verify-cmd"),
            OptionSpec("--allow"),
            OptionSpec("--protect"),
            OptionSpec("--context-refs"),
            OptionSpec("--plan", file_operand=True),
            OptionSpec("--prior-review", file_operand=True),
            OptionSpec("--race", choices=("1", "2", "3")),
            OptionSpec("--agy-session"),
            OptionSpec("--model"),
            OptionSpec("--effort"),
            OptionSpec("--max-attempts", dest="max_attempts", mcp_exposed=False),
            OptionSpec("--head-start-sec", dest="head_start_sec", mcp_exposed=False),
            OptionSpec("--run-id", mcp_exposed=False),
        ),
    ),
    "review": SubcommandSpec(
        "review",
        options=(
            OptionSpec("--branch", required=True),
            OptionSpec("--focus"),
            OptionSpec("--multi-agent", takes_value=False),
            OptionSpec("--gate"),
            OptionSpec("--plan", file_operand=True),
            OptionSpec("--prior-review", file_operand=True),
            OptionSpec("--protect"),
            OptionSpec("--out", file_operand=True),
            OptionSpec("--agy-session"),
            OptionSpec("--effort"),
            OptionSpec("--model"),
        ),
    ),
    "exec": SubcommandSpec(
        "exec",
        options=(
            OptionSpec("--prompt", file_operand=True, mutex_group="prompt"),
            OptionSpec("--prompt-text", mutex_group="prompt"),
            OptionSpec("--instructions", file_operand=True),
            OptionSpec("--schema", file_operand=True),
            OptionSpec("--out", file_operand=True),
            OptionSpec("--sandbox", default="readonly", choices=("readonly", "cow")),
            OptionSpec("--effort"),
            OptionSpec("--model"),
            OptionSpec("--session"),
            OptionSpec("--agy-session"),
            OptionSpec("--multi-agent", dest="multi_agent", takes_value=False),
        ),
    ),
    "merge-main": SubcommandSpec(
        "merge-main",
        positionals=(("branch", True), ("verified_sha", True)),
        options=(OptionSpec("--cleanup", takes_value=False),),
    ),
    "status": SubcommandSpec(
        "status",
        repo=False,
        positionals=(("repo", False), ("run_id", False), ("slice_id", False)),
        options=(
            OptionSpec("--pool", takes_value=False),
            OptionSpec("--probe", takes_value=False),
            OptionSpec("--stats", takes_value=False),
        ),
    ),
    "run": SubcommandSpec(
        "run",
        positionals=(("run_id", True), ("slice_id", True)),
        options=(
            OptionSpec("--model"),
            OptionSpec("--effort"),
            OptionSpec("--auto-stage", takes_value=False),
            OptionSpec("--continue", dest="continue_turn", takes_value=False),
            OptionSpec("--note", default=""),
            OptionSpec("--findings"),
            OptionSpec("--expect-round"),
            OptionSpec("--max-attempts", dest="max_attempts"),
            OptionSpec("--race", choices=("1", "2", "3")),
            OptionSpec("--fresh-session", dest="fresh_session", takes_value=False),
            OptionSpec("--rebase-target", dest="rebase_target", takes_value=False),
        ),
    ),
    "reverify": SubcommandSpec(
        "reverify",
        positionals=(("run_id", True), ("slice_id", True)),
        options=(
            OptionSpec("--auto-stage", takes_value=False),
            OptionSpec("--expect-round"),
            OptionSpec("--note", default=""),
        ),
    ),
    "update-spec": SubcommandSpec(
        "update-spec",
        positionals=(("run_id", True), ("slice_id", True)),
        options=(OptionSpec("--patch", required=True),),
    ),
    "recast": SubcommandSpec(
        "recast",
        positionals=(("run_id", True), ("slice_id", True)),
        options=(OptionSpec("--reason", default=""),),
    ),
    "land-batch": SubcommandSpec(
        "land-batch",
        positionals=(("run_id", True),),
        options=(
            OptionSpec("--cleanup", takes_value=False),
            OptionSpec("--handoff", dest="handoff", takes_value=False),
        ),
    ),
    "gc": SubcommandSpec("gc", options=(OptionSpec("--apply", takes_value=False),)),
}

BBX_FILE_OPTIONS = frozenset(
    opt.flag for spec in BBX_SUBCOMMANDS.values() for opt in spec.options if opt.file_operand
)

MCP_SERVER_KEY = "bbx"
MCP_PLUGIN_SERVER_NAMES = frozenset({"bbx", "bbx-runtime_bbx"})
MCP_TOOL_PREFIX = "bbx_"
MCP_CORE_SUBCOMMANDS = ("branch", "work", "review", "exec", "merge-main", "status")
MCP_RECOVERY_SUBCOMMANDS = ("run", "land-batch", "update-spec", "reverify")
MCP_EXPOSED_SUBCOMMANDS = MCP_CORE_SUBCOMMANDS + MCP_RECOVERY_SUBCOMMANDS

_STRING_LIST_OPTIONS = ("--allow", "--protect", "--context-refs")
_JSON_ARRAY_ITEMS = {
    "--slices": dict,
    "--findings": dict,
    **dict.fromkeys(_STRING_LIST_OPTIONS, str),
}
_JSON_OPTIONS = (*_JSON_ARRAY_ITEMS, "--patch")
_SCOPE_KEYS = ("allowed", "protected")
_MCP_VERIFY_CMD_DESCRIPTION = (
    "Runs in a clean git-free temporary checkout with no .git directory, no .git/info/exclude, "
    "and no untracked .env. Use focused offline unit tests, contract tests, or syntax checks. "
    "Avoid repo/Git gates such as make check-fast or repo_gates.py."
)
_MCP_INTEGER_OPTIONS = frozenset({"--race", "--expect-round", "--max-attempts"})
_MCP_TOOL_DESCRIPTIONS = {
    "branch": "Initialize or update a delivery branch worktree and its deterministic branch contract snapshot (coordinator only).",
    "work": "Run one task or a batch of parallel slices in isolated worktrees, inheriting the branch contract snapshot.",
    "review": "Run an isolated CoW convergence review on a clean delivery branch using the branch contract snapshot.",
    "exec": "Run a model turn with a prompt in a read-only or copy-on-write sandbox.",
    "merge-main": "Merge a verified delivery branch into main.",
    "status": "Inspect a repository, run, slice, or worker pool.",
    "run": "Run or continue a slice.",
    "land-batch": "Land verified slices on the batch delivery branch.",
    "update-spec": "Apply a patch to a slice specification.",
    "reverify": "Verify a slice again.",
}
_DELIVERY_BRANCH_DESCRIPTION = "Delivery branch name (feat/<slug>)."
_CONTEXT_REFS_DESCRIPTION = (
    "Repository-relative file paths only (e.g. 'contracts/cli_contract.py'). Never pass host brain/ or absolute paths."
)
_INHERITED_SESSION_DESCRIPTION = "Omit by default (inherited from the branch snapshot or inferred from plan)."
_MCP_OPTION_DESCRIPTIONS = {
    "branch": {
        "--branch": _DELIVERY_BRANCH_DESCRIPTION,
        "--plan": "Absolute host file path to the primary-source plan markdown outside worktrees "
                  "(auto-infers agy_session when under ~/.gemini/antigravity/brain/<cid>/).",
        "--goal": "Omit by default when plan is set. Short branch objective and acceptance criteria for unplanned routine tasks.",
        "--gate": "Deterministic branch verification gate command executed inside CoW review sandboxes (e.g. 'make check').",
        "--protect": "Protected repository-relative globs locked for the branch lifecycle.",
        "--agy-session": "Omit by default when plan points inside ~/.gemini/antigravity/brain/<cid>/ (inferred automatically). "
                         "Pass coordinator AGY conversation ID only when plan is omitted.",
        "--reset": "Omit by default (false). Set true only to force-rotate a fresh branch instance_id and clear prior review history.",
    },
    "work": {
        "--branch": _DELIVERY_BRANCH_DESCRIPTION,
        "--intent": "Omit by default when the branch snapshot already has plan or goal (or on single-slice repairs). "
                    "Pass <=300 chars only to note a multi-wave step boundary, or as the task objective on standalone unplanned calls. "
                    "Never restate plan prose, file lists, or lint rules.",
        "--protect": "Omit when initialized via bbx_branch (unioned automatically with the locked branch snapshot protect globs).",
        "--context-refs": _CONTEXT_REFS_DESCRIPTION,
        "--plan": "Omit when initialized via bbx_branch (inherited automatically from the branch snapshot).",
        "--prior-review": "Omit by default (the latest blocking ISSUES_FOUND review report from the branch snapshot is "
                          "attached automatically on repair runs).",
        "--agy-session": _INHERITED_SESSION_DESCRIPTION,
    },
    "review": {
        "--branch": _DELIVERY_BRANCH_DESCRIPTION,
        "--focus": "Omit by default. Pass <=300 chars only for handoff thin-wiring notes or unspoken watchpoints "
                   "(required only on standalone calls without a branch snapshot or plan). Never restate plan prose, file lists, or lint rules.",
        "--multi-agent": "Omit by default (false). Set true only for large multi-module or multi-suite branch diffs.",
        "--gate": "Omit when initialized via bbx_branch (inherited from the branch snapshot). Deterministic branch verification gate command.",
        "--plan": "Omit when initialized via bbx_branch (inherited from the branch snapshot).",
        "--prior-review": "Omit by default (latest review report from the branch snapshot is attached automatically on re-review).",
        "--protect": "Omit when initialized via bbx_branch (inherited from the branch snapshot).",
        "--out": "Omit by default (runtime writes an immutable archive report in scratch/ or temp outside worktrees and records "
                 "it in the branch snapshot; pass an explicit path outside child_wt only to export an extra copy).",
        "--agy-session": _INHERITED_SESSION_DESCRIPTION,
    },
    "exec": {
        "--prompt": "Absolute host file path outside branch and slice worktrees.",
        "--prompt-text": "Exploration question or ad-hoc CoW diagnostic prompt. Use bbx_review for branch convergence reviews.",
        "--instructions": "Trusted absolute host file path outside branch and slice worktrees.",
        "--schema": "Trusted absolute host JSON Schema path outside branch and slice worktrees.",
        "--out": "Absolute host output path; parent directories are created automatically.",
        "--agy-session": "Coordinator AGY conversation ID granting zero-copy read-only access to ~/.gemini/antigravity/brain/<cid>/.",
        "--multi-agent": "Omit by default (false). Set true only for broad multi-module exploration.",
    },
}

_NEGATIVE_NUMBER_MATCHER = ArgumentParser(add_help=False)._negative_number_matcher


def is_bbx_help_argv(argv: Sequence[str]) -> bool:
    """Recognize top-level help or help for a known BBX subcommand."""
    return (
        len(argv) == 2 and argv[1] in ("-h", "--help")
        or len(argv) == 3 and argv[1] in BBX_SUBCOMMANDS and argv[2] in ("-h", "--help")
    )


def _positional_specs(spec: SubcommandSpec) -> Tuple[Tuple[str, bool], ...]:
    return (("repo", True), *spec.positionals) if spec.repo else spec.positionals


def build_bbx_parser(parser_cls: Any, handlers: Mapping[str, Callable[..., Any]], *, description: str) -> Any:
    """Build an ArgumentParser for bbx directly from BBX_SUBCOMMANDS."""
    parser = parser_cls(description=description, allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    for name, spec in BBX_SUBCOMMANDS.items():
        child = commands.add_parser(name, allow_abbrev=False)
        child.set_defaults(handler=handlers[name])
        for pos_name, required in _positional_specs(spec):
            kwargs: Dict[str, Any] = {} if required else {"nargs": "?"}
            if pos_name == "repo":
                kwargs["type"] = lambda value: Path(value).expanduser().resolve()
            child.add_argument(pos_name, **kwargs)
        groups: Dict[str, Any] = {}
        for opt in spec.options:
            target = child
            if opt.mutex_group:
                if opt.mutex_group not in groups:
                    groups[opt.mutex_group] = child.add_mutually_exclusive_group(required=opt.mutex_group == "prompt")
                target = groups[opt.mutex_group]
            kwargs: Dict[str, Any] = {}
            if opt.dest:
                kwargs["dest"] = opt.dest
            if opt.takes_value:
                if opt.required:
                    kwargs["required"] = True
                if opt.default is not None:
                    kwargs["default"] = opt.default
                if opt.choices:
                    kwargs["choices"] = opt.choices
            else:
                kwargs["action"] = "store_true"
            target.add_argument(opt.flag, **kwargs)
    return parser


def parse_string_list_option(flag: str, raw: Any) -> list[str]:
    """Parse a list, a JSON array, or comma-separated text for a string-list option."""
    if isinstance(raw, str):
        if raw.lstrip().startswith("["):
            try:
                raw = json.loads(raw)
            except (ValueError, RecursionError) as exc:
                raise ValueError(f"{flag} requires a valid JSON array") from exc
        else:
            raw = [part.strip() for part in raw.split(",")]
    if not isinstance(raw, list) or any(not isinstance(item, str) or not item.strip() for item in raw):
        raise ValueError(f"{flag} requires a list of nonempty strings")
    return list(raw)


def parse_bbx_subcommand_args(
    subcommand: str,
    args: Sequence[str],
    *,
    allow_unknown: bool = False,
    extra_value_options: Sequence[str] = (),
    option_aliases: Optional[Mapping[str, str]] = None,
) -> Tuple[Optional[Dict[str, str]], list[str]]:
    """Parse argv after <subcommand> using BBX_SUBCOMMANDS without executing business logic."""
    spec = BBX_SUBCOMMANDS.get(subcommand)
    if spec is None:
        return None, []
    value_opts = {opt.flag for opt in spec.options if opt.takes_value} | set(extra_value_options)
    choices = {opt.flag: opt.choices for opt in spec.options if opt.choices}
    bool_opts = {opt.flag for opt in spec.options if not opt.takes_value}
    aliases = dict(option_aliases or {})
    options: Dict[str, str] = {}
    positionals: list[str] = []
    stop_options = False
    index = 0
    while index < len(args):
        arg = args[index]
        if stop_options or not arg.startswith("-") or arg == "-":
            positionals.append(arg)
            index += 1
            continue
        if arg == "--":
            stop_options = True
            index += 1
            continue
        flag, has_eq, eq_val = arg.partition("=")
        canonical = aliases.get(flag, flag)
        if canonical in value_opts:
            if has_eq:
                value = eq_val
                index += 1
            else:
                if index + 1 >= len(args):
                    return None, []
                value = args[index + 1]
                if not allow_unknown and value.startswith("--") and " " not in value:
                    return None, []
                index += 2
            if canonical in choices and value not in choices[canonical]:
                return None, []
            options[canonical] = value
            continue
        if canonical in bool_opts:
            if has_eq:
                return None, []
            options[canonical] = ""
            index += 1
            continue
        if _NEGATIVE_NUMBER_MATCHER.match(arg):
            positionals.append(arg)
        elif not allow_unknown:
            return None, []
        index += 1
    # The CLI work handler consumes these options as JSON.
    for flag in _STRING_LIST_OPTIONS:
        if flag in options:
            try:
                options[flag] = json.dumps(parse_string_list_option(flag, options[flag]))
            except ValueError:
                return None, []
    return options, positionals


def _mutex_groups(spec: SubcommandSpec) -> Dict[str, list[str]]:
    groups: Dict[str, list[str]] = {}
    for opt in spec.options:
        if opt.mutex_group:
            groups.setdefault(opt.mutex_group, []).append(opt.flag)
    return groups


def _json_option_error(flag: str, value: Any) -> Optional[str]:
    if flag == "--patch":
        if not isinstance(value, dict):
            return "--patch requires a JSON object"
        if "scope" in value:
            scope = value["scope"]
            if not isinstance(scope, dict) or any(
                not isinstance(scope.get(key), list) or any(not isinstance(item, str) for item in scope[key])
                for key in _SCOPE_KEYS
            ):
                return "--patch scope requires both allowed and protected arrays of strings"
        return None
    item_type = _JSON_ARRAY_ITEMS[flag]
    if not isinstance(value, list) or any(not isinstance(item, item_type) for item in value):
        items = "objects" if item_type is dict else "strings"
        return f"{flag} requires a JSON array of {items}"
    return None


def validate_bbx_subcommand_options(
    subcommand: str, options: Mapping[str, Any], *, positionals: Sequence[str] = ()
) -> Optional[str]:
    """Return an error for invalid CLI options or misordered status operands."""
    spec = BBX_SUBCOMMANDS.get(subcommand)
    if spec is None:
        return f"Unknown BBX subcommand: {subcommand}"
    for opt in spec.options:
        if opt.required and opt.flag not in options:
            return f"{subcommand} requires {opt.flag}"
        if opt.choices and opt.flag in options and options[opt.flag] not in opt.choices:
            return f"{opt.flag} must be one of {', '.join(opt.choices)}"
    for group, flags in _mutex_groups(spec).items():
        supplied = sum(flag in options for flag in flags)
        if group == "prompt" and supplied != 1:
            return f"{subcommand} requires exactly one of {', '.join(flags)}"
        if supplied > 1:
            return f"{subcommand} accepts at most one of {', '.join(flags)}"

    if subcommand == "branch":
        if not any(options.get(flag, "").strip() for flag in ("--plan", "--goal")):
            return "branch requires --plan or --goal"
    elif subcommand == "work":
        if "--slices" in options or "--slices-file" in options:
            for flag in ("--race", "--allow", "--context-refs"):
                if flag in options:
                    return f"work {flag} conflicts with --slices or --slices-file"
        elif "--intent" in options and not options.get("--verify-cmd", "").strip():
            return "work --intent requires --verify-cmd"
    elif subcommand == "status":
        if len(positionals) > 3:
            return "status accepts at most repo, run_id, and slice_id"
        repo, run_id, slice_id = (*positionals, "", "", "")[:3]
        if slice_id and not run_id:
            return "status slice_id requires run_id"
        if run_id and not repo:
            return "status run_id requires repo"
    elif subcommand == "run" and options.get("--race") in ("2", "3"):
        for flag in ("--continue", "--findings", "--rebase-target"):
            if flag in options:
                return f"run --race 2 or 3 conflicts with {flag}"

    for flag in _JSON_OPTIONS:
        if flag not in options or (flag in ("--slices", "--patch") and options[flag] == "-"):
            continue
        if flag in _STRING_LIST_OPTIONS:
            try:
                parse_string_list_option(flag, options[flag])
            except ValueError as exc:
                return str(exc)
            continue
        try:
            value = json.loads(options[flag])
        except (TypeError, ValueError, RecursionError):
            return f"{flag} requires valid JSON"
        if error := _json_option_error(flag, value):
            return error
    return None


def mcp_tool_name(subcommand: str) -> str:
    """Return the MCP spelling of a CLI subcommand."""
    return MCP_TOOL_PREFIX + subcommand.replace("-", "_")


def subcommand_from_mcp_tool(tool_name: str) -> Optional[str]:
    """Resolve an unqualified BBX MCP tool name to an exposed subcommand."""
    if not tool_name.startswith(MCP_TOOL_PREFIX):
        return None
    subcommand = tool_name[len(MCP_TOOL_PREFIX):].replace("_", "-")
    return subcommand if subcommand in MCP_EXPOSED_SUBCOMMANDS else None


def _is_bbx_mcp_server(server: Any) -> bool:
    return isinstance(server, str) and (server in MCP_PLUGIN_SERVER_NAMES or server.endswith("_bbx"))


def normalize_host_mcp_tool(
    tool_name: str, args: Mapping[str, Any]
) -> Optional[Tuple[str, Mapping[str, Any]]]:
    """Resolve a lazy or eager Antigravity call to its BBX subcommand and arguments."""
    arguments = args
    if tool_name == "call_mcp_tool":
        server = args.get("ServerName", args.get("serverName"))
        name = args.get("ToolName", args.get("toolName"))
        if not _is_bbx_mcp_server(server) or not isinstance(name, str):
            return None
        subcommand = subcommand_from_mcp_tool(name)
        arguments = args.get("Arguments", args.get("arguments", {}))
    else:
        subcommand = subcommand_from_mcp_tool(tool_name)
        if subcommand is None:
            server, separator, name = tool_name.rpartition("_" + MCP_TOOL_PREFIX)
            if not separator or not _is_bbx_mcp_server(server):
                return None
            subcommand = subcommand_from_mcp_tool(MCP_TOOL_PREFIX + name)
    if subcommand is None:
        return None
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments)
        except (ValueError, RecursionError) as exc:
            raise ValueError("BBX MCP arguments must be a JSON object") from exc
    if not isinstance(arguments, Mapping):
        raise ValueError("BBX MCP arguments must be a JSON object")
    return subcommand, arguments


def _mcp_option_key(flag: str) -> str:
    return flag[2:].replace("-", "_")


def _slice_spec_properties(*, for_patch: bool = False) -> dict[str, Any]:
    verify = _MCP_VERIFY_CMD_DESCRIPTION
    if not for_patch:
        verify = "Omit to inherit top-level verify_cmd. " + verify
    return {
        "intent": {
            "type": "string",
            "description": "Omit by default when a single slice covers the task. Pass <=300 chars only to assign "
                           "this slice's specific module boundary.",
        },
        "scope": {
            "type": "object",
            "additionalProperties": False,
            "required": list(_SCOPE_KEYS) if for_patch else ["allowed"],
            "properties": {key: {"type": "array", "items": {"type": "string"}} for key in _SCOPE_KEYS},
        },
        "context_refs": {
            "type": "array", "items": {"type": "string"}, "description": _CONTEXT_REFS_DESCRIPTION,
        },
        "verify_cmd": {"type": "string", "description": verify},
        "effort": {"type": "string", "enum": list(VALID_REASONING_EFFORTS)},
    }


def _mcp_option_schema(opt: OptionSpec) -> dict[str, Any]:
    if not opt.takes_value:
        return {"type": "boolean"}
    if opt.flag == "--slices":
        return {
            "type": "array",
            "description": "Omit for single-slice runs. Parallel slices with non-overlapping allowed write scopes "
                           "(inherits branch snapshot plan/goal, blocking prior_review, protect, and top-level verify_cmd).",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["slice_id", "scope"],
                "properties": {"slice_id": {"type": "string"}, **_slice_spec_properties()},
            },
        }
    if opt.flag == "--findings":
        fields = ["code", "summary", "action"]
        return {
            "type": "array",
            "items": {
                "type": "object",
                "required": fields,
                "properties": {field: {"type": "string"} for field in fields},
            },
        }
    if opt.flag in _STRING_LIST_OPTIONS:
        return {"type": "array", "items": {"type": "string"}}
    if opt.flag == "--patch":
        return {"type": "object", "additionalProperties": False, "properties": _slice_spec_properties(for_patch=True)}
    if opt.flag == "--effort":
        return {"type": "string", "enum": list(VALID_REASONING_EFFORTS)}
    if opt.flag == "--verify-cmd":
        return {"type": "string", "description": _MCP_VERIFY_CMD_DESCRIPTION}
    schema: dict[str, Any] = {"type": "string"}
    if opt.flag in _MCP_INTEGER_OPTIONS:
        schema["type"] = ["string", "integer"]
    if opt.choices:
        schema["enum"] = list(opt.choices)
        if opt.flag in _MCP_INTEGER_OPTIONS:
            schema["enum"].extend(int(choice) for choice in opt.choices)
    if opt.default is not None:
        schema["default"] = opt.default
    if opt.file_operand:
        schema["description"] = "Absolute host file path."
    return schema


def build_mcp_tool_schemas() -> list[dict[str, Any]]:
    """Build MCP tool definitions from the exposed CLI subcommands."""
    tools = []
    for subcommand in MCP_EXPOSED_SUBCOMMANDS:
        spec = BBX_SUBCOMMANDS[subcommand]
        properties: dict[str, Any] = {}
        required = []
        for name, is_required in _positional_specs(spec):
            properties[name] = {"type": "string"}
            if name == "repo":
                properties[name]["description"] = {
                    "branch": "Absolute host main repository path.",
                    "review": "Absolute host main repository path.",
                    "exec": "Absolute host repository or registered child worktree path.",
                }.get(subcommand, "Absolute host repository path.")
            if is_required:
                required.append(name)
        for opt in spec.options:
            if not opt.mcp_exposed:
                continue
            name = _mcp_option_key(opt.flag)
            properties[name] = _mcp_option_schema(opt)
            if description := _MCP_OPTION_DESCRIPTIONS.get(subcommand, {}).get(opt.flag):
                properties[name]["description"] = description
            if opt.required:
                required.append(name)
        schema = {"type": "object", "properties": properties, "required": required, "additionalProperties": False}
        if subcommand == "branch":
            schema["allOf"] = [{"anyOf": [{"required": ["plan"]}, {"required": ["goal"]}]}]
        elif subcommand == "exec":
            schema["allOf"] = [{"oneOf": [{"required": ["prompt"]}, {"required": ["prompt_text"]}]}]
        tools.append({
            "name": mcp_tool_name(subcommand),
            "description": _MCP_TOOL_DESCRIPTIONS[subcommand],
            "inputSchema": schema,
        })
    return tools


def _require_absolute_host_path(key: str, value: Any) -> None:
    if not isinstance(value, str) or "\x00" in value or not Path(value).is_absolute():
        raise ValueError(f"{key} requires an absolute host path")


def _validate_mcp_slice(flag: str, value: dict, *, for_patch: bool = False) -> None:
    properties = _slice_spec_properties(for_patch=for_patch)
    if not for_patch:
        properties["slice_id"] = {"type": "string"}
        if not {"slice_id", "scope"} <= value.keys():
            raise ValueError(f"{flag} requires slice_id and scope")
    if unknown := value.keys() - properties.keys():
        raise ValueError(f"{flag} contains unknown fields: {', '.join(sorted(map(str, unknown)))}")
    for key, raw in value.items():
        schema = properties[key]
        if key == "scope":
            if not isinstance(raw, dict) or raw.keys() - set(_SCOPE_KEYS) or any(
                not isinstance(paths, list) or any(not isinstance(path, str) for path in paths)
                for paths in raw.values()
            ) or not set(schema["required"]) <= raw.keys():
                raise ValueError(f"{flag} has invalid scope")
        elif schema["type"] == "array":
            parse_string_list_option(f"{flag}.{key}", raw if isinstance(raw, list) else None)
        elif not isinstance(raw, str) or ("enum" in schema and raw not in schema["enum"]):
            raise ValueError(f"{flag}.{key} requires a valid string")


def _encode_mcp_option(opt: OptionSpec, value: Any) -> str:
    if opt.flag in _JSON_OPTIONS:
        if error := _json_option_error(opt.flag, value):
            raise ValueError(error)
        if opt.flag == "--slices":
            for item in value:
                _validate_mcp_slice(opt.flag, item)
        elif opt.flag == "--patch":
            _validate_mcp_slice(opt.flag, value, for_patch=True)
        try:
            return json.dumps(value, ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError, RecursionError) as exc:
            raise ValueError(f"{opt.flag} requires a JSON value") from exc
    if opt.file_operand:
        _require_absolute_host_path(opt.flag, value)
    if opt.flag == "--effort" and value not in VALID_REASONING_EFFORTS:
        raise ValueError(f"{opt.flag} requires a reasoning effort")
    if isinstance(value, str):
        return value
    if opt.flag in _MCP_INTEGER_OPTIONS and type(value) is int:
        return str(value)
    raise ValueError(f"{opt.flag} requires a string value")


def mcp_args_to_cli_argv(
    subcommand: str, arguments: Mapping[str, Any], *, stdin_threshold_bytes: int = 65536
) -> Tuple[list[str], Optional[str]]:
    """Return argv starting with the subcommand and optional text to send on stdin."""
    if subcommand not in MCP_EXPOSED_SUBCOMMANDS:
        raise ValueError(f"Unknown BBX MCP subcommand: {subcommand}")
    spec = BBX_SUBCOMMANDS[subcommand]
    positional_specs = _positional_specs(spec)
    option_specs = {_mcp_option_key(opt.flag): opt for opt in spec.options if opt.mcp_exposed}
    unknown = arguments.keys() - option_specs.keys() - {name for name, _ in positional_specs}
    if unknown:
        raise ValueError(f"Unknown {subcommand} MCP arguments: {', '.join(sorted(unknown))}")

    positionals = []
    for name, required in positional_specs:
        if name not in arguments:
            if required:
                raise ValueError(f"{subcommand} requires {name}")
            positionals.append("")
            continue
        value = arguments[name]
        if name == "repo":
            _require_absolute_host_path(name, value)
        if not isinstance(value, str) or not value:
            raise ValueError(f"{name} requires a nonempty string")
        positionals.append(value)

    options: dict[str, str] = {}
    stdin_payload = None
    for key, opt in option_specs.items():
        if key not in arguments:
            continue
        value = arguments[key]
        if not opt.takes_value:
            if not isinstance(value, bool):
                raise ValueError(f"{opt.flag} requires a boolean")
            if value:
                options[opt.flag] = ""
            continue
        if opt.flag == "--findings" and isinstance(value, list) and not value:
            continue
        encoded = _encode_mcp_option(opt, value)
        if opt.flag in ("--slices", "--prompt-text") and (
            encoded == "-" or len(encoded.encode("utf-8")) > stdin_threshold_bytes
        ):
            stdin_payload, encoded = encoded, "-"
        options[opt.flag] = encoded

    if error := validate_bbx_subcommand_options(subcommand, options, positionals=positionals):
        raise ValueError(error)
    argv = [subcommand]
    argv.extend(f"{opt.flag}={options[opt.flag]}" if opt.takes_value else opt.flag
                for opt in spec.options if opt.flag in options)
    while positionals and not positionals[-1]:
        positionals.pop()
    if positionals:
        argv.extend(("--", *positionals))
    return argv, stdin_payload


def extract_mcp_host_path_access(subcommand: str, arguments: Mapping[str, Any]) -> list[tuple[str, bool]]:
    """Return top-level host paths paired with whether the tool writes to them."""
    spec = BBX_SUBCOMMANDS.get(subcommand)
    if spec is None:
        return []
    keys = [name for name, _ in _positional_specs(spec) if name == "repo"]
    keys.extend(_mcp_option_key(opt.flag) for opt in spec.options if opt.file_operand)
    return [(value, key == "out") for key in keys if isinstance(value := arguments.get(key), str)]


def extract_mcp_verify_cmds(subcommand: str, arguments: Mapping[str, Any]) -> list[str]:
    """Return explicitly supplied verification commands and branch gates."""
    commands = []
    if subcommand == "work":
        if isinstance(cmd := arguments.get("verify_cmd"), str):
            commands.append(cmd)
        slices = arguments.get("slices")
        if isinstance(slices, list):
            for item in slices:
                if isinstance(item, Mapping):
                    for source in (item, item.get("spec")):
                        if isinstance(source, Mapping) and isinstance(cmd := source.get("verify_cmd"), str) and cmd.strip():
                            commands.append(cmd)
    elif subcommand == "update-spec":
        patch = arguments.get("patch")
        if isinstance(patch, Mapping) and isinstance(cmd := patch.get("verify_cmd"), str):
            commands.append(cmd)
    elif subcommand in {"branch", "review"} and isinstance(cmd := arguments.get("gate"), str):
        commands.append(cmd)
    return commands
