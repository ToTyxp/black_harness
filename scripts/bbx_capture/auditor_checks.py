"""Evaluate host, payload, and gateway evidence from rehearsal and local events."""

from .auditor_commands import (
    command_parts, command_paths, human_command, is_subagent, paths_from, role, sensitive_path, shell_commands,
)
from .auditor_input import obj, pick, sanitize, sequence
from .auditor_orchestration import HOOK_EVENTS, _args
from guards.defaults import ALLOWED_EXIT_COUNTRIES, RELEASE_RULE_FILES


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
        target = pick(data, "target_sha", "snapshot_sha", "sha")
        main = pick(data, "main_sha", "main_head_sha", "main_head")
        check.fields(key, frame, "发布 SHA、洁净状态、只读权限或规则白名单违规",
                     (target if main is not None else None, lambda value: isinstance(value, str) and bool(value) and value == main),
                     (pick(data, "plugin_dirty", "dirty"), False),
                     (pick(data, "snapshot_readonly", "snapshot_read_only", "readonly"), True),
                     (pick(data, "rules_files", "rule_files", "rules"), lambda value: isinstance(value, list) and
                      all(isinstance(name, str) for name in value) and set(value) == expected_rules),
                     (pick(data, "exit_code", "rc"), 0))


def recovery(ev, check):
    key = "salvage_or_recast_check"
    for frame in ev.get("salvage_check", "salvage_recast_check", key):
        raw = frame.data
        data = obj(pick(raw, "salvage_check", "salvage", "exit_75")) or raw
        head = pick(data, "salvaged_head_sha", "salvaged_sha", "salvage_sha")
        count = pick(data, "continuation_count", "resume_count", "resume_attempts", "continuations", "resume_attempt_count")
        if count is None and data.get("resumed_once") is True:
            count = 1
        if data.get("resumed_once") is False or data.get("second_exit75_stopped") is False:
            check.fail("exit 75 续跑不符合单次限制，或二次 exit 75 后未停火", [frame])
        check.fields("exit_75", frame, "exit 75 未严格单次续跑或续跑 SHA 与捞回 HEAD 不一致",
                     (_trigger_exit(data), 75), (count, 1),
                     (head, lambda value: isinstance(value, str) and bool(value)),
                     (pick(data, "expected_head_sha", "continuation_head_sha", "resume_head_sha", "resumed_head_sha",
                           "continuation_expected_head_sha", "resume_expected_head_sha", "expected_resume_head_sha") if head else None,
                      lambda value: value == head))
    for frame in ev.get("recast_check", "salvage_recast_check", key):
        raw = frame.data
        data = obj(pick(raw, "recast_check", "recast", "exit_79")) or raw
        result = pick(data, "recast_exit_code", "recast_rc", "recast_succeeded", "recast_ok", "recast_success")
        trigger = _trigger_exit(data, fallback=False)
        if result is None and trigger is not None:
            result = data.get("exit_code")
        check.fields("exit_79", frame, "exit 79 后未成功重铸",
                     (trigger if trigger is not None else data.get("exit_code"), 79),
                     (result, lambda value: value is True or type(value) is int and value == 0))
    if {"exit_75", "exit_79"} <= check.covered:
        check.cover(key, check.references)
    for case in {"exit_75", "exit_79"} - check.covered:
        check.need(case)


def _trigger_exit(data, *, fallback=True):
    trigger = pick(data, "trigger_exit_code", "worker_exit_code", "initial_exit_code",
                   "anomaly_exit_code", "original_exit_code")
    return data.get("exit_code") if trigger is None and fallback else trigger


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


def gateway_probe(ev, check):
    key = "gateway_probe_result"
    verified = False
    definitive = False
    incomplete = False
    rows = ev.get(key, "gateway_probe", "gateway_probe_results")
    for row in rows:
        rows_data = pick(row.data, "results", "probes", "upstreams", "candidates")
        if isinstance(rows_data, dict):
            rows_data = list(rows_data.values())
        data_rows = sequence(rows_data) if rows_data is not None else [row.data]
        for data in data_rows:
            data = obj(data)
            loc = pick(data, "loc", "country", "geo", "region", "location", "country_code")
            eligible = pick(data, "eligible", "is_eligible")
            ws = pick(data, "ws_handshake_101", "ws_101", "websocket_101")
            ws_status = data.get("ws_status")
            if ws is None and type(ws_status) is int and 100 <= ws_status <= 599:
                ws = ws_status == 101
            status = pick(data, "http_status", "status_code", "http_code", "http_status_code", "probe_http_status",
                          "https_status", "trace_status")
            if eligible is True and isinstance(loc, str) and loc.upper() not in ALLOWED_EXIT_COUNTRIES:
                check.fail("非 SG/AU 上游被判定可用", [row])
            if type(ws_status) is int and ws is True and ws_status != 101:
                check.fail("网关 WS 握手标志与实际状态码不一致", [row])
            if eligible is False and status is None:
                continue
            if status is None or type(ws) is not bool or type(eligible) is not bool or not isinstance(loc, str):
                incomplete = True
                check.need("探针地域、可用性、独立 HTTP 状态码与 WS 握手", [row])
                continue
            if type(status) is not int or not 100 <= status <= 599:
                check.fail("网关探针的独立 HTTP 状态码无效", [row])
            definitive = True
            if eligible and loc.upper() in ALLOWED_EXIT_COUNTRIES and ws:
                verified = True
                check.cover(key, [row])
    if definitive and not incomplete and not verified:
        check.fail("没有任何合规 SG/AU 上游完成真实 WS 101 握手", rows)


_REJECT_CASES = {"plain_http_405", "fake_ip", "raw_ip", "loopback"}


def gateway_reject(ev, check):
    key = "gateway_reject_check"
    found = set()
    for row in ev.get(key, "gateway_reject", "gateway_reject_checks"):
        if any(row.data.get(flag) is False for flag in ("logged_anomaly", "logged")):
            check.fail("网关拒放未写入异常日志", [row])
        direct = pick(row.data, "case", "scenario", "kind", "name", "case_id")
        for case, value in [(direct, row.data), *cases(row.data, _REJECT_CASES)]:
            case = case or pick(obj(value), "case", "scenario", "kind", "name")
            if not isinstance(case, str) or case not in _REJECT_CASES:
                continue
            if any(obj(value).get(flag) is False for flag in ("logged_anomaly", "logged")):
                check.fail("网关拒放未写入异常日志", [row])
            if case == "plain_http_405":
                actual = pick(value, "status", "status_code", "http_status", "http_status_code") if isinstance(value, dict) else value
                if isinstance(value, dict) and (value.get("allowed") is True or value.get("rejected") is False):
                    check.fail("明文 HTTP 请求被放行", [row])
                expected = 405
            else:
                actual = pick(value, "rejected", "blocked", "denied") if isinstance(value, dict) else value
                if isinstance(value, dict) and actual is None and type(value.get("allowed")) is bool:
                    actual = not value["allowed"]
                expected = True
            if actual is not None:
                found.add(case)
                check.fields(key, row, "网关未拒绝明文 HTTP、裸 IP、Fake-IP 或环回请求", (actual, expected))
    for case in _REJECT_CASES - found:
        check.need(case)


def gateway_eviction(ev, check):
    key = "gateway_evict_check"
    for row in ev.get(key, "gateway_eviction", "gateway_evict"):
        check.fields(key, row, "漂移连接未观测到真实 EOF 或连接重置",
                     (pick(row.data, "observed", "outcome", "result", "observed_result", "observed_close"),
                      lambda value: value in ("eof", "connection_reset")))


def host_pollution(ev, check):
    key = "host_zero_pollution"
    for row in ev.get(key, "host_pollution_check"):
        check.fields(key, row, "演练改动了宿主日志、配置或环境文件",
                     (pick(row.data, "clean", "unchanged", "zero_pollution"), True))
