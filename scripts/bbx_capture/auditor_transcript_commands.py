"""Extract lifecycle evidence from recorded command calls and results."""

from pathlib import PurePosixPath
import posixpath
import re

from .auditor_commands import SHA_RE, command_parts, shell_commands
from .auditor_input import pick


_STAGE = re.compile(r"\bSTAGED_AGILE=([a-fA-F0-9]{7,64})\b")
_VERIFIED = re.compile(r"\b(?:VERIFIED_SHA|VERIFY_SHA)=([a-fA-F0-9]{7,64})\b")
_MERGED = re.compile(r"\bMERGED_MAIN=([a-fA-F0-9]{7,64})\b")


def operations(tool):
    operations = []
    for words in shell_commands(tool["command"]):
        program, args = command_parts(words)
        if not args:
            continue
        first, *tail = args
        if program == "worktree.sh":
            if first == "child-create" and len(tail) >= 2:
                operations.append(("child_create", {"repo": tail[0], "target_branch": tail[1]}))
            if first == "create" and len(tail) >= 3:
                operations.append(("squad_create", {"repo": tail[0], "run_id": tail[1], "module_id": tail[2],
                                                     "target_branch": _option(tail, "--target-branch")}))
            if first == "stage-agile" and len(tail) >= 2:
                wt_arg = tail[1] if not tail[1].startswith("$") else (tool["cwd"] or tail[1])
                wt_path = PurePosixPath(wt_arg)
                inferred_run = wt_path.parent.name if wt_path.name.startswith("wt-") and wt_path.parent.name else None
                operations.append(("stage_agile", {"wt": wt_arg, "module_id": tool["module_id"],
                                                     "run_id": _option(tail, "--run-id") or inferred_run}))
            if first == "land-batch" and len(tail) >= 2:
                operations.append(("land_batch", {"target_branch": tail[1], "run_id": _option(tail, "--run-id")}))
            if first == "child-merge" and len(tail) >= 3:
                operations.append(("child_merge", {"target_branch": tail[1], "sha": tail[2]}))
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
        if is_test:
            operations.append(("verify_sha", {}))
    return operations


def _option(args, flag):
    for index, arg in enumerate(args):
        if arg.startswith(flag + "="):
            return arg.split("=", 1)[1]
        if arg == flag and index + 1 < len(args):
            return args[index + 1]
    return None


def completed(emit, operations, tool, result, shas, branches):
    code = result["exit_code"]
    text = result["text"]
    cwd = tool["cwd"]
    head = pick(result, "verified_sha", "head_sha", "sha")
    if not head and (match := _VERIFIED.search(text)):
        head = match[1]
    host_observed = False
    for event, data in operations:
        if event == "child_create" and code == 0:
            path = next((line.strip() for line in text.splitlines() if line.startswith("/")), None)
            if path and path != data["repo"]:
                branches[path] = data["target_branch"]
                host_observed = True
                emit(event, {**data, "worktree": path})
        elif event == "read_main_status" and code == 0:
            match = re.search(r"^## ([^\s.]+)(?:\.\.\..*)?$", text, re.M)
            if match:
                dirty = bool(re.search(r"^(?:[ MADRCU?!]{2}|!!)\s+\S", text, re.M))
                emit("main_checkout_check", {"branch": match[1], "clean": not dirty})
        elif event == "read_head" and code == 0 and (match := SHA_RE.search(text)):
            shas[data["cwd"]] = match[0]
        elif event == "verify_sha" and (head or cwd in shas):
            emit(event, {"sha": head or shas[cwd], "exit_code": code})
        elif event == "stage_agile":
            match = _STAGE.search(text)
            wt = PurePosixPath(data["wt"])
            emit(event, {**data, "module_id": data["module_id"] or wt.name.removeprefix("wt-"),
                         "run_id": data["run_id"] or (wt.parent.name if wt.name.startswith("wt-") else None),
                         "staged_sha": match[1] if match else result.get("staged_sha"),
                         "exit_code": 0 if code is None and match else code})
        elif event == "child_merge":
            fast_forward = pick(result, "fast_forward", "fastForward")
            merged = _MERGED.search(text)
            if code is None and merged:
                code = 0
            if fast_forward is None and code == 0:
                # The installed child-merge entry point accepts only a fast-forward.
                fast_forward = True
            emit(event, {**data, "fast_forward": fast_forward, "exit_code": code,
                         "merged_sha": merged[1] if merged else None}, start=True)
    return host_observed
