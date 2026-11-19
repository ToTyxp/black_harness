#!/usr/bin/env python3
"""Classify app-server approvals and persist host-authorized session state."""

import hashlib
import ipaddress
import json
from pathlib import Path
import re
import shlex
from urllib.parse import urlsplit
from uuid import uuid4

from bbx_pool_home import lock_file, private_dir, read_json, write_json
from bbx_schema import UUID_RE

LEGACY = {"execCommandApproval", "applyPatchApproval"}
COMMAND = {"item/commandExecution/requestApproval", "execCommandApproval"}
FILE = {"item/fileChange/requestApproval", "applyPatchApproval"}
APPROVAL_METHODS = COMMAND | FILE
PENDING_FILE = "pending-approval.json"
DECISION_FILE = "captain-approval-decision.json"
COMPACTION_FILE = "compaction-escalation.json"

RED_PROGRAMS = {"sudo", "launchctl", "security", "osascript", "bbx_ctl.py", "bbx_codex_pool.py"}
RED_COMMAND = re.compile(r'''(?:^|[\s/'";&|()])(?:sudo|launchctl|security|osascript)(?=$|[\s'";&|()])''')
READ_COMMANDS = {"cat", "head", "tail", "ls", "stat", "wc"}
READ_FLAGS = {"-a", "-l", "-al", "-la", "-h", "-c", "-w", "-n", "--"}
WORKSPACE_WRITE_FLAGS = {"mkdir": {"-p", "--"}, "touch": {"--"}}
CURL_FLAGS = {"-q", "-f", "-s", "-S", "-sS", "-fsS", "-I", "--head", "--fail", "--silent", "--show-error"}
LITERAL = re.compile(r"^[a-zA-Z0-9_./:@%+,=~-]+$")


def within(path, root):
    return path == root or root in path.parents


def normalized(path, cwd):
    return (cwd / Path(path).expanduser()).resolve()


def loopback(endpoint):
    try:
        url = urlsplit(endpoint if "://" in endpoint else "//" + endpoint)
        if url.username or url.password or url.scheme not in ("", "http", "https"):
            return False
        if url.hostname == "localhost":
            return True
        return bool(url.hostname and ipaddress.ip_address(url.hostname).is_loopback)
    except ValueError:
        return False


def approval_response(method, accept):
    if method in LEGACY:
        return {"decision": "approved" if accept else {"denied": {"rejection": "BBX approval policy"}}}
    return {"decision": "accept" if accept else "decline"}


def operation(method, params, cwd):
    command = params.get("command")
    if isinstance(command, list):
        command = shlex.join(command) if all(isinstance(arg, str) for arg in command) else ""
    changes = params.get("fileChanges")
    return {
        "method": method,
        "cwd": params.get("cwd") or str(cwd),
        "command": command or "",
        "paths": [params["grantRoot"]] if params.get("grantRoot") else sorted(changes) if isinstance(changes, dict) else [],
        "changes": changes,
        "actions": params.get("commandActions"),
        "network": params.get("networkApprovalContext"),
        "kind": params.get("kind"),
        "permissions": params.get("additionalPermissions"),
        "policy_amendments": [params.get("proposedExecpolicyAmendment"), params.get("proposedNetworkPolicyAmendments")],
    }


class ApprovalPolicy:
    def __init__(self, config, cwd, repo, readonly):
        self.config = config
        self.cwd = Path(cwd).resolve()
        self.repo = Path(repo).resolve() if repo else None
        self.readonly = readonly

    def classify(self, op):
        if self.readonly:
            return "red"
        settings = read_json(self.config / "approval_policy.json", {})
        if not isinstance(settings, dict):
            settings = {}
        home = Path.home()
        cache_roots = [home / path for path in (
            ".cache/pip", ".npm/_cacache", ".cache/uv", ".cache/go-build", ".cargo/registry",
            "Library/Caches/pip", "Library/Caches/uv", "Library/Caches/go-build",
        )]
        cache_roots.extend(self.config_paths(settings, "read_only_roots"))
        blocked = [self.config, *(home / path for path in (".ssh", ".aws", ".codex", ".gemini/antigravity"))]
        blocked.extend(self.config_paths(settings, "deny_roots"))
        if self.repo and self.repo != self.cwd:
            blocked.append(self.repo)
        sibling_root = home / ".gemini-codex-runs"

        def red_path(path):
            if any(part in {"auth.json", "codex-blackbox", ".ssh", ".aws", ".codex", ".git"} for part in path.parts):
                return True
            if any(within(path, root.resolve()) for root in blocked):
                return True
            if within(path, sibling_root) and not within(path, self.cwd):
                return True
            if within(path, self.cwd.parent) and not within(path, self.cwd):
                parts = path.relative_to(self.cwd.parent).parts
                return bool(parts and parts[0].startswith("wt-"))
            return False

        command = op["command"]
        method = op["method"]
        if RED_COMMAND.search(command):
            return "red"
        try:
            raw = shlex.shlex(command, posix=True, punctuation_chars=True)
            raw.whitespace_split = True
            words = list(raw)
            cwd = normalized(op["cwd"], self.cwd)
            paths = [normalized(path, cwd) for path in op["paths"]]
            for action in op["actions"] or ():
                if action.get("path"):
                    paths.append(normalized(action["path"], cwd))
            permissions = op["permissions"] or {}
            filesystem = permissions.get("fileSystem") or {}
            for entry in filesystem.get("entries") or ():
                path = entry.get("path", {}).get("path")
                if path:
                    paths.append(normalized(path, cwd))
            for key in ("read", "write"):
                paths.extend(normalized(path, cwd) for path in filesystem.get(key) or ())
            for word in words:
                literal = word.split("=", 1)[-1] if "=" in word else word
                if literal.startswith(("/", "~", "..")) and "://" not in literal:
                    paths.append(normalized(literal, cwd))
                elif red_path(normalized(literal, cwd)):
                    return "red"
            programs = [Path(word).name for word in words]
        except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
            return "gray"
        if (any(name in RED_PROGRAMS for name in programs)
                or ("git" in programs and "push" in programs)
                or any(red_path(path) for path in [cwd, *paths])):
            return "red"
        if not within(cwd, self.cwd) or op["permissions"] or any(op["policy_amendments"]):
            return "gray"
        network = op["network"]
        if network:
            host = network.get("host", "") if isinstance(network, dict) else ""
            if isinstance(host, str) and loopback(host) and not command and not paths:
                return "green"
            return "gray"
        if method in FILE:
            return "green" if paths and all(within(path, self.cwd) for path in paths) else "gray"
        if op["kind"] not in (None, "command") or not words or any(not LITERAL.fullmatch(word) for word in words):
            return "gray"
        exe, *args = words
        verb = Path(exe).name
        if exe not in (verb, f"/usr/bin/{verb}", f"/bin/{verb}"):
            return "gray"
        if verb in ("pwd", "true") and not args:
            return "green"
        if verb == "echo" and all(not arg.startswith("-") for arg in args):
            return "green" if all(within(path, self.cwd) for path in paths) else "gray"
        if verb == "curl" and args[:1] == ["-q"]:
            endpoints = [arg for arg in args if arg not in CURL_FLAGS]
            return "green" if len(endpoints) == 1 and loopback(endpoints[0]) and "://" in endpoints[0] else "gray"
        if verb in WORKSPACE_WRITE_FLAGS:
            operands = [normalized(arg, cwd) for arg in args if not arg.startswith("-")]
            flags = {arg for arg in args if arg.startswith("-")}
            if (operands and flags <= WORKSPACE_WRITE_FLAGS[verb]
                    and all(within(path, self.cwd) and path != self.cwd for path in [*paths, *operands])):
                return "green"
            return "gray"
        if verb not in READ_COMMANDS:
            return "gray"
        for arg in args:
            if arg.startswith("-") and arg not in READ_FLAGS:
                return "gray"
            if not arg.startswith("-"):
                paths.append(normalized(arg, cwd))
        if all(within(path, self.cwd) or any(within(path, root.resolve()) for root in cache_roots) for path in paths):
            return "green"
        return "gray"

    @staticmethod
    def config_paths(settings, key):
        entries = settings.get(key)
        if not isinstance(entries, list):
            return []
        return [Path(entry).expanduser() for entry in entries if isinstance(entry, str)
                and Path(entry).expanduser().is_absolute()]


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
            if resume and self.data.get("pending"):
                self.consume_decision()
                if self.data.get("pending"):
                    return 73
            if resume and self.data.get("compaction_escalated"):
                if role == "sol":
                    self.data["allowed_compactions"] = self.data.get("allowed_compactions", 1) + 1
                self.data.pop("compaction_escalated")
                (task_tmp(self.cwd) / COMPACTION_FILE).unlink(missing_ok=True)
            self.save()
            return 0

    def escalate(self, op):
        with lock_file(self.path.with_suffix(".lock")):
            scratch = task_tmp(self.cwd)
            (scratch / DECISION_FILE).unlink(missing_ok=True)
            command = op["command"] or json.dumps(op, sort_keys=True)
            request = {
                "request_id": uuid4().hex,
                "command_sha256": hashlib.sha256(command.encode()).hexdigest(),
            }
            self.data.pop("grant", None)
            self.data["pending"] = {**request, "operation": op}
            self.save()
            write_json(scratch / PENDING_FILE, {**request, "session_id": self.session_id, "command": command})

    def authorize(self, request_id, command_sha256, decision):
        if decision not in ("approve", "deny"):
            raise ValueError("Invalid captain decision")
        with lock_file(self.path.with_suffix(".lock")):
            self.data = read_json(self.path, {})
            pending = self.data.get("pending")
            if (self.data.get("cwd") != self.cwd or not pending or pending["request_id"] != request_id
                    or pending["command_sha256"] != command_sha256 or "decision" in pending):
                raise ValueError("Captain decision does not match an undecided host request")
            ticket = {"request_id": request_id, "command_sha256": command_sha256, "decision": decision}
            pending["decision"] = decision
            write_json(task_tmp(self.cwd) / DECISION_FILE, ticket)
            self.save()

    def consume_decision(self):
        pending = self.data["pending"]
        path = task_tmp(self.cwd) / DECISION_FILE
        if path.is_symlink() or not path.is_file():
            return
        ticket = read_json(path)
        if not isinstance(ticket, dict):
            return
        decision = ticket.get("decision")
        if (decision not in ("approve", "deny") or pending.get("decision", decision) != decision
                or any(ticket.get(key) != pending[key] for key in ("request_id", "command_sha256"))):
            return
        self.data["grant"] = {"operation": pending["operation"], "decision": decision}
        del self.data["pending"]
        self.save()
        path.unlink(missing_ok=True)
        (path.parent / PENDING_FILE).unlink(missing_ok=True)

    def take_grant(self, op):
        grant = self.data.get("grant")
        if not grant or grant["operation"] != op:
            return None
        del self.data["grant"]
        self.save()
        return grant["decision"]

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
