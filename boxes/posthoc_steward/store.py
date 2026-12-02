"""Out-of-repository 0700/0600 journals, monotonic baselines, repo registry, and patrol drafts."""

from __future__ import annotations

from contextlib import ExitStack, contextmanager
import datetime as dt
import fcntl
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import posixpath
import re
import stat
from typing import Any, Iterator
from uuid import uuid4

DEFAULT_MAX_ISSUES_PER_RUN = 5
DEFAULT_MAX_OPEN_DRAFTS = 15
DEFAULT_COMMIT_INTERVAL = 10
VERIFIED_DRAFT = "VERIFIED_DRAFT"
TRIAGED = "TRIAGED"
CLOSED = "CLOSED"

_RUN_EVENTS = "events.jsonl"
_COVERAGE = "coverage.jsonl"
_ISSUES = "issues.jsonl"
_SUPPRESSIONS = "suppressions.jsonl"
_RULE_TOKEN = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_CONTENT_HASH = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
_TEMP_COMPONENTS = {".task-tmp", "tmp", "tmpdir", "temp"}
_SYMBOL = re.compile(r"[\w.$@()<>\[\] -]+(?:::[\w.$@()<>\[\] -]+)*")
_ROUTE = re.compile(r"(?:GET|HEAD|POST|PUT|PATCH|DELETE|OPTIONS|TRACE|CONNECT) (/[^\s|\\]*)")


class PatrolStoreError(ValueError):
    """Invalid steward or patrol data or journal state."""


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


def _required_text(record: dict[str, Any], key: str) -> str:
    value = record.get(key)
    if not isinstance(value, str) or not value.strip():
        raise PatrolStoreError(f"{key} must be a nonempty string")
    return value


def _match(value: Any, pattern: re.Pattern[str], field: str) -> str:
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise PatrolStoreError(f"Invalid {field}")
    return value


def _repo_path(path: Any) -> str:
    if not isinstance(path, str) or re.search(r"[:\x00-\x1f\x7f]", path):
        raise PatrolStoreError("Expected a repository-relative path")
    cleaned = path.replace("\\", "/")
    if not cleaned or cleaned.startswith(("/", "~")) or ".." in cleaned.split("/"):
        raise PatrolStoreError("Expected a repository-relative path")
    normal = posixpath.normpath(cleaned)
    if normal == ".":
        raise PatrolStoreError("Expected a repository-relative path")
    return normal


def _stable_path(path: Any) -> str:
    normalized = _repo_path(path)
    if (
        "|" in normalized
        or _TEMP_COMPONENTS.intersection(normalized.lower().split("/"))
        or re.search(r"#L?\d+$", normalized)
    ):
        raise PatrolStoreError("Fingerprint path must identify stable repository content")
    return normalized


def _stable_symbol(value: Any) -> str:
    if value == "":
        return ""
    route = _ROUTE.fullmatch(value) if isinstance(value, str) else None
    if route:
        path = route[1][1:]
        if path:
            _stable_path(path)
            if re.search(r"[?#]", path):
                raise PatrolStoreError("Use a route template without query or fragment")
        return value
    return _match(value.strip() if isinstance(value, str) else value, _SYMBOL, "symbol_or_route")


def _identity(norm_rel_path: Any, symbol_or_route: Any, kind: Any, stable_rule_id: Any) -> tuple[str, str, str, str]:
    return (
        _stable_path(norm_rel_path),
        _stable_symbol(symbol_or_route),
        _match(kind, _RULE_TOKEN, "kind"),
        _match(stable_rule_id, _RULE_TOKEN, "stable_rule_id"),
    )


def stable_fingerprint(norm_rel_path: str, symbol_or_route: str, kind: str, stable_rule_id: str) -> str:
    """Hash a relative source path, symbol or method-qualified route, kind, and catalog rule ID."""
    identity = _identity(norm_rel_path, symbol_or_route, kind, stable_rule_id)
    return hashlib.sha256("|".join(identity).encode("utf-8")).hexdigest()


def _suppression_key(record: dict[str, Any]) -> tuple[str, str, str]:
    return (
        _match(record.get("stable_rule_id"), _RULE_TOKEN, "stable_rule_id"),
        _stable_path(record.get("norm_rel_path")),
        _match(record.get("target_content_hash"), _CONTENT_HASH, "target_content_hash"),
    )


def _coverage_key(record: dict[str, Any]) -> tuple[str, ...]:
    _match(record.get("host_receipt_digest"), _SHA256, "host_receipt_digest")
    if "result" not in record:
        raise PatrolStoreError("Coverage observation requires a result")
    return tuple(_required_text(record, field) for field in ("target", "input_class", "oid"))


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True)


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
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd)
    try:
        if stat.S_IMODE(os.fstat(fd).st_mode) != 0o700:
            os.fchmod(fd, 0o700)
        yield fd
    finally:
        os.close(fd)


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


def _complete_end(fd: int) -> int:
    end = os.fstat(fd).st_size
    while end:
        start = max(0, end - 65536)
        last_newline = os.pread(fd, end - start, start).rfind(b"\n")
        if last_newline >= 0:
            return start + last_newline + 1
        end = start
    return 0


def read_journal(directory_fd: int, name: str) -> Iterator[dict[str, Any]]:
    try:
        with open_regular_file(name, dir_fd=directory_fd) as fd:
            with os.fdopen(fd, "rb", closefd=False) as stream:
                for number, line in enumerate(stream, start=1):
                    if not line.endswith(b"\n"):
                        break
                    try:
                        record = json.loads(line)
                        if isinstance(record, dict):
                            yield record
                            continue
                    except (ValueError, RecursionError):
                        pass
                    raise PatrolStoreError(f"Invalid journal record in {name} on line {number}")
    except FileNotFoundError:
        return


def append_journal(directory_fd: int, name: str, record: dict[str, Any]) -> None:
    payload = memoryview((_json(record) + "\n").encode("utf-8"))
    with open_regular_file(name, os.O_CREAT | os.O_RDWR | os.O_APPEND, dir_fd=directory_fd) as fd:
        end = _complete_end(fd)
        if end != os.fstat(fd).st_size:
            os.ftruncate(fd, end)
        while payload:
            written = os.write(fd, payload)
            if not written:
                raise OSError("Journal write made no progress")
            payload = payload[written:]
        os.fsync(fd)
    os.fsync(directory_fd)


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


def _apply_issue(issues: dict[str, dict[str, Any]], event: dict[str, Any]) -> None:
    issue_id = _match(event.get("issue_id"), _RULE_TOKEN, "issue_id")
    action = event.get("action")
    if action == "created":
        issues[issue_id] = {**event["issue"], "issue_id": issue_id}
    elif action == "seen":
        issues[issue_id]["seen_count"] += 1
        issues[issue_id]["last_seen_at"] = event["at"]
    elif action == "status_changed":
        issues[issue_id]["status"] = event["status"]
    else:
        raise PatrolStoreError("Unknown issue journal action")


def _issues(basket_fd: int) -> dict[str, dict[str, Any]]:
    issues: dict[str, dict[str, Any]] = {}
    for event in read_journal(basket_fd, _ISSUES):
        _apply_issue(issues, event)
    return issues


def _runs(root_fd: int) -> dict[str, dict[str, Any]]:
    return {_match(record.get("run_id"), _RULE_TOKEN, "run_id"): record for record in read_journal(root_fd, _RUN_EVENTS)}


def _coverage(root_fd: int) -> dict[tuple[str, ...], dict[str, Any]]:
    return {_coverage_key(record): record for record in read_journal(root_fd, _COVERAGE)}


def _open_drafts(issues: dict[str, dict[str, Any]]) -> int:
    return sum(issue["status"] == VERIFIED_DRAFT for issue in issues.values())


def _write_state(dirs: dict[str, int], *, runs: Any = None, coverage: Any = None, issues: Any = None) -> dict[str, Any]:
    runs = _runs(dirs["root"]) if runs is None else runs
    coverage = _coverage(dirs["root"]) if coverage is None else coverage
    issues = _issues(dirs["basket"]) if issues is None else issues
    state = {
        "run_ids": sorted(runs),
        "coverage_count": len(coverage),
        "open_drafts": _open_drafts(issues),
    }
    write_atomic_json(dirs["root"], "state.json", state)
    return state


def _write_draft(dirs: dict[str, int], issue: dict[str, Any]) -> None:
    location = issue["norm_rel_path"]
    if issue["symbol_or_route"]:
        location += f" ({issue['symbol_or_route']})"
    draft = (
        f"# {issue['title']}\n\n{issue['summary']}\n\n"
        f"- Location: {location}\n"
        f"- Kind: {issue['kind']}\n"
        f"- Rule: {issue['stable_rule_id']}\n"
        f"- Fingerprint: {issue['fingerprint']}\n"
        f"- Status: {issue['status']}\n"
        f"- Seen: {issue['seen_count']}\n"
    )
    write_atomic_text(dirs["drafts"], f"{issue['issue_id']}.md", draft)


def _record_issue(dirs: dict[str, int], issues: dict[str, dict[str, Any]], issue_id: str, action: str, **fields: Any) -> dict[str, Any]:
    event = {"action": action, "issue_id": issue_id, **fields}
    append_journal(dirs["basket"], _ISSUES, event)
    _apply_issue(issues, event)
    issue = issues[issue_id]
    _write_draft(dirs, issue)
    return issue


def _is_suppressed(root_fd: int, key: tuple[str, str, str], now: dt.datetime) -> bool:
    latest = None
    for record in read_journal(root_fd, _SUPPRESSIONS):
        if _suppression_key(record) == key:
            latest = record
    if latest is None:
        return False
    age = now - dt.datetime.fromisoformat(latest["created_at"])
    return 0 <= age.days < latest["ttl_days"]


class PatrolStore:
    """Journal patrol runs, receipt-backed coverage, suppressions and local issue drafts."""

    def __init__(
        self,
        repo: Path | str,
        *,
        log_dir: Path | str | None = None,
        patrol_root: Path | None = None,
        max_issues_per_run: int = DEFAULT_MAX_ISSUES_PER_RUN,
        max_open_drafts: int = DEFAULT_MAX_OPEN_DRAFTS,
        clock: Any = None,
    ) -> None:
        self.repo = Path(repo).expanduser().resolve()
        if patrol_root is not None:
            self.root = Path(patrol_root).expanduser().resolve()
        else:
            base = default_steward_root(log_dir)
            self.root = base / repo_hash_for_path(self.repo) / "patrol"
        if self.root.is_relative_to(self.repo):
            raise PatrolStoreError("Patrol storage must be outside the repository")
        for quota in (max_issues_per_run, max_open_drafts):
            if type(quota) is not int or quota < 0:
                raise PatrolStoreError("Issue quotas must be nonnegative integers")
        self.max_issues_per_run = max_issues_per_run
        self.max_open_drafts = max_open_drafts
        self._clock = clock or (lambda: dt.datetime.now(dt.timezone.utc))

    def _open_root(self, stack: ExitStack, *, create: bool) -> int:
        steward_base = self.root.parent.parent
        if create:
            steward_base.mkdir(mode=0o700, parents=True, exist_ok=True)
        base_fd = stack.enter_context(open_private_dir(steward_base))
        repo_fd = stack.enter_context(open_private_dir(self.root.parent.name, dir_fd=base_fd, create=create))
        return stack.enter_context(open_private_dir(self.root.name, dir_fd=repo_fd, create=create))

    @contextmanager
    def _read(self, child: str | None = None) -> Iterator[int | None]:
        with ExitStack() as stack:
            try:
                root_fd = self._open_root(stack, create=False)
                if child is not None:
                    root_fd = stack.enter_context(open_private_dir(child, dir_fd=root_fd))
            except FileNotFoundError:
                yield None
            else:
                yield root_fd

    @contextmanager
    def _locked(self) -> Iterator[dict[str, int]]:
        with ExitStack() as stack:
            root_fd = self._open_root(stack, create=True)
            lock_fd = stack.enter_context(open_regular_file(".patrol.lock", os.O_RDWR | os.O_CREAT, dir_fd=root_fd))
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            runs_fd = stack.enter_context(open_private_dir("runs", dir_fd=root_fd, create=True))
            basket_fd = stack.enter_context(open_private_dir("basket", dir_fd=root_fd, create=True))
            drafts_fd = stack.enter_context(open_private_dir("drafts", dir_fd=basket_fd, create=True))
            yield {"root": root_fd, "runs": runs_fd, "basket": basket_fd, "drafts": drafts_fd}

    def record_run(self, run_id: str, snapshot: dict[str, Any]) -> dict[str, Any]:
        _match(run_id, _RULE_TOKEN, "run_id")
        if not isinstance(snapshot, dict) or snapshot.get("run_id", run_id) != run_id:
            raise PatrolStoreError("Invalid run snapshot")
        with self._locked() as dirs:
            runs = _runs(dirs["root"])
            if any(key != run_id and key.casefold() == run_id.casefold() for key in runs):
                raise PatrolStoreError("Run ID is already used with different casing")
            record = {**snapshot, "run_id": run_id}
            append_journal(dirs["root"], _RUN_EVENTS, record)
            write_atomic_json(dirs["runs"], f"{run_id}.json", record)
            runs[run_id] = record
            _write_state(dirs, runs=runs)
            return record

    def read_run(self, run_id: str) -> dict[str, Any] | None:
        _match(run_id, _RULE_TOKEN, "run_id")
        with self._read() as root_fd:
            return _runs(root_fd).get(run_id) if root_fd is not None else None

    def record_coverage(self, observation: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(observation, dict):
            raise PatrolStoreError("Coverage observation must be an object")
        key = _coverage_key(observation)
        with self._locked() as dirs:
            record = {**observation, "observed_at": self._clock().isoformat()}
            coverage = _coverage(dirs["root"])
            append_journal(dirs["root"], _COVERAGE, record)
            coverage[key] = record
            _write_state(dirs, coverage=coverage)
            return record

    def coverage_frontier(self) -> dict[tuple[str, ...], dict[str, Any]]:
        with self._read() as root_fd:
            return _coverage(root_fd) if root_fd is not None else {}

    def add_suppression(self, *, stable_rule_id: str, norm_rel_path: str, target_content_hash: str, ttl_days: int) -> dict[str, Any]:
        rule, path, content = _suppression_key({
            "stable_rule_id": stable_rule_id,
            "norm_rel_path": norm_rel_path,
            "target_content_hash": target_content_hash,
        })
        if type(ttl_days) is not int or ttl_days <= 0:
            raise PatrolStoreError("ttl_days must be a positive integer")
        with self._locked() as dirs:
            record = {
                "stable_rule_id": rule,
                "norm_rel_path": path,
                "target_content_hash": content,
                "ttl_days": ttl_days,
                "created_at": self._clock().isoformat(),
            }
            append_journal(dirs["root"], _SUPPRESSIONS, record)
            return record

    def is_suppressed(self, *, stable_rule_id: str, norm_rel_path: str, target_content_hash: str) -> bool:
        key = _suppression_key({
            "stable_rule_id": stable_rule_id,
            "norm_rel_path": norm_rel_path,
            "target_content_hash": target_content_hash,
        })
        with self._read() as root_fd:
            return root_fd is not None and _is_suppressed(root_fd, key, self._clock())

    def add_draft(self, run_id: str, finding: dict[str, Any]) -> dict[str, Any]:
        _match(run_id, _RULE_TOKEN, "run_id")
        if not isinstance(finding, dict):
            raise PatrolStoreError("Draft finding must be an object")
        path, symbol, kind, rule = _identity(
            finding.get("norm_rel_path"),
            finding.get("symbol_or_route", ""),
            finding.get("kind"),
            finding.get("stable_rule_id"),
        )
        fingerprint = stable_fingerprint(path, symbol, kind, rule)
        content = _match(finding.get("target_content_hash"), _CONTENT_HASH, "target_content_hash")
        title, summary = (_required_text(finding, field) for field in ("title", "summary"))
        with self._locked() as dirs:
            now = self._clock()
            issues = _issues(dirs["basket"])
            for issue in issues.values():
                if issue["fingerprint"] == fingerprint and issue["status"] != CLOSED:
                    seen = _record_issue(dirs, issues, issue["issue_id"], "seen", run_id=run_id, at=now.isoformat())
                    return {"outcome": "seen", "issue": seen}
            if _is_suppressed(dirs["root"], (rule, path, content), now):
                return {"outcome": "suppressed"}
            if _open_drafts(issues) >= self.max_open_drafts:
                return {"outcome": "max_open_drafts"}
            if sum(issue["run_id"].casefold() == run_id.casefold() for issue in issues.values()) >= self.max_issues_per_run:
                return {"outcome": "max_issues_per_run"}
            issue_id = f"issue_{uuid4().hex}"
            issue = {
                "issue_id": issue_id,
                "run_id": run_id,
                "fingerprint": fingerprint,
                "norm_rel_path": path,
                "symbol_or_route": symbol,
                "kind": kind,
                "stable_rule_id": rule,
                "target_content_hash": content,
                "title": title,
                "summary": summary,
                "status": VERIFIED_DRAFT,
                "seen_count": 1,
                "created_at": now.isoformat(),
                "last_seen_at": now.isoformat(),
            }
            stored = _record_issue(dirs, issues, issue_id, "created", issue=issue)
            _write_state(dirs, issues=issues)
            return {"outcome": "created", "issue": stored}

    def read_issues(self) -> list[dict[str, Any]]:
        with self._read("basket") as basket_fd:
            return list(_issues(basket_fd).values()) if basket_fd is not None else []

    def set_issue_status(self, issue_id: str, status: str) -> dict[str, Any]:
        if status not in (TRIAGED, CLOSED):
            raise PatrolStoreError("Status must be TRIAGED or CLOSED")
        with self._locked() as dirs:
            issues = _issues(dirs["basket"])
            if not isinstance(issue_id, str) or issue_id not in issues:
                raise PatrolStoreError("Unknown patrol issue")
            issue = issues[issue_id]
            if issue["status"] == status:
                return issue
            if issue["status"] == CLOSED:
                raise PatrolStoreError("Closed issues cannot transition")
            stored = _record_issue(dirs, issues, issue_id, "status_changed", status=status)
            _write_state(dirs, issues=issues)
            return stored

    def recover(self) -> dict[str, Any]:
        with self._locked() as dirs:
            runs = _runs(dirs["root"])
            issues = _issues(dirs["basket"])
            for run_id, record in runs.items():
                write_atomic_json(dirs["runs"], f"{run_id}.json", record)
            for issue in issues.values():
                _write_draft(dirs, issue)
            return _write_state(dirs, runs=runs, issues=issues)


class StewardWorkspace:
    """Manage 0-day repository registry, baselines, archive directories, and non-blocking run locks."""

    def __init__(self, state_dir: Path | str | None = None, *, clock: Any = None) -> None:
        self.root = default_steward_root(state_dir)
        self._clock = clock or (lambda: dt.datetime.now(dt.timezone.utc))

    def ensure_repo_outside_state(self, repo: Path) -> Path:
        canon = Path(os.path.realpath(repo.expanduser()))
        if self.root == canon or self.root.is_relative_to(canon):
            raise PatrolStoreError("Steward state directory must be outside the target repository")
        return canon

    @contextmanager
    def try_run_lock(self) -> Iterator[bool]:
        with open_private_dir(self.root, create=True) as root_fd:
            fd = os.open(".run.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=root_fd)
            try:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    raise PatrolStoreError("Expected regular .run.lock file")
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    yield False
                else:
                    try:
                        yield True
                    finally:
                        fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    @contextmanager
    def _locked_registry(self, *, create: bool = True) -> Iterator[int | None]:
        if not create and not self.root.exists():
            yield None
            return
        with open_private_dir(self.root, create=create) as root_fd:
            with open_regular_file(".registry.lock", os.O_CREAT | os.O_RDWR, dir_fd=root_fd) as lock_fd:
                fcntl.flock(lock_fd, fcntl.LOCK_EX)
                yield root_fd

    def _load_repos_map(self, root_fd: int | None) -> dict[str, dict[str, Any]]:
        if root_fd is None:
            return {}
        data = read_json_if_exists(root_fd, "repos.json", {"repos": {}})
        if not isinstance(data, dict) or not isinstance(data.get("repos"), dict):
            return {}
        return {k: dict(v) for k, v in data["repos"].items() if isinstance(v, dict)}

    def register_repo(
        self,
        repo: Path,
        *,
        commit_interval: int = DEFAULT_COMMIT_INTERVAL,
        initial_oid: str = "",
        knip_status: str = "unscanned",
    ) -> dict[str, Any]:
        if type(commit_interval) is not int or commit_interval < 1:
            raise PatrolStoreError("commit_interval must be a positive integer")
        canon = self.ensure_repo_outside_state(repo)
        r_hash = repo_hash_for_path(canon)
        now_iso = self._clock().isoformat()
        with self._locked_registry(create=True) as root_fd:
            assert root_fd is not None
            repos = self._load_repos_map(root_fd)
            prev = repos.get(r_hash, {})
            entry = {
                "repo_hash": r_hash,
                "repo_path": str(canon),
                "repo_name": canon.name,
                "enabled": True,
                "commit_interval": commit_interval,
                "last_mechanical_oid": prev.get("last_mechanical_oid") or initial_oid,
                "last_patrol_oid": prev.get("last_patrol_oid") or initial_oid,
                "knip_status": prev.get("knip_status") if prev.get("knip_status") not in (None, "unscanned") else knip_status,
                "enabled_at": prev.get("enabled_at") or now_iso,
                "updated_at": now_iso,
            }
            repos[r_hash] = entry
            write_atomic_json(root_fd, "repos.json", {"repos": repos})
            return entry

    def disable_repo(self, repo: Path) -> dict[str, Any] | None:
        canon = self.ensure_repo_outside_state(repo)
        r_hash = repo_hash_for_path(canon)
        with self._locked_registry(create=False) as root_fd:
            if root_fd is None:
                return None
            repos = self._load_repos_map(root_fd)
            if r_hash not in repos:
                return None
            repos[r_hash]["enabled"] = False
            repos[r_hash]["updated_at"] = self._clock().isoformat()
            write_atomic_json(root_fd, "repos.json", {"repos": repos})
            return repos[r_hash]

    def update_repo(self, repo_hash: str, **updates: Any) -> dict[str, Any]:
        with self._locked_registry(create=True) as root_fd:
            assert root_fd is not None
            repos = self._load_repos_map(root_fd)
            if repo_hash not in repos:
                raise PatrolStoreError(f"Repository {repo_hash} is not registered")
            repos[repo_hash].update(updates)
            repos[repo_hash]["updated_at"] = self._clock().isoformat()
            write_atomic_json(root_fd, "repos.json", {"repos": repos})
            return dict(repos[repo_hash])

    def list_repos(self, *, enabled_only: bool = False) -> list[dict[str, Any]]:
        with self._locked_registry(create=False) as root_fd:
            repos = self._load_repos_map(root_fd)
        items = sorted(repos.values(), key=lambda item: str(item.get("repo_path") or ""))
        if enabled_only:
            return [item for item in items if item.get("enabled") is True]
        return items

    def get_repo(self, repo: Path) -> dict[str, Any] | None:
        canon = Path(os.path.realpath(repo.expanduser()))
        r_hash = repo_hash_for_path(canon)
        with self._locked_registry(create=False) as root_fd:
            return self._load_repos_map(root_fd).get(r_hash)

    def repo_dir(self, repo_hash: str) -> Path:
        _match(repo_hash, _RULE_TOKEN, "repo_hash")
        return self.root / repo_hash

    def patrol_store(self, repo: Path) -> PatrolStore:
        canon = self.ensure_repo_outside_state(repo)
        return PatrolStore(canon, patrol_root=self.repo_dir(repo_hash_for_path(canon)) / "patrol", clock=self._clock)

    def load_dead_code_baseline(self, repo: Path) -> tuple[dict[str, dict[str, int]], bool]:
        """Return (inventory, is_in_repo_baseline). Prefer in-repo versioned baseline when present."""
        canon = self.ensure_repo_outside_state(repo)
        in_repo = canon / "scripts" / "checks" / "baselines" / "dead-code.baseline.json"
        if in_repo.is_file() and not in_repo.is_symlink():
            return validate_baseline_inventory(json.loads(in_repo.read_text(encoding="utf-8"))), True
        r_dir = self.repo_dir(repo_hash_for_path(canon))
        if not r_dir.exists():
            return {}, False
        with open_private_dir(self.root, create=False) as root_fd:
            try:
                with open_private_dir(r_dir.name, dir_fd=root_fd, create=False) as repo_fd:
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
