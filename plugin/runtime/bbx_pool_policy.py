#!/usr/bin/env python3
"""App-server approval entry point and persisted session compaction limits."""

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from guards.pool_approval import APPROVAL_METHODS, LEGACY, PERMISSIONS, approval_response, operation
from guards.pool_approval import ApprovalPolicy as _ApprovalPolicy

from bbx_pool_home import lock_file, private_dir, read_json, write_json
from bbx_schema import UUID_RE

COMPACTION_FILE = "compaction-escalation.json"


class ApprovalPolicy(_ApprovalPolicy):
    def classify(self, op, *, home=None):
        return super().classify(op, home=Path.home() if home is None else home)


def task_tmp(cwd):
    directory = Path(cwd) / ".task-tmp"
    return private_dir(directory)


class SessionState:
    def __init__(self, config, session_id, cwd):
        if not UUID_RE.fullmatch(session_id):
            raise ValueError("Invalid Codex session ID")
        self.directory = private_dir(config / "pool-sessions")
        self.path = self.directory / f"{session_id.lower()}.json"
        self.cwd = str(Path(cwd).resolve())
        self.session_id = session_id
        self.data = read_json(self.path, {})
        if self.data and self.data.get("cwd") != self.cwd:
            raise ValueError("Codex session belongs to a different workspace")
        self.data.setdefault("cwd", self.cwd)

    def save(self):
        write_json(self.path, self.data)

    def begin(self, role, resume):
        with lock_file(self.path.with_suffix(".lock")):
            self.data.update(read_json(self.path, {}))
            family = "worker" if role in ("sol", "astra") else "reader"
            if self.data.get("family", family) != family:
                raise ValueError("Codex session belongs to a different role")
            self.data["family"] = family
            self.data.pop("pending", None)
            self.data.pop("grant", None)
            if resume and self.data.get("compaction_escalated"):
                if role == "sol":
                    self.data["allowed_compactions"] = self.data.get("allowed_compactions", 1) + 1
                self.data.pop("compaction_escalated")
                (task_tmp(self.cwd) / COMPACTION_FILE).unlink(missing_ok=True)
            self.save()
            return 0

    def compact(self, role):
        count = self.data.get("compaction_count", 0) + 1
        self.data["compaction_count"] = count
        allowed = self.data.get("allowed_compactions", 1)
        if role == "sol" and count > allowed:
            self.data["compaction_escalated"] = True
            self.save()
            write_json(task_tmp(self.cwd) / COMPACTION_FILE, {
                "session_id": self.session_id, "compaction_count": count, "allowed_compactions": allowed,
            })
            return 79
        self.save()
        return 0
