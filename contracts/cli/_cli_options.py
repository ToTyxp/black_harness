"""Shared validation for raw and decoded BBX CLI options."""

from __future__ import annotations

from argparse import ArgumentParser, Namespace
import re
from typing import Any, Dict, Mapping, Optional, Sequence, Tuple

from ._cli_grammar import BBX_SUBCOMMANDS, SubcommandSpec, _DELEGATE_OPTIONS, _positional_specs
from contracts.primitives.batch_edits import parse_batch_edits, parse_context_ref
from contracts.primitives.json_strict import dumps_strict, load_json_strict
from contracts.primitives.runtime_env import expand_host_path, resolve_canonical_path
from vocab import DELEGATION_BRANCH_SEP, BbxError, is_ordinary_branch, parse_branch_ref, parse_ordinary_branch_ref

_STRING_LIST_OPTIONS = ("--allow", "--protect", "--context-refs", "--read-pins", "--lease-ids")
_JSON_ARRAY_ITEMS = {
    "--slices": dict,
    "--findings": dict,
    **dict.fromkeys(_STRING_LIST_OPTIONS, str),
}
_JSON_OPTIONS = (*_JSON_ARRAY_ITEMS, "--patch")
_SCOPE_KEYS = ("allowed", "protected")
_STDIN_JSON_OPTIONS = ("--slices", "--patch")

_NEGATIVE_NUMBER_MATCHER = ArgumentParser(add_help=False)._negative_number_matcher


def _string_list_error(flag: str, value: Any) -> Optional[str]:
    if not isinstance(value, list) or any(not isinstance(item, str) or not item.strip() for item in value):
        return f"{flag} requires a list of nonempty strings"
    if flag == "--context-refs":
        try:
            for ref in value:
                parse_context_ref(ref)
        except ValueError as exc:
            return f"{flag}: {exc}"
    return None


def parse_string_list_option(flag: str, raw: Any) -> list[str]:
    """Parse a list, a JSON array, or comma-separated text for a string-list option."""
    if isinstance(raw, str):
        if raw.lstrip().startswith("["):
            try:
                raw = load_json_strict(raw, phase="cli")
            except BbxError as exc:
                raise ValueError(f"{flag} requires a valid JSON array: {exc.code}") from exc
        else:
            raw = [part.strip() for part in raw.split(",")]
    if error := _string_list_error(flag, raw):
        raise ValueError(error)
    return list(raw)


def parse_bbx_subcommand_args(
    subcommand: str,
    args: Sequence[str],
) -> Tuple[Optional[Dict[str, str]], list[str]]:
    """Parse argv after <subcommand> using BBX_SUBCOMMANDS without executing business logic."""
    spec = BBX_SUBCOMMANDS.get(subcommand)
    if spec is None:
        return None, []
    value_opts = {opt.flag for opt in spec.options if opt.takes_value}
    choices = {opt.flag: opt.choices for opt in spec.options if opt.choices}
    bool_opts = {opt.flag for opt in spec.options if not opt.takes_value}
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
        if flag in value_opts:
            if has_eq:
                value = eq_val
                index += 1
            else:
                if index + 1 >= len(args):
                    return None, []
                value = args[index + 1]
                if value.startswith("--") and " " not in value:
                    return None, []
                index += 2
            if flag in choices and value not in choices[flag]:
                return None, []
            options[flag] = value
            continue
        if flag in bool_opts:
            if has_eq:
                return None, []
            options[flag] = ""
            index += 1
            continue
        if _NEGATIVE_NUMBER_MATCHER.match(arg):
            positionals.append(arg)
        else:
            return None, []
        index += 1
    # Keep string-list options in JSON form for callers of the token parser.
    for flag in _STRING_LIST_OPTIONS:
        if flag in options:
            try:
                options[flag] = dumps_strict(parse_string_list_option(flag, options[flag]))
            except ValueError:
                return None, []
    return options, positionals


def _mutex_groups(spec: SubcommandSpec) -> Dict[str, list[str]]:
    groups: Dict[str, list[str]] = {}
    for opt in spec.options:
        if opt.mutex_group:
            groups.setdefault(opt.mutex_group, []).append(opt.flag)
    return groups


def _slice_input_error(flag: str, value: dict) -> Optional[str]:
    if "edits" in value:
        try:
            parse_batch_edits(value["edits"])
        except ValueError as exc:
            return f"{flag}.edits: {exc}"
    if "context_refs" in value:
        if error := _string_list_error("--context-refs", value["context_refs"]):
            return f"{flag}.context_refs: {error}"
    return None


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
        return _slice_input_error(flag, value)
    item_type = _JSON_ARRAY_ITEMS[flag]
    if not isinstance(value, list) or any(not isinstance(item, item_type) for item in value):
        items = "objects" if item_type is dict else "strings"
        return f"{flag} requires a JSON array of {items}"
    if flag == "--slices":
        for idx, item in enumerate(value):
            if error := _slice_input_error(f"{flag}[{idx}]", item):
                return error
            if isinstance(item.get("spec"), dict):
                if error := _slice_input_error(f"{flag}[{idx}].spec", item["spec"]):
                    return error
    return None


def _delegate_error(options: Mapping[str, Any]) -> Optional[str]:
    action = options["--action"]
    required, optional = _DELEGATE_OPTIONS[action]
    for flag in required:
        value = options.get(flag)
        if flag != "--allow" and (not isinstance(value, str) or not value.strip()):
            return f"delegate {action} requires nonempty {flag}"
    for flag in options:
        if flag not in ("--action", "--branch", *required, *optional):
            return f"delegate {action} does not accept {flag}"
    if "--allow" in required:
        try:
            if not parse_string_list_option("--allow", options.get("--allow", [])):
                return f"delegate {action} requires nonempty --allow"
        except ValueError as exc:
            return str(exc)

    branch = options["--branch"]
    if not isinstance(branch, str) or not branch.startswith("feat/"):
        return "delegate requires --branch feat/<slug>"
    if action == "open":
        parent = branch
        deputy = options["--deputy-id"]
    else:
        parent, marker, deputy = branch.rpartition(DELEGATION_BRANCH_SEP)
        if not marker:
            return f"delegate {action} requires --branch feat/<slug>{DELEGATION_BRANCH_SEP}<id>"
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", deputy) or not is_ordinary_branch(deputy):
        return "delegate requires a valid deputy slug"
    try:
        parse_ordinary_branch_ref(parent)
        parse_branch_ref(f"{parent}{DELEGATION_BRANCH_SEP}{deputy}")
    except BbxError:
        return "Invalid delegation branch name"
    return None


def _option_rules_error(
    subcommand: str, options: Mapping[str, Any], positionals: Sequence[str]
) -> Optional[str]:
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
    elif subcommand == "delegate":
        return _delegate_error(options)
    elif subcommand == "lead":
        if ("--action" in options) != ("--conversation" in options) or not options.get("--conversation", "id").strip():
            return "lead requires --conversation and --action together for a continuation"
    elif subcommand == "submit":
        if not options.get("--request-id", "").strip():
            return "submit requires nonempty --request-id"
        if "--slices" in options or "--slices-file" in options:
            for flag in ("--allow", "--context-refs", "--read-pins"):
                if flag in options:
                    return f"submit {flag} conflicts with --slices or --slices-file"
        elif "--intent" in options and not options.get("--verify-cmd", "").strip():
            return "submit --intent requires --verify-cmd"
    elif subcommand == "abort":
        if not options.get("--lease-id", "").strip():
            return "abort requires nonempty --lease-id"
    elif subcommand == "status":
        if len(positionals) > 3:
            return "status accepts at most repo, run_id, and slice_id"
        repo, run_id, slice_id = (*positionals, "", "", "")[:3]
        if slice_id and not run_id:
            return "status slice_id requires run_id"
        if run_id and not repo:
            return "status run_id requires repo"
        if "--branch" in options:
            if not repo:
                return "status --branch requires repo"
            if run_id or "--probe" in options or "--stats" in options:
                return "status --branch conflicts with run_id, --probe, or --stats"
        if "--history" in options and not repo and "--stats" not in options:
            return "status --history requires repo or --stats"

    return None


def _decode_json_option(flag: str, raw: Any) -> Any:
    if flag in _STDIN_JSON_OPTIONS and raw == "-":
        return raw
    if flag in _STRING_LIST_OPTIONS:
        return parse_string_list_option(flag, raw)
    try:
        value = load_json_strict(raw, phase="cli")
    except BbxError as exc:
        raise ValueError(f"{flag} requires valid JSON ({exc.code})") from exc
    if error := _json_option_error(flag, value):
        raise ValueError(error)
    return value


def validate_bbx_subcommand_options(
    subcommand: str, options: Mapping[str, Any], *, positionals: Sequence[str] = ()
) -> Optional[str]:
    """Return an error for invalid CLI options or misordered status operands."""
    if error := _option_rules_error(subcommand, options, positionals):
        return error
    try:
        for flag in _JSON_OPTIONS:
            if flag in options:
                _decode_json_option(flag, options[flag])
    except ValueError as exc:
        return str(exc)
    return None


def validate_bbx_decoded_options(
    subcommand: str, options: Mapping[str, Any], *, positionals: Sequence[str] = ()
) -> Optional[str]:
    """Validate options keyed by flag with JSON and string lists already decoded."""
    if error := _option_rules_error(subcommand, options, positionals):
        return error
    for flag in _JSON_OPTIONS:
        if flag not in options:
            continue
        check = _string_list_error if flag in _STRING_LIST_OPTIONS else _json_option_error
        if error := check(flag, options[flag]):
            return error
    return None


def decode_bbx_namespace(parsed: Namespace) -> Namespace:
    """Validate an argparse result and return a copy with structured options decoded.

    Build the parser with resolve_repo=False to preserve raw status operands for
    validation. The returned repo is resolved and a stdin marker remains "-".
    Findings are validated and kept as text for the worktree port. Invalid
    options raise ValueError.
    """
    subcommand = parsed.command
    spec = BBX_SUBCOMMANDS.get(subcommand)
    if spec is None:
        raise ValueError(f"Unknown BBX subcommand: {subcommand}")
    dests = {opt.flag: opt.dest or opt.flag[2:].replace("-", "_") for opt in spec.options}
    options = {}
    for opt in spec.options:
        value = getattr(parsed, dests[opt.flag], None)
        if value is not None and (opt.takes_value or value):
            options[opt.flag] = value
    positionals = tuple(str(getattr(parsed, name, None) or "") for name, _ in _positional_specs(spec))
    if error := _option_rules_error(subcommand, options, positionals):
        raise ValueError(error)

    decoded = Namespace(**vars(parsed))
    for flag in _JSON_OPTIONS:
        if flag in options:
            value = _decode_json_option(flag, options[flag])
            if flag != "--findings":
                setattr(decoded, dests[flag], value)
    if isinstance(repo := getattr(decoded, "repo", None), str):
        if subcommand == "lead":
            # Stable releases hash the resolved operand before Darwin restores case.
            decoded.lead_repo = expand_host_path(repo).resolve()
            repo = decoded.lead_repo
        decoded.repo = resolve_canonical_path(repo)
    return decoded
