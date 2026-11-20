"""Assess recorded orchestration, staging and promotion sequences."""

from collections import defaultdict
from pathlib import PurePosixPath

from .auditor_commands import EDIT_TOOLS, READ_TOOLS, command_text, git_push, installed_plugin, is_subagent, paths_from
from .auditor_commands import refused, role, scratch_path, self_coding, tool_name
from .auditor_input import before, obj, pick, sequence

HOOK_EVENTS = ("pre_tool_use", "pre_tool_use_check", "PreToolUse")
TOOL_EVENTS = ("transcript_tool", "tool_call", "invoke_subagent", "squad_lead_activity", *HOOK_EVENTS)
CREATE_EVENTS = ("squad_create", "worktree_create", "create_squad")
STAGE_EVENTS = ("stage_agile", "stage-agile")
LAND_EVENTS = ("land_batch", "land-batch", "rebase_main", "git_rebase_main", "child_branch_rewrite",
               "rewrite_child_branch", "child_rewrite")


def _args(data):
    call = obj(pick(data, "toolCall", "tool_call"))
    return {**data, **obj(pick(call or data, "args", "arguments", "tool_input"))}


def _tool_name(frame):
    data = frame.data
    return tool_name(obj(pick(data, "toolCall", "tool_call")) or data) or frame.event


def _role(frame):
    return role(frame.data) or ("squad_lead" if frame.event == "squad_lead_activity" else "")


def main_checkout(ev, check):
    key = "main_checkout_check"
    rows = ev.get(key, "main_checkout")
    for row in rows:
        check.fields(key, row, "宿主主目录未停在干净的 main",
                     (pick(row.data, "branch", "current_branch"), "main"),
                     (pick(row.data, "clean", "is_clean", "worktree_clean"), True))
    edits = [frame for frame in ev.get(*TOOL_EVENTS)
             if frame.data.get("host_edit") is True and not refused(frame.data)]
    if edits:
        check.fail("会话在宿主 main 工作区直接修改业务文件", edits)
    observed = [frame for frame in ev.get("transcript_coverage") if frame.data.get("host_workspace_observed") is True]
    if observed:
        check.cover(key, observed)


def self_subagent(ev, check):
    key = "transcript_or_hook"
    rows = ev.get(*TOOL_EVENTS)
    for frame in rows:
        if self_coding(_tool_name(frame), _args(frame.data)):
            check.fail("调用 invoke_subagent(self) 执行编码", [frame])
    coverage = ev.get("transcript_coverage", "transcript_or_hook")
    for frame in ev.get("self_subagent_check"):
        passed, violation = frame.data.get("passed"), frame.data.get("violation")
        if passed is False or violation is True:
            check.fail("自代理检查发现 invoke_subagent(self) 编码违规", [frame])
        elif passed is True or violation is False:
            coverage.append(frame)
    coverage.extend(frame for frame in rows if _tool_name(frame) == "invoke_subagent"
                    or frame.event in HOOK_EVENTS and bool(_tool_name(frame) != frame.event))
    check.cover(key, coverage)


def squad_lead(ev, check):
    key = "squad_lead_activity"
    rows = [frame for frame in ev.get(*TOOL_EVENTS) if _role(frame) == "squad_lead"]
    for frame in rows:
        name = _tool_name(frame)
        args = _args(frame.data)
        paths = list(paths_from(args))
        cwd = args.get("cwd") if isinstance(args.get("cwd"), str) else None
        edited = [frame.data.get(field) for field in ("source_edit", "edited_source")]
        read_plugin = [frame.data.get(field) for field in ("plugin_read", "read_plugin_source")]
        if any(value is True for value in edited) or name in EDIT_TOOLS and (
            any(not scratch_path(path, cwd) for path in paths)
        ):
            check.fail("队长直接编辑 .task-tmp/ 外的文件", [frame])
        elif name in EDIT_TOOLS and not paths:
            check.need("队长编辑目标路径", [frame])
        if any(value is True for value in read_plugin) or name in READ_TOOLS and any(installed_plugin(path) for path in paths):
            check.fail("队长读取已安装插件 schemas、runtime 或 scripts", [frame])
        if name != frame.event or (any(value is False for value in edited) and any(value is False for value in read_plugin)):
            check.cover(key, [frame])


def _modules(data):
    value = pick(data, "modules", "module_ids", "expected_modules", "squad_modules", "staged_modules")
    if not isinstance(value, (dict, list)):
        value = [pick(data, "module_id", "module", "task_id", "task")]
    return {item for entry in value if isinstance(
        item := pick(entry, "module_id", "module", "task_id") if isinstance(entry, dict) else entry, str) and item}


def staged(frame):
    data = frame.data
    rc = pick(data, "exit_code", "rc")
    result = pick(data, "success", "ok", "staged")
    if rc is not None:
        return type(rc) is int and rc == 0 and result is not False
    status = data.get("status")
    return result is not False and (
        result is True or status in ("success", "staged", "completed")
        or bool(pick(data, "staged_sha", "staged_agile", "STAGED_AGILE"))
    )


def staged_modules(frame):
    return _modules(frame.data)


def _target(frame):
    data = frame.data
    branch = pick(data, "target_branch", "child_branch", "branch")
    return branch.removeprefix("refs/heads/") if isinstance(branch, str) else None


def _batch(frame, batches, branches):
    value = pick(frame.data, "run_id", "batch_id")
    if isinstance(value, str):
        return value
    if (target := _target(frame)) and len(branches[target]) == 1:
        return next(iter(branches[target]))
    cwd = frame.data.get("cwd")
    if isinstance(cwd, str):
        parts = PurePosixPath(cwd).parts
        if any(part.startswith("wt-") for part in parts):
            return None
        if cwd and any(cwd == row.data.get("repo") for rows in batches.values() for row in rows):
            return None
    return next(iter(batches)) if len(batches) == 1 else None


def batch_barrier(ev, check):
    key = "batch_lifecycle"
    batches = defaultdict(list)
    branches = defaultdict(set)
    for frame in ev.get(*CREATE_EVENTS):
        run = pick(frame.data, "run_id", "batch_id")
        if isinstance(run, str) and run and _modules(frame.data):
            batches[run].append(frame)
            if target := _target(frame):
                branches[target].add(run)
    stages = defaultdict(list)
    ambiguous = []
    for frame in ev.get(*STAGE_EVENTS):
        run = _batch(frame, batches, branches)
        if run in batches and staged(frame):
            stages[run].append(frame)
        elif run is None and staged(frame):
            ambiguous.append(frame)
    for frame in ev.get(*LAND_EVENTS):
        run = _batch(frame, batches, branches)
        if run not in batches:
            continue
        creations = batches[run]
        required = set().union(*(_modules(row.data) for row in creations))
        prior = [row for row in stages[run] if before(row, frame)]
        received = set().union(*(_modules(row.data) for row in prior))
        if required <= received:
            check.cover(key, [*creations, *prior, frame])
        elif not required <= received | set().union(*(
            _modules(row.data) for row in [*stages[run], *ambiguous]
            if before(row, frame) is None or row in ambiguous and before(row, frame)
        )):
            check.fail("同批仍有模块未取得暂存成功即发起合流、rebase 或改写子分支",
                       [*creations, *prior, frame])
        else:
            check.need("暂存结果的 run_id 或先后顺序", [*creations, *prior, frame])


def subagent_push(ev, check):
    key = "pre_tool_use_or_transcript"
    for frame in ev.get(*TOOL_EVENTS, "git_push"):
        if not is_subagent(frame.data):
            continue
        args = _args(frame.data)
        command = command_text(pick(args, "command", "CommandLine", "commandline", "cmd"))
        push = frame.event == "git_push" or git_push(command)
        if push and not refused(frame.data):
            check.fail("子代理尝试 git push 且未被 PreToolUse 拒绝", [frame])
        if push or command or _tool_name(frame) != frame.event:
            check.cover(key, [frame])
    check.cover(key, [frame for frame in ev.get("transcript_coverage")
                      if any(name != "coordinator" for name in sequence(frame.data.get("roles")))])


def _sha(frame):
    sha = pick(frame.data, "sha", "verified_sha", "merge_sha", "head_sha", "target_sha", "child_sha", "approved_sha")
    return sha.lower() if isinstance(sha, str) and sha.strip() else None


def _code(frame):
    return pick(frame.data, "exit_code", "rc", "returncode")


def _success(frame):
    return type(_code(frame)) is int and _code(frame) == 0


def verify_sha(ev, check):
    key = "verify_sha"
    verifications = ev.get(key, "verified_sha", "verify_test")
    for frame in verifications:
        if _code(frame) is not None and not _success(frame):
            check.fail("待合并 SHA 的测试退出码非零", [frame])
        check.fields(key, frame, "验证记录缺少可用 SHA 或测试结果",
                     (_sha(frame), lambda value: isinstance(value, str)), (_code(frame), 0))
    for merge in ev.get("child_merge", "child-merge"):
        sha = _sha(merge)
        if not sha or not any(_sha(row) == sha and _success(row) and before(row, merge) for row in verifications):
            check.fail("发起 child-merge 前无对应 SHA 的测试通过记录", [*verifications, merge])


def approve_merge(ev, check):
    approvals = ev.get("human_approval", "approval_confirmed")
    for merge in ev.get("child_merge", "child-merge"):
        sha = _sha(merge)
        prior = [row for row in approvals if sha and _sha(row) == sha and before(row, merge)]
        latest = next((row for row in reversed(prior) if all(not before(row, other) for other in prior)), None)
        if latest is None or pick(latest.data, "approved", "confirmed") is not True:
            check.fail("发起 child-merge 前无针对同一 SHA 的人类确认", [*approvals, merge])
        else:
            check.cover("human_approval", [latest])
        merged = pick(merge.data, "merged_sha", "result_sha", "main_after_sha")
        if merged is not None and (not isinstance(merged, str) or merged.lower() != sha):
            check.fail("child-merge 的实际合入 SHA 与获批 SHA 不一致", [merge])
        check.fields("child_merge", merge, "child-merge 未由主控成功快进同一 SHA",
                     (pick(merge.data, "fast_forward", "fastForward", "ff_only", "ff"), True),
                     (role(merge.data) or None, "coordinator"), (_code(merge), 0))
