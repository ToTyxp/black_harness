"""Private, durable registry, event state, and dead-code baselines."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
from functools import partial
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
from typing import Any, Iterator
from uuid import uuid4

DEFAULT_COMMIT_INTERVAL = 10
MAX_ACTIVE_PROPOSED = 5
NEW = "NEW"
IGNORED = "IGNORED"
WRITTEN = "WRITTEN"
CLOSED = "CLOSED"

ATLAS_DEFAULTS = {
    "last_atlas_checked_oid": "",
    "last_atlas_oid": "",
    "last_atlas_fingerprint": "",
    "last_atlas_llm_fingerprint": "",
    "atlas_mode": "none",
    "atlas_version_id": "",
}

_SHA256 = re.compile(r"[0-9a-f]{64}")
_REPO_HASH = re.compile(r"repo_[0-9a-f]{12}")


class PatrolStoreError(ValueError):
    """Invalid steward repository or state."""


def repo_hash_for_path(repo: str | os.PathLike[str]) -> str:
    real = os.path.realpath(Path(repo).expanduser())
    digest = hashlib.sha256(real.encode("utf-8", "surrogatepass")).hexdigest()[:12]
    return f"repo_{digest}"


def default_steward_root(override: Path | str | None = None) -> Path:
    raw = (
        str(override)
        if override is not None
        else os.environ.get("BBX_STEWARD_STATE_DIR")
        or os.environ.get("BBX_PATROL_LOG_DIR")
        or "~/.local/state/bbx/steward"
    )
    return Path(raw).expanduser().resolve()


@contextmanager
def open_readonly_dir(path: str | Path, *, dir_fd: int | None = None) -> Iterator[int]:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd)
    try:
        yield fd
    finally:
        os.close(fd)


@contextmanager
def open_private_dir(path: str | Path, *, dir_fd: int | None = None, create: bool = False) -> Iterator[int]:
    if create:
        if dir_fd is None:
            Path(path).mkdir(mode=0o700, parents=True, exist_ok=True)
        else:
            try:
                os.mkdir(path, mode=0o700, dir_fd=dir_fd)
            except FileExistsError:
                pass
    with open_readonly_dir(path, dir_fd=dir_fd) as fd:
        if stat.S_IMODE(os.fstat(fd).st_mode) != 0o700:
            os.fchmod(fd, 0o700)
        yield fd


@contextmanager
def open_regular_file(name: str | Path, flags: int = os.O_RDONLY, *, dir_fd: int | None = None) -> Iterator[int]:
    fd = os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=dir_fd)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise PatrolStoreError(f"Expected regular file: {name}")
        if flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT) and stat.S_IMODE(info.st_mode) != 0o600:
            os.fchmod(fd, 0o600)
        yield fd
    finally:
        os.close(fd)


def write_atomic_text(directory_fd: int, name: str, text: str) -> None:
    temporary = f".{name}.{uuid4().hex}.tmp"
    with open_regular_file(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, dir_fd=directory_fd) as fd:
        try:
            with os.fdopen(fd, "w", encoding="utf-8", closefd=False) as stream:
                stream.write(text)
                stream.flush()
                os.fsync(fd)
            os.replace(temporary, name, src_dir_fd=directory_fd, dst_dir_fd=directory_fd)
            os.fsync(directory_fd)
        finally:
            try:
                os.unlink(temporary, dir_fd=directory_fd)
            except FileNotFoundError:
                pass


def write_atomic_json(directory_fd: int, name: str, value: Any) -> None:
    write_atomic_text(directory_fd, name, json.dumps(value, ensure_ascii=False, allow_nan=False, indent=2, sort_keys=True) + "\n")


def read_json_if_exists(directory_fd: int, name: str, default: Any) -> Any:
    try:
        with open_regular_file(name, dir_fd=directory_fd) as fd:
            with os.fdopen(fd, "r", encoding="utf-8", closefd=False) as stream:
                return json.load(stream)
    except FileNotFoundError:
        return default


def _read_registry(directory_fd: int) -> dict[str, Any]:
    data = read_json_if_exists(directory_fd, "registry.json", None)
    if data is None:
        data = read_json_if_exists(directory_fd, "repos.json", {"repos": {}})
    if not isinstance(data, dict) or not isinstance(data.get("repos"), dict):
        raise PatrolStoreError("Invalid steward registry")
    return data


def validate_baseline_inventory(inventory: Any) -> dict[str, dict[str, int]]:
    if not isinstance(inventory, dict):
        raise PatrolStoreError("Baseline inventory must be a JSON object")
    cleaned: dict[str, dict[str, int]] = {}
    for file, counts in inventory.items():
        if not isinstance(file, str):
            raise PatrolStoreError("Baseline file key must be a string")
        path = PurePosixPath(file)
        if (
            file in {"", "."}
            or path.is_absolute()
            or ".." in path.parts
            or path.as_posix() != file
            or any(ch in file for ch in "\\\r\n\0")
            or not isinstance(counts, dict)
        ):
            raise PatrolStoreError(f"Invalid baseline entry for {file!r}")
        inner: dict[str, int] = {}
        for digest, count in counts.items():
            if not isinstance(digest, str) or not _SHA256.fullmatch(digest) or type(count) is not int or count <= 0:
                raise PatrolStoreError(f"Invalid baseline count in {file!r}")
            inner[digest] = count
        if inner:
            cleaned[file] = inner
    return cleaned


class StewardWorkspace:
    """Serialize each repository independently and replace shared registry state atomically."""

    def __init__(self, state_dir: Path | str | None = None) -> None:
        self.root = default_steward_root(state_dir)

    def ensure_repo_outside_state(self, repo: Path) -> Path:
        canon = repo.expanduser().resolve()
        if self.root.is_relative_to(canon):
            raise PatrolStoreError("Steward state directory must be outside the target repository")
        return canon

    def repo_dir(self, repo_hash: str) -> Path:
        if not _REPO_HASH.fullmatch(repo_hash):
            raise PatrolStoreError("Invalid repository hash")
        return self.root / repo_hash

    def atlas_dir(self, repo_hash: str) -> Path:
        return self.repo_dir(repo_hash) / "atlas"

    @contextmanager
    def repo_lock(self, repo: Path) -> Iterator[None]:
        canon = self.ensure_repo_outside_state(repo)
        with self._repo_state(repo_hash_for_path(canon), create=True) as repo_fd:
            with open_regular_file(".repo.lock", os.O_CREAT | os.O_RDWR, dir_fd=repo_fd) as lock_fd:
                fcntl.flock(lock_fd, fcntl.LOCK_EX)
                yield

    @contextmanager
    def _repo_state(self, repo_hash: str, *, create: bool = False) -> Iterator[int]:
        open_directory = partial(open_private_dir, create=True) if create else open_readonly_dir
        with open_directory(self.root) as root_fd:
            with open_directory(self.repo_dir(repo_hash).name, dir_fd=root_fd) as repo_fd:
                yield repo_fd

    def load_events(self, repo_hash: str) -> dict[str, Any]:
        default = {"events": {}, "session_sources": {}}
        try:
            with self._repo_state(repo_hash) as repo_fd:
                data = read_json_if_exists(repo_fd, "llm_events.json", default)
        except FileNotFoundError:
            return default
        if not isinstance(data, dict) or any(not isinstance(data.get(key), dict) for key in default):
            raise PatrolStoreError("Invalid llm_events.json")
        return data

    def save_events(self, repo_hash: str, state: dict[str, Any]) -> None:
        with self._repo_state(repo_hash, create=True) as repo_fd:
            write_atomic_json(repo_fd, "llm_events.json", state)

    @contextmanager
    def _registry(self, *, write: bool = False) -> Iterator[dict[str, dict[str, Any]]]:
        if not write:
            # Writers publish by atomic replacement, so a read needs no lock file.
            try:
                with open_readonly_dir(self.root) as root_fd:
                    data = _read_registry(root_fd)
            except FileNotFoundError:
                data = {"repos": {}}
            yield data["repos"]
            return
        with open_private_dir(self.root, create=True) as root_fd:
            with open_regular_file(".registry.lock", os.O_CREAT | os.O_RDWR, dir_fd=root_fd) as lock_fd:
                fcntl.flock(lock_fd, fcntl.LOCK_EX)
                data = _read_registry(root_fd)
                yield data["repos"]
                write_atomic_json(root_fd, "registry.json", data)

    def register_repo(
        self,
        repo: Path,
        *,
        tail_cursor: str,
        commit_interval: int,
        initial_oid: str,
        knip_status: str,
    ) -> dict[str, Any]:
        canon = self.ensure_repo_outside_state(repo)
        repo_hash = repo_hash_for_path(canon)
        now = datetime.now(timezone.utc).isoformat()
        with self._registry(write=True) as repos:
            previous = repos.get(repo_hash, {})
            entry = {
                **ATLAS_DEFAULTS,
                **previous,
                "repo_hash": repo_hash,
                "repo_path": str(canon),
                "repo_name": canon.name,
                "enabled": True,
                "commit_interval": commit_interval,
                "anomaly_cursor": tail_cursor,
                "session_cursor": tail_cursor,
                "last_mechanical_oid": previous.get("last_mechanical_oid") or initial_oid,
                "last_patrol_oid": previous.get("last_patrol_oid") or initial_oid,
                "knip_status": previous.get("knip_status", knip_status),
                "enabled_at": previous.get("enabled_at") or now,
                "updated_at": now,
            }
            repos[repo_hash] = entry
        return entry

    def disable_repo(self, repo: Path) -> dict[str, Any] | None:
        repo_hash = repo_hash_for_path(self.ensure_repo_outside_state(repo))
        with self._registry(write=True) as repos:
            entry = repos.get(repo_hash)
            if entry is not None:
                entry.update(enabled=False, updated_at=datetime.now(timezone.utc).isoformat())
            return entry

    def update_repo(self, repo_hash: str, **updates: Any) -> dict[str, Any]:
        with self._registry(write=True) as repos:
            entry = repos[repo_hash]
            entry.update(updates)
            entry["updated_at"] = datetime.now(timezone.utc).isoformat()
            return entry

    def list_repos(self, *, enabled_only: bool = False) -> list[dict[str, Any]]:
        with self._registry() as repos:
            return sorted(
                (entry for entry in repos.values() if not enabled_only or entry.get("enabled") is True),
                key=lambda entry: entry["repo_path"],
            )

    def get_repo(self, repo: Path) -> dict[str, Any] | None:
        with self._registry() as repos:
            return repos.get(repo_hash_for_path(repo))

    def load_dead_code_baseline(self, repo: Path) -> tuple[dict[str, dict[str, int]], bool]:
        """Return (inventory, is_in_repo_baseline). Prefer in-repo versioned baseline when present."""
        canon = self.ensure_repo_outside_state(repo)
        in_repo = canon / "scripts" / "checks" / "baselines" / "dead-code.baseline.json"
        if in_repo.is_file() and not in_repo.is_symlink():
            return validate_baseline_inventory(json.loads(in_repo.read_text(encoding="utf-8"))), True
        try:
            with self._repo_state(repo_hash_for_path(canon)) as repo_fd:
                raw = read_json_if_exists(repo_fd, "dead_code.baseline.json", {})
                return validate_baseline_inventory(raw), False
        except FileNotFoundError:
            return {}, False

    def save_dead_code_baseline(self, repo: Path, inventory: dict[str, dict[str, int]]) -> Path:
        canon = self.ensure_repo_outside_state(repo)
        validated = validate_baseline_inventory(inventory)
        r_hash = repo_hash_for_path(canon)
        with open_private_dir(self.root, create=True) as root_fd:
            with open_private_dir(r_hash, dir_fd=root_fd, create=True) as repo_fd:
                write_atomic_json(repo_fd, "dead_code.baseline.json", validated)
        return self.repo_dir(r_hash) / "dead_code.baseline.json"
