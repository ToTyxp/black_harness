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


def _check_product(left, right):
    # Only leaves in the same directory require a wildcard product.
    widths = {}
    for atom in left:
        if atom.dirs and atom.leaf and any(c in atom.leaf for c in "*?"):
            widths[atom.dirs] = widths.get(atom.dirs, 0) + 1 + len(atom.leaf)
    if sum(widths.get(atom.dirs, 0) * (1 + len(atom.leaf or "*")) for atom in right) > 4_000_000:
        raise ValueError("Write scope product too large")


def _covered(atom, outer):
    # A wildcard as data cannot match a literal. Two such segments force
    # subtree coverage. Fixed widths cannot cover an unbounded star.
    probe = atom.dirs + (("*", "*") if atom.leaf is None else (atom.leaf,))
    variable = atom.dirs and atom.leaf and "*" in atom.leaf
    return any(_hit(probe, other) for other in outer
               if not variable or other.leaf is None or "*" in other.leaf)


def scope_contains(outer: Scope, inner: Scope) -> bool:
    _check_product(outer, inner)
    return all(_covered(atom, outer) for atom in inner)


def strict_shrink(inner: Scope, outer: Scope) -> bool:
    return bool(inner) and scope_contains(outer, inner) and not scope_contains(inner, outer)


_WILDCARD_REPS = (
    ("ss", "ß", 0, 0),
    ("ffi", "ﬃ", 0, 0),
    ("α\u0313\u0300ι", "ᾂ", 0, 240),
)


@lru_cache(maxsize=1)
def _non_hangul_table():
    """Index expanding non-Hangul scalars once for spelling and wildcard search."""
    entries = {}
    for codepoint in range(0x110000):
        if 0xD800 <= codepoint <= 0xDFFF or 0xAC00 <= codepoint <= 0xD7A3:
            continue
        char = chr(codepoint)
        folded = fold(char)
        if len(folded) <= 1:
            continue
        preferred = char == unicodedata.normalize("NFC", folded)
        prev = entries.get(folded)
        if prev is None or (not prev[4] and preferred):
            nfd = unicodedata.normalize("NFD", char)
            entries[folded] = (folded, char, unicodedata.combining(nfd[0]), unicodedata.combining(nfd[-1]), preferred)
    clean = tuple(item[:4] for item in entries.values())
    by_width = {}
    for folded, char, _, _ in clean:
        by_width.setdefault(len(folded), {})[folded] = char
    return clean, tuple(sorted(by_width.items()))


def _hangul_syllable(text):
    if len(text) not in (2, 3):
        return None
    lead, vowel = ord(text[0]) - 0x1100, ord(text[1]) - 0x1161
    if not (0 <= lead < 19 and 0 <= vowel < 21):
        return None
    tail = 0 if len(text) == 2 else ord(text[2]) - 0x11A7
    if len(text) == 3 and not (1 <= tail < 28):
        return None
    return chr(0xAC00 + (lead * 21 + vowel) * 28 + tail)


def _collapse_stars(pattern):
    out = []
    for char in pattern:
        if char != "*" or not out or out[-1] != "*":
            out.append(char)
    return "".join(out)


def _step_pattern(pattern, start, text):
    offsets = {start}
    n = len(pattern)
    for char in text:
        following = set()
        for idx in offsets:
            while idx < n and pattern[idx] == "*":
                following.add(idx)
                idx += 1
            if idx < n and (pattern[idx] == "?" or pattern[idx] == char):
                following.add(idx + 1)
        if not following:
            return ()
        offsets = following
    return offsets


def _add_hangul_units(units, literals, has_q):
    leads = [ch for ch in literals if 0x1100 <= ord(ch) <= 0x1112]
    vowels = [ch for ch in literals if 0x1161 <= ord(ch) <= 0x1175]
    tails = [ch for ch in literals if 0x11A8 <= ord(ch) <= 0x11C2]
    if not (leads or vowels or tails):
        return
    need = 1 if has_q else 2
    for lead in leads or ("\u1100",):
        for vowel in vowels or ("\u1161",):
            base_hits = (lead in literals) + (vowel in literals)
            if base_hits >= need:
                folded = lead + vowel
                units.setdefault(folded, (folded, _hangul_syllable(folded), 1, 0, 0))
            for tail in tails:
                if base_hits + 1 >= need:
                    folded = lead + vowel + tail
                    units.setdefault(folded, (folded, _hangul_syllable(folded), 1, 0, 0))


def _record_unit(units, folded, raw):
    nfd = unicodedata.normalize("NFD", raw)
    item = (folded, raw, len(raw), unicodedata.combining(nfd[0]), unicodedata.combining(nfd[-1]))
    prev = units.get(folded)
    if prev is None or (item[2], item[1]) < (prev[2], prev[1]):
        units[folded] = item


def _add_reordered_units(units, literals, patterns, raw_leaves, entries):
    low_marks = [ch for ch in literals if 0 < unicodedata.combining(ch) < 240]
    if not low_marks:
        return
    for folded, char, _s_cc, e_cc in entries:
        if not e_cc or not any(ch in literals for ch in folded):
            continue
        for mark in low_marks:
            if unicodedata.combining(mark) < e_cc:
                raw = char + mark
                reordered = fold(raw)
                if len(reordered) > 2 and sum(ch in literals for ch in reordered) >= 3:
                    _record_unit(units, reordered, raw)
    for raw_leaf in raw_leaves:
        if not raw_leaf:
            continue
        idx = 0
        while idx < len(raw_leaf):
            if raw_leaf[idx] in "*?":
                idx += 1
                continue
            end = idx + 1
            while (end < len(raw_leaf) and raw_leaf[end] not in "*?"
                   and unicodedata.combining(unicodedata.normalize("NFD", raw_leaf[end])[0]) > 0):
                end += 1
            if end - idx >= 2:
                raw = raw_leaf[idx:end]
                reordered = fold(raw)
                if len(reordered) > len(raw):
                    _record_unit(units, reordered, raw)
            idx = end
    by_base = {}
    for folded, char, _s_cc, e_cc in entries:
        if e_cc:
            by_base.setdefault(folded[0], []).append((folded, char))
    for pattern in patterns:
        idx = 0
        while idx < len(pattern):
            base = pattern[idx]
            if base in "*?" or base not in by_base:
                idx += 1
                continue
            end = idx + 1
            while end < len(pattern) and unicodedata.combining(pattern[end]) > 0:
                end += 1
            if end - idx >= 3:
                run = pattern[idx:end]
                for folded, char in by_base[base]:
                    if len(folded) < len(run) and all(mark in run[1:] for mark in folded[1:]):
                        remaining = list(run[1:])
                        for mark in folded[1:]:
                            remaining.remove(mark)
                        raw = char + "".join(remaining)
                        if len(raw) < len(run) and fold(raw) == run:
                            _record_unit(units, run, raw)
            idx = end


def _relevant_units(a, b, raw_leaves):
    entries, _ = _non_hangul_table()
    literals = {ch for ch in a + b if ch not in "*?"}
    has_q = "?" in a or "?" in b
    units = {}
    one_lit_reps = {}
    for folded, char, s_cc, e_cc in entries:
        hits = sum(ch in literals for ch in folded)
        if hits >= 2:
            units[folded] = (folded, char, 1, s_cc, e_cc)
        elif hits == 1 and has_q:
            for pos, ch in enumerate(folded):
                if ch in literals:
                    key = (ch, pos, len(folded), s_cc)
                    prev = one_lit_reps.get(key)
                    if prev is None or (e_cc, char) < (prev[4], prev[1]):
                        one_lit_reps[key] = (folded, char, 1, s_cc, e_cc)
    for item in one_lit_reps.values():
        units.setdefault(item[0], item)
    if has_q:
        for folded, char, s_cc, e_cc in _WILDCARD_REPS:
            units.setdefault(folded, (folded, char, 1, s_cc, e_cc))
    _add_hangul_units(units, literals, has_q)
    _add_reordered_units(units, literals, (a, b), raw_leaves, entries)
    all_units = sorted(units.values(), key=lambda unit: (unit[2], unit[1]))
    by_first, by_char = {}, {}
    for unit in all_units:
        by_first.setdefault(unit[0][0], []).append(unit)
        for ch in set(unit[0]):
            by_char.setdefault(ch, []).append(unit)
    return all_units, by_first, by_char


def _select_units(a, b, i, j, x, y, all_units, by_first, by_char):
    if x not in "*?":
        return () if y not in "*?" and x != y else by_first.get(x, ())
    if y not in "*?":
        return by_first.get(y, ())
    if x == "*" and y == "*":
        nx, ny = a[i + 1:i + 2], b[j + 1:j + 2]
        if nx and ny and nx != ny:
            left_u, right_u = by_char.get(nx, ()), by_char.get(ny, ())
            return left_u if not right_u else right_u if not left_u else dict.fromkeys((*left_u, *right_u))
        return by_char.get(nx or ny, ()) if (nx or ny) else ()
    return all_units


def _close_stars(current, a, b, best_flen):
    queue = deque(current.items())
    while queue:
        state, entry = queue.popleft()
        if current.get(state) != entry:
            continue
        i, j, tag = state
        flen, _ = entry
        for ni, nj in (((i + 1, j),) if i < len(a) and a[i] == "*" else ()) + (
            ((i, j + 1),) if j < len(b) and b[j] == "*" else ()
        ):
            nxt = (ni, nj, tag)
            if flen < best_flen.get(nxt, 513):
                prev = current.get(nxt)
                if prev is None or entry < prev:
                    current[nxt] = entry
                    queue.append((nxt, entry))


def _suffix_min_folded(pattern):
    counts = [0] * (len(pattern) + 1)
    for idx in range(len(pattern) - 1, -1, -1):
        counts[idx] = counts[idx + 1] + (pattern[idx] != "*")
    return counts


def _common_leaf(a, b, max_raw=255, raw_leaves=()):
    """Raw-length BFS with folded-length dominance. Never drops compressible spellings."""
    if max_raw < 1:
        return None
    a, b = sorted((_collapse_stars(a), _collapse_stars(b)))
    all_units, by_first, by_char = _relevant_units(a, b, raw_leaves)
    rem_a, rem_b = _suffix_min_folded(a), _suffix_min_folded(b)
    max_fold_step = max((len(unit[0]) for unit in all_units), default=1)
    buckets = [{} for _ in range(max_raw + 1)]
    buckets[0][(0, 0, "")] = (0, "")
    best_flen = {}

    for rlen in range(max_raw + 1):
        current = buckets[rlen]
        buckets[rlen] = None
        if not current:
            continue
        _close_stars(current, a, b, best_flen)
        found = None
        rem_raw = max_raw - rlen
        for (i, j, tag), (flen, word) in current.items():
            if flen >= best_flen.get((i, j, tag), 513):
                continue
            best_flen[(i, j, tag)] = flen
            x, y = a[i:i + 1], b[j:j + 1]
            if not x and not y and tag not in ("", ".", ".."):
                if found is None or word < found:
                    found = word
                continue
            if found is not None or not rem_raw or not x or not y:
                continue
            min_rem = max(rem_a[i], rem_b[j])
            if min_rem > rem_raw * max_fold_step or flen + min_rem > 512:
                continue
            end_cc = 0 if isinstance(tag, str) else tag
            if flen + 1 <= 512 and (x == y or x in "*?" or y in "*?"):
                char = x if x not in "*?" else y if y not in "*?" else "a"
                ch_cc = unicodedata.combining(char)
                if not (end_cc > ch_cc > 0):
                    ni, nj = i + (x != "*"), j + (y != "*")
                    nw, nf = word + char, flen + 1
                    nxt = (ni, nj, nw if nw in (".", "..") else ch_cc)
                    if nf < best_flen.get(nxt, 513) and nf + max(rem_a[ni], rem_b[nj]) <= 512:
                        dst = buckets[rlen + 1]
                        prev = dst.get(nxt)
                        if prev is None or (nf, nw) < prev:
                            dst[nxt] = (nf, nw)
            if not all_units:
                continue
            for folded, raw, cost, s_cc, e_cc in _select_units(a, b, i, j, x, y, all_units, by_first, by_char):
                if cost > rem_raw or flen + len(folded) > 512 or end_cc > s_cc > 0:
                    continue
                oa = _step_pattern(a, i, folded)
                if not oa:
                    continue
                ob = _step_pattern(b, j, folded)
                if not ob:
                    continue
                nf, nw = flen + len(folded), word + raw
                dst = buckets[rlen + cost]
                for ni in oa:
                    for nj in ob:
                        if ni == i and nj == j:
                            continue
                        nxt = (ni, nj, e_cc)
                        if nf < best_flen.get(nxt, 513) and nf + max(rem_a[ni], rem_b[nj]) <= 512:
                            prev = dst.get(nxt)
                            if prev is None or (nf, nw) < prev:
                                dst[nxt] = (nf, nw)
        if found is not None:
            return found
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
    dir_prefix = "/".join(_witness_component(part, i, (a, b)) for i, part in enumerate(a.dirs))
    max_raw = min(255, 4096 - len(dir_prefix) - 1)
    leaf = _common_leaf(a.leaf or "*", b.leaf or "*", max_raw=max_raw, raw_leaves=(a.raw_leaf, b.raw_leaf))
    return f"{dir_prefix}/{leaf}" if leaf else None


def _shortest_spelling(part):
    """Find a minimum-length segmentation of the bounded folded component."""
    _, expansions = _non_hangul_table()
    best = [""]
    for end, char in enumerate(part, 1):
        shortest = best[-1] + char
        for width in (2, 3):
            if width <= end and (syllable := _hangul_syllable(part[end - width:end])) is not None:
                candidate = best[end - width] + syllable
                if (len(candidate), candidate) < (len(shortest), shortest):
                    shortest = candidate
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
               key=lambda value: (len(value), value != part, value), default=part)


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
    """Shortest valid conflicting file or file/directory prefix."""
    _check_product(left, right)
    _check_product(right, left)
    best = None
    for a in left:
        for b in right:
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
