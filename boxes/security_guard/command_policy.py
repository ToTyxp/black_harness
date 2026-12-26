"""Dispatch visible shell segments and combine denials and confirmation requirements."""

from __future__ import annotations

from collections.abc import Mapping
import os

from contracts.policies.guard_policy import get_guard_policy
from contracts.ports.guard_contract import TurnSandboxPolicy
from vocab.ids import MAIN_REF

from ._file_policy import (
    BranchCommand, BranchLeadMode, _CHILD_WRITE_FLAGS, _CONTROL, _FIND_MUTATING_ACTIONS,
    _IN_PLACE, _RG_EXEC_OPTIONS, _SLICE_READONLY_PROGRAMS, _WRITE_COMMANDS, _branch_write_targets,
    _flag_present, _operand_denial, _path_denial, _redirect_denial, branch_file_denial,
)
from ._git_policy import (
    _CHILD_GIT_WRITES, _DEPUTY_GIT_DENIED, _GIT_READ, _git_cwd, _git_external_option, _is_destructive_git,
    _is_safe_feature_merge, _mutates_git_head_or_env, _scan_git_args, branch_git_denial,
)
from ._git_scan import git_invocation
from ._segment import ParsedSegment, parse_segment, program_name
from ._shell_bindings import _bound_segments
from ._turn_commands import CommandCheck, _rpc_command_denial, _rpc_git_admin_denied, _worker_denial
from .defaults import SHELL_MAX_WORKING_DIRECTORIES
from .policy import _BRANCH_GLOB_DENY, _OUTSIDE_ALLOW, BranchWriteScope, ProtectedPaths, absolute
from .shell_guard import SHELLS, _ASSIGNMENT, ShellCommand, path_candidates, split_commands, visible_execution


NESTED_SHELL_MAX_DEPTH = get_guard_policy().limits.nested_shell_max_depth
_CONFIRM = get_guard_policy().host_confirmation
ASK_BBX = _CONFIRM.ask_bbx
FORCE_ASK_BBX = _CONFIRM.force_ask_bbx
_RELEASE_SCRIPTS = _CONFIRM.release_scripts
_HOST_PROGRAMS = _CONFIRM.host_programs
_BRANCH_BUILTINS = _SLICE_READONLY_PROGRAMS | SHELLS | _WRITE_COMMANDS | {"git", "cd", ".", "eval", "source"}
_DEPUTY_GIT_DENY = "Deputies cannot merge, rewrite history or publish Git refs."


def force_ask_flag(command: str, args: Mapping | tuple[str, ...]) -> str:
    for flag in _CONFIRM.force_ask_bbx_flags.get(command, ()):
        if isinstance(args, Mapping):
            if flag.removeprefix("--").replace("-", "_") in args:
                return flag
        elif any(word.partition("=")[0] == flag for word in args):
            return flag
    return ""


def _merge_reasons(*groups: tuple[str, ...]) -> tuple[str, ...]:
    merged: list[str] = []
    for group in groups:
        for item in group:
            if item and item not in merged:
                merged.append(item)
    return tuple(merged)


def _confirmation_reason(
    parsed: ParsedSegment, paths: ProtectedPaths, worker: bool, git_cwd: str, *, head_uncertain: bool,
) -> str:
    program, shell_argv = parsed.program, parsed.shell_argv
    git_subcommand = parsed.git_subcommand
    bbx_subcommand = parsed.bbx_subcommand
    if program in _HOST_PROGRAMS or program in _RELEASE_SCRIPTS:
        return program
    if shell_argv:
        shell_program = program_name(shell_argv[0], parsed.command_cwd, paths)
        if shell_program in _RELEASE_SCRIPTS:
            return shell_program
    if git_subcommand == "push":
        return "git push"
    if not worker and program == "git" and _is_destructive_git(git_subcommand, parsed.git_args):
        if not _is_safe_feature_merge(parsed, git_cwd, head_uncertain=head_uncertain):
            return "git commit --amend" if git_subcommand == "commit" else f"git {git_subcommand}"
    if bbx_subcommand in FORCE_ASK_BBX:
        return f"bbx {bbx_subcommand}"
    if flag := force_ask_flag(bbx_subcommand, parsed.script[2:]):
        return f"bbx {bbx_subcommand} {flag}"
    return ""


def _in_place(parsed: ParsedSegment) -> bool:
    return any(arg.partition("=")[0] == "--in-place" or _IN_PLACE[parsed.program].match(arg) for arg in parsed.args)


_WRITE_TESTS = {
    **dict.fromkeys(_IN_PLACE, _in_place),
    "git": lambda p: p.git_subcommand not in _GIT_READ or _git_external_option(p.git_args),
    "find": lambda p: _flag_present(p.args, _FIND_MUTATING_ACTIONS),
    "sort": lambda p: any(arg.partition("=")[0] == "--output" or arg.startswith("-o") for arg in p.args),
}


def _writes_files(parsed: ParsedSegment) -> bool:
    test = _WRITE_TESTS.get(parsed.program)
    return test(parsed) if test else parsed.program in _WRITE_COMMANDS


def _slice_readonly(
    program: str, args: tuple[str, ...], writes: bool,
    git_subcommand: str, git_args: tuple[str, ...], safe_git_options: bool,
) -> bool:
    if program == "git":
        if not safe_git_options or _git_external_option(git_args):
            return False
        if git_subcommand == "clean":
            return not _is_destructive_git("clean", git_args) and not any(
                option in {"-f", "--force", "-i", "--interactive"}
                for option, _ in _scan_git_args("clean", git_args)
            )
        return git_subcommand in _GIT_READ
    return program in _SLICE_READONLY_PROGRAMS and not writes and not (
        program == "rg" and _flag_present(args, _RG_EXEC_OPTIONS)
    )


def _branch_denial(reason: str, scope: BranchWriteScope) -> CommandCheck:
    rule = "guard:host.branch_protect"
    if scope.role == "deputy":
        if reason == _DEPUTY_GIT_DENY:
            rule = "guard:deputy.git_denied"
        elif reason == _OUTSIDE_ALLOW:
            rule = "guard:deputy.outside_allow"
        elif reason == _BRANCH_GLOB_DENY:
            rule = "guard:deputy.protect"
    return CommandCheck(reason, rule=rule)


def _branch_read_denial(parsed: ParsedSegment, context: BranchCommand) -> str:
    program, args = parsed.program, parsed.args
    if context.writes or (
        program == "rg" and _flag_present(args, _RG_EXEC_OPTIONS)
        or program == "file" and any(
            arg.startswith("--") and len(arg) > 2 and any(
                option.startswith(arg) for option in ("--compile", "--decompress", "--uncompress", "--uncompress-noreport")
            )
            or arg.startswith("-") and not arg.startswith("--") and set(arg[1:]) & {"C", "z", "Z"}
            for arg in args
        )
        or program in {"printf", "test", "["} and "-v" in args
    ):
        return "Shell program is outside the branch policy."
    return ""


_BRANCH_COMMANDS = {
    **dict.fromkeys(_SLICE_READONLY_PROGRAMS, _branch_read_denial),
    **dict.fromkeys(_CHILD_WRITE_FLAGS, branch_file_denial),
    "git": branch_git_denial,
}


def _frozen_environment(prefix: tuple[str, ...], parsed: ParsedSegment, frozen: bool) -> bool:
    if not frozen or not parsed.program:
        return False
    assignments = prefix[1:] if prefix[0] == "env" else prefix
    return bool(assignments) and all(
        _ASSIGNMENT.match(word) and not word.startswith(("GIT_", "CDPATH=", "PATH=")) for word in assignments
    )


def _branch_segment_denial(
    parsed: ParsedSegment, boundary: str, paths: ProtectedPaths, mode: BranchLeadMode,
    scope: BranchWriteScope, writes: bool, branch_base_ref: str, frozen_gate: bool,
) -> str:
    segment = parsed.segment
    program, args = parsed.program, parsed.args
    git_subcommand = parsed.git_subcommand
    if scope.role == "deputy" and git_subcommand in _DEPUTY_GIT_DENIED:
        return _DEPUTY_GIT_DENY
    grouping = frozen_gate and segment.separator in {"(", ")"}
    if not segment.literal or not grouping and segment.separator not in _CONTROL:
        return "Branch locks require inspectable shell commands."
    prefix = segment.words[:len(segment.words) - len(parsed.words)]
    if prefix and not _frozen_environment(prefix, parsed, frozen_gate):
        return "Branch locks require inspectable shell commands."
    # Frozen runners extend the program set only. Known file and Git programs keep their checks.
    if frozen_gate and program and not parsed.bbx and not writes and (
        program not in _BRANCH_BUILTINS or parsed.nested_shell and len(args) == 2
    ):
        return ""
    if parsed.words and parsed.words[0] != program:
        return "Branch locks require inspectable shell commands."
    if mode == "repo_readonly" and segment.redirects:
        return "The repository is read-only for the branch lock."
    if handler := _BRANCH_COMMANDS.get(program):
        return handler(parsed, BranchCommand(boundary, paths, mode, scope, branch_base_ref, writes))
    if program and not (mode == "child_wt" and program == "cd"):
        return "Shell program is outside the branch policy."
    return ""


def _cd_locations(
    parsed: ParsedSegment, cwd: str, paths: ProtectedPaths, boundary: str, worker: bool, readonly: bool,
    child_wt: bool, result: CommandCheck, path_rule: str,
) -> tuple[CommandCheck, tuple[str, ...]]:
    segment, args, command_cwd = parsed.segment, parsed.args, parsed.command_cwd
    here = (cwd,)
    operands = args[1:] if args[:1] == ("--",) else args
    if not segment.literal or len(operands) > 1 or (operands and operands[0].startswith("-")):
        if boundary or readonly or paths.turn:
            return CommandCheck("Working directory cannot be determined."), here
        slice_destinations = tuple(
            candidate for operand in operands if not operand.startswith("-")
            for candidate in path_candidates(operand, command_cwd, paths.home)
            if paths.touches_slice_worktree(candidate, patterns=True)
        )
        return result, here + slice_destinations
    cwd = absolute(operands[0] if operands else "~", command_cwd, paths.home)
    if reason := _path_denial(cwd, paths, boundary, worker, require_contained=child_wt):
        return CommandCheck(reason, rule=path_rule), here
    return result, (cwd if worker else os.path.normpath(cwd),)


def _check_segment(
    segment: ShellCommand,
    cwd: str,
    paths: ProtectedPaths,
    boundary: str,
    worker: bool,
    readonly: bool,
    depth: int,
    *,
    assignment_export: bool = False,
    chained: bool = False,
    branch_scope: BranchWriteScope = BranchWriteScope(),
    frozen_gate: bool = False,
    branch_lead_mode: BranchLeadMode = "",
    branch_base_ref: str = MAIN_REF,
    head_uncertain: bool = False,
) -> tuple[CommandCheck, tuple[str, ...]]:
    here = (cwd,)
    rpc_policy = paths.turn
    path_rule = "guard:rpc.outside_turn_sandbox" if rpc_policy else "guard:host.protected_path"
    words, directories = visible_execution(segment)
    command_cwd = cwd
    child_wt = branch_lead_mode == "child_wt"
    for directory in directories:
        command_cwd = absolute(os.path.expandvars(directory), command_cwd, paths.home)
        if reason := _path_denial(command_cwd, paths, boundary, worker, require_contained=child_wt):
            return CommandCheck(reason, rule=path_rule), here
    parsed = parse_segment(segment, words, command_cwd, paths)
    program, args = parsed.program, parsed.args
    if rpc_policy and (denial := _rpc_command_denial(parsed, rpc_policy)):
        return denial, here
    if any(token.heredoc for token in segment.tokens) and (
        not segment.heredoc_quoted or program not in {"cat", "tee", "grep", "rg", "wc", "head", "tail", "sort", "uniq"}
        or segment.separator == "|"
    ):
        return CommandCheck("Cannot verify an expanding, incomplete or executable here-document."), here
    if parsed.bbx and (paths.require_direct_bbx or parsed.bbx_subcommand == "consult"):
        return CommandCheck(
            "Run BBX directly from the installed runtime as a separate command.", rule="guard:host.bbx_role_denied",
        ), here
    bbx_subcommand = parsed.bbx_subcommand
    ask_reasons = (f"bbx {bbx_subcommand}",) if bbx_subcommand in ASK_BBX else ()
    try:
        git_cwd, safe_git_options = _git_cwd(parsed.git_options, command_cwd, paths, boundary, worker, readonly)
    except ValueError as exc:
        return CommandCheck(str(exc), rule=path_rule), here
    confirm_reason = _confirmation_reason(parsed, paths, worker, git_cwd, head_uncertain=head_uncertain)
    confirm_reasons = (confirm_reason,) if confirm_reason else ()
    if reason := _path_denial(cwd, paths, boundary, worker, require_contained=child_wt):
        return CommandCheck(reason, rule=path_rule), here
    writes = _writes_files(parsed)
    if rpc_policy and program == "git" and _rpc_git_admin_denied(git_cwd, paths, rpc_policy, writes):
        return CommandCheck("Git metadata is outside the turn sandbox.", rule=path_rule), here
    if rpc_policy and writes and not rpc_policy.writable_roots:
        return CommandCheck("Write outside the turn sandbox.", rule=path_rule), here
    if branch_lead_mode:
        try:
            reason = _branch_segment_denial(
                parsed, boundary, paths, branch_lead_mode, branch_scope, writes, branch_base_ref, frozen_gate,
            )
        except (OSError, ValueError) as exc:
            return _branch_denial(str(exc), branch_scope), here
        if reason:
            return _branch_denial(reason, branch_scope), here
    nested_shell = parsed.nested_shell
    slice_write = (
        paths.protect_slice_worktrees and bool(program) and program not in {"cd", "cp"}
        and not assignment_export
        and not (nested_shell and depth < NESTED_SHELL_MAX_DEPTH)
        and not _slice_readonly(program, args, writes, parsed.git_subcommand, parsed.git_args, safe_git_options)
    )
    # A literal nested script has its own parser and frozen environment below.
    if not (rpc_policy and nested_shell):
        if reason := _operand_denial(
            parsed, cwd, git_cwd, paths, boundary, worker, writes=writes, slice_write=slice_write, child_wt=child_wt,
            branch_scope=branch_scope, chained=chained,
        ):
            if child_wt and reason in (_BRANCH_GLOB_DENY, _OUTSIDE_ALLOW):
                return _branch_denial(reason, branch_scope), here
            return CommandCheck(reason, rule=path_rule), here
    if rpc_policy and program in _CHILD_WRITE_FLAGS:
        try:
            for target, _ in _branch_write_targets(program, args, command_cwd, boundary, paths):
                if paths.touches(target, include_ancestors=True, write=True):
                    return CommandCheck("File command leaves the turn sandbox.", rule=path_rule), here
        except (OSError, ValueError):
            return CommandCheck("Cannot verify file command targets.", rule="guard:rpc.escalation_denied"), here
    if reason := _redirect_denial(segment, cwd, paths, boundary, worker, readonly, branch_lead_mode, branch_scope):
        if reason in (_BRANCH_GLOB_DENY, _OUTSIDE_ALLOW):
            return _branch_denial(reason, branch_scope), here
        return CommandCheck(reason, rule=path_rule), here
    if nested_shell and depth >= NESTED_SHELL_MAX_DEPTH:
        if worker:
            return CommandCheck("Nested shell evaluation exceeds inspection depth."), here
        confirm_reasons = _merge_reasons(confirm_reasons, ("nested shell depth",))
    elif nested_shell:
        nested = inspect_shell(
            split_commands(args[1], paths.home), command_cwd, paths,
            boundary=boundary, worker=worker, readonly=readonly, depth=depth + 1,
            branch_scope=branch_scope, branch_lead_mode=branch_lead_mode, branch_base_ref=branch_base_ref,
            frozen_gate=frozen_gate,
            head_uncertain=head_uncertain, rpc_policy=rpc_policy,
        )
        if nested.denied:
            return nested, here
        confirm_reasons = _merge_reasons(confirm_reasons, nested.confirm_reasons)
        ask_reasons = _merge_reasons(ask_reasons, nested.ask_reasons)
    confirmation = bool(confirm_reasons)
    ask = bool(ask_reasons)
    if worker and (reason := _worker_denial(parsed, paths, boundary, readonly, writes, confirmation or ask)):
        return CommandCheck(reason), here
    result = CommandCheck(
        confirm=confirmation,
        ask=ask and not confirmation,
        confirm_reasons=confirm_reasons,
        ask_reasons=() if confirmation else ask_reasons,
    )
    if program == "cd":
        return _cd_locations(parsed, cwd, paths, boundary, worker, readonly, child_wt, result, path_rule)
    return result, here


def _branch_sequence_denial(segments: list[ShellCommand], branch_scope: BranchWriteScope) -> CommandCheck | None:
    git_writes = []
    other_writes = False
    for segment in segments:
        words, _ = visible_execution(segment)
        program, *args = words or ("",)
        if program == "git":
            subcommand, _, _ = git_invocation(tuple(args))
            if branch_scope.role == "deputy" and subcommand in _DEPUTY_GIT_DENIED:
                return _branch_denial(_DEPUTY_GIT_DENY, branch_scope)
            if subcommand in _CHILD_GIT_WRITES:
                git_writes.append(subcommand)
        other_writes |= program in _CHILD_WRITE_FLAGS or any(">" in op for op, _ in segment.redirects)
    scoped = branch_scope.protect or branch_scope.allowed or branch_scope.reserved
    checked_writes = {"merge", "restore", "reset"} if scoped else {"merge"}
    if checked_writes.intersection(git_writes) and (len(git_writes) > 1 or other_writes):
        return CommandCheck("Git merge, restore, and reset require a separate write command to check branch protection.")
    return None


def inspect_shell(
    segments: list[ShellCommand],
    cwd: str,
    paths: ProtectedPaths,
    *,
    boundary: str = "",
    worker: bool = False,
    readonly: bool = False,
    depth: int = 0,
    branch_scope: BranchWriteScope = BranchWriteScope(),
    frozen_gate: bool = False,
    branch_lead_mode: BranchLeadMode = "",
    branch_base_ref: str = MAIN_REF,
    head_uncertain: bool = False,
    rpc_policy: TurnSandboxPolicy | None = None,
) -> CommandCheck:
    """Check visible commands under possible working directories and bindings."""
    if rpc_policy is not None:
        worker = True
        readonly = not rpc_policy.writable_roots
        if paths.turn is not rpc_policy:
            paths = ProtectedPaths.for_turn(paths.home, rpc_policy)
    if branch_lead_mode == "child_wt":
        if denial := _branch_sequence_denial(segments, branch_scope):
            return denial
    stack = []
    locations = {cwd}
    chain_separators = ("&&", "") if worker else ("&&", ";", "\n", "")
    if frozen_gate:
        chain_separators += ("(", ")")
    direct_chain = all(segment.separator in chain_separators for segment in segments)
    sequence_end = max((index for index, segment in enumerate(segments) if segment.separator in (";", "\n")), default=-1)
    # An earlier OR-list does not affect the success requirement of a final AND-list.
    direct_tail = (
        not worker
        and all(segment.separator in (*chain_separators, "||") for segment in segments[:sequence_end + 1])
        and all(segment.separator in chain_separators for segment in segments[sequence_end + 1:])
    )
    skipped_locations: set[str] = set()
    confirm_reasons: tuple[str, ...] = ()
    ask_reasons: tuple[str, ...] = ()
    visible = (
        _bound_segments(segments, paths.home, env=rpc_policy.env_set if rpc_policy else None)
        if not worker or rpc_policy
        else ({(segment, False)} for segment in segments)
    )
    segment_variants = list(zip(segments, visible))
    if any(not variants for _, variants in segment_variants):
        return CommandCheck("Too many possible shell variable bindings.")
    possible_writes = sum(
        any(">" in op for op, _ in segment.redirects)
        or bool(segment.words) and (
            segment.words[0] not in _SLICE_READONLY_PROGRAMS or segment.words[0] in _WRITE_TESTS
            or segment.words[0] == "rg" and _flag_present(segment.words[1:], _RG_EXEC_OPTIONS)
        )
        for segment in segments
    )
    any_head_mutation = head_uncertain
    shell_indices: set[int] = set()
    if not worker:
        for index, (_, variants) in enumerate(segment_variants):
            for segment, assignment_export in variants:
                mutates, runs_shell = _mutates_git_head_or_env(segment, cwd, paths, assignment_export)
                any_head_mutation |= mutates
                if runs_shell:
                    shell_indices.add(index)
    for index, (original, variants) in enumerate(segment_variants):
        segment_head_uncertain = any_head_mutation or bool(shell_indices - {index})
        destinations: set[str] = set()
        # Report the slice rule consistently even when an earlier cd may fail.
        ordered = sorted(locations, key=lambda path: not paths.touches_slice_worktree(path, patterns=True)) if (
            paths.protect_slice_worktrees and len(locations) > 1
        ) else locations
        for location in ordered:
            for segment, assignment_export in variants:
                check, possible_cwds = _check_segment(
                    segment, location, paths, boundary, worker, readonly, depth, assignment_export=assignment_export,
                    branch_scope=branch_scope, branch_lead_mode=branch_lead_mode, frozen_gate=frozen_gate,
                    branch_base_ref=branch_base_ref, head_uncertain=segment_head_uncertain,
                    chained=possible_writes > 1,
                )
                if check.denied:
                    return check
                confirm_reasons = _merge_reasons(confirm_reasons, check.confirm_reasons)
                ask_reasons = _merge_reasons(ask_reasons, check.ask_reasons)
                destinations.update(possible_cwds)
        if frozen_gate and original.separator == "(":
            if original.words or original.redirects:
                return CommandCheck("Expected a standalone subshell.")
            stack.append(locations.copy())
        elif frozen_gate and original.separator == ")":
            if not stack:
                return CommandCheck("Unbalanced subshell.")
            locations = stack.pop()
        elif original.separator == "&&" and (direct_chain or (direct_tail and index > sequence_end)):
            if index < sequence_end:
                skipped_locations.update(locations)
            locations = destinations
        else:
            locations |= destinations | skipped_locations
            skipped_locations.clear()
        if len(locations | skipped_locations) > SHELL_MAX_WORKING_DIRECTORIES:
            return CommandCheck("Too many possible command working directories.")
    if stack:
        return CommandCheck("Unbalanced subshell.")
    confirm = bool(confirm_reasons)
    ask = bool(ask_reasons) and not confirm
    return CommandCheck(
        confirm=confirm,
        ask=ask,
        confirm_reasons=confirm_reasons,
        ask_reasons=() if confirm else ask_reasons,
    )
