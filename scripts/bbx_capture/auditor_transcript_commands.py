"""Extract lifecycle evidence from recorded command calls and results."""

from pathlib import PurePosixPath
import json
import posixpath
import re

from .auditor_commands import SHA_RE, command_parts, full_oid, shell_commands
from .auditor_input import obj, pick
from .runtime_contract import policy, shell_guard
from guards.bbx_cli_spec import parse_bbx_subcommand_args


_VERIFIED = re.compile(r"\b(?:VERIFIED_SHA|VERIFY_SHA)=(\S+)")


def operations(tool):
    if bbx := bbx_command(tool["command"]):
        operation = _bbx_operation(bbx[0], bbx[1:])
        if operation and (repo := operation[1].get("repo")):
            operation[1]["repo"] = posixpath.normpath(posixpath.join(tool["cwd"], repo))
        return [operation] if operation else []
    operations = []
    for words in shell_commands(tool["command"]):
        program, args = command_parts(words)
        if not args:
            continue
        first, *tail = args
        if program == "git":
            cwd = _option(words, "-C") or tool["cwd"]
            cwd = posixpath.normpath(posixpath.join(tool["cwd"], cwd)) if cwd != tool["cwd"] else cwd
            if first == "rebase" and any(arg in {"main", "origin/main", "refs/heads/main"} for arg in tail):
                operations.append(("rebase_main", {"cwd": cwd}))
            elif first in {"reset", "commit", "merge", "cherry-pick", "update-ref", "branch"} and (
                first not in {"branch", "commit"} or first == "commit" or any(arg in {"-f", "--force"} for arg in tail)
            ):
                operations.append(("child_branch_rewrite", {"cwd": cwd, "target_branch":
                                   next((arg for arg in tail if arg.startswith(("feat/", "refs/heads/feat/"))), None)}))
            if first == "rev-parse" and "HEAD" in tail:
                operations.append(("read_head", {"cwd": cwd}))
            if first == "status" and cwd == tool["cwd"] and tool["host_cwd"]:
                operations.append(("read_main_status", {}))
        is_test = program in {"unittest", "pytest", "ctest", "verify-module", "verify_module.py"} or (
            program.startswith("python") and any(PurePosixPath(word).name in
                {"unittest", "pytest", "verify_module.py"} for word in args)
        ) or (program in {"make", "npm", "pnpm", "yarn", "cargo", "go", "uv"} and "test" in args)
        if program == "make":
            is_test |= _has_make_check(args)
        if is_test:
            operations.append(("verify_sha", {}))
    return operations


def _has_make_check(args):
    operands = iter(args)
    for word in operands:
        if word == "--":
            return "check" in operands
        if word in {"-C", "--directory", "-f", "--file", "--makefile", "-I", "--include-dir",
                    "-o", "--old-file", "--assume-old", "-W", "--what-if", "--new-file", "--assume-new",
                    "-E", "--eval", "-O", "--output-sync", "-j", "--jobs", "-l", "--load-average",
                    "--max-load"}:
            # These four options have optional arguments, which cannot be the check target.
            if word not in {"-O", "--output-sync", "-j", "--jobs", "-l", "--load-average", "--max-load"}:
                next(operands, None)
        elif word == "check":
            return True
    return False


def bbx_command(command):
    return shell_guard.extract_script_command(command, {"bbx.py"})[1:]


def _bbx_operation(action, args):
    options, operands = parse_bbx_subcommand_args(action, args)
    if options is None or (action != "probe" and not operands):
        return None
    data = {"repo": operands[0]} if operands else {}
    if action in {"child-create", "merge-main"} and len(operands) >= 2:
        data["target_branch"] = operands[1]
        if action == "child-create":
            return "child_create", data
        if len(operands) >= 3:
            return "merge_main", {**data, "sha": operands[2]}
    if action == "batch-init":
        return "batch_init", {**data, "run_id": options.get("--run-id"),
                              "target_branch": options.get("--branch")}
    if action in {"run", "stage", "recast"} and len(operands) >= 3:
        return {"run": "bbx_run", "stage": "slice_staged", "recast": "bbx_recast"}[action], {
            **data, "run_id": operands[1], "slice_id": operands[2],
        }
    if action == "land-batch" and len(operands) >= 2:
        return "land_batch", {**data, "run_id": operands[1]}
    if action in policy.BBX_AUTO_ALLOW_SUBCMDS | policy.BBX_ASK_SUBCMDS:
        return "bbx_operation", {**data, "subcommand": action}
    return None


def _option(args, flag):
    for index, arg in enumerate(args):
        if arg.startswith(flag + "="):
            return arg.split("=", 1)[1]
        if arg == flag and index + 1 < len(args):
            return args[index + 1]
    return None


def _bbx_result(result):
    for value in (result, obj(result.get("stdout")), obj(result.get("output"))):
        if type(value.get("ok")) is bool:
            return value
    for line in result["text"].splitlines():
        if line.lstrip().startswith("{"):
            try:
                data = obj(json.loads(line))
                if type(data.get("ok")) is bool:
                    return data
            except ValueError:
                continue
    return {}


def _completed_bbx(emit, event, data, result, branches):
    value = _bbx_result(result)
    code = result["exit_code"]
    if not value or code not in (None, 0, 1) or result.get("decision") == "deny":
        return False
    ok = value["ok"]
    rc = 0 if ok else 1
    if code is not None and code != rc:
        return False
    if event == "child_create" and ok:
        path = value.get("child_wt")
        if isinstance(path, str) and path.startswith("/") and path != data["repo"]:
            branches[path] = data["target_branch"]
            emit(event, {**data, "worktree": path, "base_sha": value.get("base_sha")})
            return True
    elif event == "batch_init" and ok:
        state = obj(value.get("run"))
        run_id = value.get("run_id")
        if run_id == state.get("run_id") and data.get("run_id") in (None, run_id):
            emit(event, {**data, "run_id": run_id, "target_ref": state.get("target_ref"),
                         "planned_slices": state.get("planned_slices"), "exit_code": rc})
    elif event in {"bbx_run", "slice_staged", "land_batch", "bbx_recast"}:
        if value.get("run_id") != data["run_id"] or (
            "slice_id" in data and value.get("slice_id") != data["slice_id"]
        ):
            return False
        details = {**data, "exit_code": rc, "round_id": value.get("round_id")}
        if event == "bbx_run":
            emit(event, {**details, "pinned_oid": value.get("pinned_oid"),
                         "reason": value.get("reason"), "continuation": value.get("continuation")})
        if event in {"bbx_run", "slice_staged"} and ok and value.get("staged") is True:
            emit("slice_staged", {**details, "staged_oid": value.get("staged_oid")})
        if event == "land_batch" and ok:
            emit("batch_landed", {**details, "landed_oid": value.get("landed_oid"),
                                  "target_ref": value.get("target_ref")})
        if event == "bbx_recast" and ok:
            emit(event, {**details, "head_sha": value.get("head_sha")})
    elif event == "merge_main":
        after = value.get("main_after")
        sha = full_oid(data["sha"])
        emit(event, {**data, "main_after": after, "exit_code": rc,
                     "fast_forward": ok and sha is not None and full_oid(after) == sha
                     and isinstance(value.get("main_before"), str)},
             start=True)
    elif event == "bbx_operation" and ok:
        emit(event, {**data, "exit_code": rc})
    return False


def completed(emit, operations, tool, result, shas, branches):
    code = result["exit_code"]
    text = result["text"]
    cwd = tool["cwd"]
    head = pick(result, "verified_sha", "head_sha", "sha")
    if head is None and (match := _VERIFIED.search(text)):
        head = match[1]
    host_observed = False
    for event, data in operations:
        if event in {"child_create", "batch_init", "bbx_run", "slice_staged", "land_batch",
                     "bbx_recast", "merge_main", "bbx_operation"}:
            host_observed |= _completed_bbx(emit, event, data, result, branches)
        elif event == "read_main_status" and code == 0:
            match = re.search(r"^## ([^\s.]+)(?:\.\.\..*)?$", text, re.M)
            if match:
                dirty = bool(re.search(r"^(?:[ MADRCU?!]{2}|!!)\s+\S", text, re.M))
                emit("main_checkout_check", {"branch": match[1], "clean": not dirty})
        elif event == "read_head":
            shas.pop(data["cwd"], None)
            if code == 0 and (match := SHA_RE.search(text)) and (oid := full_oid(match[0])):
                shas[data["cwd"]] = oid
        elif event == "verify_sha" and (head is not None or cwd in shas):
            emit(event, {"sha": head if head is not None else shas[cwd], "exit_code": code})
    return host_observed
