"""Scan Git global options without treating their values as independent flags."""

from collections.abc import Iterator
from typing import NamedTuple


_GIT_VALUE_OPTIONS = frozenset({"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env", "--super-prefix"})
_SAFE_OPTIONS = frozenset({"--no-pager", "--literal-pathspecs", "--no-optional-locks"})


class GitOption(NamedTuple):
    index: int
    name: str
    value: str | None

    @property
    def disables_hooks(self) -> bool:
        return self.name == "-c" and self.value == "core.hooksPath=/dev/null"

    @property
    def end(self) -> int:
        return self.index + (2 if self.value is not None else 1)

    @property
    def directory(self) -> str | None:
        """None marks a different option. An empty -C is a no-op for cwd resolution."""
        return self.value if self.name == "-C" else None


def git_options(args: tuple[str, ...]) -> Iterator[GitOption]:
    index = 0
    while index < len(args) and args[index].startswith("-"):
        name = args[index]
        value = None
        if name in _GIT_VALUE_OPTIONS:
            value = args[index + 1] if index + 1 < len(args) else ""
        option = GitOption(index, name, value)
        yield option
        index = option.end


def git_invocation(args: tuple[str, ...]) -> tuple[str, tuple[str, ...], tuple[str, ...]]:
    """Separate global options, padding a missing value with the empty string."""
    end = 0
    for option in git_options(args):
        end = option.end
    if end < len(args):
        return args[end], args[end + 1:], args[:end]
    if end > len(args):
        args += ("",)
    return "", (), args


def git_overrides(options: tuple[str, ...]) -> Iterator[GitOption]:
    """Yield each -C and each flag requiring a policy decision, in command order."""
    return (option for option in git_options(options) if option.name not in _SAFE_OPTIONS and not option.disables_hooks)
