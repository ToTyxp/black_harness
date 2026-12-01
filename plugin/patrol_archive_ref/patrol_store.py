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
import html
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import unicodedata
from urllib.parse import unquote
from uuid import uuid4

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
for source_dir in (PLUGIN_ROOT, PLUGIN_ROOT / "scripts", PLUGIN_ROOT / "runtime"):
    if str(source_dir) not in sys.path:
        sys.path.insert(0, str(source_dir))

import bbx_ledger
from bbx_schema import MODULE_ID_RE
import telemetry_store
from guards import git_fence


DEFAULT_MAX_ISSUES_PER_RUN = 5
DEFAULT_MAX_OPEN_DRAFTS = 15
VERIFIED_DRAFT = "VERIFIED_DRAFT"
TRIAGED = "TRIAGED"
PUBLISHED = "PUBLISHED"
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
_GITHUB_REPO = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})/[A-Za-z0-9_.-]{1,100}")
_GITHUB_LIST_LIMIT = 1000
_PRIVATE_OUTPUT = re.compile(
    r"/(?:Us" r"ers|ho" r"me)/"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----"
    r"|\b(?:gh[pousr]_|github_pat_|glpat-|xox[a-z]-|sk[-_]|npm_|AIza)[a-zA-Z0-9_-]{8,}"
    r"|\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"
    r"|\beyJ[a-zA-Z0-9_-]+\.[a-zA-Z0-9_-]+\.[a-zA-Z0-9_-]+"
    r"|\b(?:bearer|basic)\s+[a-zA-Z0-9+/_.=-]{8,}"
    r"|\b(?:[\w-]*(?:token|password|passwd|secret|(?:api|access|private)[_ -]?key)|authorization)"
    r"[\"']?\s*[:=]\s*[\"']?[^\s\"']+"
    r"|[a-z][a-z0-9+.-]*://[^\s/@]+:[^\s/@]+@",
    re.IGNORECASE,
)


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
        normal = git_fence.normalize_rel_repo_path(path)
    except git_fence.SchemaError:
        raise PatrolStoreError("Expected a repository-relative path") from None
    if normal.startswith("~"):
        raise PatrolStoreError("Expected a repository-relative path")
    return normal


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
    elif action == "publish_pending":
        issues[issue_id]["github_pending_repo"] = event["github_repo"]
    elif action == "published":
        issue = issues[issue_id]
        issue.pop("github_pending_repo", None)
        issue.update(
            status=PUBLISHED, github_repo=event["github_repo"],
            github_issue_number=event["github_issue_number"],
        )
    elif action == "handoff_exported":
        issues[issue_id]["handoff_slices"] = event["slices"]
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
    if action == "handoff_exported":
        _write_handoff(dirs, issue)
    elif action != "publish_pending":
        _write_draft(dirs, issue)
    return issue


def _find_issue(issues, issue_id):
    if not isinstance(issue_id, str) or issue_id not in issues:
        raise PatrolStoreError("Unknown patrol issue")
    return issues[issue_id]


def _is_suppressed(root, key, now):
    latest = None
    for record in _journal(root, _SUPPRESSIONS):
        if _suppression_key(record) == key:
            latest = record
    if latest is None:
        return False
    age = now - dt.datetime.fromisoformat(latest["created_at"])
    return 0 <= age.days < latest["ttl_days"]


def _safe_output_field(value, field, max_length):
    if len(value) > max_length or any(unicodedata.category(char) in {"Cc", "Zl", "Zp"} for char in value):
        raise PatrolStoreError(f"Unsafe GitHub output field: {field}")
    decoded = value
    while True:
        normalized = unicodedata.normalize("NFKC", unquote(html.unescape(decoded)))
        if normalized == decoded:
            break
        decoded = normalized
    canonical = "".join(char for char in decoded if unicodedata.category(char) != "Cf")
    if _PRIVATE_OUTPUT.search(canonical.replace("\\", "/").replace("`", "")):
        raise PatrolStoreError(f"Sensitive GitHub output field: {field}")
    return value


def _github_payload(issue):
    title = _safe_output_field(issue["title"], "title", 160)
    allowed = {
        field: html.escape(_safe_output_field(issue[field], field, limit), quote=False)
        for field, limit in (
            ("summary", 600), ("norm_rel_path", 300), ("symbol_or_route", 200),
            ("kind", 128), ("stable_rule_id", 128),
        )
    }
    marker = f"<!-- bbx-patrol-fp:{issue['fingerprint']} -->"
    body = (
        f"{allowed['summary']}\n\n"
        f"- Path: {allowed['norm_rel_path']}\n"
        f"- Symbol or route: {allowed['symbol_or_route']}\n"
        f"- Kind: {allowed['kind']}\n"
        f"- Rule: {allowed['stable_rule_id']}\n\n{marker}\n"
    )
    return title, body, marker


def _run_gh(argv, timeout):
    try:
        return subprocess.run(
            ["gh", "issue", *argv], check=True, capture_output=True, text=True,
            stdin=subprocess.DEVNULL, timeout=timeout,
        ).stdout
    except subprocess.TimeoutExpired:
        raise PatrolStoreError(f"GitHub issue {argv[0]} timed out") from None
    except (OSError, subprocess.CalledProcessError, UnicodeError):
        raise PatrolStoreError(f"GitHub issue {argv[0]} failed") from None


def _github_issue_number(repo, marker, timeout):
    output = _run_gh([
        "list", "--repo", f"github.com/{repo}", "--state", "all",
        "--limit", str(_GITHUB_LIST_LIMIT), "--json", "number,body",
    ], timeout)
    try:
        rows = json.loads(output)
    except ValueError:
        raise PatrolStoreError("GitHub issue list returned invalid JSON") from None
    if not isinstance(rows, list):
        raise PatrolStoreError("GitHub issue list returned invalid rows")
    matches = set()
    for row in rows:
        if (not isinstance(row, dict) or type(row.get("number")) is not int
                or row["number"] <= 0 or not isinstance(row.get("body"), str)):
            raise PatrolStoreError("GitHub issue list returned an invalid issue")
        if marker in row["body"].splitlines():
            matches.add(row["number"])
    if len(matches) == 1:
        return matches.pop()
    if matches:
        raise PatrolStoreError("Multiple GitHub issues have the patrol fingerprint")
    if len(rows) >= _GITHUB_LIST_LIMIT:
        raise PatrolStoreError("GitHub issue list limit reached before reconciliation")
    return None


def _create_github_issue(repo, title, body, timeout):
    url = _run_gh([
        "create", "--repo", f"github.com/{repo}", f"--title={title}", f"--body={body}",
    ], timeout).strip()
    match = re.fullmatch(rf"https://github\.com/{re.escape(repo)}/issues/([1-9][0-9]*)", url, re.IGNORECASE)
    if not match:
        raise PatrolStoreError("GitHub issue create did not confirm the target issue URL")
    return int(match[1])


def _handoff_name(issue):
    return f"{issue['issue_id']}.slices.json"


def _write_handoff(dirs, issue):
    _write_json(dirs["handoff"], _handoff_name(issue), issue["handoff_slices"])


def _handoff_path(path):
    if not isinstance(path, str) or re.search(r"[$\\`*?\[\]{}]", path):
        raise PatrolStoreError("Handoff requires a literal repository-relative path")
    normal = _repo_path(path)
    if normal.split("/")[0] in git_fence.HARD_PROTECTED_EXACT:
        raise PatrolStoreError("Handoff path points into protected metadata")
    return normal


def _normalize_scope(scope):
    git_fence.validate_scope(scope)
    if scope.get("allow_root_files"):
        raise PatrolStoreError("Handoff scope must list each writable root file explicitly")
    for key in ("allowed", "protected", "allow_large_assets"):
        if key in scope:
            patterns = []
            for pattern in scope[key]:
                path = pattern.strip().strip("`").strip()
                if re.search(r"[$\\`]", path):
                    raise PatrolStoreError("Handoff scope must use repository-relative patterns")
                normal = _repo_path(path)
                patterns.append(normal + ("/" if path.endswith("/") else ""))
            scope[key] = patterns
    return scope


def _head_has_file(repo, path):
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_NO_LAZY_FETCH="1", GIT_CEILING_DIRECTORIES=str(repo.parent))
    try:
        result = subprocess.run(
            ["git", "--no-replace-objects", "--literal-pathspecs", "-C", str(repo),
             "ls-tree", "-z", "HEAD", "--", path],
            capture_output=True, timeout=5, env=env,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0 and result.stdout.startswith((b"100644 blob ", b"100755 blob "))


def _handoff_verify(repo, command, scope):
    try:
        argv = shlex.split(command)
    except ValueError:
        argv = []
    if argv[:2] == ["python3", "-B"]:
        argv.pop(1)
    if len(argv) != 4 or argv[:3] != ["python3", "-m", "unittest"]:
        raise PatrolStoreError("Handoff verify_cmd must run python3 -m unittest on a repository test file")
    path = _handoff_path(argv[3])
    if not re.fullmatch(r"[A-Za-z0-9_./-]+\.py", path) or path.startswith("-"):
        raise PatrolStoreError("Handoff verify_cmd must name a repository-relative Python test file")
    candidate = (repo / path).resolve()
    if not candidate.is_relative_to(repo) or (candidate.exists() and not candidate.is_file()):
        raise PatrolStoreError("Handoff verify_cmd points outside the repository or to a non-file")
    writable, _ = git_fence.check_path_scope(path, scope["allowed"], scope["protected"])
    if not writable and not _head_has_file(repo, path):
        raise PatrolStoreError("Handoff test must be committed at HEAD or writable in the slice scope")
    return shlex.join(["python3", "-B", "-m", "unittest", path])


def _handoff_manifest(repo, slices):
    if not isinstance(slices, list) or not slices:
        raise PatrolStoreError("Handoff requires a nonempty array of slices")
    manifest, used = [], set()
    for item in slices:
        if not isinstance(item, dict):
            raise PatrolStoreError("Handoff slice must be an object")
        slice_id = _match(item.get("slice_id"), MODULE_ID_RE, "slice_id")
        key = slice_id.casefold()
        if key in used or slice_id.startswith(".") or slice_id.endswith(".lock") or ".." in slice_id:
            raise PatrolStoreError("Invalid or duplicate handoff slice ID")
        used.add(key)
        fields = {name: value for name, value in item.items() if name not in ("slice_id", "backend")}
        if "spec" in fields:
            if len(fields) != 1 or not isinstance(fields["spec"], dict):
                raise PatrolStoreError("Ambiguous handoff slice spec")
            fields = fields["spec"]
        fields = dict(fields)
        if isinstance(fields.get("context_refs"), list):
            fields["context_refs"] = [_handoff_path(path) for path in fields["context_refs"]]
        spec, _ = bbx_ledger.validate_slice_spec(fields, require_runnable=True)
        scope = _normalize_scope(spec["scope"])
        spec["verify_cmd"] = _handoff_verify(repo, spec["verify_cmd"], scope)
        entry = {"slice_id": slice_id, **spec}
        if "backend" in item:
            entry["backend"] = _required_text(item, "backend")
        manifest.append(entry)
    return manifest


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
            for name, parent in (("runs", "root"), ("basket", "root"), ("drafts", "basket"), ("handoff", "root")):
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

    def read_run(self, run_id):
        """Return a run's latest journaled snapshot, if recorded."""
        _match(run_id, _RULE_TOKEN, "run_id")
        with self._locked() as dirs:
            return _runs(dirs["root"]).get(run_id)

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
            if status == TRIAGED and issue["status"] == PUBLISHED:
                raise PatrolStoreError("Published issues can only be closed")
            if status == CLOSED and "github_pending_repo" in issue:
                raise PatrolStoreError("Resolve the pending GitHub publication before closing")
            stored = _record_issue(dirs, issues, issue_id, "status_changed", status=status)
            _write_state(dirs, issues=issues)
            return stored

    def publish_issue_to_github(self, issue_id, repo, *, timeout=30):
        """Publish allowlisted data to a trusted GitHub owner/repo and return its issue number.

        A durable pending event makes an ambiguous create reconcile-only on retry.
        """
        repo = _match(repo, _GITHUB_REPO, "GitHub repository").lower()
        if repo.split("/")[1] in {".", ".."}:
            raise PatrolStoreError("Invalid GitHub repository")
        if type(timeout) not in (int, float) or not 0 < timeout < float("inf"):
            raise PatrolStoreError("GitHub timeout must be a positive finite number")
        with self._locked() as dirs:
            issues = _issues(dirs["basket"])
            issue = _find_issue(issues, issue_id)
            pending_repo = issue.get("github_pending_repo")
            bound_repo = issue.get("github_repo", pending_repo)
            if bound_repo is not None and bound_repo != repo:
                raise PatrolStoreError("Issue is bound to a different GitHub repository")
            if "github_issue_number" in issue:
                return issue["github_issue_number"]
            if issue["status"] == CLOSED:
                raise PatrolStoreError("Closed issues cannot be published")
            title, body, marker = _github_payload(issue)
            number = _github_issue_number(repo, marker, timeout)
            if number is None:
                if pending_repo is not None:
                    raise PatrolStoreError("GitHub publication is pending reconciliation")
                _record_issue(dirs, issues, issue_id, "publish_pending", github_repo=repo)
                number = _create_github_issue(repo, title, body, timeout)
            _record_issue(dirs, issues, issue_id, "published", github_repo=repo, github_issue_number=number)
            _write_state(dirs, issues=issues)
            return number

    def export_handoff_slices(self, issue_id, slices):
        """Export a BBX manifest with a durable stdlib regression-test command per slice."""
        with self._locked() as dirs:
            issues = _issues(dirs["basket"])
            _find_issue(issues, issue_id)
            try:
                manifest = _handoff_manifest(self.repo, slices)
            except (bbx_ledger.LedgerError, git_fence.SchemaError) as exc:
                raise PatrolStoreError(exc.message) from None
            issue = _record_issue(dirs, issues, issue_id, "handoff_exported", slices=manifest)
            return self.root / "handoff" / _handoff_name(issue)

    def recover(self):
        """Rebuild state, run snapshots, drafts, and handoffs from complete journal records."""
        with self._locked() as dirs:
            runs = _runs(dirs["root"])
            issues = _issues(dirs["basket"])
            for run_id, record in runs.items():
                _write_json(dirs["runs"], f"{run_id}.json", record)
            for issue in issues.values():
                _write_draft(dirs, issue)
                if "handoff_slices" in issue:
                    _write_handoff(dirs, issue)
            return _write_state(dirs, runs=runs, issues=issues)
