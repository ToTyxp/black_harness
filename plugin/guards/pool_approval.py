"""App-server approval protocol and policy."""

import shlex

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
        command = shlex.join(command)
    changes = params.get("fileChanges")
    paths = list(changes) if isinstance(changes, dict) else []
    if params.get("grantRoot"):
        paths.append(params["grantRoot"])
    return {
        "cwd": params.get("cwd") or str(cwd),
        "command": command if isinstance(command, str) else "",
        "paths": paths,
        "actions": params.get("commandActions"),
        "permissions": params.get("permissions" if method == PERMISSIONS else "additionalPermissions"),
    }
