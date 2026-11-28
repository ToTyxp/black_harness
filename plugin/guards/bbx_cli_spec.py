"""Shared side-effect-free CLI argument specification for BBX V9.0 (`bbx.py`).

Used as the single grammar truth by:
- plugin/runtime/bbx.py (builds ArgumentParser directly from BBX_SUBCOMMANDS)
- plugin/guards/shell_guard.py (validates exact real CLI flags and positional bindings)
- scripts/bbx_capture/auditor_transcript_commands.py (parses recorded bbx.py invocations)
"""

from __future__ import annotations

from argparse import ArgumentParser
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Mapping, Optional, Sequence, Tuple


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


@dataclass(frozen=True)
class SubcommandSpec:
    name: str
    repo: bool = True
    positionals: Tuple[Tuple[str, bool], ...] = ()
    options: Tuple[OptionSpec, ...] = ()


BBX_REVIEW_MODES = ("reviewer", "plan-audit")
PATROL_ACTIONS = ("run", "list", "show", "dismiss", "publish", "handoff", "schedule")
PATROL_ISSUE_STATUSES = ("VERIFIED_DRAFT", "TRIAGED", "PUBLISHED", "CLOSED")
PATROL_SCHEDULE_FLAGS = frozenset({"--status", "--enable", "--disable"})


BBX_SUBCOMMANDS: Dict[str, SubcommandSpec] = {
    "child-create": SubcommandSpec("child-create", positionals=(("branch", True),)),
    "batch-init": SubcommandSpec(
        "batch-init",
        options=(
            OptionSpec("--branch", required=True),
            OptionSpec("--goal", required=True),
            OptionSpec("--run-id"),
            OptionSpec("--slices", mutex_group="slices"),
            OptionSpec("--slices-file", file_operand=True, mutex_group="slices"),
        ),
    ),
    "run": SubcommandSpec(
        "run",
        positionals=(("run_id", True), ("slice_id", True)),
        options=(
            OptionSpec("--backend"),
            OptionSpec("--tier", default="sol"),
            OptionSpec("--auto-stage", takes_value=False),
            OptionSpec("--continue", dest="continue_turn", takes_value=False),
            OptionSpec("--note", default=""),
            OptionSpec("--findings"),
            OptionSpec("--expect-round"),
        ),
    ),
    "update-spec": SubcommandSpec(
        "update-spec",
        positionals=(("run_id", True), ("slice_id", True)),
        options=(OptionSpec("--patch", required=True),),
    ),
    "stage": SubcommandSpec(
        "stage",
        positionals=(("run_id", True), ("slice_id", True)),
        options=(OptionSpec("--cleanup", takes_value=False),),
    ),
    "recast": SubcommandSpec(
        "recast",
        positionals=(("run_id", True), ("slice_id", True)),
        options=(OptionSpec("--reason", default=""),),
    ),
    "land-batch": SubcommandSpec(
        "land-batch",
        positionals=(("run_id", True),),
        options=(OptionSpec("--cleanup", takes_value=False),),
    ),
    "merge-main": SubcommandSpec(
        "merge-main",
        positionals=(("branch", True), ("verified_sha", True)),
        options=(OptionSpec("--cleanup", takes_value=False),),
    ),
    "review": SubcommandSpec(
        "review",
        options=(
            OptionSpec("--prompt", required=True, file_operand=True),
            OptionSpec("--out", file_operand=True),
            OptionSpec("--mode", default="reviewer", choices=BBX_REVIEW_MODES),
            OptionSpec("--effort"),
            OptionSpec("--model"),
            OptionSpec("--session"),
            OptionSpec("--backend", default="codex"),
        ),
    ),
    "atlas": SubcommandSpec(
        "atlas",
        options=(
            OptionSpec("--scope"),
            OptionSpec("--diagnose", takes_value=False),
            OptionSpec("--refresh", takes_value=False),
            OptionSpec("--json", dest="as_json", takes_value=False),
            OptionSpec("--out", file_operand=True),
        ),
    ),
    "patrol": SubcommandSpec(
        "patrol",
        positionals=(("action", True),),
        options=(
            OptionSpec("--focus"),
            OptionSpec("--effort"),
            OptionSpec("--model"),
            OptionSpec("--scheduled", takes_value=False),
            OptionSpec("--issue"),
            OptionSpec("--reason"),
            OptionSpec("--note"),
            OptionSpec("--github-repo"),
            OptionSpec("--ttl-days"),
            OptionSpec("--status", takes_value=False),
            OptionSpec("--enable", takes_value=False),
            OptionSpec("--disable", takes_value=False),
            OptionSpec("--calendar"),
            OptionSpec("--json", dest="as_json", takes_value=False),
        ),
    ),
    "autopilot": SubcommandSpec(
        "autopilot",
        options=(OptionSpec("--state", default="toggle", choices=("on", "off", "toggle", "status")),),
    ),
    "probe": SubcommandSpec(
        "probe",
        repo=False,
        options=(
            OptionSpec("--backend", default="codex"),
            OptionSpec("--stats", takes_value=False),
        ),
    ),
    "status": SubcommandSpec("status", positionals=(("run_id", False), ("slice_id", False))),
    "gc": SubcommandSpec("gc", options=(OptionSpec("--apply", takes_value=False),)),
}

BBX_FILE_OPTIONS = frozenset(
    opt.flag for spec in BBX_SUBCOMMANDS.values() for opt in spec.options if opt.file_operand
)

# Keep negative positional recognition aligned with the host's argparse version.
_NEGATIVE_NUMBER_MATCHER = ArgumentParser(add_help=False)._negative_number_matcher


def validate_patrol_options(action, options):
    """Validate the action and its explicit flags for the runtime and guards."""
    permitted = {
        "run": {"--focus", "--effort", "--model", "--scheduled"},
        "list": {"--status"},
        "show": {"--issue"},
        "dismiss": {"--issue", "--reason", "--note", "--ttl-days"},
        "publish": {"--issue", "--github-repo"},
        "handoff": {"--issue", "--note"},
        "schedule": PATROL_SCHEDULE_FLAGS | {"--calendar"},
    }
    if action not in permitted or options.keys() - permitted[action] - {"--json"}:
        raise ValueError("Invalid patrol action or options")
    required = {
        "show": ("--issue",), "dismiss": ("--issue", "--reason"),
        "publish": ("--issue", "--github-repo"), "handoff": ("--issue",),
    }
    for flag in required.get(action, ()):
        if not (options.get(flag) or "").strip():
            raise ValueError(f"Patrol {action} requires {flag}")
    if options.get("--status") and (action != "list" or options["--status"] not in PATROL_ISSUE_STATUSES):
        raise ValueError("Issue status filtering is available on patrol list")
    if action == "schedule":
        if len(PATROL_SCHEDULE_FLAGS & options.keys()) != 1:
            raise ValueError("Patrol schedule requires one of --status, --enable, or --disable")
        if ("--enable" in options) != ("--calendar" in options) or (
            "--calendar" in options and not options["--calendar"].strip()
        ):
            raise ValueError("Use --calendar with --enable")


def is_bbx_help_argv(argv: Sequence[str]) -> bool:
    """Recognize top-level help or help for a known BBX subcommand."""
    return (
        len(argv) == 2 and argv[1] in ("-h", "--help")
        or len(argv) == 3 and argv[1] in BBX_SUBCOMMANDS and argv[2] in ("-h", "--help")
    )


def build_bbx_parser(parser_cls: Any, handlers: Mapping[str, Callable[..., Any]], *, description: str) -> Any:
    """Build an ArgumentParser for bbx.py directly from BBX_SUBCOMMANDS."""
    parser = parser_cls(description=description, allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    for name, spec in BBX_SUBCOMMANDS.items():
        child = commands.add_parser(name, allow_abbrev=False)
        child.set_defaults(handler=handlers[name])
        if spec.repo:
            child.add_argument("repo", type=lambda value: Path(value).expanduser().resolve())
        for pos_name, required in spec.positionals:
            if name == "patrol" and pos_name == "action":
                child.add_argument(pos_name, choices=PATROL_ACTIONS)
                continue
            if required:
                child.add_argument(pos_name)
            else:
                child.add_argument(pos_name, nargs="?")
        groups: Dict[str, Any] = {}
        for opt in spec.options:
            target = child
            if opt.mutex_group:
                if opt.mutex_group not in groups:
                    groups[opt.mutex_group] = child.add_mutually_exclusive_group(required=True)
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
                if name == "patrol" and opt.flag == "--status":
                    # Schedule uses a flag. List also accepts --status <issue status>.
                    kwargs.update(nargs="?", const="", choices=("", *PATROL_ISSUE_STATUSES))
                else:
                    kwargs["action"] = "store_true"
            target.add_argument(opt.flag, **kwargs)
    return parser


def parse_bbx_subcommand_args(
    subcommand: str,
    args: Sequence[str],
    *,
    allow_unknown: bool = False,
    extra_value_options: Sequence[str] = (),
    option_aliases: Optional[Mapping[str, str]] = None,
) -> Tuple[Optional[Dict[str, str]], list[str]]:
    """Parse argv after <subcommand> using BBX_SUBCOMMANDS without executing business logic.

    Returns (options_dict, positionals_list), or (None, []) on invalid/ambiguous syntax.
    Boolean flags are recorded with value "" in options_dict when present.
    """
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
        if subcommand == "patrol" and canonical == "--status":
            if has_eq:
                options[canonical] = eq_val
            elif index + 1 < len(args) and args[index + 1] in ("", *PATROL_ISSUE_STATUSES):
                index += 1
                options[canonical] = args[index]
            else:
                options[canonical] = ""
            index += 1
            continue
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
    return options, positionals
