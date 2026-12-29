"""Locate prose and local references without running a Markdown renderer."""

from dataclasses import dataclass
import re
from urllib.parse import unquote

if __package__:
    from ._common import LOCAL_NOTES
else:
    from _common import LOCAL_NOTES


_COMMENT = re.compile(r"<!--.*?(?:-->|\Z)", re.S)
_FRONTMATTER_END = re.compile(r"(?m)^(?:---|\.\.\.)[ \t]*$")
_QUOTE = re.compile(r"^\s*>\s?")
_LIST = re.compile(r"^[ \t]*(?:[-+*]|\d{1,9}[.)])\s+")
_FENCE = re.compile(r"^\s*(?P<run>~{3,}|\x60{3,})(?P<tail>.*)$")
_HEADING = re.compile(r"^\s{0,3}#{1,6}(?:\s|$)")
_RULE = re.compile(r"^\s*(?:(?:-\s*){3,}|(?:\*\s*){3,}|(?:_\s*){3,}|=+|-+)\s*$")
_TABLE_DIVIDER = re.compile(r"^\s*\|?\s*:?-+:?\s*(?:\|\s*:?-+:?\s*)+\|?\s*$")
_INLINE_CODE = re.compile(r"(?<!\x60)(\x60+)(?!\x60)(.*?)\1(?!\x60)")
_DEST = r"(<[^>]+>|(?:\\.|[^\s\\()]|\([^()\n]*\))+)"
_LINK = re.compile(r"(?<!\\)\[(?:\\.|[^\]\\])*\]\(\s*" + _DEST
                   + r"""(?:\s+(?:"[^"]*"|'[^']*'|\([^()]*\)))?\s*\)""")
_REFERENCE = re.compile(r"^\s{0,3}\[((?:\\.|[^\]\\])+)\]:\s*" + _DEST)
_REFERENCE_USE = re.compile(r"(?<!\\)\[([^\[\]]+)\](?:\[([^\[\]]*)\])?(?![\w\[(])")
_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")
_FILENAME = re.compile(r"[\w.-]+\.(?:md|txt|json|ya?ml|toml|ini|cfg|py|sh|js|[cm]js|ts|tsx|jsx|css|html|"
                       r"svg|png|jpg|go|rs|swift|java|kt|rb|sql|xml|plist|lock|csv|rst)", re.I)
_PATH = re.compile(r"(?:(?:\./|\.\./)+)?[\w.-]+(?:/[\w.@+ -]+)*/?")
_ROOT_DIRS = {"docs", "src", "lib", "app", "scripts", "tests", "test", "plugin", ".agents", ".github"}
_LITERAL_PATHS = {"Makefile", "Dockerfile", ".gitignore", ".gitattributes", ".editorconfig"}


def _blank(match):
    return "".join("\n" if char == "\n" else " " for char in match[0])


@dataclass(frozen=True)
class Row:
    number: int
    text: str
    original: str
    quote: int
    fence_info: str | None = None
    fence_end: bool = False
    budget_text: str | None = None


def _comment_end(lines, start):
    """Locate the closing line, allowing arrows in a wrapped Mermaid example."""
    mermaid = None
    first_arrow = None
    for number in range(start + 1, len(lines) + 1):
        line = lines[number - 1]
        marker = _FENCE.match(line)
        if mermaid is None and marker and re.match(r"\s*mermaid(?:\s|$)", marker['tail'], re.I):
            mermaid = marker['run']
        elif mermaid and marker and marker['run'].startswith(mermaid) and not marker['tail'].strip():
            if first_arrow is not None:
                if number < len(lines) and lines[number].lstrip().startswith('-->'):
                    return number + 1
                return first_arrow
            mermaid = None
        if '-->' in line:
            if not mermaid or line.lstrip().startswith('-->'):
                return first_arrow or number
            first_arrow = first_arrow or number
    return first_arrow


def rows(source):
    """Skip whole fenced blocks, frontmatter, and HTML comments."""
    original = source.splitlines()
    if source.startswith("---\n") and (end := _FRONTMATTER_END.search(source, 4)):
        source = "\n" * source.count("\n", 0, end.end()) + source[end.end():]
    fence = None
    # Mask comments after fences: a literal opening comment inside code must not consume later prose.
    comment_end = 0
    lines = source.splitlines()
    for number, raw in enumerate(lines, 1):
        text = raw
        quote = 0
        while match := _QUOTE.match(text):
            quote += 1
            text = text[match.end():]
        text_without_list = _LIST.sub("", text, count=1)
        marker = _FENCE.match(text_without_list)
        if fence is not None:
            if quote < fence[2]:
                fence = None
            else:
                closing = (marker is not None and quote == fence[2] and marker["run"][0] == fence[0]
                           and len(marker["run"]) >= fence[1] and not marker["tail"].strip())
                if closing:
                    fence = None
                yield Row(number, "", original[number - 1], quote, fence_end=closing)
                continue
        if marker and not comment_end and not (marker["run"][0] == "\x60" and "\x60" in marker["tail"]):
            fence = (marker["run"][0], len(marker["run"]), quote)
            yield Row(number, "", original[number - 1], quote, fence_info=marker["tail"])
            continue
        budget_text = None
        if comment_end:
            if number < comment_end:
                yield Row(number, "", original[number - 1], quote,
                          budget_text="" if comment_end <= len(lines) else None)
                continue
            close = text.find("-->") + 3
            text = " " * close + text[close:]
            budget_text = text if text.strip() else ""
            comment_end = 0
        comments = list(_COMMENT.finditer(text))
        if comments and not comments[-1][0].endswith("-->"):
            comment_end = _comment_end(lines, number) or len(lines) + 1
            if comment_end <= len(lines):
                prefix = text[:comments[-1].start()]
                budget_text = prefix if prefix.strip() else ""
        yield Row(number, _COMMENT.sub(_blank, text), original[number - 1], quote, budget_text=budget_text)


def _local_destination(raw):
    raw = raw[1:-1] if raw.startswith("<") else raw
    path = unquote(raw.split("#", 1)[0].split("?", 1)[0])
    path = re.sub(r"\\([!-/:-@\[-\x60{-~])", r"\1", path)
    return path if path and not path.startswith("/") and not _SCHEME.match(path) else None


def _reference_label(label):
    return " ".join(label.casefold().split())


def definition(text):
    match = _REFERENCE.match(text)
    if match and (path := _local_destination(match[2])):
        return _reference_label(match[1]), path
    return None


def named_links(text, definitions, *, include_images=True):
    text = _LINK.sub(_blank, _INLINE_CODE.sub(_blank, text))
    if not _REFERENCE.match(text):
        for match in _REFERENCE_USE.finditer(text):
            if not include_images and match.start() and text[match.start() - 1] == "!":
                continue
            if path := definitions.get(_reference_label(match[2] or match[1])):
                yield path


def _direct_links(text, *, include_images):
    for match in _LINK.finditer(text):
        if not include_images and match.start() and text[match.start() - 1] == "!":
            continue
        if path := _local_destination(match[1]):
            yield path


def link_uses(text, definitions):
    """Yield local hyperlinks, excluding images and reference declarations."""
    yield from _direct_links(_INLINE_CODE.sub(_blank, text), include_images=False)
    yield from named_links(text, definitions, include_images=False)


def link_targets(text):
    text = _INLINE_CODE.sub(_blank, text)
    yield from _direct_links(text, include_images=True)
    if entry := definition(text):
        yield entry[1]


def inline_paths(text, root, directory):
    for match in _INLINE_CODE.finditer(text):
        value = match[2].strip()
        value = re.sub(r":\d+$", "", value.split("#", 1)[0])
        if value in LOCAL_NOTES or not _PATH.fullmatch(value):
            continue
        first = value.split("/", 1)[0]
        leaf = value.rstrip("/").rsplit("/", 1)[-1]
        if first in {".git", ".task-tmp"}:
            continue
        if (value.startswith(("./", "../")) or value.endswith("/") or _FILENAME.fullmatch(leaf)
                or leaf in _LITERAL_PATHS or "/" in value and
                (first in _ROOT_DIRS or (root / first).is_dir() or (directory / first).is_dir())):
            yield value


def prose(text):
    """Return text for terminology checks, with link destinations removed."""
    return _REFERENCE.sub("", _LINK.sub(lambda m: m[0].split("](", 1)[0], text))


def wrapped_lines(document):
    previous = None
    in_list = False
    in_table = False
    for index, row in enumerate(document):
        text = row.text
        if index + 1 < len(document) and "|" in text and _TABLE_DIVIDER.fullmatch(document[index + 1].text):
            in_table = True
        elif "|" not in text:
            in_table = False
        if _LIST.match(text):
            in_list = True
            previous = None
            continue
        if not text.strip() or _HEADING.match(text) or _RULE.fullmatch(text) or row.quote or in_table:
            in_list = False
        if (not text.strip() or _HEADING.match(text) or _RULE.fullmatch(text) or _REFERENCE.match(text)
                or text.lstrip().startswith("|") or in_table or text.startswith(("    ", "\t"))
                or _TABLE_DIVIDER.fullmatch(text)):
            previous = None
            continue
        if in_list or row.quote:
            previous = None
            continue
        if previous is not None:
            yield row.number
        previous = row
