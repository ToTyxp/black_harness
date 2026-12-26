"""Classify visible Git operations and verify writes to the bound branch."""

from __future__ import annotations

from collections.abc import Iterator
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory

from contracts.policies.guard_policy import get_guard_policy
from contracts.primitives.runtime_env import clean_git_env, resolve_cache_dir
from vocab.ids import COMMIT_OID_RE, HEADS_PREFIX, short_branch_name

from ._file_policy import BranchCommand, _OUTSIDE_ALLOW, _branch_write_denial, _path_denial
from ._git_scan import git_invocation, git_options as scan_git_options, git_overrides
from ._segment import ParsedSegment, program_name
from .defaults import GIT_MUTATION_PROBE_TIMEOUT_SECONDS
from .policy import ProtectedPaths, absolute, contained
from .shell_guard import SHELLS, ShellCommand, visible_execution


_GIT_READ = frozenset({"status", "diff", "log", "show", "rev-parse", "ls-files", "ls-tree", "cat-file"})
_GIT_LOCATION_OPTIONS = frozenset({"--git-dir", "--work-tree"})
_GIT_EXEC_OPTIONS = frozenset({"--ext-diff", "--textconv", "--output", "--exec", "--exec-path"})
_GIT_FORCE_ASK_SUBCOMMANDS = get_guard_policy().host_confirmation.git_force_ask_subcommands
_FEATURE_BRANCH_PREFIX = HEADS_PREFIX + "feat/"
_SAFE_MERGE_FLAGS = frozenset({
    "--ff-only", "--no-ff", "--ff", "--no-edit", "--commit", "--no-commit", "--stat", "--no-stat",
    "-n", "-q", "--quiet", "-v", "--verbose", "--progress", "--no-progress",
})
_NON_EDITING_MERGE_STATE_FLAGS = frozenset({"--abort", "--quit"})
_MERGE_HOOKS = ("pre-merge-commit", "prepare-commit-msg", "commit-msg", "post-merge")
_COMMIT_HOOKS = ("pre-commit", "post-commit")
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
_CHILD_GIT_WRITES = frozenset({"add", "commit", "restore", "reset", "merge"})
_DEPUTY_GIT_DENIED = frozenset({"merge", "rebase", "cherry-pick", "reset", "pull", "push", "replace", "update-ref"})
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
    cwd: str, ref: str, *, continuing: bool = False, allow_disabled_hooks: bool = False, options: tuple[str, ...] = (),
) -> bool:
    branch = short_branch_name(ref)
    if _git_paths(cwd, "config", "--get-all", f"branch.{branch}.mergeOptions", missing_ok=True):
        return False
    if any(option.disables_hooks for option in scan_git_options(options)):
        return True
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
            and _git_merge_config_is_safe(git_cwd, ref, continuing=continuing, options=parsed.git_options)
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
            if worker and option.name.startswith(("-c", "--config-env")):
                raise ValueError("Git global option is outside the branch policy.")
    return cwd, safe_options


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
    subcommand: str, args: tuple[str, ...], branch_base_ref: str, *, literal: bool,
) -> tuple[tuple[str, ...], str]:
    """Resolve inspectable Git pathspecs and the tree used by restore/reset."""
    if subcommand == "merge":
        base_short = short_branch_name(branch_base_ref)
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
    if not literal and any("[" in path or "]" in path for path in operands):
        raise ValueError("Bracket paths require explicit literal pathspecs. Use git --literal-pathspecs add -- '<path>'.")
    if any(not path or path.startswith(":") or any(char in path for char in "*?") for path in operands):
        raise ValueError("Git requires literal pathspecs for branch writes.")
    return tuple(operands), source


def _git_paths(
    boundary: str, *args: str, missing_ok: bool = False, allow_conflicts: bool = False,
    object_directory: Path | None = None, stdin: bytes | None = None,
) -> tuple[str, ...]:
    git = shutil.which("git", path=os.defpath)
    if not git:
        raise ValueError("Git is required to verify branch write paths.")
    env = clean_git_env()
    env.update(GIT_NO_LAZY_FETCH="1", GIT_OPTIONAL_LOCKS="0")
    if object_directory is not None:
        env["GIT_OBJECT_DIRECTORY"] = str(object_directory)
    result = subprocess.run(
        (git, "--no-pager", "--literal-pathspecs", "-c", "core.fsmonitor=false", *args), cwd=boundary, env=env,
        stdin=subprocess.DEVNULL if stdin is None else None, input=stdin, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        timeout=GIT_MUTATION_PROBE_TIMEOUT_SECONDS, check=False,
    )
    if result.returncode == 1 and missing_ok:
        return ()
    if result.returncode and not (result.returncode == 1 and allow_conflicts):
        raise ValueError("Git write paths cannot be verified.")
    return tuple(os.fsdecode(path) for path in result.stdout.split(b"\0") if path)


def _check_merge_attributes(
    boundary: str, paths: set[str], *sources: tuple[str, ...], objects: Path | None = None,
) -> None:
    # Probe all tracked names, including unchanged files selected by a changed attributes file.
    names = sorted(paths)
    data = b"".join(os.fsencode(path) + b"\0" for path in names)
    for source in sources:
        values = _git_paths(
            boundary, "check-attr", "-z", "--stdin", *source, "filter", "merge",
            object_directory=objects, stdin=data,
        )
        if len(values) != 6 * len(names):
            raise ValueError("Git merge attributes cannot be verified.")
        for index, path in enumerate(names):
            first, attr, driver, second, merge, strategy = values[index * 6:index * 6 + 6]
            if (first, attr, second, merge) != (path, "filter", path, "merge"):
                raise ValueError("Git merge attributes cannot be verified.")
            if driver not in {"unset", "unspecified"} or strategy not in {
                "set", "unset", "unspecified", "text", "binary", "union",
            }:
                raise ValueError("External Git filter or merge attributes are outside the branch policy.")


def _git_merge_changed_paths(
    boundary: str, args: tuple[str, ...], base_ref: str, diff: tuple[str, ...], options: tuple[str, ...],
) -> Iterator[str]:
    if not os.path.lexists(os.path.join(boundary, ".git")):
        raise ValueError("Git merge requires a registered Git checkout.")
    ref, = _git_paths(boundary, "symbolic-ref", "--quiet", "HEAD")
    continuing = args == ("--continue",)
    if not _git_merge_config_is_safe(
        boundary, ref.removesuffix("\n"), continuing=continuing, allow_disabled_hooks=True, options=options,
    ):
        raise ValueError("Check merge options and disable hooks with git -c core.hooksPath=/dev/null merge ...")
    if _git_paths(
        boundary, "config", "--get-regexp",
        r"^(pull\.twohead|merge\.(autostash|renormalize|default|.+\.driver))$",
        missing_ok=True,
    ):
        raise ValueError("Git merge configuration is outside the branch policy.")
    paths = set(_git_paths(boundary, "ls-files", "--cached", "-z"))
    paths.update(_git_paths(boundary, "ls-tree", "-r", "--name-only", "-z", "HEAD"))
    if continuing or args == ("--abort",):
        _check_merge_attributes(boundary, paths, (), ("--cached",), ("--source=HEAD",))
        autostash, = _git_paths(boundary, "rev-parse", "--path-format=absolute", "--git-path", "MERGE_AUTOSTASH")
        if os.path.lexists(autostash.removesuffix("\n")):
            raise ValueError("Git merge autostash is outside the branch policy.")
        if continuing:
            merge_head, = _git_paths(boundary, "rev-parse", "--path-format=absolute", "--git-path", "MERGE_HEAD")
            try:
                with Path(merge_head.removesuffix("\n")).open(encoding="ascii") as pending:
                    target = pending.read(66).removesuffix("\n")
                if not COMMIT_OID_RE.fullmatch(target):
                    raise ValueError("Invalid MERGE_HEAD.")
                _git_paths(boundary, "merge-base", "--is-ancestor", target, base_ref)
            except (OSError, ValueError):
                raise ValueError("Git MERGE_HEAD must be an ancestor of the frozen base branch.") from None
        yield from _git_paths(boundary, *diff, "--cached", "--")
        yield from _git_paths(boundary, *diff, "--")
        return

    base_short = short_branch_name(base_ref)
    if _git_paths(boundary, "rev-parse", "--symbolic-full-name", "--verify", "--end-of-options", base_short) != (
        base_ref + "\n",
    ):
        raise ValueError("Git merge target must resolve to the frozen base branch.")
    target, = _git_paths(boundary, "rev-parse", "--verify", base_ref + "^{commit}")
    target = target.removesuffix("\n")
    paths.update(_git_paths(boundary, "ls-tree", "-r", "--name-only", "-z", target))
    sources = ((), ("--cached",), (f"--source={target}",))
    _check_merge_attributes(boundary, paths, *sources)
    bases, = _git_paths(boundary, "merge-base", "--all", "HEAD", target)
    for base in bases.splitlines():
        yield from _git_paths(boundary, *diff, base, target, "--")

    # Merge-tree writes its result objects, so only its temporary object store is writable.
    objects, = _git_paths(boundary, "rev-parse", "--path-format=absolute", "--git-path", "objects")
    if "\n" in objects.removesuffix("\n"):
        raise ValueError("Git object directory cannot be verified.")
    root = resolve_cache_dir("bbx-guard")
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="bbx-merge-probe-", dir=root) as directory:
        probe_objects = Path(directory)
        (probe_objects / "info").mkdir()
        (probe_objects / "info/alternates").write_bytes(os.fsencode(objects))
        tree, *conflicts = _git_paths(
            boundary, "merge-tree", "--write-tree", "--no-messages", "-z", "HEAD", target,
            allow_conflicts=True, object_directory=probe_objects,
        )
        if not COMMIT_OID_RE.fullmatch(tree):
            raise ValueError("Git merge result tree cannot be verified.")
        changed = _git_paths(boundary, *diff, "HEAD", tree, "--", object_directory=probe_objects)
        conflict_paths = []
        for entry in conflicts:
            _, separator, path = entry.partition("\t")
            if not separator or not path:
                raise ValueError("Git merge conflict paths cannot be verified.")
            conflict_paths.append(path)
        generated = set(changed).union(conflict_paths) - paths
        if generated:
            _check_merge_attributes(boundary, generated, *sources)
        _check_merge_attributes(boundary, paths | generated, (f"--source={tree}",), objects=probe_objects)
        yield from changed
        yield from conflict_paths


def _git_changed_paths(
    subcommand: str, args: tuple[str, ...], cwd: str, boundary: str, operands: tuple[str, ...], source: str,
    branch_base_ref: str, options: tuple[str, ...],
) -> Iterator[str]:
    """Inspect paths affected without a literal target, including deleted tracked files."""
    diff = ("diff", "--name-only", "-z", "--no-ext-diff", "--no-textconv", "--no-renames")
    # Git resolves its working directory before interpreting relative pathspecs.
    physical_cwd, root = os.path.realpath(cwd), os.path.realpath(boundary)
    specs = ("--", *(os.path.relpath(os.path.join(physical_cwd, path), root) for path in operands))
    if subcommand == "merge":
        yield from _git_merge_changed_paths(boundary, args, branch_base_ref, (*diff, "--ignore-submodules=none"), options)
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


def branch_git_denial(parsed: ParsedSegment, context: BranchCommand) -> str:
    boundary, paths, scope = context.boundary, context.paths, context.scope
    mode, branch_base_ref, cwd = context.mode, context.base_ref, parsed.command_cwd
    git_subcommand, git_args, git_options = parsed.git_subcommand, parsed.git_args, parsed.git_options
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
    operands, source = _branch_git_paths(
        git_subcommand, git_args, branch_base_ref,
        literal=parsed.literal_pathspecs,
    )
    inspect_paths = bool(scope.reserved) or (
        (scope.protect or scope.role == "deputy") and os.path.lexists(os.path.join(boundary, ".git"))
    )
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
                git_subcommand, git_args, git_cwd, boundary, operands, source, branch_base_ref, git_options,
            ):
                if reason := _branch_write_denial(os.path.join(boundary, path), boundary, paths, scope):
                    return reason
        except subprocess.TimeoutExpired:
            return "Git write paths cannot be verified."
    return ""
