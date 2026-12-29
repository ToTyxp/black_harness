"""Positive file ownership and independent protection globs."""

from collections import deque
from dataclasses import dataclass, field
from functools import lru_cache
import unicodedata


def fold(value: str) -> str:
    return unicodedata.normalize("NFD", value).casefold()


def repo_path(path: str) -> str:
    if (not isinstance(path, str) or not path or len(path) > 4096 or path.startswith("~")
            or "\0" in path or "\\" in path
            or any(p in ("", ".", "..") or len(p) > 255 or len(fold(p)) > 512 for p in path.split("/"))):
        raise ValueError(f"Invalid repository-relative path {path!r}")
    return path


def scope_patterns(patterns):
    if not isinstance(patterns, (list, tuple)) or len(patterns) > 1024:
        raise ValueError("Scope patterns must be a bounded string array")
    result = []
    budget = 65536
    for pattern in patterns:
        if not isinstance(pattern, str) or len(pattern) > 4096:
            raise ValueError("Invalid scope pattern")
        pattern = pattern.strip()
        if pattern.endswith("/"):
            pattern = pattern.rstrip("/") + "/**"
        result.append(repo_path(pattern))
        budget -= max(len(pattern), len(fold(pattern)))
        if budget < 0:
            raise ValueError("Scope patterns too large")
    return result


def is_metadata_path(path: str) -> bool:
    return any(fold(part) in (".git", ".jj", ".task-tmp") for part in path.split("/"))


@dataclass(frozen=True)
class ScopeAtom:
    dirs: tuple[str, ...]
    leaf: str | None  # None owns only strict descendants.
    # Spelling helps construct witnesses without changing ownership equality.
    raw_dirs: tuple[str, ...] = field(default=(), compare=False)
    raw_leaf: str | None = field(default=None, compare=False)


Scope = tuple[ScopeAtom, ...]


def compile_scope(patterns, *, allow_brackets: bool = True) -> Scope:
    """Compile ownership patterns with literal brackets, optionally rejecting '['."""
    atoms = []
    for pattern in scope_patterns(patterns):
        *dirs, leaf = fold(pattern).split("/")
        if ((not allow_brackets and "[" in pattern)
                or any(c in part for part in dirs for c in "*?")
                or (dirs and "*" in leaf and "?" in leaf)):
            raise ValueError(f"Unsupported write scope: {pattern!r}")
        *raw_dirs, raw_leaf = pattern.split("/")
        atoms.append(ScopeAtom(tuple(dirs), None if leaf == "**" else leaf,
                               tuple(raw_dirs), None if leaf == "**" else raw_leaf))
    return tuple(atoms)


def _wildcard(text, tokens, units=None, *, protection=False):
    """Track all reachable folded offsets after each token."""
    offsets = {0}
    for token in tokens:
        if token == "*":
            offsets = set(range(min(offsets), len(text) + 1))
        elif isinstance(token, _Class):
            offsets = {i + len(units[i]) for i in offsets if i in units and token.accepts(units[i])}
        elif token == "?":
            following = {i + 1 for i in offsets if i < len(text)}
            if protection:
                following.update(i + len(units[i]) for i in offsets if i in units)
            offsets = following
        else:
            offsets = {i + 1 for i in offsets if i < len(text) and text[i] == token}
        if not offsets:
            return False
    return len(text) in offsets


def _hit(parts, atom):
    n = len(atom.dirs)
    if len(parts) <= n or parts[:n] != atom.dirs:
        return False
    if atom.leaf is None:
        return True
    if len(parts) != n + 1:
        return False
    if not n or not any(c in atom.leaf for c in "*?"):
        return parts[n] == atom.leaf
    return _wildcard(parts[n], atom.leaf)


def allows_path(path: str, scope: Scope) -> bool:
    parts = tuple(fold(repo_path(path)).split("/"))
    return any(_hit(parts, atom) for atom in scope)


def _product_too_large(left, right):
    # Only leaves in the same directory require a wildcard product.
    widths = {}
    for atom in left:
        if atom.dirs and atom.leaf and any(c in atom.leaf for c in "*?"):
            widths[atom.dirs] = widths.get(atom.dirs, 0) + 1 + len(atom.leaf)
    return sum(widths.get(atom.dirs, 0) * (1 + len(atom.leaf or "*")) for atom in right) > 4_000_000


def _covered(atom, outer):
    # A wildcard as data cannot match a literal. Two such segments force
    # subtree coverage. Fixed widths cannot cover an unbounded star.
    probe = atom.dirs + (("*", "*") if atom.leaf is None else (atom.leaf,))
    variable = atom.dirs and atom.leaf and "*" in atom.leaf
    return any(_hit(probe, other) for other in outer
               if not variable or other.leaf is None or "*" in other.leaf)


def scope_contains(outer: Scope, inner: Scope) -> bool:
    if _product_too_large(outer, inner):
        raise ValueError("Write scope product too large")
    return all(_covered(atom, outer) for atom in inner)


def strict_shrink(inner: Scope, outer: Scope) -> bool:
    return bool(inner) and scope_contains(outer, inner) and not scope_contains(inner, outer)


def _common_leaf(a, b):
    """0-1 BFS. Empty, dot and double dot prefixes cannot terminate a file."""
    queue = deque([(0, 0, "")])
    seen = set()
    while queue:
        i, j, word = queue.popleft()
        state = (i, j, word if word in ("", ".", "..") else unicodedata.combining(word[-1]))
        if state in seen:
            continue
        seen.add(state)
        x, y = a[i:i+1], b[j:j+1]
        if not x and not y and word not in ("", ".", ".."):
            return word
        if x == "*":
            queue.appendleft((i + 1, j, word))
        if y == "*":
            queue.appendleft((i, j + 1, word))
        if x and y and (x == y or x in "*?" or y in "*?"):
            char = x if x not in "*?" else y if y not in "*?" else "a"
            # A folded filename has canonically ordered combining marks.
            if word and unicodedata.combining(word[-1]) > unicodedata.combining(char) > 0:
                continue
            queue.append((i + (x != "*"), j + (y != "*"), word + char))
    return None


def _conflict(a, b):
    if len(a.dirs) > len(b.dirs):
        a, b = b, a
    n = len(a.dirs)
    if a.dirs != b.dirs[:n]:
        return None
    if n < len(b.dirs):
        prefix = b.dirs[:n+1]
        return "/".join(prefix) if _hit(prefix, a) else None
    if not n:
        if None in (a.leaf, b.leaf) or a.leaf == b.leaf:
            return a.leaf or b.leaf or "a"
        return None
    for exact, other in ((a, b), (b, a)):
        if exact.leaf and "*" not in exact.leaf and "?" not in exact.leaf:
            parts = (*exact.dirs, exact.leaf)
            return "/".join(parts) if _hit(parts, other) else None
    leaf = _common_leaf(*sorted((a.leaf or "*", b.leaf or "*")))
    return "/".join((*a.dirs, leaf)) if leaf else None


@lru_cache(maxsize=1)
def _fold_expansions():
    """Index every expanding Unicode scalar by folded width and spelling."""
    by_width = {}
    for codepoint in range(0x110000):
        if 0xD800 <= codepoint <= 0xDFFF:
            continue
        char = chr(codepoint)
        folded = fold(char)
        if len(folded) > 1:
            # Ascending scalar order gives each expansion a stable representative.
            by_width.setdefault(len(folded), {}).setdefault(folded, char)
    return tuple(sorted(by_width.items()))


def _shortest_spelling(part):
    """Find a minimum-length segmentation of the bounded folded component."""
    expansions = _fold_expansions()
    best = [""]
    for end, char in enumerate(part, 1):
        shortest = best[-1] + char
        for width, inverse in expansions:
            if width > end:
                break
            start = end - width
            scalar = inverse.get(part[start:end])
            if scalar is not None:
                candidate = best[start] + scalar
                if (len(candidate), candidate) < (len(shortest), shortest):
                    shortest = candidate
        best.append(shortest)
    return best[-1]


def _witness_component(part, index, atoms):
    spellings = {part, unicodedata.normalize("NFC", part), _shortest_spelling(part)}
    # Whole input spellings also preserve canonical ordering across scalar boundaries.
    for atom in atoms:
        if index < len(atom.raw_dirs):
            spellings.add(atom.raw_dirs[index])
        elif index == len(atom.dirs) and atom.raw_leaf is not None:
            spellings.add(atom.raw_leaf)
    return min((value for value in spellings if fold(value) == part),
               key=lambda value: (len(value), value), default=part)


def _witness_spellings(path, a, b):
    yield path
    composed = unicodedata.normalize("NFC", path)
    if composed != path:
        yield composed
    # No spelling can reduce the folded width checked by repo_path.
    if any(len(part) > 512 for part in path.split("/")):
        return
    # Wildcards can meet on a scalar absent from both input patterns.
    yield "/".join(_witness_component(part, i, (a, b))
                   for i, part in enumerate(path.split("/")))


def _validated_witness(path, a, b):
    for candidate in _witness_spellings(path, a, b):
        try:
            repo_path(candidate)
        except ValueError:
            continue
        parts = tuple(fold(candidate).split("/"))
        # A file can also block a directory required by the other writer.
        if all(_hit(parts, atom) or atom.dirs[:len(parts)] == parts for atom in (a, b)):
            return candidate
    return None


def write_scopes_overlap(left: Scope, right: Scope) -> str | None:
    """Shortest valid conflict, conservatively reserving shared directories over budget."""
    bounded = _product_too_large(left, right) or _product_too_large(right, left)
    best = None
    for a in left:
        for b in right:
            if (bounded and a.dirs and a.dirs == b.dirs
                    and any(c in (atom.leaf or "*") for atom in (a, b) for c in "*?")):
                # Avoid the wildcard product. Both writers require this directory.
                witness = "/".join(a.dirs)
            else:
                witness = _conflict(a, b)
            if witness is None:
                continue
            witness = _validated_witness(witness, a, b)
            if witness is not None and (best is None or (len(witness), witness) < (len(best), best)):
                best = witness
    return best


def conflicts_path(path: str, reserved: Scope) -> bool:
    parts = tuple(fold(repo_path(path)).split("/"))
    return any(_hit(parts[:len(atom.dirs)+1], atom) or atom.dirs[:len(parts)] == parts
               for atom in reserved)


@dataclass(frozen=True)
class _Class:
    negate: bool
    members: frozenset[str]
    ranges: tuple[tuple[str, str], ...]

    def accepts(self, unit):
        return self.negate != (unit in self.members or any(lo <= unit <= hi for lo, hi in self.ranges))


@lru_cache(maxsize=1024)
def _tokens(pattern):
    # Parse ranges before folding. An expanding member remains a single unit.
    tokens = []
    i = 0
    while i < len(pattern):
        if pattern[i] == "[":
            negate = pattern.startswith("[!", i)
            start = i + 1 + negate
            end = pattern.find("]", start + pattern.startswith("]", start))
            if end >= 0:
                members, ranges = set(), []
                while start < end:
                    if start + 2 < end and pattern[start+1] == "-":
                        ranges.append((fold(pattern[start]), fold(pattern[start+2])))
                        start += 3
                    else:
                        members.add(fold(pattern[start]))
                        start += 1
                tokens.append(_Class(negate, frozenset(members), tuple(ranges)))
                i = end + 1
                continue
        tokens.extend(fold(pattern[i]))
        i += 1
    return tuple(tokens)


def _component(value, pattern, protection):
    text = fold(value)
    if text == fold(pattern):
        return True
    tokens = _tokens(unicodedata.normalize("NFC", pattern))
    # Ownership counts folded code points. Protection also supports unit globs.
    if not any(isinstance(token, _Class) or (protection and token == "?") for token in tokens):
        return _wildcard(text, tokens)
    # Class boundaries follow canonical units, literals compare as folded runs.
    units = {}
    offset = 0
    for char in unicodedata.normalize("NFC", value):
        units[offset] = fold(char)
        offset += len(units[offset])
    return _wildcard(text, tokens, units, protection=protection)


def matches(path: str, pattern: str, *, protection: bool = False) -> bool:
    parts = path.split("/")
    offsets = {0}
    for component in pattern.split("/"):
        if component == "**":
            offsets = set(range(min(offsets), len(parts) + 1))
        else:
            offsets = {i + 1 for i in offsets if i < len(parts) and _component(parts[i], component, protection)}
        if not offsets:
            return False
    return len(parts) in offsets


def escape_protect_brackets(pattern: str) -> str:
    """Quote literal route brackets for protect while retaining * and ? wildcards."""
    return pattern.replace("[", "[[]")


def matches_path_globs(path: str, patterns) -> bool:
    repo_path(path)
    return any(matches(path, pattern, protection=True) for pattern in scope_patterns(patterns))
