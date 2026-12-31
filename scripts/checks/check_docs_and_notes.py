#!/usr/bin/env python3
"""Check repository documentation offline, or enforce history against a pinned base."""

import argparse
from datetime import date
import json
import os
from pathlib import Path
import re

if __package__:
    from . import docs_history, markdown_sources as markdown, test_suites
    from ._common import ARCHIVED_NOTES_DIR, BASE_IGNORED_DIRS, Finding, LOCAL_NOTES, NOTES_DIR
else:
    import docs_history
    import markdown_sources as markdown
    import test_suites
    from _common import ARCHIVED_NOTES_DIR, BASE_IGNORED_DIRS, Finding, LOCAL_NOTES, NOTES_DIR


BUDGETS = "doc-budgets.json"
_CONDUCTOR = "boxes/conductor"
_STATES = {"proposed", "implemented", "rejected", "archived"}
_CATEGORIES = {"feature", "bug-fix", "simplification", "architecture", "process", "testing"}
_STATUS = re.compile(r"^\s*(?:[-*+]\s+)?Status\s*:\s*(\S.*?)\s*$", re.I)
_SECTION = re.compile(r"^\s*(#{1,6})\s+(.+?)\s*(?:\s+#+)?$")
_NOTE_FILE = re.compile(r"(\d{4}-\d{2}-\d{2})-.+\.md")
_POSTMORTEM = re.compile(r"docs/postmortem/\d{4}-[^/]+\.md")
_SKILLS = ".agents/skills"
_TEMPLATES = _SKILLS + "/bbx-doc-writing/templates"
_DOC_KINDS = {
    "architecture-overview": re.compile(r"docs/architecture\.md"),
    "architecture-domain": re.compile(r"docs/architecture/[^/]+\.md"),
    "philosophy": re.compile(r"docs/philosophy\.md"),
    "governance-reference": re.compile(r"docs/(?:lifecycle|rollback)\.md"),
    "postmortem-index": re.compile(r"docs/postmortem/README\.md"),
    "postmortem": _POSTMORTEM,
}
_SKILL_ENTRY = re.compile(r"\.agents/skills/([^/]+)/SKILL\.md")
_SKILL_NAME = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_EMPTY_PROMOTION = ("最先进", "最佳实践", "全面介绍")
_LINE_FRAGMENT = re.compile(r"L[0-9]+(?:-L?[0-9]+)?", re.I)
_SHA = re.compile(r"(?<![A-Za-z0-9_])[0-9A-Fa-f]{7,40}(?![A-Za-z0-9_])")
_URL = re.compile(r"(?:[a-z][a-z0-9+.-]*:)?//[^\s<>`\"'，。；、（）]+", re.I)
_VOLATILE_ALLOW = re.compile(r"<!--\s*volatile-ref:\s*allow\s+([^<>]*?)\s*-->", re.I)
_SUITE_INDEX = "tests/suites.json"
_TEST_TOKEN = re.compile(
    r"(?<![A-Za-z0-9_-])(?:"
    r"(?:bbx-observer/)?tests/(?:[\w.@+-]+/)*[\w.@+-]+\.(?:py|test\.mjs)(?![A-Za-z0-9_*-])"
    r"|tests\.(?:contracts|assembly)\.test_\w+(?![\w*?\[]))"
)
_WORDS = re.compile(r"[\u3400-\u9fff]|(?:(?![\u3400-\u9fff])[^\W_])+", re.UNICODE)
_TERMS = {
    "response shape": "name the exact JSON fields or return value",
    "validation boundary": "name the validator and the input it checks",
    "module shape": "name the module and its public interface",
    "provenance": "name the source file, commit, or recorded command",
}
_TERM = re.compile(r"(?<![\w-])(" + "|".join(_TERMS) + r")(?![\w-])", re.I)
_EXEMPT = re.compile(r"<!--\s*concrete-terms:\s*allow\s+("
                     + "|".join(_TERMS) + r")\s+--\s+[^<>]+?-->", re.I)
_IMPLEMENTED_DRAFT = {"Proposal", "Plan", "Acceptance criteria"}
_IGNORED_DIRS = BASE_IGNORED_DIRS | {".worktrees"}
_GUARD_SUFFIXES = {".py", ".sh", ".js", ".ts", ".mjs", ".cjs", ".tsx", ".jsx", ".go", ".rs", ".swift",
                   ".rb", ".java", ".kt", ".cs", ".moon", ".bats"}


def _issue(gate, file, line, invariant, prescription):
    return gate, Finding(file, line, invariant, prescription)


def _walk(root):
    if root.is_symlink():
        return
    for directory, dirs, names in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in _IGNORED_DIRS)
        for name in sorted(names):
            yield Path(directory) / name


def _local_path(root, path):
    try:
        resolved = path.resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        return None
    return resolved if resolved.is_relative_to(root) else None


def _budgets(root):
    path = _local_path(root, root / BUDGETS)
    if path is None:
        raise ValueError(f"missing or out-of-tree {BUDGETS}")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("budgets must map repository paths to word and line limits")
    for file, limits in data.items():
        name = Path(file)
        if (not file or name.is_absolute() or ".." in name.parts or name.as_posix() != file
                or not isinstance(limits, dict) or not limits):
            raise ValueError(f"invalid budget for {file!r}")
        if any(key not in {"words", "lines", "max_words", "max_lines"} or type(value) is not int or value < 0
               for key, value in limits.items()):
            raise ValueError(f"expected non-negative word and line limits for {file!r}")
        if any(key in limits and "max_" + key in limits for key in ("words", "lines")):
            raise ValueError(f"duplicate limit for {file!r}")
    return data


def _budget_findings(file, source, limits, document=None):
    if Path(file).suffix.lower() == ".md":
        if document is None:
            document = markdown.rows(source)
        lines = [(row.number, row.original if row.budget_text is None else row.budget_text)
                 for row in document if row.budget_text != ""]
    else:
        lines = list(enumerate(source.splitlines(), 1))
    for key, limit in limits.items():
        metric = key.removeprefix("max_")
        if metric == "lines":
            count = len(lines)
            line = lines[limit][0] if count > limit else 1
        else:
            words = [number for number, text in lines for _ in _WORDS.finditer(text)]
            count = len(words)
            line = words[limit] if count > limit else 1
        if count > limit:
            yield _issue("doc-budget", file, line, f"{count} {metric} exceeds the {limit}-{metric} budget",
                         f"trim this document to {limit} {metric}")


def _sections(rows):
    for row in rows:
        if not row.quote and (match := _SECTION.match(row.text)):
            yield len(match[1]), match[2].strip(), row.number


def _is_dated_note(name):
    match = _NOTE_FILE.fullmatch(name)
    try:
        return bool(match and date.fromisoformat(match[1]))
    except ValueError:
        return False


def _note_findings(file, document, sections):
    if not file.startswith(NOTES_DIR + "/") or file == NOTES_DIR + "/README.md":
        return
    components = file.removeprefix(NOTES_DIR + "/").split("/")
    if (len(components) != 3 or components[0] not in _STATES or components[1] not in _CATEGORIES
            or not _is_dated_note(components[2])):
        yield _issue("note-path", file, 1, "note path must contain a state, category, and valid dated filename",
                     "move it to .agents/notes/<state>/<category>/yyyy-mm-dd-<name>.md")
        return
    state = components[0]
    statuses = [(row.number, match[1].casefold()) for row in document if not row.quote
                and (match := _STATUS.match(row.text.replace("**", "").replace("__", "")))]
    if len(statuses) != 1 or statuses[0][1] != state:
        yield _issue("note-status", file, statuses[0][0] if statuses else 1,
                     f"note must have exactly one Status matching {state}", f"set Status: {state}")
    headings = {title for level, title, _ in sections if level == 2}
    if "Alternatives considered" not in headings:
        yield _issue("note-sections", file, 1, "note is missing ## Alternatives considered",
                     "add ## Alternatives considered and document the choices")
    if state == "implemented":
        if "Decision" not in headings:
            yield _issue("note-sections", file, 1, "implemented note is missing ## Decision",
                         "add ## Decision and describe the implemented design in present tense")
        for level, title, line in sections:
            if level == 2 and title in _IMPLEMENTED_DRAFT:
                yield _issue("note-sections", file, line, f"implemented note retains ## {title}",
                             "remove the draft section and record the implemented outcome")


def _is_guard(root, path):
    if path is None or not path.is_file():
        return False
    relative = path.relative_to(root)
    if relative.parts[:2] == ("scripts", "checks"):
        return path.suffix.lower() in _GUARD_SUFFIXES
    return relative.parts[0] == "hooks" and (not path.suffix or path.suffix.lower() in _GUARD_SUFFIXES)


class _SuiteAnchors:
    """Share one lazy index snapshot across all documents in a fast check."""

    def __init__(self, root):
        self.root = root
        self.suites = None
        self.error = None

    def problem(self, fragment):
        if not fragment:
            return "missing suite id"
        if self.suites is None and self.error is None:
            try:
                if _local_path(self.root, self.root / _SUITE_INDEX) is None:
                    raise ValueError(f"missing or out-of-tree {_SUITE_INDEX}")
                self.suites = test_suites.load_suites(self.root).suites
            except (OSError, ValueError) as exc:
                self.error = str(exc)
        if self.error is not None:
            return self.error
        if fragment not in self.suites:
            return f"unknown suite id {fragment!r}"
        if not self.suites[fragment].files:
            return f"suite {fragment!r} has no test files"
        return None


def _test_references(root, file, document, anchors, guard_lines):
    directory = (root / file).parent
    sources = set()
    for line, target, fragment in markdown.local_links_with_fragments(document):
        candidate = directory / target
        path = _local_path(root, candidate)
        relative = os.path.relpath(candidate, root)
        if path is not None:
            relative = path.relative_to(root).as_posix()
        if relative == _SUITE_INDEX:
            problem = anchors.problem(fragment)
            if problem is None:
                guard_lines.add(line)
            else:
                yield _issue("test-suite-anchor", file, line, f"{_SUITE_INDEX}: {problem}",
                             "link to tests/suites.json#<suite-id> using a populated suite")
        elif test_suites.is_test_source_path(relative) or test_suites.is_test_module_name(target):
            sources.add((line, relative))
        elif _is_guard(root, path):
            guard_lines.add(line)
    for row in document:
        text = row.original if row.fenced else markdown.prose(row.text)
        for match in _TEST_TOKEN.finditer(text):
            token = match[0]
            if test_suites.is_test_source_path(token) or test_suites.is_test_module_name(token):
                sources.add((row.number, token))
        for target in markdown.inline_paths(row.text, root, directory):
            relative = os.path.relpath(directory / target, root)
            if test_suites.is_test_source_path(relative):
                sources.add((row.number, relative))
    for line, source in sorted(sources):
        yield _issue("test-doc-link", file, line, f"direct test source reference: {source}",
                     "link to tests/suites.json#<suite-id> or run the suite with --suite")


def _postmortem_findings(root, file, document, sections, guard_lines):
    if not _POSTMORTEM.fullmatch(file):
        return
    headings = {title: line for level, title, line in sections if level == 2}
    if "Executive summary" not in headings:
        yield _issue("postmortem", file, 1, "postmortem is missing ## Executive summary",
                     "add ## Executive summary with the incident and impact")
    first = headings.get("Guardrails")
    if first:
        end = next((line for level, _, line in sections if level <= 2 and line > first), len(document) + 1)
        if any(first < line < end for line in guard_lines):
            return
    yield _issue("postmortem", file, first or 1, "## Guardrails must link to an existing guard or test suite",
                 "link to a guard in scripts/checks/ or hooks/ or to tests/suites.json#<suite-id>")


def _references(root, file, document, named_files):
    directory = (root / file).parent
    conductor = file.startswith(_CONDUCTOR + "/")
    link_root = root / _CONDUCTOR if conductor else root
    boundary = _CONDUCTOR if conductor else "the repository"
    for row in document:
        for target in markdown.link_targets(row.text):
            if not _local_path(link_root, directory / target):
                yield _issue("local-link", file, row.number, f"local link is missing or leaves {boundary}: {target}",
                             f"link to an existing path in {boundary} relative to this document")
        if conductor:
            # Inline examples describe paths in the project that installs the plugin.
            continue
        for target in markdown.inline_paths(row.text, root, directory):
            if "/" not in target and target in named_files:
                continue
            if not any(_local_path(root, path / target) for path in (root, directory)):
                yield _issue("inline-path", file, row.number, f"referenced repository path is missing: {target}",
                             "use the current repository path or remove the obsolete reference")


def _template_findings(root, paths):
    expected = {f"{_TEMPLATES}/{kind}.md" for kind in _DOC_KINDS}
    actual = {file for file in paths if file.startswith(_TEMPLATES + "/")}
    for file in sorted(expected):
        path = _local_path(root, root / file)
        if file not in actual or path is None or not path.is_file():
            yield _issue("doc-frontmatter", file, 1, "missing document kind template",
                         "provide one local Markdown template for each kind in docs/AGENTS.md")
    for file in sorted(actual - expected):
        yield _issue("doc-frontmatter", file, 1, "template has no matching document kind",
                     "keep only the templates listed in docs/AGENTS.md")


def _doc_fields(file, fields):
    kind = next((name for name, pattern in _DOC_KINDS.items() if pattern.fullmatch(file)), None)
    if kind is None:
        yield 1, "document path has no governed kind", "use a path listed in docs/AGENTS.md"
    else:
        value, line = fields.get("kind", ("", 1))
        if value != kind:
            yield line, f"expected kind {kind!r} for this path", f"set kind: {kind}"
    description, line = fields.get("description", ("", 1))
    if not 15 <= len(description.strip()) <= 220 or any(word in description for word in _EMPTY_PROMOTION):
        yield line, "missing, promotional or invalid description", "describe scope and use in 15–220 characters"
    if kind == "philosophy":
        trigger, line = fields.get("trigger", ("", 1))
        if trigger != "model_decision":
            yield line, "philosophy rule requires trigger: model_decision", "restore trigger: model_decision"


def _skill_fields(slug, fields):
    name, line = fields.get("name", ("", 1))
    if not _SKILL_NAME.fullmatch(name) or name != slug:
        yield line, "skill name must match its kebab-case directory", "use the same lowercase slug for both"
    description, line = fields.get("description", ("", 1))
    if not description.strip():
        yield line, "missing or empty skill description", "describe when to use this skill"


def _metadata_findings(file, source):
    skill = _SKILL_ENTRY.fullmatch(file)
    if skill:
        gate = "skill-frontmatter"
        allowed = {"name", "description", "disable-model-invocation", "user-invocable"}
    elif file.startswith("docs/") and file != "docs/AGENTS.md":
        gate = "doc-frontmatter"
        allowed = {"description", "kind"}
        if file == "docs/philosophy.md":
            allowed.add("trigger")
    else:
        return
    try:
        fields = markdown.parse_frontmatter(source)
    except markdown.FrontmatterError as exc:
        yield _issue(gate, file, exc.line, str(exc), "provide a flat YAML header with one unique key per line")
        return
    for key, (_, line) in fields.items():
        if key not in allowed:
            yield _issue(gate, file, line, f"unknown frontmatter field {key!r}", f"remove {key!r}")
    problems = _skill_fields(skill[1], fields) if skill else _doc_fields(file, fields)
    for line, problem, fix in problems:
        yield _issue(gate, file, line, problem, fix)


def _volatile_findings(file, document):
    if file not in {"README.md", "AGENTS.md"} and (
            not file.startswith("docs/") or file.startswith("docs/postmortem/")):
        return
    exempt = {row.number for row in document if "volatile-ref" in row.original.casefold()
              and any(m[1].strip() for m in _VOLATILE_ALLOW.finditer(markdown.outside_inline_code(row.original)))}
    for line, path, fragment in markdown.local_links_with_fragments(document):
        if line not in exempt and _LINE_FRAGMENT.fullmatch(fragment):
            yield _issue("volatile-ref", file, line, f"line-number link: {path}#{fragment}",
                         "link to the file or a stable section")
    for row in document:
        if row.number in exempt:
            continue
        text = _URL.sub(" ", markdown.prose(row.text))
        for token in dict.fromkeys(_SHA.findall(text)):
            if not token.isdigit():
                yield _issue("volatile-ref", file, row.number, f"unanchored commit SHA: {token}",
                             "remove the SHA or justify a pinned baseline with <!-- volatile-ref: allow reason -->")


def _fast_findings(root):
    budgets = {}
    try:
        budgets = _budgets(root)
    except (OSError, ValueError) as exc:
        yield _issue("doc-budget", BUDGETS, 1, str(exc), "provide repository paths and their word or line limits")

    claude = root / "CLAUDE.md"
    if os.path.lexists(claude) and (not claude.is_symlink() or os.readlink(claude) != "AGENTS.md"):
        yield _issue("claude-symlink", "CLAUDE.md", 1,
                     "CLAUDE.md must be a relative symlink pointing to AGENTS.md",
                     "replace CLAUDE.md with ln -sfn AGENTS.md CLAUDE.md")

    names = {p.name for p in _walk(root) if p.is_file() and not p.is_symlink()}
    paths = {p.relative_to(root).as_posix() for p in
             [*root.glob("*.md"), *_walk(root / NOTES_DIR), *_walk(root / _CONDUCTOR)]
             if p.suffix.lower() == ".md" and p.name not in LOCAL_NOTES}
    paths.update(p.relative_to(root).as_posix() for directory in ("docs", _SKILLS)
                 for p in _walk(root / directory) if p.suffix.lower() == ".md")
    yield from _template_findings(root, paths)
    anchors = _SuiteAnchors(root)
    for file in sorted(paths | budgets.keys()):
        if file == "CLAUDE.md" and os.path.lexists(claude):
            continue
        path = _local_path(root, root / file)
        try:
            if path is None or not path.is_file():
                raise ValueError("document is missing or leaves the repository")
            source = path.read_text(encoding="utf-8")
        except (OSError, ValueError) as exc:
            yield _issue("managed-doc", file, 1, str(exc), "restore the document inside the repository")
            continue
        document = list(markdown.rows(source)) if Path(file).suffix.lower() == ".md" else None
        if file in budgets:
            yield from _budget_findings(file, source, budgets[file], document)
        if document is None:
            continue
        yield from _metadata_findings(file, source)
        yield from _volatile_findings(file, document)
        sections = list(_sections(document))
        yield from _note_findings(file, document, sections)
        if file.startswith(ARCHIVED_NOTES_DIR + "/"):
            continue
        if file in {"README.md", "AGENTS.md"} or file.startswith(
                ("docs/", NOTES_DIR + "/implemented/", NOTES_DIR + "/rejected/")):
            guard_lines = set()
            yield from _test_references(root, file, document, anchors, guard_lines)
            yield from _postmortem_findings(root, file, document, sections, guard_lines)
        yield from _references(root, file, document, names)
        for line in markdown.wrapped_lines(document):
            yield _issue("md-wrap", file, line, "prose paragraph spans physical lines",
                         "join the paragraph onto one physical line")
        for row in document:
            allowed = {match[1].casefold() for match in _EXEMPT.finditer(row.original)}
            for term in dict.fromkeys(match[1].casefold() for match in _TERM.finditer(markdown.prose(row.text))):
                if term not in allowed:
                    yield _issue("concrete-terms", file, row.number, f"use concrete wording instead of {term!r}",
                                 _TERMS[term])


def main(argv=None, *, default_root=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=default_root or Path(__file__).resolve().parents[2])
    parser.add_argument("--mode", choices=("fast", "history"), default="fast")
    parser.add_argument("--base-sha")
    args = parser.parse_args(argv)
    if args.mode == "history" and not args.base_sha:
        parser.error("--mode history requires --base-sha")
    root = args.root.resolve()
    found = False
    try:
        checks = _fast_findings(root) if args.mode == "fast" else docs_history.findings(root, args.base_sha)
        for gate, finding in checks:
            found = True
            print(finding.format(gate))
    except (OSError, ValueError) as exc:
        print(Finding(".", 1, str(exc), "check the repository and provide an available base commit").format("doc-history"))
        return 1
    return int(found)


if __name__ == "__main__":
    raise SystemExit(main())
