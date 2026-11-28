#!/usr/bin/env python3
"""Out-of-repo patrol journal and recoverable projections.

Pass the primary repository path and, optionally, a trusted log directory.
Callers provide host-produced receipt digests and rule-catalog identities.
"""

from __future__ import annotations

from contextlib import ExitStack, contextmanager
import datetime as dt
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import sys
from uuid import uuid4

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
for source_dir in (PLUGIN_ROOT, PLUGIN_ROOT / "scripts", PLUGIN_ROOT / "runtime"):
    if str(source_dir) not in sys.path:
        sys.path.insert(0, str(source_dir))

import telemetry_store
from guards import git_fence


DEFAULT_MAX_ISSUES_PER_RUN = 5
DEFAULT_MAX_OPEN_DRAFTS = 15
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
    """Invalid patrol data, journal state, or publication result."""


def _required_text(record, key):
    value = record.get(key)
    if not isinstance(value, str) or not value.strip():
        raise PatrolStoreError(f"{key} must be a nonempty string")
    return value


def _match(value, pattern, field):
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise PatrolStoreError(f"Invalid {field}")
    return value


def _repo_path(path):
    if not isinstance(path, str) or re.search(r"[:\x00-\x1f\x7f]", path):
        raise PatrolStoreError("Expected a repository-relative path")
    try:
        return git_fence.normalize_rel_repo_path(path)
    except git_fence.SchemaError:
        raise PatrolStoreError("Expected a repository-relative path") from None


def _stable_path(path):
    normalized = _repo_path(path)
    if ("|" in normalized or _TEMP_COMPONENTS.intersection(normalized.lower().split("/"))
            or re.search(r"#L?\d+$", normalized)):
        raise PatrolStoreError("Fingerprint path must identify stable repository content")
    return normalized


def _stable_symbol(value):
    if value == "":
        return value
    route = _ROUTE.fullmatch(value) if isinstance(value, str) else None
    if route:
        path = route[1][1:]
        if path:
            _stable_path(path)
            if re.search(r"[?#]", path):
                raise PatrolStoreError("Use a route template without query or fragment")
        return value
    return _match(value.strip() if isinstance(value, str) else value, _SYMBOL, "symbol_or_route")


def _identity(norm_rel_path, symbol_or_route, kind, stable_rule_id):
    return (
        _stable_path(norm_rel_path),
        _stable_symbol(symbol_or_route),
        _match(kind, _RULE_TOKEN, "kind"),
        _match(stable_rule_id, _RULE_TOKEN, "stable_rule_id"),
    )


def stable_fingerprint(norm_rel_path, symbol_or_route, kind, stable_rule_id) -> str:
    """Hash a relative source path, symbol or method-qualified route, kind, and catalog rule ID."""
    identity = _identity(norm_rel_path, symbol_or_route, kind, stable_rule_id)
    return hashlib.sha256("|".join(identity).encode("utf-8")).hexdigest()


def _suppression_key(record):
    return (
        _match(record.get("stable_rule_id"), _RULE_TOKEN, "stable_rule_id"),
        _stable_path(record.get("norm_rel_path")),
        _match(record.get("target_content_hash"), _CONTENT_HASH, "target_content_hash"),
    )


def _coverage_key(record):
    _match(record.get("host_receipt_digest"), _SHA256, "host_receipt_digest")
    if "result" not in record:
        raise PatrolStoreError("Coverage observation requires a result")
    return tuple(_required_text(record, field) for field in ("target", "input_class", "oid"))


def _json(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True)


def _journal(directory, name):
    try:
        with telemetry_store.open_regular(name, dir_fd=directory) as fd:
            with os.fdopen(fd, "rb", closefd=False) as stream:
                for number, line in enumerate(stream, start=1):
                    if not line.endswith(b"\n"):
                        break
                    try:
                        record = json.loads(line)
                        if isinstance(record, dict):
                            yield record
                            continue
                    except ValueError:
                        pass
                    raise PatrolStoreError(f"Invalid journal record in {name} on line {number}")
    except FileNotFoundError:
        return


def _append(directory, name, record):
    _json(record)
    telemetry_store.append_jsonl_records(name, [record], dir_fd=directory)
    os.fsync(directory)


def _write_projection(directory, name, text):
    temporary = f".{name}.{uuid4().hex}.tmp"
    with telemetry_store.open_regular(
        temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, dir_fd=directory,
    ) as fd:
        try:
            with os.fdopen(fd, "w", encoding="utf-8", closefd=False) as stream:
                stream.write(text)
                stream.flush()
                os.fsync(fd)
            os.replace(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
            os.fsync(directory)
        finally:
            try:
                os.unlink(temporary, dir_fd=directory)
            except FileNotFoundError:
                pass


def _write_json(directory, name, value):
    _write_projection(directory, name, _json(value) + "\n")


def _apply_issue(issues, event):
    issue_id, action = event["issue_id"], event["action"]
    if action == "created":
        issues[issue_id] = event["issue"].copy()
    elif action == "seen":
        issues[issue_id]["seen_count"] += 1
        issues[issue_id]["last_seen_at"] = event["at"]
    elif action == "status_changed":
        issues[issue_id]["status"] = event["status"]
    else:
        raise PatrolStoreError("Unknown issue journal action")


def _issues(basket):
    issues = {}
    for event in _journal(basket, _ISSUES):
        _apply_issue(issues, event)
    return issues


def _runs(root):
    return {record["run_id"]: record for record in _journal(root, _RUN_EVENTS)}


def _coverage(root):
    return {_coverage_key(record): record for record in _journal(root, _COVERAGE)}


def _open_drafts(issues):
    return sum(issue["status"] == VERIFIED_DRAFT for issue in issues.values())


def _write_state(dirs, *, runs=None, coverage=None, issues=None):
    runs = _runs(dirs["root"]) if runs is None else runs
    coverage = _coverage(dirs["root"]) if coverage is None else coverage
    issues = _issues(dirs["basket"]) if issues is None else issues
    state = {
        "run_ids": sorted(runs),
        "coverage_count": len(coverage),
        "open_drafts": _open_drafts(issues),
    }
    _write_json(dirs["root"], "state.json", state)
    return state


def _write_draft(dirs, issue):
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
    _write_projection(dirs["drafts"], f"{issue['issue_id']}.md", draft)


def _record_issue(dirs, issues, issue_id, action, **fields):
    event = {"action": action, "issue_id": issue_id, **fields}
    _append(dirs["basket"], _ISSUES, event)
    _apply_issue(issues, event)
    issue = issues[issue_id]
    _write_draft(dirs, issue)
    return issue


def _find_issue(issues, issue_id):
    try:
        return issues[issue_id]
    except KeyError:
        raise PatrolStoreError("Unknown patrol issue") from None


def _is_suppressed(root, key, now):
    latest = None
    for record in _journal(root, _SUPPRESSIONS):
        if _suppression_key(record) == key:
            latest = record
    if latest is None:
        return False
    age = now - dt.datetime.fromisoformat(latest["created_at"])
    return 0 <= age.days < latest["ttl_days"]


class PatrolStore:
    """One repository's journals, protected by a single exclusive flock."""

    def __init__(
        self, repo, *, log_dir=None, max_issues_per_run=DEFAULT_MAX_ISSUES_PER_RUN,
        max_open_drafts=DEFAULT_MAX_OPEN_DRAFTS, clock=None,
    ):
        self.repo = Path(repo).expanduser().resolve()
        logs = Path(telemetry_store.get_log_dir() if log_dir is None else log_dir).expanduser().absolute()
        self.root = logs / "patrol" / telemetry_store.hash_repo(str(self.repo))
        if self.root.resolve().is_relative_to(self.repo):
            raise PatrolStoreError("Patrol storage must be outside the repository")
        for quota in (max_issues_per_run, max_open_drafts):
            if type(quota) is not int or quota < 0:
                raise PatrolStoreError("Issue quotas must be nonnegative integers")
        self.max_issues_per_run = max_issues_per_run
        self.max_open_drafts = max_open_drafts
        self._clock = clock or (lambda: dt.datetime.now(dt.timezone.utc))

    @contextmanager
    def _locked(self):
        logs = self.root.parent.parent
        logs.mkdir(mode=0o700, parents=True, exist_ok=True)
        with ExitStack() as stack:
            open_dir = telemetry_store._open_directory
            log_fd = stack.enter_context(open_dir(logs))
            patrol = stack.enter_context(open_dir("patrol", dir_fd=log_fd, create=True))
            root = stack.enter_context(open_dir(self.root.name, dir_fd=patrol, create=True))
            # Exclusive creation avoids racing another process opening the first lock file on macOS.
            try:
                lock = stack.enter_context(telemetry_store.open_regular(
                    ".patrol.lock", os.O_RDWR | os.O_CREAT | os.O_EXCL, dir_fd=root,
                ))
            except FileExistsError:
                lock = stack.enter_context(telemetry_store.open_regular(".patrol.lock", os.O_RDWR, dir_fd=root))
            fcntl.flock(lock, fcntl.LOCK_EX)
            dirs = {"root": root}
            for name, parent in (("runs", "root"), ("basket", "root"), ("drafts", "basket")):
                dirs[name] = stack.enter_context(open_dir(name, dir_fd=dirs[parent], create=True))
            yield dirs

    def record_run(self, run_id, snapshot):
        """Journal a complete run snapshot and refresh its derived JSON view."""
        _match(run_id, _RULE_TOKEN, "run_id")
        if not isinstance(snapshot, dict) or snapshot.get("run_id", run_id) != run_id:
            raise PatrolStoreError("Invalid run snapshot")
        with self._locked() as dirs:
            runs = _runs(dirs["root"])
            if any(key != run_id and key.casefold() == run_id.casefold() for key in runs):
                raise PatrolStoreError("Run ID is already used with different casing")
            record = {**snapshot, "run_id": run_id}
            _append(dirs["root"], _RUN_EVENTS, record)
            _write_json(dirs["runs"], f"{run_id}.json", record)
            runs[run_id] = record
            _write_state(dirs, runs=runs)
            return record

    def record_coverage(self, observation):
        """Append a host observation and advance its (target, input_class, oid) entry."""
        if not isinstance(observation, dict):
            raise PatrolStoreError("Coverage observation must be an object")
        key = _coverage_key(observation)
        with self._locked() as dirs:
            record = {**observation, "observed_at": self._clock().isoformat()}
            coverage = _coverage(dirs["root"])
            _append(dirs["root"], _COVERAGE, record)
            coverage[key] = record
            _write_state(dirs, coverage=coverage)
            return record

    def coverage_frontier(self):
        """Return the latest receipt-backed observation for each coverage key."""
        with self._locked() as dirs:
            return _coverage(dirs["root"])

    def add_suppression(self, *, stable_rule_id, norm_rel_path, target_content_hash, ttl_days):
        rule, path, content = _suppression_key({
            "stable_rule_id": stable_rule_id,
            "norm_rel_path": norm_rel_path,
            "target_content_hash": target_content_hash,
        })
        if type(ttl_days) is not int or ttl_days <= 0:
            raise PatrolStoreError("ttl_days must be a positive integer")
        with self._locked() as dirs:
            record = {
                "stable_rule_id": rule, "norm_rel_path": path, "target_content_hash": content,
                "ttl_days": ttl_days, "created_at": self._clock().isoformat(),
            }
            _append(dirs["root"], _SUPPRESSIONS, record)
            return record

    def is_suppressed(self, *, stable_rule_id, norm_rel_path, target_content_hash):
        key = _suppression_key({
            "stable_rule_id": stable_rule_id,
            "norm_rel_path": norm_rel_path,
            "target_content_hash": target_content_hash,
        })
        with self._locked() as dirs:
            return _is_suppressed(dirs["root"], key, self._clock())

    def add_draft(self, run_id, finding):
        """Return an outcome and the issue for a new draft or repeat sighting."""
        _match(run_id, _RULE_TOKEN, "run_id")
        if not isinstance(finding, dict):
            raise PatrolStoreError("Draft finding must be an object")
        path, symbol, kind, rule = _identity(
            finding.get("norm_rel_path"), finding.get("symbol_or_route", ""),
            finding.get("kind"), finding.get("stable_rule_id"),
        )
        fingerprint = stable_fingerprint(path, symbol, kind, rule)
        content = _match(finding.get("target_content_hash"), _CONTENT_HASH, "target_content_hash")
        title, summary = (_required_text(finding, field) for field in ("title", "summary"))
        with self._locked() as dirs:
            now = self._clock()
            issues = _issues(dirs["basket"])
            for issue in issues.values():
                if issue["fingerprint"] == fingerprint and issue["status"] != CLOSED:
                    seen = _record_issue(
                        dirs, issues, issue["issue_id"], "seen", run_id=run_id, at=now.isoformat(),
                    )
                    return {"outcome": "seen", "issue": seen}
            if _is_suppressed(dirs["root"], (rule, path, content), now):
                return {"outcome": "suppressed"}
            if _open_drafts(issues) >= self.max_open_drafts:
                return {"outcome": "max_open_drafts"}
            if sum(issue["run_id"].casefold() == run_id.casefold() for issue in issues.values()) >= self.max_issues_per_run:
                return {"outcome": "max_issues_per_run"}
            issue_id = f"issue_{uuid4().hex}"
            issue = {
                "issue_id": issue_id, "run_id": run_id, "fingerprint": fingerprint,
                "norm_rel_path": path, "symbol_or_route": symbol, "kind": kind,
                "stable_rule_id": rule, "target_content_hash": content, "title": title, "summary": summary,
                "status": VERIFIED_DRAFT, "seen_count": 1, "created_at": now.isoformat(),
                "last_seen_at": now.isoformat(),
            }
            stored = _record_issue(dirs, issues, issue_id, "created", issue=issue)
            _write_state(dirs, issues=issues)
            return {"outcome": "created", "issue": stored}

    def read_issues(self):
        with self._locked() as dirs:
            return list(_issues(dirs["basket"]).values())

    def set_issue_status(self, issue_id, status):
        """Triage or close a draft. Closing it releases its active fingerprint."""
        if status not in (TRIAGED, CLOSED):
            raise PatrolStoreError("Status must be TRIAGED or CLOSED")
        with self._locked() as dirs:
            issues = _issues(dirs["basket"])
            issue = _find_issue(issues, issue_id)
            if issue["status"] == status:
                return issue
            if issue["status"] == CLOSED:
                raise PatrolStoreError("Closed issues cannot transition")
            stored = _record_issue(dirs, issues, issue_id, "status_changed", status=status)
            _write_state(dirs, issues=issues)
            return stored

    def recover(self):
        """Rebuild state, run snapshots, and drafts from complete journal records."""
        with self._locked() as dirs:
            runs = _runs(dirs["root"])
            issues = _issues(dirs["basket"])
            for run_id, record in runs.items():
                _write_json(dirs["runs"], f"{run_id}.json", record)
            for issue in issues.values():
                _write_draft(dirs, issue)
            return _write_state(dirs, runs=runs, issues=issues)
