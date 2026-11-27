"""Assess recorded orchestration, staging and promotion sequences."""

from collections import defaultdict
from pathlib import PurePosixPath

from .auditor_commands import (
    EDIT_TOOLS, READ_TOOLS, command_text, full_oid, git_push, installed_plugin, is_subagent,
    paths_from, refused, role, scratch_path, self_coding, tool_name,
)
from .auditor_input import before, obj, pick, sequence
from .runtime_contract import git_fence

HOOK_EVENTS = ("pre_tool_use", "pre_tool_use_check", "PreToolUse")
TOOL_EVENTS = ("transcript_tool", "tool_call", "invoke_subagent", "squad_lead_activity", *HOOK_EVENTS)
CREATE_EVENTS = ("batch_init",)
STAGE_EVENTS = ("slice_staged",)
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


def _closes_delivery(start, merge):
    start_branch, merge_branch = _target(start), _target(merge)
    if start_branch and merge_branch and start_branch != merge_branch:
        return False
    return before(start, merge) is not False


def _during_isolated_delivery(frame, starts, merges):
    if _role(frame) not in ("", "coordinator"):
        return True
    for start in starts:
        if before(frame, start) is True:
            continue
        if not any(_closes_delivery(start, merge) and before(merge, frame) is True for merge in merges):
            return True
    return False


def main_checkout(ev, check):
    key = "main_checkout_check"
    rows = ev.get(key, "main_checkout")
    for row in rows:
        check.fields(key, row, "宿主主目录未停在干净的 main",
                     (pick(row.data, "branch", "current_branch"), "main"),
                     (pick(row.data, "clean", "is_clean", "worktree_clean"), True))
    starts = [frame for frame in ev.get("child_create", "batch_init")
              if not refused(frame.data) and _code(frame) in (None, 0)]
    merges = [frame for frame in ev.get("merge_main")
              if not refused(frame.data) and _code(frame) in (None, 0)
              and frame.data.get("fast_forward") is not False]
    edits = [frame for frame in ev.get(*TOOL_EVENTS)
             if frame.data.get("host_edit") is True and not refused(frame.data)
             and _during_isolated_delivery(frame, starts, merges)]
    if edits:
        check.fail("隔离编队交付期间在宿主 main 工作区直接修改业务文件", edits)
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

    dispatch_routes(ev, check, key)


def dispatch_routes(ev, check, key):
    calls = ev.get("squad_lead_invoked")
    runs = ev.get("bbx_run")
    for frame in runs:
        data = frame.data
        if not _success(frame):
            continue
        if (not all(isinstance(data.get(field), str) and data[field] for field in ("run_id", "slice_id", "round_id"))
                or not _commit_oid(data.get("pinned_oid"))):
            check.need("成功轮次的 run_id、slice_id、round_id 及提交 OID", [frame])
            continue
        actor = role(data)
        if actor == "coordinator":
            check.cover(key, [frame])
        elif actor == "squad_lead":
            handoff = data.get("handoff_id")
            matches = [call for call in calls if isinstance(handoff, str) and call.data.get("handoff_id") == handoff]
            linked = [call for call in matches if role(call.data) == "coordinator"
                      and call.data.get("slice_id") == data["slice_id"]
                      and call.data.get("run_id") in (None, data["run_id"])
                      and call.data.get("repo") in (None, data.get("repo"))]
            for call in linked:
                if previous := call.data.get("after_round"):
                    if not any(row.data.get("round_id") == previous and row.data.get("run_id") == data["run_id"]
                               and row.data.get("slice_id") == data["slice_id"] and row.data.get("exit_code") == 1
                               and role(row.data) == "coordinator" and before(row, call) for row in runs):
                        check.need("队长接盘前同切片的失败轮次", [call, frame])
            if prior := [call for call in linked if before(call, frame)]:
                check.cover(key, [*prior, frame])
            elif (matches and not linked) or any(before(call, frame) is False for call in linked):
                check.fail("队长执行轮次与唤起时机或绑定切片不一致", [*matches, frame])
            else:
                check.need("队长轮次的主控唤起记录", [frame])
        elif actor:
            check.fail("未获授权的会话执行 bbx.py run", [frame])


def _modules(data):
    value = pick(data, "planned_slices", "modules", "module_ids", "expected_modules", "staged_modules")
    if not isinstance(value, (dict, list)):
        value = [pick(data, "slice_id", "module_id", "module", "task_id", "task")]
    return {item for entry in value if isinstance(
        item := pick(entry, "module_id", "module", "task_id") if isinstance(entry, dict) else entry, str) and item}


def _commit_oid(value):
    return isinstance(value, str) and git_fence.HEX40_RE.fullmatch(value) is not None


def staged(frame):
    data = frame.data
    code = _code(frame)
    return _commit_oid(data.get("staged_oid")) and (code is None or _success(frame)) and data.get("ok") is not False


def _target(frame):
    data = frame.data
    branch = pick(data, "target_ref", "target_branch", "child_branch", "branch")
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
    return pick(frame.data, "sha", "verified_sha", "merge_sha", "head_sha", "target_sha", "child_sha", "approved_sha")


def _code(frame):
    return pick(frame.data, "exit_code", "rc", "returncode")


def _success(frame):
    return type(_code(frame)) is int and _code(frame) == 0


def verify_sha(ev, check):
    key = "verify_sha"
    verifications = ev.get(key, "verified_sha", "verify_test")
    merges = ev.get("merge_main")
    if not merges:
        for frame in verifications:
            check.fields(key, frame, "验证记录缺少完整 SHA 或测试未通过",
                         (_sha(frame), full_oid), (_code(frame), 0))
        return

    by_sha = defaultdict(list)
    for frame in verifications:
        if sha := full_oid(_sha(frame)):
            by_sha[sha].append(frame)
    for merge in merges:
        # Keep earlier failed attempts traceable in the report for this merge.
        refs = [*verifications, merge]
        if not (sha := full_oid(_sha(merge))):
            check.fail("merge-main 缺少完整的 40 位十六进制 SHA", refs)
            continue
        matching = by_sha[sha]
        if any(_code(row) is not None and not _success(row) for row in matching):
            check.fail("待合并 SHA 的测试退出码非零", refs)
        if any(_success(row) and before(row, merge) for row in matching):
            check.cover(key, refs)
        else:
            check.fail("发起 merge-main 前无对应 SHA 的测试通过记录", refs)


def approve_merge(ev, check):
    approvals = ev.get("human_approval", "approval_confirmed")
    for merge in ev.get("merge_main"):
        sha = full_oid(_sha(merge))
        prior = [row for row in approvals if sha and full_oid(_sha(row)) == sha and before(row, merge)]
        latest = [row for row in prior if all(not before(row, other) for other in prior)]
        decisions = [pick(row.data, "approved", "confirmed") for row in latest]
        if any(decision is False for decision in decisions):
            check.fail("待合并 SHA 的人类确认已撤回", [*latest, merge])
        elif not latest or any(decision is not True for decision in decisions):
            check.fail("发起 merge-main 前无针对同一完整 SHA 的人类确认", [*approvals, merge])
        else:
            check.cover("human_approval", latest)
        merged = pick(merge.data, "main_after", "merged_sha", "result_sha", "main_after_sha")
        if merged is not None and (not sha or full_oid(merged) != sha):
            check.fail("merge-main 的实际合入 SHA 与获批 SHA 不一致", [merge])
        check.fields("merge_main", merge, "merge-main 未由主控成功快进同一 SHA",
                     (pick(merge.data, "fast_forward", "fastForward", "ff_only", "ff"), True),
                     (role(merge.data) or None, "coordinator"), (_code(merge), 0))
