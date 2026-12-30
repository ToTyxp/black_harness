"""Bounded, one-based context from a frozen base and explicit objective documents."""

import ast
from io import StringIO
from pathlib import Path
import re

from contracts.primitives.batch_edits import ContextRef, parse_context_ref
from contracts.primitives.json_strict import dumps_strict
from contracts.primitives.path_rules import matches
from vocab import BbxError

from . import _edits, _git as g


def encode(payload, limit):
    prompt = dumps_strict(payload, ensure_ascii=False, separators=(",", ":"))
    if len(prompt.encode()) > limit:
        raise BbxError("context", "CONTEXT_ROUNDS_EXCEEDED", "Context byte budget exceeded")
    return prompt


def text_blob(repo, entry):
    if entry.mode in _edits.REGULAR:
        data = g.output(repo, "cat-file", "blob", entry.oid)
        if b"\0" not in data:
            try:
                return data.decode("utf-8")
            except UnicodeDecodeError:
                return None
    return None


def _symbols(path, text, lines):
    if path.endswith(".py"):
        try:
            tree = ast.parse(text)
        except (SyntaxError, RecursionError, ValueError):
            tree = None
        if tree:
            return [dict(name=node.name, start_line=node.lineno, end_line=node.end_lineno)
                    for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))]
    symbol = re.compile(r"^\s*(?:export\s+)?(?:async\s+)?(?:class|def|function|fn|func|interface|struct)\s+(\w+)")
    return [dict(name=match[1], start_line=i, end_line=i)
            for i, line in enumerate(lines, 1) if (match := symbol.match(line))]


def _block(ref, text, inline=True, *, clamp_end=False):
    # Python source lines end at LF, CRLF or CR. Preserve the original terminators.
    lines = StringIO(text, newline="").readlines()
    block = dict(path=ref.path, size=len(text.encode()), line_count=len(lines))
    if not inline:
        return dict(block, symbols=_symbols(ref.path, text, lines))
    if not lines and (ref.start_line is None or (clamp_end and ref.start_line == 1)):
        return dict(block, text="")
    start, end = ref.start_line or 1, ref.end_line or len(lines)
    if clamp_end:
        end = min(end, len(lines))
    if start > len(lines) or end > len(lines):
        raise BbxError("context", "INVALID_CONTEXT_RANGE", ref.path)
    return dict(block, start_line=start, end_line=end,
                text="".join(f"{i}: {lines[i-1]}" for i in range(start, end + 1)))


def _pin(attempt, path, entry):
    pin = {"path": path, "blob_oid": entry.oid}
    pins = attempt["dynamic_read_pins"]
    if pin not in pins:
        pins.append(pin)


_RULES = ("AGENTS.md", "CLAUDE.md")


def _references(repo, base, refs, files):
    tree = None
    for name in _RULES:
        if name in files:
            yield ContextRef(name), files[name], False
    for ref in refs:
        if ref.path in files:
            yield ref, files[ref.path], False
        elif ref.start_line is not None:
            raise BbxError("context", "CONTEXT_NOT_FOUND", ref.path)
        elif any(c in ref.path for c in "*?["):
            if tree is None:
                tree = _edits.entries(repo, base)
            for path, entry in tree.items():
                if matches(path, ref.path):
                    yield ContextRef(path), entry, True
        else:
            yield ref, None, False


def initial(repo, state, run, attempt, policy):
    blocks, omitted, missing = {}, {}, []
    spec = attempt["spec"]
    refs = [parse_context_ref(raw) for raw in spec["context_refs"]]
    conflicts = attempt.get("rebase_conflicts", ())
    sources = {}
    for key in ("plan", "prior_review"):
        if key in spec:
            path = Path(spec[key])
            for root in (Path(run["child_wt"]), repo):
                if path.is_relative_to(root):
                    path = path.relative_to(root)
                    break
            sources[key] = path
    paths = {*_RULES, *(ref.path for ref in refs), *(row["path"] for row in conflicts),
             *(str(path) for path in sources.values() if not path.is_absolute())}
    base = attempt["base_sha"]
    files = _edits.entries(repo, base, sorted(paths))
    for conflict in conflicts:
        path = conflict["path"]
        _pin(attempt, path, files[path])
    remaining = policy.max_initial_bytes
    for ref, entry, broad in dict.fromkeys(_references(repo, base, refs, files)):
        if entry is None:
            missing.append(ref.path)
            continue
        text = text_blob(repo, entry)
        if entry.mode != "160000":
            _pin(attempt, ref.path, entry)
        if text is None:
            kind = {"120000": "symlink", "160000": "gitlink"}.get(entry.mode, "binary")
            record = dict(path=ref.path, kind=kind, size=entry.size)
            records, key = omitted, (ref.path, kind)
        else:
            inline = ref.start_line is not None or not broad and entry.size <= policy.max_inline_bytes
            record = _block(ref, text, inline)
            if ref.start_line and len(record["text"].encode()) > policy.max_inline_bytes:
                raise BbxError("context", "CONTEXT_ROUNDS_EXCEEDED", ref.path)
            records, key = blocks, (ref.path, inline, record.get("start_line"), record.get("end_line"))
        if key not in records:
            remaining -= len(encode(record, remaining).encode())
            records[key] = record
    documents = {}
    for key, path in sources.items():
        if path.is_absolute():
            if (path.is_symlink() or not path.is_file() or path.resolve().is_relative_to(repo)
                    or path.resolve().is_relative_to(state.workspace_root)):
                raise BbxError("context", "INVALID_CONTEXT_SOURCE", str(path))
            with path.open("rb") as stream:
                data = stream.read(policy.max_initial_bytes + 1)
            if len(data) > policy.max_initial_bytes:
                raise BbxError("context", "CONTEXT_ROUNDS_EXCEEDED", key)
            documents[key] = data.decode()
        else:
            name = str(path)
            if name not in files or (text := text_blob(repo, files[name])) is None:
                raise BbxError("context", "INVALID_CONTEXT_SOURCE", name)
            _pin(attempt, name, files[name])
            documents[key] = text
    attempt["missing_context_refs"] = missing
    return dict(context=list(blocks.values()), omitted_non_text=list(omitted.values()),
                missing_context_refs=missing, documents=documents)


def supplement(repo, attempt, reads, policy, number, total, identity):
    if number > policy.max_context_rounds or len(reads) > policy.max_reads_per_round:
        raise BbxError("context", "CONTEXT_ROUNDS_EXCEEDED")
    base = attempt["base_sha"]
    files = _edits.entries(repo, base, sorted({read.path for read in reads}))
    blocks = []
    for read in reads:
        entry = files.get(read.path)
        if entry is None:
            blocks.append(dict(path=read.path, missing=True))
            continue
        if (text := text_blob(repo, entry)) is None:
            raise BbxError("context", "CONTEXT_NOT_TEXT", read.path)
        blocks.append(_block(read, text, clamp_end=True))
        _pin(attempt, read.path, entry)
    limit = min(policy.max_read_bytes_per_round, policy.max_total_read_bytes - total)
    return encode(dict(identity, context=blocks), limit)
