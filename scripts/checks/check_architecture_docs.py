#!/usr/bin/env python3
"""Check architecture and README sections, domain routing and exclusive module ownership."""

from collections import Counter
from pathlib import Path
import re
import sys

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts import gen_architecture_index as index
from scripts.checks import markdown_sources as markdown
from scripts.checks._common import Finding, run_repository_gate


_OVERVIEW = ("1. 分层拓扑", "2. 按域路由", "3. 代码真源清单（自动生成）", "4. 全局架构红线")
_DOMAIN = ("1. 边界与职责", "2. 核心流与接缝", "3. 状态与不变式", "4. 策略与门禁归因")
_README = ("软件目的与设计", "核心能力", "在 Codex 项目中启用 BBX", "架构文档与维护哲学",
           "`bbx` 子命令参数速查（自动生成）", "常用门禁与发布命令")
_ROUTE_COLUMNS = ["域文档", "认领范围", "核心接缝", "阅读时机"]
_HEADING = re.compile(r"^ {0,3}##\s+(.+?)(?:\s+#+)?\s*$")
_FENCE = re.compile(r"^\s*(?:>\s*)*(?:(?:[-+*]|\d+[.)])\s+)?(`{3,}|~{3,})(.*)$")
_PATHS = re.compile(r"`[^`]+`(?:\s*,\s*`[^`]+`)*")


def _diagrams(file, document):
    # rows masks fenced code. Track the outer delimiter to ignore examples inside longer fences.
    fence = None
    count = 0
    for row in document:
        if fence and row.quote < fence[2]:
            fence = None
        marker = _FENCE.match(row.original) if not row.text else None
        if fence:
            run, start, quote, mermaid = fence
            if marker and row.quote == quote and marker[1].startswith(run) and not marker[2].strip():
                if mermaid and row.number - start - 1 > 10:
                    yield Finding(file, start, "Mermaid exceeds 10 lines", "shorten the topology diagram")
                fence = None
        elif marker:
            mermaid = bool(re.match(r"\s*mermaid(?:\s|$)", marker[2], re.I))
            fence = (marker[1], row.number, row.quote, mermaid)
            if mermaid:
                count += 1
                if file != index.OVERVIEW or count > 1:
                    yield Finding(file, row.number, "unexpected Mermaid diagram",
                                  "keep at most one diagram in the overview and none in domain documents")
    if fence and fence[3]:
        yield Finding(file, fence[1], "unclosed Mermaid diagram", "close the code fence")


def _cells(text):
    return [cell.strip() for cell in re.split(r"(?<!\\)\|", text.strip().removeprefix("|").removesuffix("|"))]


def _routes(document, start, end, domains):
    file = index.OVERVIEW
    rows = [row for row in document[start:end - 1] if row.text.strip() and not row.quote]
    divider = _cells(rows[1].text) if len(rows) >= 2 else []
    if (len(rows) < 2 or _cells(rows[0].text) != _ROUTE_COLUMNS
            or len(divider) != 4 or not all(re.fullmatch(r":?-+:?", cell) for cell in divider)
            or rows[-1].number - rows[0].number + 1 != len(rows)):
        yield Finding(file, start, "missing four-column domain routing table", "use " + " | ".join(_ROUTE_COLUMNS))
        return
    definitions = dict(entry for row in document if (entry := markdown.definition(row.text)))
    routes = Counter()
    other_links = Counter()
    for row in rows[2:]:
        cells = _cells(row.text)
        targets = [*markdown.link_targets(cells[0]), *markdown.named_links(cells[0], definitions)]
        if len(cells) != 4 or len(targets) != 1 or cells[0].startswith("!["):
            yield Finding(file, row.number, "invalid domain route", "link one domain in the first of four cells")
            continue
        routes[Path(targets[0]).as_posix()] += 1
        for cell in cells[1:]:
            for target in (*markdown.link_targets(cell), *markdown.named_links(cell, definitions)):
                if Path(target).parent == Path("architecture") and target.endswith(".md"):
                    other_links[Path(target).as_posix()] += 1
    expected = Counter(path.relative_to("docs").as_posix() for path in domains)
    links = routes + other_links
    for target in sorted(links.keys() | expected.keys()):
        if routes[target] != expected[target]:
            yield Finding(file, start, f"domain route {target} occurs {routes[target]} times in the first column",
                          "give each docs/architecture/*.md its own routing row and remove obsolete routes")
        elif links[target] != expected[target]:
            yield Finding(file, start, f"domain route {target} occurs {links[target]} times",
                          "link each docs/architecture/*.md exactly once and remove obsolete routes")


def _overview(source, document, sections, domains):
    _, route, generated, last = sections
    yield from _routes(document, route, generated, domains)
    try:
        block = index.marked_block(source)
        body = "\n".join(row.original for row in document[generated:last - 1]).strip()
        if body != block[0]:
            raise ValueError("the generated section must contain only the architecture index")
    except ValueError as exc:
        yield Finding(index.OVERVIEW, generated, str(exc), "restore both markers in section 3 and run make gen")


def _claims(file, document, expected, owners):
    rows = [row for row in document if row.text.strip() and not row.quote]
    slug = Path(file).stem
    if (len(rows) < 4 or not re.fullmatch(r"#\s+\S.*", rows[0].text)
            or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", slug)
            or rows[1].text.rstrip() != f"- Domain: {slug}"):
        yield Finding(file, 1, "invalid domain header", f"follow # Title with - Domain: {slug}, Owns and Contracts")
        return
    for row, key in zip(rows[2:4], ("Owns", "Contracts")):
        prefix = f"- {key}: "
        text = row.text.rstrip()
        if not text.startswith(prefix) or not _PATHS.fullmatch(text[len(prefix):]):
            yield Finding(file, row.number, f"invalid {key} metadata", f"use {prefix}and comma-separated `paths`")
            continue
        for path in re.findall(r"`([^`]+)`", text):
            if path not in expected[key]:
                yield Finding(file, row.number, f"unknown {key} path {path}", "claim an existing path in its category")
            elif path in owners:
                yield Finding(file, row.number, f"duplicate claim for {path} (already in {owners[path]})",
                              "keep exactly one claim")
            else:
                owners[path] = file
    for row in rows[4:]:
        if re.match(r"^- (Domain|Owns|Contracts):", row.text):
            yield Finding(file, row.number, "duplicate domain metadata", "keep only the three header fields")


def scan_repository(root):
    domains = sorted(path.relative_to(root) for path in (root / "docs/architecture").glob("*.md") if path.is_file())
    issues = []
    if len(domains) != 4:
        issues.append(Finding("docs/architecture", 1, f"found {len(domains)} domain documents",
                              "provide exactly four domain documents"))
    expected = {
        "Owns": set(index.box_paths(root)) | set(index.module_paths(root, "assembly")),
        "Contracts": {path for directory in ("contracts/ports", "contracts/policies", "contracts/cli")
                      for path in index.module_paths(root, directory) if not path.startswith("contracts/cli/_")},
    }
    owners = {}
    schemas = {index.OVERVIEW: _OVERVIEW, "README.md": _README, **{path.as_posix(): _DOMAIN for path in domains}}
    for file, required in schemas.items():
        try:
            source = (root / file).read_text(encoding="utf-8")
        except (OSError, ValueError) as exc:
            issues.append(Finding(file, 1, str(exc), "restore the UTF-8 document"))
            continue
        document = list(markdown.rows(source))
        headings = [(match[1], row.number) for row in document if not row.quote and (match := _HEADING.match(row.text))]
        if tuple(title for title, _ in headings) != required:
            issues.append(Finding(file, 1, "incorrect ## sections or order",
                                  "use these headings: " + ", ".join(required)))
        elif file == index.OVERVIEW:
            issues.extend(_overview(source, document, [line for _, line in headings], domains))
        if file != "README.md":
            issues.extend(_diagrams(file, document))
        if required == _DOMAIN:
            issues.extend(_claims(file, document, expected, owners))
    for key, paths in expected.items():
        for path in sorted(paths - owners.keys()):
            issues.append(Finding("docs/architecture", 1, f"unclaimed path {path}", f"add it to one {key} field"))
    return issues


def main(argv=None):
    return run_repository_gate("architecture-docs", __doc__, scan_repository, argv)


if __name__ == "__main__":
    raise SystemExit(main())
