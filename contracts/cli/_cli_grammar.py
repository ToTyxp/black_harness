"""Declarative BBX commands and their argparse grammar."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Mapping, Optional, Sequence, Tuple

from contracts.ports.worktree_contract import BRANCH_COORDINATORS
from contracts.ports.lead_contract import LEAD_TIERS, RELAY_RESUME

from contracts.policies.model_policy import WORKER_REASONING_EFFORTS, resolve_role_turn_policy

_REVIEW = resolve_role_turn_policy("review")
_EXEC = resolve_role_turn_policy("exec")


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
    mcp_repo_default: Optional[str] = None


# Action-specific required and optional flags, shared by CLI validation and MCP schemas.
_DELEGATE_OPTIONS = {
    "open": (
        ("--deputy-id", "--allow", "--goal", "--gate"),
        ("--read-pins", "--protect", "--max-attempts", "--max-parallel", "--deadline-ts", "--max-effort"),
    ),
    "shrink": (("--allow",), ()),
    "escalate": ((), ("--reason",)),
    "takeover": (("--draft-sha",), ()),
    "abort": ((), ("--reason",)),
}

BBX_SUBCOMMANDS: Dict[str, SubcommandSpec] = {
    "branch": SubcommandSpec(
        "branch",
        options=(
            OptionSpec("--branch", required=True),
            OptionSpec("--coordinator", choices=BRANCH_COORDINATORS),
            OptionSpec("--base"),
            OptionSpec("--plan", file_operand=True),
            OptionSpec("--goal"),
            OptionSpec("--gate", required=True),
            OptionSpec("--protect"),
            OptionSpec("--agy-session"),
            OptionSpec("--frozen-model"),
            OptionSpec("--max-effort", choices=WORKER_REASONING_EFFORTS),
            OptionSpec("--max-attempts", dest="max_attempts"),
            OptionSpec("--max-parallel", dest="max_parallel"),
            OptionSpec("--deadline-ts", dest="deadline_ts"),
            OptionSpec("--reset", takes_value=False),
        ),
    ),
    "delegate": SubcommandSpec(
        "delegate",
        options=(
            OptionSpec("--action", required=True, choices=tuple(_DELEGATE_OPTIONS)),
            OptionSpec("--branch", required=True),
            OptionSpec("--deputy-id"),
            OptionSpec("--allow"),
            OptionSpec("--read-pins"),
            OptionSpec("--protect"),
            OptionSpec("--goal"),
            OptionSpec("--gate"),
            OptionSpec("--max-attempts"),
            OptionSpec("--max-parallel"),
            OptionSpec("--deadline-ts"),
            OptionSpec("--max-effort", choices=WORKER_REASONING_EFFORTS),
            OptionSpec("--draft-sha"),
            OptionSpec("--reason"),
        ),
    ),
    "lead": SubcommandSpec(
        "lead",
        options=(
            OptionSpec("--branch", required=True),
            OptionSpec("--tier", required=True, choices=LEAD_TIERS),
            OptionSpec("--conversation"),
            OptionSpec("--action", choices=tuple(RELAY_RESUME)),
        ),
    ),
    "submit": SubcommandSpec(
        "submit",
        options=(
            OptionSpec("--branch", required=True),
            OptionSpec("--request-id", required=True),
            OptionSpec("--intent"),
            OptionSpec("--slices", mutex_group="submit_mode"),
            OptionSpec("--slices-file", file_operand=True, mutex_group="submit_mode", mcp_exposed=False),
            OptionSpec("--verify-cmd"),
            OptionSpec("--allow"),
            OptionSpec("--read-pins"),
            OptionSpec("--protect"),
            OptionSpec("--context-refs"),
            OptionSpec("--plan", file_operand=True),
            OptionSpec("--prior-review", file_operand=True),
            OptionSpec("--agy-session"),
            OptionSpec("--model"),
            OptionSpec("--effort", choices=WORKER_REASONING_EFFORTS),
            OptionSpec("--max-attempts", dest="max_attempts"),
            OptionSpec("--run-id"),
        ),
    ),
    "wait": SubcommandSpec(
        "wait",
        options=(
            OptionSpec("--branch", required=True),
            OptionSpec("--lease-ids"),
            OptionSpec("--timeout-sec", dest="timeout_sec"),
        ),
    ),
    "abort": SubcommandSpec(
        "abort",
        options=(
            OptionSpec("--branch", required=True),
            OptionSpec("--lease-id", required=True),
            OptionSpec("--reason", default=""),
        ),
    ),
    "review": SubcommandSpec(
        "review",
        options=(
            OptionSpec("--branch", required=True),
            OptionSpec("--focus"),
            OptionSpec("--multi-agent", takes_value=False, mutex_group="multi_agent"),
            OptionSpec("--no-multi-agent", takes_value=False, mutex_group="multi_agent", mcp_exposed=False),
            OptionSpec("--gate"),
            OptionSpec("--plan", file_operand=True),
            OptionSpec("--prior-review", file_operand=True),
            OptionSpec("--protect"),
            OptionSpec("--out", file_operand=True),
            OptionSpec("--agy-session"),
            OptionSpec("--effort", choices=_REVIEW.allowed_efforts, default=_REVIEW.effort),
            OptionSpec("--model", default=_REVIEW.model),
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
            OptionSpec("--effort", choices=_EXEC.allowed_efforts, default=_EXEC.effort),
            OptionSpec("--model", default=_EXEC.model),
            OptionSpec("--session"),
            OptionSpec("--agy-session"),
            OptionSpec("--multi-agent", dest="multi_agent", takes_value=False),
        ),
    ),
    "consult": SubcommandSpec(
        "consult",
        mcp_repo_default=".",
        options=(
            OptionSpec("--prompt", file_operand=True, mutex_group="prompt"),
            OptionSpec("--prompt-text", mutex_group="prompt"),
            OptionSpec("--effort", choices=_EXEC.allowed_efforts, default=_EXEC.effort),
            OptionSpec("--multi-agent", dest="multi_agent", takes_value=False),
        ),
    ),
    "merge-main": SubcommandSpec(
        "merge-main",
        positionals=(("branch", True), ("verified_sha", True)),
        options=(OptionSpec("--cleanup", takes_value=False),),
    ),
    "merge-branch": SubcommandSpec(
        "merge-branch",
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
            OptionSpec("--branch"),
            OptionSpec("--history", takes_value=False),
        ),
    ),
    "run": SubcommandSpec(
        "run",
        positionals=(("run_id", True), ("slice_id", True)),
        options=(
            OptionSpec("--model"),
            OptionSpec("--effort", choices=WORKER_REASONING_EFFORTS),
            OptionSpec("--auto-stage", takes_value=False),
            OptionSpec("--continue", dest="continue_turn", takes_value=False),
            OptionSpec("--note", default=""),
            OptionSpec("--findings"),
            OptionSpec("--expect-round"),
            OptionSpec("--max-attempts", dest="max_attempts"),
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
        options=(OptionSpec("--handoff", takes_value=False),),
    ),
    "gc": SubcommandSpec("gc", options=(OptionSpec("--apply", takes_value=False),)),
}


def is_bbx_help_argv(argv: Sequence[str]) -> bool:
    """Recognize top-level help or help for a known BBX subcommand."""
    return (
        len(argv) == 2 and argv[1] in ("-h", "--help")
        or len(argv) == 3 and argv[1] in BBX_SUBCOMMANDS and argv[2] in ("-h", "--help")
    )


def _positional_specs(spec: SubcommandSpec) -> Tuple[Tuple[str, bool], ...]:
    return (("repo", True), *spec.positionals) if spec.repo else spec.positionals


def build_bbx_parser(
    parser_cls: Any, handlers: Mapping[str, Callable[..., Any]], *, description: str, resolve_repo: bool = True
) -> Any:
    """Build the BBX parser. Defer path resolution when using decode_bbx_namespace."""
    parser = parser_cls(description=description, allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    for name, spec in BBX_SUBCOMMANDS.items():
        child = commands.add_parser(name, allow_abbrev=False)
        child.set_defaults(handler=handlers[name])
        for pos_name, required in _positional_specs(spec):
            kwargs: Dict[str, Any] = {} if required else {"nargs": "?"}
            if pos_name == "repo" and resolve_repo:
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
            elif opt.mutex_group == "multi_agent":
                kwargs.update(dest=opt.mutex_group, action="store_const", const=opt.flag == "--multi-agent")
            else:
                kwargs["action"] = "store_true"
            target.add_argument(opt.flag, **kwargs)
    return parser
