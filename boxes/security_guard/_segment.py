"""Immutable view of one visible shell command in its effective directory."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
import os

from ._git_scan import git_invocation, git_options as scan_git_options
from .bbx_command import BBX_NAMES, bbx_words
from .policy import ProtectedPaths, absolute
from .shell_guard import SHELL_EVAL, SHELLS, ShellCommand, path_candidates


@dataclass(frozen=True)
class ParsedSegment:
    segment: ShellCommand
    words: tuple[str, ...]
    command_cwd: str
    program: str
    args: tuple[str, ...]
    git_subcommand: str
    git_args: tuple[str, ...]
    git_options: tuple[str, ...]
    shell_argv: tuple[str, ...]
    script: tuple[str, ...]
    bbx: bool

    @property
    def bbx_subcommand(self) -> str:
        return self.script[1] if self.bbx and len(self.script) > 1 else ""

    @property
    def literal_pathspecs(self) -> bool:
        return any(option.name == "--literal-pathspecs" for option in scan_git_options(self.git_options))

    @property
    def nested_shell(self) -> bool:
        return self.program in SHELLS and len(self.args) >= 2 and bool(SHELL_EVAL.fullmatch(self.args[0]))

    def operand_paths(self, cwd: str, git_cwd: str, paths: ProtectedPaths) -> Iterator[str]:
        # Wrapper words precede directory changes. Only Git operands use Git's cwd.
        count = len(self.segment.words)
        start = count - len(self.args)
        config_values = {
            start + option.index + 1 for option in scan_git_options(self.git_options) if option.disables_hooks
        }
        for index, word in enumerate(self.segment.words):
            if index in config_values:
                continue
            if index < count - len(self.words):
                base = cwd
            elif self.git_subcommand and index >= count - len(self.git_args):
                base = git_cwd
            else:
                base = self.command_cwd
            yield from path_candidates(word, base, paths.home)


def program_name(word: str, cwd: str, paths: ProtectedPaths) -> str:
    return os.path.basename(os.path.expandvars(word)) if "/" not in word else os.path.basename(
        os.path.realpath(absolute(word, cwd, paths.home))
    )


def parse_segment(
    segment: ShellCommand, words: tuple[str, ...], command_cwd: str, paths: ProtectedPaths,
) -> ParsedSegment:
    program = program_name(words[0], command_cwd, paths) if words else ""
    args = words[1:]
    git_subcommand, git_args, git_options = git_invocation(args) if program == "git" else ("", (), ())
    shell_argv = tuple(arg for arg in args if not arg.startswith("-")) if program in SHELLS else ()
    script, interpreter = bbx_words(shell_argv or words)
    if interpreter and script[:2] == ("-m", "assembly.bbx_cli"):
        script = ("bbx_cli.py", *script[2:])
    bbx = bool(script) and (
        os.path.basename(script[0]) in BBX_NAMES or program_name(script[0], command_cwd, paths) in BBX_NAMES
    )
    return ParsedSegment(
        segment, words, command_cwd, program, args, git_subcommand, git_args, git_options, shell_argv, script, bbx,
    )
