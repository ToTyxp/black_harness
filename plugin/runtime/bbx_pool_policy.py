#!/usr/bin/env python3
"""App-server approval entry point and persisted session compaction limits."""

import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from guards.defaults import DEFAULT_BASE_COMPACTIONS, DEFAULT_MAX_SOL_EXTENSIONS
from guards.pool_approval import APPROVAL_METHODS, LEGACY, PERMISSIONS, approval_response, operation
from guards.pool_approval import ApprovalPolicy as _ApprovalPolicy
from guards.policy import review_approval_paths_within_checkout, review_sandbox_cwd

from bbx_pool_home import lock_file, private_dir, read_json, write_json
from bbx_schema import UUID_RE

COMPACTION_FILE = "compaction-escalation.json"
COMPACTION_ESCALATION = 79
BASE_COMPACTIONS = DEFAULT_BASE_COMPACTIONS
MAX_SOL_EXTENSIONS = DEFAULT_MAX_SOL_EXTENSIONS


class CompactionEscalation(Exception):
    """A resumed Sol session has consumed its extra compaction."""


class ApprovalPolicy(_ApprovalPolicy):
    def classify(self, op, *, home=None):
        home = Path.home() if home is None else home
        tier = super().classify(op, home=home)
        if tier == "green" and review_sandbox_cwd(self.cwd):
            if not review_approval_paths_within_checkout(self.cwd, op, home=home):
                return "red"
        return tier


def task_tmp(cwd):
    directory = Path(cwd) / ".task-tmp"
    return private_dir(directory)


def session_busy_lock(config, session_id):
    """Acquire a non-blocking exclusive turn lock for session_id separate from SessionState metadata locks."""
    if not isinstance(session_id, str) or not UUID_RE.fullmatch(session_id):
        raise ValueError("Invalid Codex session ID")
    directory = private_dir(Path(config) / "pool-sessions")
    return lock_file(directory / f"{session_id.lower()}.busy.lock", nonblocking=True)


class SessionState:
    def __init__(self, config, session_id, cwd):
        if not UUID_RE.fullmatch(session_id):
            raise ValueError("Invalid Codex session ID")
        self.directory = private_dir(config / "pool-sessions")
        self.path = self.directory / f"{session_id.lower()}.json"
        self.cwd = str(Path(cwd).resolve())
        self.session_id = session_id
        self.data = self._read()
        if self.data and self.data.get("cwd") != self.cwd:
            raise ValueError("Codex session belongs to a different workspace")
        self.data.setdefault("cwd", self.cwd)

    def save(self):
        write_json(self.path, self.data)

    def _read(self):
        try:
            with self.path.open(encoding="utf-8") as stream:
                data = json.load(stream)
        except FileNotFoundError:
            return {}
        except ValueError as exc:
            raise ValueError("Invalid Codex session JSON") from exc
        if not isinstance(data, dict):
            raise ValueError("Codex session JSON must be an object")
        return data

    def _load_role(self, role, readonly=None):
        self.data = self._read()
        if self.data.get("cwd", self.cwd) != self.cwd:
            raise ValueError("Codex session belongs to a different workspace")
        self.data.setdefault("cwd", self.cwd)
        if role == "plan-audit" or readonly is True:
            family = "reader"
        else:
            family = "reviewer" if role == "reviewer" else "worker"
        if self.data.get("family", family) != family:
            raise ValueError("Codex session belongs to a different role")
        return family

    def _resume_compaction(self, role, extensions):
        allowed = self.data.get("allowed_compactions", BASE_COMPACTIONS)
        extensions = min(MAX_SOL_EXTENSIONS, max(0, extensions, allowed - BASE_COMPACTIONS))
        blocked = role == "sol" and self.data.get("compaction_escalated") and extensions >= MAX_SOL_EXTENSIONS
        return COMPACTION_ESCALATION if blocked else 0, extensions

    def resume_status(self, role, extensions=0, *, readonly=None):
        """Read the current decision without spending the Sol extension."""
        with lock_file(self.path.with_suffix(".lock")):
            self._load_role(role, readonly)
            return self._resume_compaction(role, extensions)

    def _update_escalation_marker(self, data=None):
        directory = task_tmp(self.cwd)
        sid = self.session_id.lower()
        marker = directory / f"compaction-escalation-{sid}.json"
        legacy = directory / COMPACTION_FILE
        # Older readers still look up the latest escalation by its shared filename.
        with lock_file(legacy.with_suffix(".lock")):
            if data is not None:
                write_json(marker, data)
                write_json(legacy, data)
            else:
                marker.unlink(missing_ok=True)
                previous = read_json(legacy)
                owner = previous.get("session_id") if isinstance(previous, dict) else None
                if isinstance(owner, str) and owner.lower() == sid:
                    legacy.unlink(missing_ok=True)

    def begin(self, role, resume, *, readonly=None):
        with lock_file(self.path.with_suffix(".lock")):
            family = self._load_role(role, readonly)
            if resume and self._resume_compaction(role, 0)[0]:
                raise CompactionEscalation
            self.data["family"] = family
            self.data.pop("pending", None)
            self.data.pop("grant", None)
            escalated = resume and self.data.pop("compaction_escalated", False)
            if escalated:
                if role == "sol":
                    self.data["allowed_compactions"] = BASE_COMPACTIONS + MAX_SOL_EXTENSIONS
            self.save()
            if escalated:
                self._update_escalation_marker()

    def compact(self, role, *, readonly=None):
        with lock_file(self.path.with_suffix(".lock")):
            self._load_role(role, readonly)
            count = self.data.get("compaction_count", 0) + 1
            self.data["compaction_count"] = count
            allowed = self.data.get("allowed_compactions", BASE_COMPACTIONS)
            if role == "sol" and count > allowed:
                self.data["compaction_escalated"] = True
                self.save()
                self._update_escalation_marker({
                    "session_id": self.session_id, "compaction_count": count, "allowed_compactions": allowed,
                })
                return COMPACTION_ESCALATION
            self.save()
            return 0
