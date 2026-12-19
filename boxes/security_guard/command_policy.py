"""Apply path, approval, and read-only rules to visible command execution."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, replace
import os
from pathlib import Path
import re
from shlex import quote
import shutil
import subprocess
from tempfile import TemporaryDirectory
from typing import Literal

from contracts.policies.guard_policy import get_guard_policy
from contracts.ports.guard_contract import TurnSandboxPolicy

from ._git_scan import git_invocation, git_overrides
from ._segment import ParsedSegment, parse_segment, program_name
from .defaults import (
    GIT_MUTATION_PROBE_TIMEOUT_SECONDS, NESTED_SHELL_MAX_DEPTH, SHELL_MAX_BINDING_STATES,
    SHELL_MAX_WORKING_DIRECTORIES,
)
from .policy import (
    SLICE_WORKTREE_WRITE_DENY, BranchWriteScope, ProtectedPaths, absolute, contained, mutation_descendants, path_forms,
    touches_named_slice, touches_protected_globs,
)
from .shell_guard import (
    SHELLS, ShellCommand, _ASSIGNMENT, _TOKEN, _decode_word, path_candidates,
    split_commands, visible_execution,
)


_CONFIRM = get_guard_policy().host_confirmation
ASK_BBX = frozenset(_CONFIRM.ask_bbx)
FORCE_ASK_BBX = frozenset(_CONFIRM.force_ask_bbx)
_RELEASE_SCRIPTS = frozenset(_CONFIRM.release_scripts)
_HOST_PROGRAMS = frozenset(_CONFIRM.host_programs)
_REMOVAL = frozenset({"rm", "rmdir"})
_WRITE_COMMANDS = _REMOVAL | frozenset({
    "mv", "cp", "chmod", "chown", "chgrp", "mkdir", "mktemp", "touch", "tee", "ln", "unlink", "dd", "truncate",
    "install", "patch", "ed", "ex",
})
_GIT_READ = frozenset({"status", "diff", "log", "show", "rev-parse", "ls-files", "ls-tree", "cat-file"})
_SLICE_READONLY_PROGRAMS = frozenset({
    "ls", "cat", "head", "tail", "wc", "stat", "file", "find", "rg", "grep", "pwd", "echo", "printf",
    "realpath", "readlink", "test", "[", "true", "false",
})
_GIT_LOCATION_OPTIONS = frozenset({"--git-dir", "--work-tree"})
_GIT_EXEC_OPTIONS = frozenset({"--ext-diff", "--textconv", "--output", "--exec", "--exec-path"})
_GIT_FORCE_ASK_SUBCOMMANDS = frozenset(_CONFIRM.git_force_ask_subcommands)
_FEATURE_BRANCH_PREFIX = "refs/heads/feat/"
_SAFE_MERGE_FLAGS = frozenset({
    "--ff-only", "--no-ff", "--ff", "--no-edit", "--commit", "--no-commit", "--stat", "--no-stat",
    "-n", "-q", "--quiet", "-v", "--verbose", "--progress", "--no-progress",
})
_NON_EDITING_MERGE_STATE_FLAGS = frozenset({"--abort", "--quit"})
_MERGE_HOOKS = ("pre-merge-commit", "prepare-commit-msg", "commit-msg", "post-merge")
_COMMIT_HOOKS = ("pre-commit", "post-commit")
_OBJECT_ID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
_HEAD_MUTATING_GIT_SUBCOMMANDS = frozenset({
    "switch", "checkout", "symbolic-ref", "update-ref", "reset", "worktree", "branch", "config",
})
# Git accepts unique long-option prefixes. Include competing names (e.g. force/format)
# and mark options that consume a separate argument with '='.
_CHECKOUT_OPTIONS = (
    "guess quiet recurse-submodules progress merge conflict= detach track force orphan= "
    "overwrite-ignore ignore-other-worktrees discard-changes"
)
_GIT_LONG_OPTIONS = {
    "commit": (
        "quiet verbose file= author= date= message= reedit-message= reuse-message= fixup= squash= "
        "reset-author trailer= signoff template= edit cleanup= status gpg-sign all include interactive "
        "patch unified= inter-hunk-context= only verify dry-run short branch ahead-behind porcelain "
        "long null amend post-rewrite untracked-files pathspec-from-file= pathspec-file-nul "
        "allow-empty allow-empty-message"
    ).split(),
    "branch": (
        "verbose quiet track set-upstream set-upstream-to= unset-upstream color remotes contains "
        "with abbrev all delete move omit-empty copy list show-current create-reflog "
        "edit-description force merged column sort= points-at= ignore-case recurse-submodules format="
    ).split(),
    "checkout": (_CHECKOUT_OPTIONS + " overlay ours theirs patch unified= inter-hunk-context= "
                 "ignore-skip-worktree-bits pathspec-from-file= pathspec-file-nul").split(),
    "switch": (_CHECKOUT_OPTIONS + " create= force-create=").split(),
    "restore": (
        "source= staged worktree ignore-unmerged overlay quiet recurse-submodules progress merge "
        "conflict= ours theirs patch unified= inter-hunk-context= ignore-skip-worktree-bits "
        "pathspec-from-file= pathspec-file-nul"
    ).split(),
    "clean": "quiet dry-run force interactive exclude=".split(),
    "symbolic-ref": "quiet delete short recurse".split(),
}
_GIT_VALUE_SHORT = {
    "commit": "mFCctU", "branch": "u", "checkout": "bBU", "switch": "cC",
    "restore": "sU", "clean": "e", "symbolic-ref": "m",
}
_GIT_OPTIONAL_SHORT = {"commit": "Su", "branch": "t"}
_GIT_DESTRUCTIVE_FLAGS = {
    "branch": {"-D", "-M", "-C", "--delete", "--force", "--move", "--copy"},
    "checkout": {
        "--force", "-B", "-2", "--ours", "-3", "--theirs", "--discard-changes",
        "--merge", "--patch", "--pathspec-from-file", "--",
    },
    "switch": {"--force", "--discard-changes", "--force-create"},
    "symbolic-ref": {"--delete"},
}
_GIT_TOGGLE_ALIASES = {
    "branch": {"-d": "--delete", "-f": "--force", "-m": "--move", "-c": "--copy"},
    "checkout": {"-f": "--force", "-m": "--merge", "-p": "--patch"},
    "switch": {"-f": "--force", "-C": "--force-create"},
    "restore": {"-S": "--staged", "-W": "--worktree"},
    "clean": {"-n": "--dry-run", "-f": "--force"},
    "symbolic-ref": {"-d": "--delete"},
}
_RG_EXEC_OPTIONS = frozenset({"--pre", "--pre-glob", "--hostname-bin"})
_FIND_MUTATING_ACTIONS = frozenset({"-delete", "-fls", "-fprint", "-fprint0", "-fprintf", "-exec", "-execdir", "-ok", "-okdir"})
_IN_PLACE = {"sed": re.compile(r"-[Ealnrsu]*i"), "perl": re.compile(r"-[0-9aclnpsuw]*i")}
_CONTROL = frozenset({"&&", "||", "|", ";", "\n", ""})
BranchLeadMode = Literal["", "repo_readonly", "child_wt"]
BranchGate = Callable[[ShellCommand, str], bool]
_CHILD_WRITE_FLAGS = {
    "cp": frozenset({"-R", "-r", "-f", "-i", "-n", "-p", "-v", "--recursive"}),
    "mv": frozenset({"-f", "-i", "-n", "-v"}),
    "rm": frozenset({"-r", "-R", "-f", "-i", "-v", "--recursive", "--force"}),
    "rmdir": frozenset({"-v"}),
    "mkdir": frozenset({"-p", "-v", "--parents"}),
    "touch": frozenset({"-a", "-c", "-m", "--no-create"}),
    "tee": frozenset({"-a", "-i", "--append", "--ignore-interrupts"}),
    "unlink": frozenset(),
}
_CHILD_GIT_WRITES = frozenset({"add", "commit", "restore", "reset", "merge"})
_DEPUTY_GIT_DENIED = frozenset({"merge", "rebase", "cherry-pick", "reset", "pull", "push", "replace", "update-ref"})
_BRANCH_BUILTINS = _SLICE_READONLY_PROGRAMS | SHELLS | _WRITE_COMMANDS | {"git", "cd", ".", "eval", "source"}
_CHILD_ADD_FLAGS = frozenset({
    "-A", "-N", "-f", "-n", "-u", "-v", "--all", "--force", "--dry-run", "--intent-to-add",
    "--ignore-errors", "--refresh", "--sparse", "--update", "--verbose",
})
_CHILD_RESET_FLAGS = frozenset({
    "-q", "--quiet", "--hard", "--soft", "--mixed", "--merge", "--keep", "--no-refresh",
})
_CHILD_RESTORE_FLAGS = frozenset({
    "-S", "-W", "-q", "-s", "--source", "--staged", "--worktree", "--quiet", "--ours", "--theirs",
    "--ignore-unmerged", "--overlay", "--no-overlay",
})
_BRANCH_GLOB_DENY = "Command writes to a path protected by the branch lock."
_OUTSIDE_ALLOW = "Command writes outside the delegated scope."
_DEPUTY_GIT_DENY = "Deputies cannot merge, rewrite history or publish Git refs."
_VARIABLE = r"\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))"
_NO_EXPANSION = r"\\[\s\S]|\x60[^\x60]*\x60|\$\$"
_WORD_VARIABLES = re.compile(r"""'[^']*'|"(?:\\[\s\S]|[^"\\])*"|""" + _NO_EXPANSION + "|" + _VARIABLE)
_DOUBLE_VARIABLES = re.compile(_NO_EXPANSION + "|" + _VARIABLE)
_DOUBLE_QUOTE_ESCAPES = str.maketrans({char: "\\" + char for char in '"\\$`'})


@dataclass(frozen=True)
class CommandCheck:
    denied: str = ""
    confirm: bool = False
    ask: bool = False
    confirm_reasons: tuple[str, ...] = ()
    ask_reasons: tuple[str, ...] = ()
    rule: str = ""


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


def _flag_present(args: tuple[str, ...], flags: frozenset[str]) -> bool:
    return any(arg.partition("=")[0] in flags for arg in args)


def _git_external_option(args: tuple[str, ...]) -> bool:
    return any(
        flag.startswith("--") and len(flag) > 2 and any(option.startswith(flag) for option in _GIT_EXEC_OPTIONS)
        for arg in args
        for flag in (arg.partition("=")[0],)
    )


def _scan_git_args(subcommand: str, args: tuple[str, ...]) -> Iterator[tuple[str, str]]:
    """Yield (option, value) in order. An empty option denotes a positional."""
    words = iter(args)
    for word in words:
        if word in ("--", "--end-of-options"):
            yield word, ""
            for operand in words:
                yield "", operand
            return
        if word.startswith("--"):
            option, attached, value = word.partition("=")
            name = option.removeprefix("--").removeprefix("no-")
            matches = [spec for spec in _GIT_LONG_OPTIONS[subcommand] if spec.startswith(name)]
            exact = next((spec for spec in matches if spec.rstrip("=") == name), None)
            spec = exact or (matches[0] if len(matches) == 1 else "")
            if spec and name:
                negated = option.startswith("--no-")
                option = ("--no-" if negated else "--") + spec.rstrip("=")
                if spec.endswith("=") and not negated and not attached:
                    value = next(words, "")
            yield option, value
        elif word.startswith("-") and word != "-":
            for index, flag in enumerate(word[1:], start=2):
                if flag in _GIT_VALUE_SHORT[subcommand]:
                    yield "-" + flag, word[index:] or next(words, "")
                    break
                yield "-" + flag, ""
                if flag in _GIT_OPTIONAL_SHORT.get(subcommand, ""):  # Optional attached value.
                    break
        else:
            yield "", word


def _is_destructive_git(subcommand: str, args: tuple[str, ...]) -> bool:
    if subcommand in _GIT_FORCE_ASK_SUBCOMMANDS:
        return True
    if subcommand in ("stash", "worktree"):
        action = next((arg for arg in args if not arg.startswith("-")), "")
        return action in (("drop", "clear") if subcommand == "stash" else ("remove", "prune"))
    if subcommand not in _GIT_LONG_OPTIONS:
        return False

    destructive_flags = _GIT_DESTRUCTIVE_FLAGS.get(subcommand, frozenset())
    aliases = _GIT_TOGGLE_ALIASES.get(subcommand, {})
    active: set[str] = set()
    positionals = 0
    new_branch = False
    for option, value in _scan_git_args(subcommand, args):
        if not option:
            positionals += 1
        elif subcommand == "checkout" and option == "-b":
            new_branch = bool(value) and not value.startswith("-")
        elif option.startswith("--no-"):
            active.discard("--" + option.removeprefix("--no-"))
        else:
            active.add(aliases.get(option, option))

    if active & destructive_flags:
        return True
    if subcommand == "checkout":
        return not new_branch or positionals > 1
    if subcommand == "restore":
        return "--staged" not in active or "--worktree" in active
    if subcommand == "clean":
        return "--dry-run" not in active or "--force" in active
    if subcommand == "commit":
        return "--amend" in active
    return subcommand == "symbolic-ref" and positionals >= 2


def _has_safe_merge_options(git_options: tuple[str, ...]) -> bool:
    return all(option.directory for option in git_overrides(git_options))


def _has_safe_merge_args(git_args: tuple[str, ...]) -> bool:
    if len(git_args) == 1 and git_args[0] in _NON_EDITING_MERGE_STATE_FLAGS:
        return True
    positionals = 0
    end_of_options = False
    ff_only = False
    no_commit = False
    no_edit = False
    words = iter(git_args)
    for arg in words:
        if not end_of_options and arg in ("--", "--end-of-options"):
            end_of_options = True
            continue
        if not end_of_options and arg.startswith("-"):
            if arg in ("-m", "--message"):
                if next(words, None) is None:
                    return False
                no_edit = True
            elif arg.startswith("--message=") or arg.startswith("-m"):
                no_edit = True
            elif arg not in _SAFE_MERGE_FLAGS:
                return False
            elif arg in ("--ff-only", "--ff", "--no-ff"):
                ff_only = arg == "--ff-only"
            elif arg in ("--no-commit", "--commit"):
                no_commit = arg == "--no-commit"
            elif arg == "--no-edit":
                no_edit = True
        else:
            if not arg:
                return False
            positionals += 1
    # Git skips auto-edit for an explicit message or when no merge commit is created.
    return positionals == 1 and (ff_only or no_commit or no_edit)


def _git_merge_config_is_safe(
    cwd: str, ref: str, *, continuing: bool = False, allow_disabled_hooks: bool = False,
) -> bool:
    branch = ref.removeprefix("refs/heads/")
    if _git_paths(cwd, "config", "--get-all", f"branch.{branch}.mergeOptions", missing_ok=True):
        return False
    hook_paths = _git_paths(cwd, "config", "--get-all", "core.hooksPath", missing_ok=True)
    if hook_paths:
        return allow_disabled_hooks and hook_paths == (os.devnull + "\n",)
    hooks, = _git_paths(cwd, "rev-parse", "--path-format=absolute", "--git-path", "hooks")
    hook_dir = Path(hooks.removesuffix("\n"))
    names = _MERGE_HOOKS + (_COMMIT_HOOKS if continuing else ())
    return not any(os.access(hook_dir / name, os.X_OK) for name in names)


def _is_safe_feature_merge(
    parsed: ParsedSegment, git_cwd: str, *, head_uncertain: bool,
) -> bool:
    segment, words = parsed.segment, parsed.words
    git_subcommand, git_args = parsed.git_subcommand, parsed.git_args
    if head_uncertain or git_subcommand != "merge" or not segment.literal or segment.assignments:
        return False
    prefix = segment.words[:len(segment.words) - len(words)]
    continuing = git_args == ("--continue",)
    if continuing:
        # Git delegates to commit, where GIT_EDITOR=: skips the editor entirely.
        if prefix != ("env", "GIT_EDITOR=:") or words[0] != "git":
            return False
    elif not _has_safe_merge_args(git_args) or any(
        "GIT_" in word or word == "--split-string" or word.startswith(("-S", "--split-string="))
        for word in prefix
    ):
        return False
    if not _has_safe_merge_options(parsed.git_options):
        return False
    try:
        ref, = _git_paths(git_cwd, "symbolic-ref", "--quiet", "HEAD")
        ref = ref.removesuffix("\n")
        return (
            ref.startswith(_FEATURE_BRANCH_PREFIX) and len(ref) > len(_FEATURE_BRANCH_PREFIX)
            and _git_paths(git_cwd, "rev-parse", "--is-inside-work-tree") == ("true\n",)
            and _git_merge_config_is_safe(git_cwd, ref, continuing=continuing)
        )
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return False


def _mutates_git_head_or_env(
    segment: ShellCommand,
    cwd: str,
    paths: ProtectedPaths,
    assignment_export: bool,
) -> tuple[bool, bool]:
    """Return (mutates_head_or_env, runs_opaque_shell) for a visible segment."""
    if segment.assignments and any(word.startswith("GIT_") for word in segment.words[:segment.assignments]):
        return True, False
    if assignment_export and any(word.startswith("GIT_") for word in segment.words[1:]):
        return True, False
    words, _ = visible_execution(segment)
    program = program_name(words[0], cwd, paths) if words else ""
    if program in ("export", "declare", "typeset", "local", "unset") and any("GIT_" in word for word in words[1:]):
        return True, False
    if program in (".", "eval", "source"):
        return True, True
    if program in SHELLS:
        return False, True
    if program == "git":
        git_subcommand, _, _ = git_invocation(words[1:])
        if git_subcommand in _HEAD_MUTATING_GIT_SUBCOMMANDS or not git_subcommand or any(
            char in git_subcommand for char in "$`"
        ):
            return True, False
    return False, False


def _confirmation_reason(
    parsed: ParsedSegment, paths: ProtectedPaths, worker: bool, git_cwd: str, *, head_uncertain: bool,
) -> str:
    program, shell_argv = parsed.program, parsed.shell_argv
    git_subcommand = parsed.git_subcommand
    bbx_subcommand = parsed.bbx_subcommand
    if program in _HOST_PROGRAMS | _RELEASE_SCRIPTS:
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


def _path_denial(
    raw: str,
    paths: ProtectedPaths,
    boundary: str,
    worker: bool,
    *,
    write: bool = False,
    patterns: bool = False,
    require_contained: bool = False,
) -> str:
    if paths.touches(raw, include_ancestors=write, git_admin=worker, patterns=patterns):
        return "Command touches a protected path."
    if boundary and not contained(raw, boundary) and (write or require_contained or not paths.is_readonly_allowed(raw)):
        return "Command path is outside the locked checkout."
    return ""


def _git_cwd(
    options: tuple[str, ...], cwd: str, paths: ProtectedPaths, boundary: str, worker: bool, readonly: bool,
) -> tuple[str, bool]:
    safe_options = True
    for option in git_overrides(options):
        value = option.directory
        if value is not None:
            if value:
                cwd = absolute(value, cwd, paths.home)
                if reason := _path_denial(cwd, paths, boundary, worker):
                    raise ValueError(reason)
        else:
            safe_options &= option.name.partition("=")[0] in _GIT_LOCATION_OPTIONS
            if worker and readonly:
                raise ValueError("Git global option is outside the read-only policy.")
    return cwd, safe_options


def _writes_files(parsed: ParsedSegment) -> bool:
    program, args = parsed.program, parsed.args
    if program in _WRITE_COMMANDS:
        return True
    if program == "git":
        return parsed.git_subcommand not in _GIT_READ or _git_external_option(parsed.git_args)
    if program in _IN_PLACE:
        in_place = _IN_PLACE[program]
        return any(arg.partition("=")[0] == "--in-place" or in_place.match(arg) for arg in args)
    if program == "find":
        return _flag_present(args, _FIND_MUTATING_ACTIONS)
    if program == "sort":
        return any(arg.partition("=")[0] == "--output" or arg.startswith("-o") for arg in args)
    return False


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


def _transfer_operands(args: tuple[str, ...]) -> tuple[list[str], str]:
    operands = []
    target_dir = ""
    words = iter(args)
    for word in words:
        if word == "--":
            operands.extend(words)
            break
        if word.startswith("--"):
            option, attached, value = word.partition("=")
            if len(option) > 2 and "--target-directory".startswith(option):
                target_dir = value if attached else next(words, "")
            elif len(option) >= 4 and "--suffix".startswith(option) and not attached:
                next(words, None)
        elif word.startswith("-") and word != "-":
            for index, flag in enumerate(word[1:], start=2):
                if flag in "tS":
                    value = word[index:] or next(words, "")
                    if flag == "t":
                        target_dir = value
                    break
        else:
            operands.append(word)
    return operands, target_dir


def _copy_targets(args: tuple[str, ...], cwd: str, paths: ProtectedPaths) -> Iterator[str]:
    operands, target_dir = _transfer_operands(args)
    if not target_dir and len(operands) < 2:
        return
    target = target_dir or operands.pop()
    for destination in path_candidates(target, cwd, paths.home):
        yield destination
        if target_dir or os.path.isdir(destination):
            for source in operands:
                yield os.path.join(destination, os.path.basename(source.rstrip(os.sep)))


def _directory_mutation_operands(program: str, args: tuple[str, ...]) -> list[str]:
    if program == "mv":
        operands, target_dir = _transfer_operands(args)
        return operands if target_dir else operands[:-1]
    if program not in {"rm", "chmod", "chown", "chgrp"}:
        return []
    operands = []
    recursive = False
    has_reference = False
    words = iter(args)
    for word in words:
        if word == "--":
            operands.extend(words)
            break
        if word.startswith("--"):
            option, attached, _ = word.partition("=")
            recursive |= option == "--recursive"
            if option == "--reference" and program != "rm":
                has_reference = True
                if not attached:
                    next(words, None)
        elif word.startswith("-") and word != "-":
            recursive |= "R" in word or (program == "rm" and "r" in word)
            if program == "chmod" and re.fullmatch(r"-[rwxXstugo]+", word):
                operands.append(word)
        else:
            operands.append(word)
    if not recursive:
        return []
    return operands if program == "rm" or has_reference else operands[1:]


def _branch_git_cwd(options: tuple[str, ...], cwd: str, boundary: str, paths: ProtectedPaths) -> str:
    for option in git_overrides(options):
        value = option.directory
        if value is None:
            raise ValueError("Git global option is outside the branch policy.")
        if value:
            cwd = absolute(value, cwd, paths.home)
            if not contained(cwd, boundary):
                raise ValueError("Git working directory is outside the branch checkout.")
    folder = Path(cwd).resolve()
    root = Path(boundary).resolve()
    while folder != root:
        if not folder.is_relative_to(root) or os.path.lexists(folder / ".git"):
            raise ValueError("Git working directory belongs to another repository.")
        folder = folder.parent
    return cwd


def _branch_git_paths(
    subcommand: str, args: tuple[str, ...], branch_base_ref: str,
) -> tuple[tuple[str, ...], str]:
    """Resolve inspectable Git pathspecs and the tree used by restore/reset."""
    if subcommand == "merge":
        base_short = branch_base_ref.removeprefix("refs/heads/")
        if args not in {
            (base_short,), ("--no-edit", base_short), (base_short, "--no-edit"),
            ("--abort",), ("--continue",),
        }:
            raise ValueError("Only merging the frozen base branch or resuming that merge is allowed.")
        return (), ""

    source = ""
    operands = []
    separated = False
    before_separator = 0
    if subcommand == "commit":
        for option, value in _scan_git_args("commit", args):
            if option in {"--pathspec-from-file", "--interactive", "--patch", "-i", "-p"}:
                raise ValueError("Git commit requires inspectable pathspecs.")
            if not option:
                operands.append(value)
    else:
        flags = {"add": _CHILD_ADD_FLAGS, "restore": _CHILD_RESTORE_FLAGS, "reset": _CHILD_RESET_FLAGS}[subcommand]
        words = iter(args)
        for arg in words:
            if arg == "--" and not separated:
                separated = True
                before_separator = len(operands)
            elif not separated and arg.startswith("-"):
                name, attached, value = arg.partition("=")
                if name not in flags or attached and name != "--source":
                    raise ValueError("Git option is outside the branch write policy.")
                if name in {"-s", "--source"}:
                    source = value if attached else next(words, "")
                    if not source or source.startswith("-"):
                        raise ValueError("Git restore requires an explicit source tree.")
            else:
                operands.append(arg)
    if subcommand == "reset" and operands and (not separated or before_separator):
        # With no separator the first operand may name either a revision or a path.
        source = operands[0]
        if separated:
            if before_separator != 1:
                raise ValueError("Git reset requires a single source tree.")
            operands.pop(0)
    if any(not path or path.startswith(":") or any(char in path for char in "*?[") for path in operands):
        raise ValueError("Git requires literal pathspecs for branch writes.")
    return tuple(operands), source


def _git_paths(
    boundary: str, *args: str, missing_ok: bool = False, allow_conflicts: bool = False,
    object_directory: Path | None = None,
) -> tuple[str, ...]:
    git = shutil.which("git", path=os.defpath)
    if not git:
        raise ValueError("Git is required to verify branch write paths.")
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_NO_LAZY_FETCH="1", GIT_OPTIONAL_LOCKS="0")
    if object_directory is not None:
        env["GIT_OBJECT_DIRECTORY"] = str(object_directory)
    result = subprocess.run(
        (git, "--no-pager", "--literal-pathspecs", "-c", "core.fsmonitor=false", *args), cwd=boundary, env=env,
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        timeout=GIT_MUTATION_PROBE_TIMEOUT_SECONDS, check=False,
    )
    if result.returncode == 1 and missing_ok:
        return ()
    if result.returncode and not (result.returncode == 1 and allow_conflicts):
        raise ValueError("Git write paths cannot be verified.")
    return tuple(os.fsdecode(path) for path in result.stdout.split(b"\0") if path)


def _git_merge_changed_paths(
    boundary: str, args: tuple[str, ...], base_ref: str, diff: tuple[str, ...],
) -> Iterator[str]:
    if not os.path.lexists(os.path.join(boundary, ".git")):
        raise ValueError("Git merge requires a registered Git checkout.")
    ref, = _git_paths(boundary, "symbolic-ref", "--quiet", "HEAD")
    continuing = args == ("--continue",)
    if not _git_merge_config_is_safe(
        boundary, ref.removesuffix("\n"), continuing=continuing, allow_disabled_hooks=True,
    ):
        raise ValueError("Git merge configuration is outside the branch policy.")
    if _git_paths(
        boundary, "config", "--get-regexp",
        r"^(pull\.twohead|merge\.(autostash|renormalize|.+\.driver)|filter\..+\.(clean|smudge|process))$",
        missing_ok=True,
    ):
        raise ValueError("Git merge configuration is outside the branch policy.")
    if continuing or args == ("--abort",):
        autostash, = _git_paths(boundary, "rev-parse", "--path-format=absolute", "--git-path", "MERGE_AUTOSTASH")
        if os.path.lexists(autostash.removesuffix("\n")):
            raise ValueError("Git merge autostash is outside the branch policy.")
        if continuing:
            merge_head, = _git_paths(boundary, "rev-parse", "--path-format=absolute", "--git-path", "MERGE_HEAD")
            try:
                with Path(merge_head.removesuffix("\n")).open(encoding="ascii") as pending:
                    target = pending.read(66).removesuffix("\n")
                if not _OBJECT_ID.fullmatch(target):
                    raise ValueError("Invalid MERGE_HEAD.")
                _git_paths(boundary, "merge-base", "--is-ancestor", target, base_ref)
            except (OSError, ValueError):
                raise ValueError("Git MERGE_HEAD must be an ancestor of the frozen base branch.") from None
        yield from _git_paths(boundary, *diff, "--cached", "--")
        yield from _git_paths(boundary, *diff, "--")
        return

    base_short = base_ref.removeprefix("refs/heads/")
    if _git_paths(boundary, "rev-parse", "--symbolic-full-name", "--verify", "--end-of-options", base_short) != (
        base_ref + "\n",
    ):
        raise ValueError("Git merge target must resolve to the frozen base branch.")
    target, = _git_paths(boundary, "rev-parse", "--verify", base_ref + "^{commit}")
    target = target.removesuffix("\n")
    bases, = _git_paths(boundary, "merge-base", "--all", "HEAD", target)
    for base in bases.splitlines():
        yield from _git_paths(boundary, *diff, base, target, "--")

    # Merge-tree writes its result objects, so only its temporary object store is writable.
    objects, = _git_paths(boundary, "rev-parse", "--path-format=absolute", "--git-path", "objects")
    if "\n" in objects.removesuffix("\n"):
        raise ValueError("Git object directory cannot be verified.")
    with TemporaryDirectory(prefix="bbx-merge-probe-") as directory:
        probe_objects = Path(directory)
        (probe_objects / "info").mkdir()
        (probe_objects / "info/alternates").write_bytes(os.fsencode(objects))
        tree, *conflicts = _git_paths(
            boundary, "merge-tree", "--write-tree", "--no-messages", "-z", "HEAD", target,
            allow_conflicts=True, object_directory=probe_objects,
        )
        if not _OBJECT_ID.fullmatch(tree):
            raise ValueError("Git merge result tree cannot be verified.")
        yield from _git_paths(boundary, *diff, "HEAD", tree, "--", object_directory=probe_objects)
        for entry in conflicts:
            _, separator, path = entry.partition("\t")
            if not separator or not path:
                raise ValueError("Git merge conflict paths cannot be verified.")
            yield path


def _git_changed_paths(
    subcommand: str, args: tuple[str, ...], cwd: str, boundary: str, operands: tuple[str, ...], source: str,
    branch_base_ref: str,
) -> Iterator[str]:
    """Inspect paths affected without a literal target, including deleted tracked files."""
    diff = ("diff", "--name-only", "-z", "--no-ext-diff", "--no-textconv", "--no-renames")
    specs = ("--", *(os.path.relpath(os.path.join(cwd, path), boundary) for path in operands))
    if subcommand == "merge":
        yield from _git_merge_changed_paths(boundary, args, branch_base_ref, (*diff, "--ignore-submodules=none"))
    elif subcommand == "commit":
        yield from _git_paths(boundary, *diff, "--cached", "--")
        if operands or any(
            option in ("-a", "--all", "--include") for option, _ in _scan_git_args("commit", args)
        ):
            yield from _git_paths(boundary, *diff, *specs)
    elif subcommand == "add":
        yield from _git_paths(boundary, *diff, *specs)
        excludes = () if "-f" in args or "--force" in args else ("--exclude-standard",)
        yield from _git_paths(boundary, "ls-files", "-z", "--others", *excludes, *specs)
    elif subcommand == "restore":
        if source:
            yield from _git_paths(boundary, *diff, "--end-of-options", source, *specs)
            yield from _git_paths(boundary, *diff, "--cached", "--end-of-options", source, *specs)
        else:
            yield from _git_paths(boundary, *diff, *specs)
            if "--staged" in args or "-S" in args:
                yield from _git_paths(boundary, *diff, "--cached", *specs)
    elif "--soft" not in args:
        if operands and "--" not in args:
            # Git accepts both 'reset <tree>' and 'reset <path>'.
            if _git_paths(boundary, "rev-parse", "--verify", "--quiet", "--end-of-options", source + "^{tree}",
                          missing_ok=True):
                specs = ("--", *specs[2:])
            else:
                source = ""
        revision = ("--end-of-options", source or "HEAD")
        yield from _git_paths(boundary, *diff, "--cached", *revision, *specs)
        if set(args) & {"--hard", "--merge", "--keep"}:
            yield from _git_paths(boundary, *diff, *revision, *specs)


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


def _branch_write_denial(
    raw: str, boundary: str, paths: ProtectedPaths, scope: BranchWriteScope,
) -> str:
    if reason := _path_denial(raw, paths, boundary, True, write=True):
        return reason
    if paths.touches_slice_worktree(raw) or touches_named_slice(raw):
        return SLICE_WORKTREE_WRITE_DENY
    if scope.outside_allow(raw, boundary):
        return _OUTSIDE_ALLOW
    if touches_protected_globs(raw, boundary, scope.protect):
        return _BRANCH_GLOB_DENY
    return ""


def _branch_write_targets(
    program: str, args: tuple[str, ...], cwd: str, boundary: str, paths: ProtectedPaths,
) -> Iterator[str]:
    operands = []
    literal = False
    for arg in args:
        if arg == "--" and not literal:
            literal = True
        elif not literal and arg.startswith("-") and arg != "-":
            flags = _CHILD_WRITE_FLAGS[program]
            if arg not in flags and (arg.startswith("--") or any("-" + flag not in flags for flag in arg[1:])):
                raise ValueError("File command option is outside the branch write policy.")
        elif not arg:
            raise ValueError("File commands require explicit targets.")
        else:
            operands.append(absolute(arg, cwd, paths.home))
    if program in {"cp", "mv"}:
        if len(operands) < 2:
            raise ValueError("File transfer requires explicit source and destination paths.")
        destination = operands.pop()
        for source in operands:
            if reason := _path_denial(source, paths, boundary, True, write=program == "mv"):
                raise ValueError(reason)
            target = os.path.join(destination, os.path.basename(os.path.normpath(source))) if (
                os.path.isdir(destination)
            ) else destination
            yield target
            if program == "mv":
                yield source
            for child in mutation_descendants(source):
                if program == "mv":
                    yield child
                yield os.path.join(target, os.path.relpath(child, source))
                if program == "cp" and os.path.isdir(destination) and source.endswith(os.sep):
                    yield os.path.join(destination, os.path.relpath(child, source))
    else:
        if not operands and program != "tee":
            raise ValueError("File commands require explicit targets.")
        for target in operands:
            yield target
            if program in _REMOVAL:
                yield from mutation_descendants(target)


def _branch_segment_denial(
    parsed: ParsedSegment, boundary: str, paths: ProtectedPaths, mode: BranchLeadMode,
    scope: BranchWriteScope, writes: bool, branch_base_ref: str, branch_gate: BranchGate | None,
) -> str:
    segment, cwd = parsed.segment, parsed.command_cwd
    program, args = parsed.program, parsed.args
    git_subcommand, git_args, git_options = parsed.git_subcommand, parsed.git_args, parsed.git_options
    if scope.role == "deputy" and git_subcommand in _DEPUTY_GIT_DENIED:
        return _DEPUTY_GIT_DENY
    executable = segment.words[segment.assignments:]
    if not segment.literal or segment.separator not in _CONTROL:
        return "Branch locks require inspectable shell commands."
    # A frozen test runner can extend the program set, never the Git or file-write rules.
    shell_gate = parsed.nested_shell and len(args) == 2 and segment.words == parsed.words
    if (branch_gate and mode == "child_wt" and program and not parsed.bbx and not writes
            and (program not in _BRANCH_BUILTINS or shell_gate)
            and branch_gate(segment, cwd)):
        return ""
    if segment.assignments or executable and executable[0] != program:
        return "Branch locks require inspectable shell commands."
    if mode == "repo_readonly" and segment.redirects:
        return "The repository is read-only for the branch lock."
    if program == "git":
        git_cwd = _branch_git_cwd(git_options, cwd, boundary, paths)
        if _git_external_option(git_args) or git_subcommand == "cat-file" and any(
            flag in ("--filters", "--follow-symlinks") for flag in git_args
        ):
            return "Git execution options are outside the branch policy."
        if git_subcommand in _GIT_READ:
            if mode == "repo_readonly" and git_subcommand == "status" and "--no-optional-locks" not in git_options:
                return "Repository status requires git --no-optional-locks status."
            return ""
        if mode != "child_wt" or git_subcommand not in _CHILD_GIT_WRITES:
            return "Git operation is outside the branch policy."
        operands, source = _branch_git_paths(git_subcommand, git_args, branch_base_ref)
        inspect_paths = (scope.protect or scope.role == "deputy") and os.path.lexists(os.path.join(boundary, ".git"))
        for operand in operands:
            target = absolute(operand, git_cwd, paths.home)
            reason = _branch_write_denial(target, boundary, paths, scope)
            if reason == _OUTSIDE_ALLOW and inspect_paths and git_subcommand == "add" and os.path.isdir(target):
                # Directory pathspecs select files. Check the actual tracked and untracked paths below.
                continue
            if reason:
                return reason
        if git_subcommand == "merge" or inspect_paths:
            try:
                for path in _git_changed_paths(
                    git_subcommand, git_args, git_cwd, boundary, operands, source, branch_base_ref,
                ):
                    if reason := _branch_write_denial(os.path.join(boundary, path), boundary, paths, scope):
                        return reason
            except subprocess.TimeoutExpired:
                return "Git write paths cannot be verified."
    elif program in _SLICE_READONLY_PROGRAMS and not writes and not (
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
        return ""
    elif mode == "child_wt" and program in _CHILD_WRITE_FLAGS:
        for target in _branch_write_targets(program, args, cwd, boundary, paths):
            if os.path.realpath(target) == os.path.realpath(boundary):
                return "File commands must target a child of the branch checkout."
            if reason := _branch_write_denial(target, boundary, paths, scope):
                return reason
    elif program and not (mode == "child_wt" and program == "cd"):
        return "Shell program is outside the branch policy."
    return ""


def _operand_denial(
    parsed: ParsedSegment, cwd: str, git_cwd: str, paths: ProtectedPaths, boundary: str,
    worker: bool, *, writes: bool, slice_write: bool,
) -> str:
    program, args, command_cwd = parsed.program, parsed.args, parsed.command_cwd
    if slice_write and paths.touches_slice_worktree(git_cwd, patterns=True):
        return SLICE_WORKTREE_WRITE_DENY
    if paths.protect_slice_worktrees and program == "cp" and any(
        paths.touches_slice_worktree(target, patterns=True) for target in _copy_targets(args, command_cwd, paths)
    ):
        return SLICE_WORKTREE_WRITE_DENY
    for path in parsed.operand_paths(cwd, git_cwd, paths):
        if reason := _path_denial(path, paths, boundary, worker, write=writes, patterns=True):
            return reason
        if slice_write and paths.touches_slice_worktree(path, patterns=True):
            return SLICE_WORKTREE_WRITE_DENY
    if slice_write and any(
        paths.contains_slice_worktrees(absolute(operand, command_cwd, paths.home), patterns=True)
        for operand in _directory_mutation_operands(program, args)
    ):
        return SLICE_WORKTREE_WRITE_DENY
    return ""


def _redirect_denial(
    segment: ShellCommand, cwd: str, paths: ProtectedPaths, boundary: str, worker: bool, readonly: bool,
    branch_lead_mode: BranchLeadMode, branch_scope: BranchWriteScope,
) -> str:
    for operator, word in segment.redirects:
        if branch_lead_mode and ("<<" in operator or not word):
            return "Branch locks require literal redirect paths."
        output = ">" in operator
        if readonly and (output or not word):
            return "Read-only approvals cannot redirect output."
        for path in path_candidates(word, cwd, paths.home):
            if reason := _path_denial(path, paths, boundary, worker, write=output, patterns=True):
                return reason
            if output and paths.touches_slice_worktree(path, patterns=True):
                return SLICE_WORKTREE_WRITE_DENY
            if output and branch_lead_mode == "child_wt":
                if reason := _branch_write_denial(path, boundary, paths, branch_scope):
                    return reason
    return ""


_RPC_LOCAL_GIT = _CHILD_GIT_WRITES | {
    "switch", "checkout", "branch", "bisect", "read-tree", "update-ref", "rm", "mv", "clean", "stash",
}
_RPC_PROGRAMS = _SLICE_READONLY_PROGRAMS.union(_CHILD_WRITE_FLAGS) | {
    "cd", "jq", "cut", "tr", "sort", "uniq",
}


def _rpc_git_admin_denied(cwd: str, paths: ProtectedPaths, policy: TurnSandboxPolicy, writes: bool) -> bool:
    if policy.git_dir_access == "none" or not contained(cwd, policy.cwd):
        return True
    # Git discovers .git upwards from its effective -C directory. Read-only roles
    # may use metadata implicitly, while explicit .git operands remain restricted.
    protected = ProtectedPaths(paths.home, paths.roots, readonly_roots=paths.readonly_roots)
    for start in map(Path, path_forms(cwd)):
        for folder in (start, *start.parents):
            admin = folder / ".git"
            if not contained(str(admin), policy.cwd) or protected.touches(
                str(admin), include_ancestors=True, write=writes,
            ):
                return True
            # Only the OCC-bound worktree has an independently verified gitfile.
            if admin.is_file() and not (policy.graph_dir and str(folder) == policy.cwd):
                return True
            if os.path.lexists(admin / "commondir"):
                return True
            if str(folder) == policy.cwd:
                break
    if policy.graph_dir:
        store = os.path.join(policy.graph_dir, ".git")
        if not contained(store, policy.graph_dir) or protected.touches(store, include_ancestors=True, write=writes):
            return True
    return False


def _rpc_command_denial(parsed: ParsedSegment, policy: TurnSandboxPolicy) -> CommandCheck | None:
    program, segment = parsed.program, parsed.segment
    if program == "jj" and not policy.allow_jj:
        return CommandCheck("The host OCC manages the workspace. Do not run jj.", rule="guard:rpc.jj_denied")
    if program == "git":
        subcommand = parsed.git_subcommand
        if (
            subcommand not in _GIT_READ and (not policy.allow_git_write or subcommand not in _RPC_LOCAL_GIT)
            or any(option.directory is None for option in git_overrides(parsed.git_options))
            or _git_external_option(parsed.git_args)
            or subcommand == "cat-file" and _flag_present(parsed.git_args, frozenset({"--filters", "--follow-symlinks"}))
        ):
            return CommandCheck(
                "Git operation is outside this turn. Workers must report changes in deliverables.",
                rule="guard:rpc.git_write_denied",
            )
        if subcommand == "bisect" and "run" in parsed.git_args:
            return CommandCheck("Cannot approve external bisect commands.", rule="guard:rpc.escalation_denied")
    if (
        not segment.literal or segment.assignments or segment.separator not in _CONTROL
        or segment.words != parsed.words or parsed.words and "/" in parsed.words[0]
        or program and program not in _RPC_PROGRAMS and program not in {"git", "jj"} and not parsed.nested_shell
        or parsed.nested_shell and len(parsed.args) != 2
        or any(arg.startswith("-") and "/" in arg.partition("=")[0] for arg in parsed.args)
        or program == "find" and _flag_present(parsed.args, _FIND_MUTATING_ACTIONS)
        or program == "rg" and _flag_present(parsed.args, _RG_EXEC_OPTIONS)
        or program == "file" and any(arg.startswith("-") for arg in parsed.args)
        or program == "sort" and any(arg.startswith(("--compress", "-o")) for arg in parsed.args)
        or program == "uniq" and len(parsed.args) > 1
        or program in {"printf", "test", "["} and "-v" in parsed.args
        or any(not word or "<<" in op for op, word in segment.redirects)
    ):
        return CommandCheck("Command cannot be confined to the turn policy.", rule="guard:rpc.escalation_denied")
    return None


def _worker_denial(
    parsed: ParsedSegment, paths: ProtectedPaths, boundary: str, readonly: bool, writes: bool, requires_approval: bool,
) -> str:
    program, args = parsed.program, parsed.args
    segment, words = parsed.segment, parsed.words
    if requires_approval or parsed.bbx:
        return "This command requires the coordinator or a direct, bound BBX invocation."
    if program in _REMOVAL:
        roots = paths.turn.writable_roots if paths.turn else (boundary or paths.checkout,)
        operands = args[args.index("--") + 1:] if "--" in args else tuple(arg for arg in args if not arg.startswith("-"))
        for operand in operands:
            target = absolute(operand, parsed.command_cwd, paths.home)
            if not any(contained(target, root) and os.path.realpath(target) != os.path.realpath(root) for root in roots):
                return "Removal must target a child of a writable root."
    if readonly and (
        not segment.literal
        or segment.separator not in _CONTROL
        or segment.assignments
        or "/" in (words[0] if words else "")
        or writes
        or program in SHELLS and not parsed.nested_shell
        or program in (".", "eval", "source")
        or program == "rg" and _flag_present(args, _RG_EXEC_OPTIONS)
    ):
        return "Read-only approvals disallow write operations or unverifiable shell syntax."
    return ""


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
    branch_scope: BranchWriteScope = BranchWriteScope(),
    branch_gate: BranchGate | None = None,
    branch_lead_mode: BranchLeadMode = "",
    branch_base_ref: str = "refs/heads/main",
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
    if parsed.bbx and paths.require_direct_bbx:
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
                parsed, boundary, paths, branch_lead_mode, branch_scope, writes, branch_base_ref, branch_gate,
            )
        except (OSError, ValueError) as exc:
            return CommandCheck(str(exc), rule="guard:host.branch_protect"), here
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
            parsed, cwd, git_cwd, paths, boundary, worker, writes=writes, slice_write=slice_write,
        ):
            return CommandCheck(reason, rule=path_rule), here
    if rpc_policy and program in _CHILD_WRITE_FLAGS:
        try:
            for target in _branch_write_targets(program, args, command_cwd, boundary, paths):
                if paths.touches(target, include_ancestors=True, write=True):
                    return CommandCheck("File command leaves the turn sandbox.", rule=path_rule), here
        except ValueError:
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
            split_commands(args[1], paths.home), command_cwd, paths, source=args[1],
            boundary=boundary, worker=worker, readonly=readonly, depth=depth + 1,
            branch_scope=branch_scope, branch_lead_mode=branch_lead_mode, branch_base_ref=branch_base_ref,
            branch_gate=branch_gate,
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
        operands = args[1:] if args[:1] == ("--",) else args
        if not segment.literal or len(operands) > 1 or (operands and operands[0].startswith("-")):
            if boundary or readonly or rpc_policy:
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
    return result, here


def _expand_bound_word(word: str, bindings: dict[str, str]) -> str:
    def double_quoted(match: re.Match[str]) -> str:
        value = bindings.get(match[1] or match[2] or "")
        return match[0] if value is None else value.translate(_DOUBLE_QUOTE_ESCAPES)

    def expand(match: re.Match[str]) -> str:
        if match[0].startswith('"'):
            return _DOUBLE_VARIABLES.sub(double_quoted, match[0])
        value = bindings.get(match[1] or match[2] or "")
        if not value or any(char.isspace() or char in "*?[" for char in value):
            return match[0]
        return quote(value)

    return _WORD_VARIABLES.sub(expand, word)


def _expand_segment(
    source: str,
    start: int,
    end: int,
    words: list[re.Match[str]],
    segment: ShellCommand,
    home: Path,
    bindings: dict[str, str],
    assignment_export: bool,
) -> ShellCommand:
    sequential = bool(segment.words) and segment.assignments == len(segment.words) and not segment.redirects
    cursor = start
    fragments = []
    exported: list[str] = []
    for index, token in enumerate(words):
        raw = token[0]
        word = _expand_bound_word(raw, bindings) if bindings else raw
        if sequential:
            _bind_assignment(word, bindings, home)
        elif assignment_export and index:
            exported.append(word)
        if word != raw:
            fragments.extend((source[cursor:token.start()], word))
            cursor = token.end()
    for word in exported:
        _bind_assignment(word, bindings, home)
    if not fragments:
        return segment
    fragments.append(source[cursor:end])
    expanded = split_commands("".join(fragments), home)[0]
    return replace(expanded, separator=segment.separator)


def _bind_assignment(word: str, bindings: dict[str, str], home: Path) -> None:
    assignment, literal = _decode_word(word, home)
    name, _, value = assignment.partition("=")
    if literal:
        bindings[name] = value
    else:
        bindings.pop(name, None)


def _bound_segments(
    source: str, segments: list[ShellCommand], home: Path, *, env: Mapping[str, str] | None = None,
) -> Iterator[set[tuple[ShellCommand, bool]]]:
    """Expand the visible words under each possible set of shell bindings."""
    tokens = iter(_TOKEN.finditer(source))
    states: set[tuple[tuple[frozenset[tuple[str, str]], ...], bool | None]] = {((frozenset((env or {}).items()),), None)}
    start = 0
    previous = ""
    for segment in segments:
        end = len(source)
        raw_words = []
        for token in tokens:
            if token.lastgroup == "separator":
                end = token.start()
                break
            if token.lastgroup == "word" and token[0] != "\\\n":
                raw_words.append(token)
        separator = segment.separator
        raw = tuple(token[0] for token in raw_words)
        assignment_export = (
            len(raw) > 1 and raw[0] == "export" and not segment.redirects
            and all(_ASSIGNMENT.match(word.replace("\\\n", "")) for word in raw[1:])
        )
        continuation = separator == "\n" and previous in {"&&", "||"} and not raw and not segment.redirects
        variants = set()
        next_states = set()
        for scopes, status in states:
            bindings = dict(scopes[-1])
            expanded = _expand_segment(source, start, end, raw_words, segment, home, bindings, assignment_export)
            variants.add((expanded, assignment_export and expanded.literal))
            # Continue the same conditional across a newline following && or ||.
            if continuation:
                next_states.add((scopes, status))
                continue
            skipped = (previous == "&&" and status is False) or (previous == "||" and status is True)
            if not skipped:
                if previous != "|" and separator not in {"|", "&"}:
                    scopes = scopes[:-1] + (frozenset(bindings.items()),)
                status = None
                if previous != "|" and segment.literal and not segment.redirects and raw in {("true",), ("false",)}:
                    status = raw == ("true",)
            if separator == "(":
                scopes += (scopes[-1],)
            elif separator == ")" and len(scopes) > 1:
                scopes = scopes[:-1]
            if separator not in {"&&", "||"}:
                next_states.add((scopes, None))
            elif status is None:
                next_states.update(((scopes, True), (scopes, False)))
            else:
                next_states.add((scopes, status))
        if len(next_states) > SHELL_MAX_BINDING_STATES:
            yield set()
            return
        yield variants
        states = next_states
        start = end + len(separator)
        if not continuation:
            previous = separator


def inspect_shell(
    segments: list[ShellCommand],
    cwd: str,
    paths: ProtectedPaths,
    *,
    source: str | None = None,
    boundary: str = "",
    worker: bool = False,
    readonly: bool = False,
    depth: int = 0,
    branch_scope: BranchWriteScope = BranchWriteScope(),
    branch_gate: BranchGate | None = None,
    branch_lead_mode: BranchLeadMode = "",
    branch_base_ref: str = "refs/heads/main",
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
        git_writes = []
        other_writes = False
        for segment in segments:
            program, *args = segment.words or ("",)
            if program == "git":
                subcommand, _, _ = git_invocation(tuple(args))
                if branch_scope.role == "deputy" and subcommand in _DEPUTY_GIT_DENIED:
                    return _branch_denial(_DEPUTY_GIT_DENY, branch_scope)
                if subcommand in _CHILD_GIT_WRITES:
                    git_writes.append(subcommand)
            other_writes |= program in _CHILD_WRITE_FLAGS or any(">" in op for op, _ in segment.redirects)
        checked_writes = {"merge", "restore", "reset"} if branch_scope.protect or branch_scope.allowed else {"merge"}
        if checked_writes.intersection(git_writes) and (len(git_writes) > 1 or other_writes):
            return CommandCheck("Git merge, restore, and reset require a separate write command to check branch protection.")
    locations = {cwd}
    chain_separators = ("&&", "") if worker else ("&&", ";", "\n", "")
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
        _bound_segments(source, segments, paths.home, env=rpc_policy.env_set if rpc_policy else None)
        if (not worker or rpc_policy) and source is not None
        else ({(segment, False)} for segment in segments)
    )
    segment_variants = list(zip(segments, visible))
    if any(not variants for _, variants in segment_variants):
        return CommandCheck("Too many possible shell variable bindings.")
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
        for location in locations:
            for segment, assignment_export in variants:
                check, possible_cwds = _check_segment(
                    segment, location, paths, boundary, worker, readonly, depth, assignment_export=assignment_export,
                    branch_scope=branch_scope, branch_lead_mode=branch_lead_mode, branch_gate=branch_gate,
                    branch_base_ref=branch_base_ref, head_uncertain=segment_head_uncertain,
                )
                if check.denied:
                    return check
                confirm_reasons = _merge_reasons(confirm_reasons, check.confirm_reasons)
                ask_reasons = _merge_reasons(ask_reasons, check.ask_reasons)
                destinations.update(possible_cwds)
        if original.separator == "&&" and (direct_chain or (direct_tail and index > sequence_end)):
            if index < sequence_end:
                skipped_locations.update(locations)
            locations = destinations
        else:
            locations |= destinations | skipped_locations
            skipped_locations.clear()
        if len(locations | skipped_locations) > SHELL_MAX_WORKING_DIRECTORIES:
            return CommandCheck("Too many possible command working directories.")
    confirm = bool(confirm_reasons)
    ask = bool(ask_reasons) and not confirm
    return CommandCheck(
        confirm=confirm,
        ask=ask,
        confirm_reasons=confirm_reasons,
        ask_reasons=() if confirm else ask_reasons,
    )
