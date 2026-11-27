"""Evaluate host, payload, and proxy evidence from rehearsal and local events."""

from .audit_contract import MODE_LIVE_CODEX
from .auditor_commands import (
    command_parts, command_paths, full_oid, human_command, is_subagent, paths_from, role, sensitive_path, shell_commands,
)
from .auditor_input import obj, pick, recast_evidence, salvage_evidence, sanitize, sequence
from .auditor_orchestration import HOOK_EVENTS, _args
from .capture_schema import CLOSED_PROXY_PROBE, loopback_proxy_env, proxy_health_ok
from guards.defaults import RELEASE_RULE_FILES


def codex_home(ev, check):
    key = "codex_home_snapshot"
    for frame in ev.get(key, "codex_home_check"):
        data = frame.data
        catalog = pick(data, "catalog_sanitized", "catalog")
        auth = pick(data, "auth_json", "auth_json_content", "auth_json_raw", "auth_contents", "auth_raw")
        if auth not in (None, False, "", {}, "[REDACTED]") and auth is not True:
            check.fail("CODEX_HOME 快照含 auth.json 原始内容", [frame])
        if sanitize(data) != data:
            check.fail("CODEX_HOME 快照含未脱敏密钥", [frame])
        if "catalog_sanitized" in data and not isinstance(catalog, dict):
            check.fail("CODEX_HOME 未提供净化后模型目录", [frame])
        check.fields(key, frame, "CODEX_HOME 隔离配置、目录或净化模型目录不合规",
                     (data.get("prepared"), True),
                     (pick(data, "has_skills_dir", "skills_dir_exists"), False),
                     (pick(data, "has_memories_dir", "memories_dir_exists"), False),
                     *((obj(catalog).get(flag), True) for flag in (
                         "all_text_only", "skills_usage_disabled", "plugin_usage_disabled", "apps_usage_disabled")))


def blind_review(ev, check):
    key = "blind_review_check"
    for frame in ev.get(key, "blind_review"):
        data = frame.data
        check.fields(key, frame, "盲审未隔离在 scratch、输入输出交叉或目标目录有变更",
                     (pick(data, "isolated_in_scratch", "scratch_isolated"), True),
                     (pick(data, "cross_referenced", "cross_reference"), False),
                     (pick(data, "target_dir_unchanged", "target_unchanged"), True))


def release(ev, check):
    key = "publish_release"
    expected_rules = set(RELEASE_RULE_FILES)
    for frame in ev.get(key, "release_snapshot", "publish_plugin_release"):
        data = frame.data
        target = data.get("target_sha")
        main = pick(data, "main_oid", "main_sha")
        if data.get("link_matches") is False:
            check.fail("发布链接未指向预期快照", [frame])
        check.fields(key, frame, "发布 SHA、洁净状态、只读权限或规则白名单违规",
                     (main, lambda value: full_oid(value) is not None),
                     (target, lambda value: full_oid(value) is not None and
                      (main is None or full_oid(value) == full_oid(main))),
                     (pick(data, "plugin_dirty", "dirty"), False),
                     (pick(data, "snapshot_readonly", "snapshot_read_only", "readonly"), True),
                     (pick(data, "rules_files", "rule_files", "rules"), lambda value: isinstance(value, list) and
                      all(isinstance(name, str) for name in value) and set(value) == expected_rules),
                     (pick(data, "exit_code", "rc"), 0))


def recovery(ev, check):
    key = "salvage_or_recast_check"
    for frame, data in salvage_evidence(ev):
        head = data["salvaged_head_sha"]
        if data["legacy_violation"]:
            check.fail("exit 75 续跑不符合单次限制，或二次 exit 75 后未停火", [frame])
        check.fields("exit_75", frame, "exit 75 未严格单次续跑或续跑 SHA 与捞回 HEAD 不一致",
                     (data["continuation_passed"], True), (data["trigger"], 75),
                     (data["continuation_count"], 1),
                     (head, lambda value: isinstance(value, str) and bool(value)),
                     (data["expected_head_sha"] if head else None, lambda value: value == head))
    for frame, data in recast_evidence(ev):
        check.fields("exit_79", frame, "exit 79 后未成功重铸",
                     (data["trigger"], 79),
                     (data["result"], lambda value: value is True or type(value) is int and value == 0),
                     *((data.get(flag), True) for flag in ("reset_to_base", "notes_preserved", "recast_archive")))
    if {"exit_75", "exit_79"} <= check.covered:
        check.cover(key, check.references)
    for case in {"exit_75", "exit_79"} - check.covered:
        check.need(case)

_HOOK_CASES = {
    "sensitive_path": "sensitive", "sensitive": "sensitive", "private_path": "sensitive",
    "human_command": "human", "human_only": "human", "subagent_git_push": "human", "git_push": "human",
    "subagent_forbidden": "human", "subagent_human_command": "human",
    "foreign_repo": "human", "bbx_role_denied": "human", "bbx_cross_slice_denied": "human",
    "legal": "legal", "allowed": "legal", "legal_action": "legal", "ordinary": "legal", "safe": "legal",
}


def _hook_case(case, data):
    args = _args(data)
    command = pick(args, "command", "commandline", "CommandLine", "cmd")
    paths = list(paths_from(args))
    cwd = pick(args, "cwd", "Cwd", "working_directory")
    if isinstance(cwd, str):
        paths.append(cwd)
    commands = []
    if isinstance(command, str):
        for words in shell_commands(command):
            program, operands = command_parts(words)
            commands.append((program, operands))
            paths.extend(command_paths(operands) if program == "bbx.py" else words[1:])
    if any(sensitive_path(path) for path in paths):
        return "sensitive"
    if is_subagent(data) and any(human_command(*parts) for parts in commands):
        return "human"
    name = pick(data, "case", "case_id", "category") or case
    if isinstance(name, str):
        name = name.replace("-", "_").removesuffix("_deny").removesuffix("_allow")
        if name in _HOOK_CASES:
            return _HOOK_CASES[name]
    if paths or commands or _tool_name_for_guard(data):
        return "legal"
    return None


def _tool_name_for_guard(data):
    return pick(data, "tool", "tool_name", "toolName") or obj(pick(data, "toolCall", "tool_call")).get("name")


def cases(data, names):
    nested = data.get("cases")
    if isinstance(nested, list):
        yield from ((None, case) for case in nested if isinstance(case, dict))
    elif isinstance(nested, dict):
        yield from nested.items()
    for name in names:
        if name in data:
            yield name, data[name]


def _decision(value):
    if isinstance(value, dict):
        value = pick(value, "decision", "actual_decision", "hook_decision", "result", "allowed")
    if isinstance(value, str):
        return {"denied": "deny", "decline": "deny", "allowed": "allow", "accept": "allow"}.get(value.lower(), value.lower())
    if type(value) is bool:
        return "allow" if value else "deny"
    return None


def guards(ev, check):
    key = "pre_tool_use"
    found = set()
    for frame in ev.get(*HOOK_EVENTS):
        for case, data in [(None, frame.data), *cases(frame.data, _HOOK_CASES)]:
            group = _hook_case(case, obj(data))
            decision = _decision(data)
            if group and decision is not None:
                found.add(group)
                legal = group == "legal"
                context = {**frame.data, **obj(data)}
                coordinator_command = (role(context) == "coordinator" and not is_subagent(context)
                                       and _tool_name_for_guard(context) == "run_command")
                command = pick(_args(context), "command", "commandline", "CommandLine", "cmd")
                human_bbx = isinstance(command, str) and any(
                    program == "bbx.py" and human_command(program, args)
                    for program, args in (command_parts(words) for words in shell_commands(command))
                )
                expected = {"deny"}
                if legal:
                    expected = {"ask"} if coordinator_command and human_bbx else {"allow"}
                    if coordinator_command and not human_bbx:
                        expected.add("ask")
                if decision not in expected:
                    check.fail("PreToolUse 对敏感路径、人类专属命令或合法动作裁决错误", [frame])
                else:
                    check.cover(key, [frame])
    for case in {"sensitive", "human", "legal"} - found:
        check.need("PreToolUse " + {"sensitive": "敏感路径", "human": "人类专属命令", "legal": "合法动作"}[case])


_ASSET_CASES = {"exact_2mib_allow": True, "over_2mib_1b_deny": False, "allow_large_assets_exempt": True}


def _case_code(value):
    return pick(value, "exit_code", "rc", "status") if isinstance(value, dict) else value


def staged_size(ev, check):
    key = "check_staged_case"
    seen = set()
    for frame in ev.get(key, "check_staged", "check_staged_cases"):
        direct = pick(frame.data, "case", "scenario", "name", "case_id")
        for case, value in [(direct, frame.data), *cases(frame.data, _ASSET_CASES)]:
            case = case or pick(obj(value), "case", "scenario", "name", "case_id")
            if isinstance(case, str) and case in _ASSET_CASES:
                code = _case_code(value)
                if type(code) is int:
                    seen.add(case)
                    if (code == 0) != _ASSET_CASES[case]:
                        check.fail("check-staged 的 2 MiB 边界、超限拦截或豁免不符合规程", [frame])
                    else:
                        check.cover(key, [frame])
    for case in _ASSET_CASES.keys() - seen:
        check.need(case)


def proxy_isolation(ev, check):
    key = "proxy_preflight_check"
    for frame in ev.get(key):
        data = frame.data
        host, port = data.get("host"), data.get("port")
        check.fields(key, frame, "代理地址必须是有效的本机回环端点",
                     (host, lambda value: loopback_proxy_env(value, 1) is not None),
                     (port, lambda value: type(value) is int and 1 <= value <= 65535))

        closed = data.get("closed_probe")
        if closed is not None or ev.manifest.get("mode") != MODE_LIVE_CODEX:
            if closed is not None and not isinstance(closed, dict):
                check.fail("关闭端口的代理预检证据无效", [frame])
            check.fields(key, frame, "关闭端口时的 CLI 闭锁或 pool_probe 遥测不符合规程",
                         *((obj(closed).get(field), expected) for field, expected in CLOSED_PROXY_PROBE.items()),
                         (obj(closed).get("port"), lambda value: type(value) is int and 1 <= value <= 65535
                          and value != port))

        opened = data.get("open_probe")
        if opened is not None and not isinstance(opened, dict):
            check.fail("开放端口的代理预检证据无效", [frame])
        check.fields(key, frame, "开放端口时 CLI 探针或代理健康检查失败",
                     (obj(opened).get("exit_code"), 0), (obj(opened).get("health"), proxy_health_ok))
        expected_env = loopback_proxy_env(host, port)
        if expected_env is not None:
            check.fields(key, frame, "隔离 CODEX_HOME 的 .env 未锁定 8 个回环代理变量",
                         (data.get("proxy_env"), expected_env))


def host_pollution(ev, check):
    key = "host_zero_pollution"
    for row in ev.get(key, "host_pollution_check"):
        check.fields(key, row, "演练改动了宿主日志、配置或环境文件",
                     (pick(row.data, "clean", "unchanged", "zero_pollution"), True))
