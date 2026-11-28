"""App-server approval protocol and policy."""

import json
import os
from pathlib import Path
import re
import shlex

from .policy import (
    BBX_RUNS_ROOT, PATROL_DENIED_PROGRAMS, WORKER_DENIED_PATH_PARTS, WORKER_DENIED_PROGRAMS, home_path,
    patrol_credential_roots, review_sandbox_cwd, worker_seatbelt_denied_paths,
)
from .shell_guard import (
    cd_destination, dynamic_cd_target, git_subcommand, has_command_substitution, has_direct_cd_chain,
    path_forms, sensitive_path_forms, split_approval_commands, split_flat_commands, unsafe_rm, within,
)

LEGACY = {"execCommandApproval", "applyPatchApproval"}
PERMISSIONS = "item/permissions/requestApproval"
APPROVAL_METHODS = LEGACY | {
    "item/commandExecution/requestApproval", "item/fileChange/requestApproval", PERMISSIONS,
}


def approval_response(method, accept):
    if method in LEGACY:
        return {"decision": "approved" if accept else {"denied": {"rejection": "BBX approval policy"}}}
    return {"decision": "accept" if accept else "decline"}


def operation(method, params, cwd):
    command = params.get("command")
    if isinstance(command, list) and all(isinstance(arg, str) for arg in command):
        if (len(command) == 3 and os.path.basename(command[0]) in ("sh", "bash", "zsh")
                and re.fullmatch(r"-[eluvx]*c", command[1])):
            command = command[2]
        else:
            command = shlex.join(command)
    changes = params.get("fileChanges")
    paths = list(changes) if isinstance(changes, dict) else []
    if params.get("grantRoot"):
        paths.append(params["grantRoot"])
    return {
        "method": method,
        "cwd": params.get("cwd") or str(cwd),
        "command": command if isinstance(command, str) else "",
        "paths": paths,
        "actions": params.get("commandActions"),
        "permissions": params.get("permissions" if method == PERMISSIONS else "additionalPermissions"),
    }


def _requested_paths(op):
    yield from op["paths"]
    for action in op["actions"] or ():
        if path := action.get("path"):
            yield path
    filesystem = (op["permissions"] or {}).get("fileSystem") or {}
    for entry in filesystem.get("entries") or ():
        if path := entry.get("path", {}).get("path"):
            yield path
    for key in ("read", "write"):
        yield from filesystem.get(key) or ()


def review_approval_paths_within_checkout(cwd, operation, *, home):
    def contained(path, base):
        return all(within(form, cwd) for form in path_forms(home_path(path, home), base))

    initial = os.path.join(cwd, home_path(operation["cwd"], home))
    if not contained(initial, cwd) or any(not contained(path, initial) for path in _requested_paths(operation)):
        return False
    command = operation["command"]
    if has_command_substitution(command):
        return False

    locations = set(path_forms(initial, cwd))
    direct_chain = has_direct_cd_chain(command)
    for argv, operands in split_flat_commands(command):
        if any(not contained(path, current)
               for path in operands if path and "://" not in path for current in locations):
            return False
        if argv and os.path.basename(argv[0]) == "cd":
            target = home_path(cd_destination(argv[1:], home=home), home)
            if dynamic_cd_target(target):
                return False
            destinations = {path for current in locations for path in path_forms(target, current)}
            if any(not contained(path, cwd) for path in destinations):
                return False
            # An indirect or skipped cd can leave the shell in its previous directory.
            locations = destinations if direct_chain else locations | destinations
    return True


class ApprovalPolicy:
    def __init__(self, config, cwd, repo, readonly, role=None):
        self.config = Path(config)
        self.cwd = os.path.realpath(cwd)
        self.repo = os.path.realpath(repo) if repo else None
        self.readonly = readonly
        self.role = role

    def _deny_roots(self, home):
        roots = worker_seatbelt_denied_paths(self.config, home=home)
        if self.role == "patrol":
            roots.update(patrol_credential_roots(home=home))
        if self.repo and self.repo != self.cwd:
            roots.add(self.repo)
        try:
            with (self.config / "approval_policy.json").open(encoding="utf-8") as stream:
                settings = json.load(stream)
        except (OSError, ValueError):
            settings = {}
        entries = settings.get("deny_roots") if isinstance(settings, dict) else None
        if isinstance(entries, list):
            for entry in entries:
                if isinstance(entry, str) and os.path.isabs(path := home_path(entry, home)):
                    roots.add(path)
        return {form for root in roots for form in path_forms(home_path(root, home), self.cwd)}

    def classify(self, op, *, home=None):
        if self.readonly:
            return "red"
        patrol = self.role == "patrol"
        denied_programs = PATROL_DENIED_PROGRAMS if patrol else WORKER_DENIED_PROGRAMS
        home = Path.home() if home is None else home
        siblings = os.path.realpath(home_path(BBX_RUNS_ROOT, home))
        parent = os.path.dirname(self.cwd)

        def red_path(path, cwd):
            for form in sensitive_path_forms(home_path(path, home), cwd):
                if WORKER_DENIED_PATH_PARTS.intersection(form.split(os.sep)):
                    return True
                if any(within(form, root) or within(root, form) for root in blocked) or within(siblings, form):
                    return True
                if not within(form, self.cwd) and (
                    within(form, siblings)
                    or (within(form, parent) and os.path.relpath(form, parent).startswith("wt-"))
                ):
                    return True
            return False

        try:
            if patrol:
                method = op.get("method")
                if method == PERMISSIONS or method not in APPROVAL_METHODS or op.get("permissions"):
                    return "red"
            blocked = self._deny_roots(home)
            initial = os.path.join(self.cwd, home_path(op["cwd"], home))
            if red_path(initial, "") or any(red_path(path, initial) for path in _requested_paths(op)):
                return "red"

            command = op["command"]
            if has_command_substitution(command):
                return "red"

            locations = path_forms(initial, self.cwd)
            direct_chain = has_direct_cd_chain(command)
            for argv, operands in split_approval_commands(command):
                if argv is None or any(
                    red_path(path, cwd)
                    for path in operands if path and "://" not in path
                    for cwd in locations
                ):
                    return "red"
                if not argv:
                    continue
                program = os.path.basename(argv[0])
                args = argv[1:]
                if program in denied_programs or (program == "git" and git_subcommand(args) == "push"):
                    return "red"
                if program == "rm" and any(unsafe_rm(args, cwd, self.cwd) for cwd in locations):
                    return "red"
                if program == "cd":
                    target = home_path(cd_destination(args, home=home), home)
                    if dynamic_cd_target(target):
                        return "red"
                    destinations = {path for cwd in locations for path in path_forms(target, cwd)}
                    if any(red_path(path, "") for path in destinations):
                        return "red"
                    locations = destinations if direct_chain else locations | destinations
            if review_sandbox_cwd(self.cwd) and not review_approval_paths_within_checkout(self.cwd, op, home=home):
                return "red"
        except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
            return "red"
        return "green"
