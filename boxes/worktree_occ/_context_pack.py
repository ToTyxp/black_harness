"""Bounded, one-based context from a frozen base and explicit objective documents."""

import ast
from contextlib import ExitStack, contextmanager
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


def _decode_text(data):
    if b"\0" not in data:
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError:
            return None
    return None


def text_blob(repo, entry):
    if entry.mode in _edits.REGULAR:
        return _decode_text(g.output(repo, "cat-file", "blob", entry.oid))
    return None


def _read_exact(stream, size):
    chunks = []
    remaining = size
    while remaining > 0:
        chunk = stream.read(remaining)
        if not chunk:
            raise BbxError("git", "GIT_FAILED", "Incomplete blob")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


@contextmanager
def _blob_reader(repo, regular_count):
    """Stream one blob at a time over cat-file --batch when reading multiple regular blobs."""
    if regular_count <= 1:
        yield lambda entry: text_blob(repo, entry)
        return
    with ExitStack() as stack:
        process = None

        def read(entry):
            nonlocal process
            if entry.mode not in _edits.REGULAR:
                return None
            if process is None:
                process = stack.enter_context(g.blob_batch(repo))
            oid = entry.oid.encode("ascii")
            expected = oid + b" blob " + str(entry.size).encode("ascii") + b"\n"
            try:
                process.stdin.write(oid + b"\n")
                process.stdin.flush()
                header = process.stdout.readline(len(expected) + 64)
                if header != expected:
                    raise BbxError("git", "GIT_FAILED", "Unexpected blob header")
                data = _read_exact(process.stdout, entry.size)
                if process.stdout.read(1) != b"\n":
                    raise BbxError("git", "GIT_FAILED", "Incomplete blob")
            except OSError as exc:
                raise g._git_io_error(exc) from exc
            return _decode_text(data)

        yield read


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


def commit_pins(attempt, pins):
    for path, entry in pins:
        _pin(attempt, path, entry)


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


def initial(repo, state, run, attempt, policy, *, deferred_pins=None):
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
    staged_pins = [(conflict["path"], files[conflict["path"]]) for conflict in conflicts]
    remaining = policy.max_initial_bytes
    items = list(dict.fromkeys(_references(repo, base, refs, files)))
    regular_count = sum(1 for _, entry, _ in items if entry is not None and entry.mode in _edits.REGULAR)
    regular_count += sum(
        1 for path in sources.values()
        if not path.is_absolute() and (entry := files.get(str(path))) is not None and entry.mode in _edits.REGULAR
    )
    documents = {}
    with _blob_reader(repo, regular_count) as read_text:
        for ref, entry, broad in items:
            if entry is None:
                missing.append(ref.path)
                continue
            text = read_text(entry)
            if entry.mode != "160000":
                staged_pins.append((ref.path, entry))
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
                if name not in files or (text := read_text(files[name])) is None:
                    raise BbxError("context", "INVALID_CONTEXT_SOURCE", name)
                staged_pins.append((name, files[name]))
                documents[key] = text
    if deferred_pins is None:
        commit_pins(attempt, staged_pins)
        attempt["missing_context_refs"] = missing
    else:
        deferred_pins.extend(staged_pins)
    return dict(context=list(blocks.values()), omitted_non_text=list(omitted.values()),
                missing_context_refs=missing, documents=documents)


def supplement(repo, attempt, reads, policy, number, total, identity):
    if number > policy.max_context_rounds or len(reads) > policy.max_reads_per_round:
        raise BbxError("context", "CONTEXT_ROUNDS_EXCEEDED")
    base = attempt["base_sha"]
    files = _edits.entries(repo, base, sorted({read.path for read in reads}))
    regular_count = sum(
        1 for read in reads if (entry := files.get(read.path)) is not None and entry.mode in _edits.REGULAR
    )
    blocks, staged_pins = [], []
    with _blob_reader(repo, regular_count) as read_text:
        for read in reads:
            entry = files.get(read.path)
            if entry is None:
                blocks.append(dict(path=read.path, missing=True))
                continue
            if (text := read_text(entry)) is None:
                raise BbxError("context", "CONTEXT_NOT_TEXT", read.path)
            blocks.append(_block(read, text, clamp_end=True))
            staged_pins.append((read.path, entry))
    limit = min(policy.max_read_bytes_per_round, policy.max_total_read_bytes - total)
    encoded = encode(dict(identity, context=blocks), limit)
    for path, entry in staged_pins:
        _pin(attempt, path, entry)
    return encoded
