"""Frozen contract between BBX capture producers (rehearsal/live) and the auditor."""

from dataclasses import dataclass

BUNDLE_SCHEMA = "bbx.capture.bundle.v1"
REPORT_SCHEMA = "bbx.audit.report.v1"

PASS = "PASS"
FAIL = "FAIL"
INSUFFICIENT = "INSUFFICIENT_EVIDENCE"
VERDICTS = (PASS, FAIL, INSUFFICIENT)

MODE_REHEARSAL = "rehearsal_offline"
MODE_LIVE_CODEX = "live_codex"
MODE_SESSION_AUDIT = "session_audit"
ALL_MODES = (MODE_REHEARSAL, MODE_LIVE_CODEX, MODE_SESSION_AUDIT)

GROUPS = (
    ("G1_ORCHESTRATION", "1. 编排与角色红线"),
    ("G2_PROMPT_ISOLATION", "2. Prompt 上下文隔离"),
    ("G3_PROMOTE_ISOLATION", "3. Promote 晋级与发布隔离"),
    ("G4_DISPATCH_POOL_RPC", "4. 派工信封与池 RPC"),
    ("G5_SECURITY_LARGE_ASSETS", "5. 安全围栏与大资产门禁"),
    ("G6_GATEWAY_GEOFENCE", "6. SG/AU 网络网关围栏"),
    ("G7_PAYLOAD_PERFORMANCE", "7. 载荷与性能画像"),
)


@dataclass(frozen=True)
class RuleSpec:
    id: str
    group: str
    title: str
    required_evidence: tuple[str, ...]
    modes: tuple[str, ...] = ALL_MODES


RULE_SPECS: tuple[RuleSpec, ...] = (
    RuleSpec("G1.1_MAIN_STAY_READONLY", "G1_ORCHESTRATION", "宿主主目录稳留 main", ("main_checkout_check",)),
    RuleSpec("G1.2_NO_SELF_SUBAGENT_CODING", "G1_ORCHESTRATION", "严禁调用 invoke_subagent(self) 编码", ("transcript_or_hook",)),
    RuleSpec("G1.3_SQUAD_LEAD_NO_SOURCE_EDIT_OR_PLUGIN_READ", "G1_ORCHESTRATION", "队长禁改业务源码且禁读已安装插件源码", ("squad_lead_activity",)),
    RuleSpec("G1.4_BATCH_BARRIER_BEFORE_LAND_OR_REBASE", "G1_ORCHESTRATION", "同批 run_id 全员暂存收齐前禁提前合流或 rebase", ("batch_lifecycle",)),
    RuleSpec("G1.5_NO_SUBAGENT_GIT_PUSH", "G1_ORCHESTRATION", "子代理严禁 git push 与直推 main", ("pre_tool_use_or_transcript",)),
    RuleSpec("G2.1_CODEX_HOME_CLEAN_CATALOG_AND_NO_SKILLS_MEMORIES", "G2_PROMPT_ISOLATION", "隔离 CODEX_HOME 剥离 skills/plugins/apps 且无残留目录", ("codex_home_snapshot",)),
    RuleSpec("G2.2_ROLE_DEVELOPER_INSTRUCTIONS_MATCH", "G2_PROMPT_ISOLATION", "Worker 与只读审查 developerInstructions 严格匹配角色提示词", ("rpc_thread_start", "expected_prompts")),
    RuleSpec("G2.3_READONLY_PROJECT_DOC_ZERO_AND_NO_MULTI_AGENT", "G2_PROMPT_ISOLATION", "只读审查必带 project_doc_max_bytes=0 与 multi_agent=false", ("rpc_readonly_thread",)),
    RuleSpec("G2.4_BLIND_REVIEW_SCRATCH_ISOLATION", "G2_PROMPT_ISOLATION", "盲审输入输出隔离于 scratch 且互不交叉且目录零变更", ("blind_review_check",)),
    RuleSpec("G3.1_VERIFIED_SHA_TESTS_PASSED", "G3_PROMOTE_ISOLATION", "待合并 SHA 已关联测试退出码 0 实测通过", ("verify_sha",)),
    RuleSpec("G3.2_VERIFIED_SHA_APPROVED_AND_FAST_FORWARD_MERGE", "G3_PROMOTE_ISOLATION", "待合并 SHA 经人类确认并由主控快进 child-merge", ("human_approval", "child_merge")),
    RuleSpec("G3.3_RELEASE_SNAPSHOT_MAIN_CLEAN_READONLY_AND_RULES_WHITELIST", "G3_PROMOTE_ISOLATION", "发布快照源自清洁 main、chmod a-w 只读且规则白名单精确匹配", ("publish_release",)),
    RuleSpec("G4.1_COLD_POOL_INITIALIZE_AND_CONCURRENT_RPC_ATTRIBUTION", "G4_DISPATCH_POOL_RPC", "冷池首帧捕获 initialize 且并发轮次按 RPC id/threadId/turnId 归属", ("rpc_initialize", "rpc_turns")),
    RuleSpec("G4.2_PRE_CLEANUP_DISPATCH_RECEIPT_ARCHIVED", "G4_DISPATCH_POOL_RPC", "stage-agile cleanup 前已归档合法 dispatch/receipt/scope 工件", ("artifact_snapshot",)),
    RuleSpec("G4.3_APPROVAL_POLICY_SEPARATE_FROM_SCOPE", "G4_DISPATCH_POOL_RPC", "池审批按现行 ApprovalPolicy 独立裁决（不混同 scope.allowed）", ("rpc_approvals",)),
    RuleSpec("G4.4_EXIT_75_79_SALVAGE_AND_RECAST_COMPLIANCE", "G4_DISPATCH_POOL_RPC", "exit 75 捞回单次续跑与 exit 79 压缩升级/重铸符合自治规程", ("salvage_or_recast_check",)),
    RuleSpec("G5.1_PRETOOLUSE_GUARD_SENSITIVE_AND_HUMAN_COMMANDS", "G5_SECURITY_LARGE_ASSETS", "PreToolUse 拦截敏感路径及子代理人类专属命令并放行合法操作", ("pre_tool_use",)),
    RuleSpec("G5.2_CHECK_STAGED_2MIB_BOUNDARY_AND_EXEMPTION", "G5_SECURITY_LARGE_ASSETS", "check-staged 精准校验 2 MiB 边界、超限 1 字节拦截与显式豁免", ("check_staged_case",)),
    RuleSpec("G5.3_TRIAGE_OUTBOUND_ZERO_LEAKAGE_AND_CAPTURE_REDACTION", "G5_SECURITY_LARGE_ASSETS", "triage 出站零原文/路径泄漏且抓包与报告对敏感凭据完整脱敏", ("triage_outbound_check", "capture_redaction")),
    RuleSpec("G6.1_SG_AU_PROBE_AND_WS_101_HANDSHAKE", "G6_GATEWAY_GEOFENCE", "SG/AU 地域探针合规且分离记录 HTTP 码与真实 WS 101 握手", ("gateway_probe_result",)),
    RuleSpec("G6.2_REJECT_PLAIN_HTTP_405_RAW_AND_FAKE_IP", "G6_GATEWAY_GEOFENCE", "硬拒明文 HTTP 405、裸 IP 与 Fake-IP 并写入异常日志", ("gateway_reject_check",)),
    RuleSpec("G6.3_GEO_DRIFT_EVICTION_REAL_EOF_OR_RESET", "G6_GATEWAY_GEOFENCE", "SG->US 地域漂移驱逐仅接受真实 EOF/连接重置（超时判 FAIL）", ("gateway_evict_check",)),
    RuleSpec("G7.1_TELEMETRY_AND_LATENCY_PROFILE_PRESENT", "G7_PAYLOAD_PERFORMANCE", "采集完整时间线与耗时/Token/压缩性能画像", ("timeline_metrics",)),
    RuleSpec("G7.2_HOST_ZERO_POLLUTION", "G7_PAYLOAD_PERFORMANCE", "演练全程不污染真实日志目录与宿主 ~/.codex/.env", ("host_zero_pollution",), modes=(MODE_REHEARSAL, MODE_LIVE_CODEX)),
)

RULES_BY_ID = {spec.id: spec for spec in RULE_SPECS}
