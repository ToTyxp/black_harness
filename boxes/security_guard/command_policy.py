"""Apply path, approval, and read-only rules to visible command execution."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, replace
import os
from pathlib import Path
import re
from shlex import quote

from .bbx_command import BBX_NAMES, bbx_words
from .policy import SLICE_WORKTREE_WRITE_DENY, ProtectedPaths, absolute, contained
from .shell_guard import (
    SHELL_EVAL, SHELLS, ShellCommand, _ASSIGNMENT, _TOKEN, _decode_word, git_invocation, path_candidates,
    split_commands, visible_execution,
)


ASK_BBX = frozenset({"update-spec"})
FORCE_ASK_BBX = frozenset({"merge-main"})
_RELEASE_SCRIPTS = frozenset({"publish-release.sh", "publish-plugin-release.sh"})
_HOST_PROGRAMS = frozenset({"sudo", "su", "launchctl", "security", "osascript"})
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
_GIT_SAFE_OPTIONS = frozenset({"--no-pager", "--literal-pathspecs", "--no-optional-locks"})
_GIT_LOCATION_OPTIONS = frozenset({"--git-dir", "--work-tree"})
_GIT_EXEC_OPTIONS = frozenset({"--ext-diff", "--textconv", "--output", "--exec", "--exec-path"})
_GIT_FORCE_ASK_SUBCOMMANDS = frozenset({
    "merge", "pull", "rebase", "cherry-pick", "reset", "update-ref", "read-tree", "am",
    "filter-branch", "filter-repo", "replace",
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


def _program(word: str, cwd: str, paths: ProtectedPaths) -> str:
    return os.path.basename(os.path.expandvars(word)) if "/" not in word else os.path.basename(
        os.path.realpath(absolute(word, cwd, paths.home))
    )


def _path_denial(
    raw: str,
    paths: ProtectedPaths,
    boundary: str,
    worker: bool,
    *,
    write: bool = False,
    patterns: bool = False,
) -> str:
    if paths.touches(raw, include_ancestors=write, git_admin=worker, patterns=patterns):
        return "Command touches a protected path."
    if boundary and not contained(raw, boundary) and (write or not paths.is_readonly_allowed(raw)):
        return "Command path is outside the locked checkout."
    return ""


def _git_cwd(
    options: tuple[str, ...], cwd: str, paths: ProtectedPaths, boundary: str, worker: bool, readonly: bool,
) -> tuple[str, bool]:
    safe_options = True
    flags = iter(options)
    for option in flags:
        if option == "-C":
            value = next(flags, "")
            if value:
                cwd = absolute(value, cwd, paths.home)
                if reason := _path_denial(cwd, paths, boundary, worker):
                    raise ValueError(reason)
        elif option not in _GIT_SAFE_OPTIONS:
            safe_options &= option.partition("=")[0] in _GIT_LOCATION_OPTIONS
            if worker and readonly:
                raise ValueError("Git global option is outside the read-only policy.")
            if option in _GIT_LOCATION_OPTIONS | {"-c", "--namespace", "--config-env", "--super-prefix"}:
                next(flags, None)
    return cwd, safe_options


def _writes_files(program: str, args: tuple[str, ...], git_subcommand: str) -> bool:
    if program in _WRITE_COMMANDS:
        return True
    if program == "git":
        return git_subcommand not in _GIT_READ or _git_external_option(args)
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
) -> tuple[CommandCheck, tuple[str, ...]]:
    here = (cwd,)
    words, directories = visible_execution(segment)
    command_cwd = cwd
    for directory in directories:
        command_cwd = absolute(os.path.expandvars(directory), command_cwd, paths.home)
        if reason := _path_denial(command_cwd, paths, boundary, worker):
            return CommandCheck(reason), here
    program = _program(words[0], command_cwd, paths) if words else ""
    args = words[1:]
    git_subcommand, git_args, git_options = git_invocation(args) if program == "git" else ("", (), ())
    shell_argv = tuple(arg for arg in args if not arg.startswith("-")) if program in SHELLS else ()
    script, _ = bbx_words(shell_argv or words)
    bbx = bool(script) and (
        os.path.basename(script[0]) in BBX_NAMES or _program(script[0], command_cwd, paths) in BBX_NAMES
    )
    bbx_subcommand = script[1] if bbx and len(script) > 1 else ""
    ask = bbx_subcommand in ASK_BBX
    confirmation = (
        program in _HOST_PROGRAMS | _RELEASE_SCRIPTS
        or bool(shell_argv and _program(shell_argv[0], command_cwd, paths) in _RELEASE_SCRIPTS)
        or git_subcommand == "push"
        or not worker and program == "git" and _is_destructive_git(git_subcommand, git_args)
        or bbx_subcommand in FORCE_ASK_BBX
        or bbx_subcommand == "gc" and "--apply" in script[2:]
    )
    try:
        git_cwd, safe_git_options = _git_cwd(git_options, command_cwd, paths, boundary, worker, readonly)
    except ValueError as exc:
        return CommandCheck(str(exc)), here
    if reason := _path_denial(cwd, paths, boundary, worker):
        return CommandCheck(reason), here
    writes = _writes_files(program, git_args if program == "git" else args, git_subcommand)
    nested_shell = program in SHELLS and len(args) >= 2 and SHELL_EVAL.fullmatch(args[0])
    slice_write = (
        not worker and paths.protect_slice_worktrees and program and program not in {"cd", "cp"}
        and not assignment_export
        and not (nested_shell and depth < 3)
        and not _slice_readonly(program, args, writes, git_subcommand, git_args, safe_git_options)
    )
    if slice_write and paths.touches_slice_worktree(git_cwd, patterns=True):
        return CommandCheck(SLICE_WORKTREE_WRITE_DENY), here
    if not worker and paths.protect_slice_worktrees and program == "cp" and any(
        paths.touches_slice_worktree(target, patterns=True) for target in _copy_targets(args, command_cwd, paths)
    ):
        return CommandCheck(SLICE_WORKTREE_WRITE_DENY), here
    for index, word in enumerate(segment.words):
        # Git's subcommand operands use its own working directory. Shell redirects use the shell cwd.
        base = git_cwd if git_subcommand and index >= len(segment.words) - len(git_args) else command_cwd
        if index < len(segment.words) - len(words):
            base = cwd
        for path in path_candidates(word, base, paths.home):
            if reason := _path_denial(path, paths, boundary, worker, write=writes, patterns=True):
                return CommandCheck(reason), here
            if slice_write and paths.touches_slice_worktree(path, patterns=True):
                return CommandCheck(SLICE_WORKTREE_WRITE_DENY), here
    if slice_write and any(
        paths.contains_slice_worktrees(absolute(operand, command_cwd, paths.home), patterns=True)
        for operand in _directory_mutation_operands(program, args)
    ):
        return CommandCheck(SLICE_WORKTREE_WRITE_DENY), here
    for operator, word in segment.redirects:
        if readonly and (">" in operator or not word):
            return CommandCheck("Read-only approvals cannot redirect output."), here
        for path in path_candidates(word, cwd, paths.home):
            if reason := _path_denial(path, paths, boundary, worker, write=">" in operator, patterns=True):
                return CommandCheck(reason), here
            if not worker and ">" in operator and paths.touches_slice_worktree(path, patterns=True):
                return CommandCheck(SLICE_WORKTREE_WRITE_DENY), here
    if nested_shell and depth >= 3:
        if worker:
            return CommandCheck("Nested shell evaluation exceeds inspection depth."), here
        confirmation = True
    elif nested_shell:
        nested = inspect_shell(
            split_commands(args[1], paths.home), command_cwd, paths, source=args[1],
            boundary=boundary, worker=worker, readonly=readonly, depth=depth + 1,
        )
        if nested.denied:
            return nested, here
        confirmation |= nested.confirm
        ask |= nested.ask
    if worker:
        if confirmation or ask or bbx:
            return CommandCheck("This command requires the coordinator or a direct, bound BBX invocation."), here
        if program in _REMOVAL:
            root = boundary or paths.checkout
            operands = args[args.index("--") + 1:] if "--" in args else tuple(arg for arg in args if not arg.startswith("-"))
            for operand in operands:
                target = absolute(operand, command_cwd, paths.home)
                if not contained(target, root) or os.path.realpath(target) == os.path.realpath(root):
                    return CommandCheck("Removal must target a child of the checkout."), here
        if readonly and (
            not segment.literal
            or segment.separator not in _CONTROL
            or segment.assignments
            or "/" in (words[0] if words else "")
            or writes
            or program in SHELLS and not nested_shell
            or program in (".", "eval", "source")
            or program == "rg" and _flag_present(args, _RG_EXEC_OPTIONS)
        ):
            return CommandCheck("Read-only approvals disallow write operations or unverifiable shell syntax."), here
    result = CommandCheck(confirm=confirmation, ask=ask and not confirmation)
    if program == "cd":
        operands = args[1:] if args[:1] == ("--",) else args
        if not segment.literal or len(operands) > 1 or (operands and operands[0].startswith("-")):
            if boundary or readonly:
                return CommandCheck("Working directory cannot be determined."), here
            slice_destinations = tuple(
                candidate for operand in operands if not operand.startswith("-")
                for candidate in path_candidates(operand, command_cwd, paths.home)
                if paths.touches_slice_worktree(candidate, patterns=True)
            )
            return result, here + slice_destinations
        cwd = absolute(operands[0] if operands else "~", command_cwd, paths.home)
        if reason := _path_denial(cwd, paths, boundary, worker):
            return CommandCheck(reason), here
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
    source: str, segments: list[ShellCommand], home: Path,
) -> Iterator[set[tuple[ShellCommand, bool]]]:
    """Expand the visible words under each possible set of shell bindings."""
    tokens = iter(_TOKEN.finditer(source))
    states: set[tuple[tuple[frozenset[tuple[str, str]], ...], bool | None]] = {((frozenset(),), None)}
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
        if len(next_states) > 32:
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
) -> CommandCheck:
    """Check visible commands under possible working directories and bindings."""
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
    confirm = False
    ask = False
    visible = (
        _bound_segments(source, segments, paths.home) if not worker and source is not None
        else ({(segment, False)} for segment in segments)
    )
    for index, (original, variants) in enumerate(zip(segments, visible)):
        if not variants:
            return CommandCheck("Too many possible shell variable bindings.")
        destinations: set[str] = set()
        for location in locations:
            for segment, assignment_export in variants:
                check, possible_cwds = _check_segment(
                    segment, location, paths, boundary, worker, readonly, depth, assignment_export=assignment_export,
                )
                if check.denied:
                    return check
                confirm |= check.confirm
                ask |= check.ask
                destinations.update(possible_cwds)
        if original.separator == "&&" and (direct_chain or (direct_tail and index > sequence_end)):
            if index < sequence_end:
                skipped_locations.update(locations)
            locations = destinations
        else:
            locations |= destinations | skipped_locations
            skipped_locations.clear()
        if len(locations | skipped_locations) > 32:
            return CommandCheck("Too many possible command working directories.")
    return CommandCheck(confirm=confirm, ask=ask and not confirm)
