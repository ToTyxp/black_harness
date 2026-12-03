"""Prepare, gate, publish, and reconcile steward documents."""

from __future__ import annotations

from contextlib import ExitStack, contextmanager
import hashlib
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
from typing import Any, Iterator
from uuid import uuid4

from .doc_archiver import rewrite_note_as_archived, validate_note_draft
from .snapshot import blob_oid_at_commit, git_env, run_git
from .store import CLOSED, MAX_ACTIVE_PROPOSED, WRITTEN, PatrolStoreError, open_regular_file

NOTES = ".agents/notes"
POSTMORTEMS = "docs/postmortem"
PROPOSED = NOTES + "/proposed/"
_GATE = "scripts/checks/check_docs_and_notes.py"
_POSTMORTEM = re.compile(r"docs/postmortem/[0-9]{4}-[a-z0-9][a-z0-9-]*\.md")
_NOTE = re.compile(
    r"\.agents/notes/(proposed|implemented|rejected|archived)"
    r"/(feature|bug-fix|simplification|architecture|process|testing)/[0-9]{4}-[0-9]{2}-[0-9]{2}-[a-z0-9][a-z0-9-]*\.md"
)
_MARKER = re.compile(rb"<!-- bbx-steward-doc: ([0-9a-f]{32}) -->")
_ARCHIVED = NOTES + "/archived/"


class GateRejected(PatrolStoreError):
    """A candidate needs revision before publication."""


class QuotaDeferred(PatrolStoreError):
    """The working tree has insufficient proposed-note slots."""


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def repo_relative(value: Any) -> str:
    if not isinstance(value, str):
        raise GateRejected("Expected a repository-relative path")
    path = PurePosixPath(value)
    if (value in {"", "."} or path.is_absolute() or value != path.as_posix()
            or any(part in {"..", ".git", ".task-tmp"} for part in path.parts)
            or any(ord(char) < 32 or char == "\\" for char in value)):
        raise GateRejected("Invalid repository-relative path")
    return value


@contextmanager
def _parent(root: Path, rel_path: str, *, create: bool = False) -> Iterator[tuple[int, str]]:
    *parents, name = PurePosixPath(repo_relative(rel_path)).parts
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    with ExitStack() as stack:
        fd = os.open(root, flags)
        stack.callback(os.close, fd)
        for part in parents:
            if create:
                try:
                    os.mkdir(part, dir_fd=fd)
                except FileExistsError:
                    pass
                os.fsync(fd)
            fd = os.open(part, flags, dir_fd=fd)
            stack.callback(os.close, fd)
        yield fd, name


def _read_at(fd: int, name: str) -> bytes:
    with open_regular_file(name, dir_fd=fd) as file_fd:
        with os.fdopen(file_fd, "rb", closefd=False) as stream:
            return stream.read()


def _read(root: Path, rel_path: str) -> bytes | None:
    try:
        with _parent(root, rel_path) as (fd, name):
            return _read_at(fd, name)
    except FileNotFoundError:
        return None


def _managed_files(repo: Path, directory: str) -> Iterator[Path]:
    root = repo / directory
    if not root.is_dir() or root.resolve() != root:
        return
    for parent, dirs, names in os.walk(root):
        dirs[:] = sorted(set(dirs) - {"archived", ".git", ".task-tmp"})
        for name in sorted(names):
            path = Path(parent) / name
            if path.suffix == ".md" and stat.S_ISREG(path.lstat().st_mode):
                yield path


def active_inventory(repo: Path) -> list[str]:
    return [path.relative_to(repo).as_posix()
            for directory in (NOTES, POSTMORTEMS)
            for path in _managed_files(repo, directory)]


def proposed_paths(repo: Path) -> set[str]:
    return {path.relative_to(repo).as_posix() for path in _managed_files(repo, PROPOSED)}


def _document(rel_path: str, source: str, *, archived: bool = False) -> dict[str, Any]:
    if not archived and (rel_path.startswith(_ARCHIVED) or
                         not (_NOTE.fullmatch(rel_path) or _POSTMORTEM.fullmatch(rel_path))):
        raise GateRejected("New documents must be active notes or numbered postmortems")
    if not isinstance(source, str) or not source.strip() or len(source) > 60000 or "\0" in source:
        raise GateRejected("Invalid document content")
    try:
        encoded = source.encode()
    except UnicodeError as exc:
        raise GateRejected("Document must be valid UTF-8") from exc
    if not archived and _MARKER.search(encoded):
        raise GateRejected("Document content already contains a steward marker")
    doc_id = uuid4().hex
    content = source.rstrip() + f"\n\n<!-- bbx-steward-doc: {doc_id} -->\n"
    return {
        "doc_id": doc_id, "rel_path": rel_path, "sha256": sha256(content.encode()),
        "is_proposed": rel_path.startswith(PROPOSED), "content": content,
    }


def prepare_manifest(repo: Path, delivered_oid: str, decision: dict[str, Any]) -> dict[str, Any]:
    docs = [_document(repo_relative(row.get("rel_path")), row.get("content")) for row in decision["files"]]
    moves = []
    for row in decision["archive_moves"]:
        source = repo_relative(row.get("source"))
        dest = repo_relative(row.get("dest"))
        note = _NOTE.fullmatch(source)
        if (not note or note[1] == "archived" or dest != f"{_ARCHIVED}{source.split('/', 3)[3]}"):
            raise GateRejected("Archive destination must retain the committed note's category and filename")
        committed = blob_oid_at_commit(repo, delivered_oid, source)
        before = _read(repo, source)
        if not committed or before is None or before != run_git(repo, "cat-file", "blob", committed):
            raise GateRejected("Archive source must match the delivered note")
        archived = rewrite_note_as_archived(before.decode("utf-8"))
        doc = _document(dest, archived, archived=True)
        docs.append(doc)
        moves.append({"source": source, "dest": dest, "source_sha256": sha256(before), "dest_sha256": doc["sha256"]})
    for doc in docs:
        if blob_oid_at_commit(repo, delivered_oid, doc["rel_path"]):
            raise GateRejected(f"Publication destination already exists in the delivered tree: {doc['rel_path']}")
    return {"docs": docs, "archive_moves": moves}


def _check_quota(repo: Path, docs: list[dict[str, Any]], moves: list[dict[str, Any]]) -> None:
    proposed = proposed_paths(repo)
    new = {doc["rel_path"] for doc in docs if doc["is_proposed"]} - proposed
    if len(new) > MAX_ACTIVE_PROPOSED:
        raise GateRejected("A decision may introduce at most five proposed notes")
    if new and len(proposed - {move["source"] for move in moves} | new) > MAX_ACTIVE_PROPOSED:
        raise QuotaDeferred("Working tree has insufficient proposed-note slots")


def _check_inputs(repo: Path, docs: list[dict[str, Any]], moves: list[dict[str, Any]], *, recovery: bool) -> None:
    if len({doc["rel_path"] for doc in docs}) != len(docs) or len({move["source"] for move in moves}) != len(moves):
        raise GateRejected("Duplicate publication path")
    dest_hashes = {}
    for doc in docs:
        before = _read(repo, doc["rel_path"])
        if before is not None and (not recovery or sha256(before) != doc["sha256"]):
            raise GateRejected(f"Publication destination is occupied: {doc['rel_path']}")
        if sha256(doc["content"].encode()) != doc["sha256"]:
            raise GateRejected("Publication manifest content differs from its hash")
        dest_hashes[doc["rel_path"]] = doc["sha256"]
    for move in moves:
        if move["source"] in dest_hashes or dest_hashes.get(move["dest"]) != move["dest_sha256"]:
            raise GateRejected("Archive move does not match the publication documents")
        before = _read(repo, move["source"])
        if before is None:
            dest = _read(repo, move["dest"])
            if not recovery or dest is None or sha256(dest) != move["dest_sha256"]:
                raise GateRejected(f"Archive source is missing: {move['source']}")
        elif sha256(before) != move["source_sha256"]:
            raise GateRejected(f"Archive source has changed: {move['source']}")


def _builtin_fallback(preview: Path, docs: list[dict[str, Any]]) -> None:
    for doc in docs:
        name, content = doc["rel_path"], doc["content"]
        if name.startswith(NOTES + "/"):
            errors = validate_note_draft(name, content)
            if errors:
                raise GateRejected(f"builtin_fallback: {name}: {'; '.join(errors)}")
        else:
            headings = re.findall(r"^## (.+?)\s*$", content, re.M)
            guardrails = re.search(r"^## Guardrails\s*\n(.*?)(?=^#{1,2} |\Z)", content, re.S | re.M)
            links = re.findall(r"\]\(([^)]+)\)", guardrails[1]) if guardrails else []
            guards = [(preview / name).parent.joinpath(link.split("#", 1)[0]).resolve() for link in links]
            if "Executive summary" not in headings or not any(
                path.is_relative_to(preview) and path.is_file()
                and any(part in {"tests", "test", "checks", "guards"} for part in path.relative_to(preview).parts[:-1])
                for path in guards
            ):
                raise GateRejected(f"builtin_fallback: {name} requires an Executive summary and a Guardrails test or check link")


def _skip_overlay_entries(directory: str, names: list[str]) -> set[str]:
    skipped = {".git", ".task-tmp", "__pycache__"}.intersection(names)
    for name in set(names) - skipped:
        mode = (Path(directory) / name).lstat().st_mode
        if not (stat.S_ISREG(mode) or stat.S_ISDIR(mode) or stat.S_ISLNK(mode)):
            skipped.add(name)
    return skipped


def verify_overlay(repo: Path, manifests: list[dict[str, Any]]) -> str:
    docs = [doc for manifest in manifests for doc in manifest["docs"]]
    moves = [move for manifest in manifests for move in manifest["archive_moves"]]
    _check_quota(repo, docs, moves)
    _check_inputs(repo, docs, moves, recovery=False)
    with TemporaryDirectory(prefix="bbx-steward-overlay-") as scratch:
        preview = Path(scratch).resolve() / "tree"
        if preview.is_relative_to(repo):
            raise PatrolStoreError("Steward overlay must stay outside the target repository")
        shutil.copytree(repo, preview, symlinks=True, ignore=_skip_overlay_entries)
        for move in moves:
            with _parent(preview, move["source"]) as (fd, name):
                os.unlink(name, dir_fd=fd)
        for doc in docs:
            with _parent(preview, doc["rel_path"], create=True) as (fd, name):
                with os.fdopen(os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644, dir_fd=fd), "wb") as stream:
                    stream.write(doc["content"].encode())
        if _read(preview, _GATE) is None:
            _builtin_fallback(preview, docs)
            return "builtin_fallback"
        try:
            proc = subprocess.run(
                [sys.executable, "-B", str(preview / _GATE), "--root", str(preview), "--mode", "fast"],
                cwd=preview, env=git_env(), stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30,
            )
        except subprocess.TimeoutExpired as exc:
            raise GateRejected("Repository docs gate timed out") from exc
        if proc.returncode:
            raise GateRejected((proc.stdout or proc.stderr).strip()[:4000] or f"Repository docs gate exited {proc.returncode}")
        return "repo_gate"


def _create_verified(repo: Path, doc: dict[str, Any]) -> None:
    rel_path, payload = doc["rel_path"], doc["content"].encode()
    temporary = f".bbx-steward-{doc['doc_id']}.tmp"
    with _parent(repo, rel_path, create=True) as (fd, name):
        try:
            leftover = _read_at(fd, temporary)
        except FileNotFoundError:
            pass
        else:
            if not payload.startswith(leftover):
                raise GateRejected(f"Publication temporary file changed: {rel_path}")
            os.unlink(temporary, dir_fd=fd)
        try:
            before = _read_at(fd, name)
        except FileNotFoundError:
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
            file_fd = os.open(temporary, flags, 0o644, dir_fd=fd)
            try:
                with os.fdopen(file_fd, "wb") as stream:
                    stream.write(payload)
                    stream.flush()
                    os.fsync(stream.fileno())
                try:
                    os.link(temporary, name, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
                except FileExistsError:
                    pass
                before = _read_at(fd, name)
            finally:
                os.unlink(temporary, dir_fd=fd)
        if sha256(before) != doc["sha256"]:
            raise GateRejected(f"Publication destination changed: {rel_path}")
        os.fsync(fd)


def _remove_archive_source(repo: Path, move: dict[str, Any]) -> None:
    dest = _read(repo, move["dest"])
    if dest is None or sha256(dest) != move["dest_sha256"]:
        raise GateRejected(f"Archive destination is missing or changed: {move['dest']}")
    try:
        with _parent(repo, move["source"]) as (fd, name):
            before = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if sha256(_read_at(fd, name)) != move["source_sha256"] or before != os.stat(
                name, dir_fd=fd, follow_symlinks=False
            ):
                raise GateRejected(f"Archive source changed: {move['source']}")
            os.unlink(name, dir_fd=fd)
            os.fsync(fd)
    except FileNotFoundError:
        pass


def publish_manifest(repo: Path, manifest: dict[str, Any]) -> None:
    docs, moves = manifest["docs"], manifest["archive_moves"]
    _check_inputs(repo, docs, moves, recovery=True)
    _check_quota(repo, docs, moves)
    for doc in docs:
        if not doc["is_proposed"]:
            _create_verified(repo, doc)
    for move in moves:
        _remove_archive_source(repo, move)
    for doc in docs:
        if doc["is_proposed"]:
            _check_quota(repo, [doc], [])
            _create_verified(repo, doc)


def _working_markers(repo: Path, wanted: set[bytes]) -> set[bytes]:
    found: set[bytes] = set()

    def onerror(error: OSError) -> None:
        raise error

    for parent, dirs, names in os.walk(repo, onerror=onerror):
        dirs[:] = sorted(set(dirs) - {".git", ".task-tmp"})
        for name in names:
            path = Path(parent) / name
            try:
                if not stat.S_ISREG(path.lstat().st_mode):
                    continue
                with open_regular_file(path) as fd, os.fdopen(fd, "rb", closefd=False) as stream:
                    overlap = b""
                    while chunk := stream.read(65536):
                        data = overlap + chunk
                        found.update(wanted.intersection(_MARKER.findall(data)))
                        if found == wanted:
                            return found
                        overlap = data[-64:]
            except FileNotFoundError:
                continue
    return found


def reconcile_written(repo: Path, delivered_oid: str, events: dict[str, Any]) -> bool:
    written = [event for event in events.values() if event["state"] == WRITTEN]
    docs = [doc for event in written for doc in event["publish_manifest"]["docs"] if doc["delivery"] == "pending"]
    if not docs:
        return False
    delivered_paths = {
        os.fsdecode(row.split(b"\t", 1)[1])
        for row in run_git(repo, "ls-tree", "-rz", delivered_oid).split(b"\0")
        if row.startswith((b"100644 blob ", b"100755 blob "))
    }
    wanted = [doc["doc_id"] for doc in docs if doc["rel_path"] not in delivered_paths]
    delivered_ids = set()
    if wanted:
        patterns = [arg for doc_id in wanted for arg in ("-e", f"<!-- bbx-steward-doc: {doc_id} -->")]
        matches = run_git(repo, "grep", "-h", "-I", "-F", "-o", *patterns, delivered_oid, "--", allowed_codes=(0, 1))
        delivered_ids = set(_MARKER.findall(matches))
    missing = set()
    changed = False
    for doc in docs:
        doc_id = doc["doc_id"].encode()
        if doc["rel_path"] in delivered_paths or doc_id in delivered_ids:
            doc["delivery"] = "committed"
            changed = True
        else:
            path = repo / doc["rel_path"]
            if path.resolve() != path or not path.is_file():
                missing.add(doc_id)
    if missing:
        working_ids = _working_markers(repo, missing)
        for doc in docs:
            if doc["doc_id"].encode() in missing - working_ids:
                doc["delivery"] = "dismissed"
                changed = True
    for event in written:
        deliveries = {doc["delivery"] for doc in event["publish_manifest"]["docs"]}
        if "pending" not in deliveries:
            event.update(state=CLOSED, disposition="committed" if "committed" in deliveries else "dismissed")
    return changed
