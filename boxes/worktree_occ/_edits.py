"""Apply a batch to regular files from an immutable Git tree."""

from dataclasses import asdict, dataclass
import os

from contracts.ports.runner_contract import DeliverableItem
from contracts.primitives.batch_edits import apply_batch_edits
from vocab import BbxError

from . import _git as g
from .hooks.rules import check_path

REGULAR = ("100644", "100755")


@dataclass(frozen=True)
class Entry:
    mode: str
    oid: str
    size: int


def entries(repo, base, paths=None):
    files = {}
    if paths is None:
        args = ("ls-tree", "-rlz", base)
    elif not paths:
        return files
    else:
        args = ("--literal-pathspecs", "ls-tree", "-lz", base, "--", *paths)
    for record in g.output(repo, *args).split(b"\0"):
        if record:
            metadata, name = record.split(b"\t", 1)
            mode, kind, oid, size = metadata.decode().split()
            if kind == "tree":
                continue
            files[os.fsdecode(name)] = Entry(mode, oid, int(size) if size != "-" else 0)
    return files


def manifest(edits):
    ops = {"create": "add", "replace": "modify", "edit": "modify", "delete": "delete", "rename": "rename"}
    return [asdict(DeliverableItem(edit.path, ops[edit.op], edit.from_path))
            for edit in {edit.path: edit for edit in edits}.values()]


def apply(repo, base, edits, scope):
    paths = {path for edit in edits for path in (edit.path, edit.from_path) if path}
    files = entries(repo, base, sorted(paths))
    sources, modes = {}, {}
    for edit in edits:
        source = edit.from_path or edit.path
        for path in {source, edit.path}:
            try:
                check_path(path, scope)
            except ValueError as exc:
                code = "PROTECTED_PATH" if str(exc).startswith("Protected path:") else "GIT_FENCE_DENY"
                raise BbxError("audit", code, str(exc)) from exc
            if path in files and path not in sources:
                entry = files[path]
                if entry.mode not in REGULAR:
                    raise BbxError("audit", "GIT_FENCE_DENY", path)
                sources[path] = g.output(repo, "cat-file", "blob", entry.oid)
        modes[edit.path] = files[source].mode if source in files else "100644"
    try:
        updated = apply_batch_edits(sources, edits)
    except ValueError as exc:
        raise BbxError("audit", "INVALID_EDITS", str(exc)) from exc
    return sources.keys() - updated.keys(), {path: (modes[path], data) for path, data in updated.items()}
