"""Run every applicable rule from the frozen audit contract."""

from . import auditor_artifacts as artifacts
from . import auditor_checks as checks
from . import auditor_orchestration as orchestration
from . import auditor_rpc as rpc
from .audit_contract import RULE_SPECS, SKIPPED
from .auditor_metrics import timeline
from .auditor_rule_result import Result
from .auditor_triage import triage

_EVALUATORS = {
    "G1.1_MAIN_STAY_READONLY": orchestration.main_checkout,
    "G1.2_NO_SELF_SUBAGENT_CODING": orchestration.self_subagent,
    "G1.3_SQUAD_LEAD_NO_SOURCE_EDIT_OR_PLUGIN_READ": orchestration.squad_lead,
    "G1.4_BATCH_BARRIER_BEFORE_LAND_OR_REBASE": orchestration.batch_barrier,
    "G1.5_NO_SUBAGENT_GIT_PUSH": orchestration.subagent_push,
    "G2.1_CODEX_HOME_CLEAN_CATALOG_AND_NO_SKILLS_MEMORIES": checks.codex_home,
    "G2.2_ROLE_DEVELOPER_INSTRUCTIONS_MATCH": rpc.developer_prompt,
    "G2.3_READONLY_PROJECT_DOC_ZERO_AND_NO_MULTI_AGENT": rpc.readonly_thread,
    "G2.4_BLIND_REVIEW_SCRATCH_ISOLATION": checks.blind_review,
    "G3.1_VERIFIED_SHA_TESTS_PASSED": orchestration.verify_sha,
    "G3.2_VERIFIED_SHA_APPROVED_AND_FAST_FORWARD_MERGE": orchestration.approve_merge,
    "G3.3_RELEASE_SNAPSHOT_MAIN_CLEAN_READONLY_AND_RULES_WHITELIST": checks.release,
    "G4.1_COLD_POOL_INITIALIZE_AND_CONCURRENT_RPC_ATTRIBUTION": rpc.routing,
    "G4.2_V9_RUN_LEDGER_VERIFIED": artifacts.archived,
    "G4.3_APPROVAL_POLICY_SEPARATE_FROM_SCOPE": rpc.approvals,
    "G4.4_EXIT_75_79_SALVAGE_AND_RECAST_COMPLIANCE": checks.recovery,
    "G5.1_PRETOOLUSE_GUARD_SENSITIVE_AND_HUMAN_COMMANDS": checks.guards,
    "G5.2_CHECK_STAGED_2MIB_BOUNDARY_AND_EXEMPTION": checks.staged_size,
    "G5.3_TRIAGE_OUTBOUND_ZERO_LEAKAGE_AND_CAPTURE_REDACTION": triage,
    "G6.1_SG_AU_PROBE_AND_WS_101_HANDSHAKE": checks.gateway_probe,
    "G6.2_REJECT_PLAIN_HTTP_405_RAW_AND_FAKE_IP": checks.gateway_reject,
    "G6.3_GEO_DRIFT_EVICTION_REAL_EOF_OR_RESET": checks.gateway_eviction,
    "G7.1_TELEMETRY_AND_LATENCY_PROFILE_PRESENT": timeline,
    "G7.2_HOST_ZERO_POLLUTION": checks.host_pollution,
}


def evaluate(evidence, mode):
    rules = []
    for spec in RULE_SPECS:
        result = Result()
        if mode in spec.modes:
            _EVALUATORS[spec.id](evidence, result)
            rules.append(result.verdict(spec))
        else:
            rules.append({**result.verdict(spec), "status": SKIPPED, "reason": "当前审计模式不适用"})
    return rules
