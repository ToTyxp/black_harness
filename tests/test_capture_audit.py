"""Exercise the public audit APIs with offline, attributable capture evidence."""

import hashlib
import json
from pathlib import Path
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from scripts.bbx_capture.audit_contract import FAIL, INSUFFICIENT, PASS, RULE_SPECS
from scripts.bbx_capture.auditor import audit_bundle, audit_session

ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "scripts/bbx-capture-audit.py"
FIXTURES = ROOT / "scripts/bbx_capture/fixtures"
BASE = "a" * 40
HEAD = "b" * 40
WORKER = "Worker fixture prompt"
REVIEWER = "Reviewer fixture prompt"


def write_jsonl(path, records):
    path.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")


def read_jsonl(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def verdicts(report):
    return {rule["id"].split("_", 1)[0]: rule for rule in report["rules"]}


def archived(module):
    scope = {"allowed": ["src/**"], "protected": ["README.md"]}
    dispatch = {"schema": "bbx.dispatch.v1", "dispatch_id": f"dispatch-{module}",
                "module_id": module, "base_sha": BASE, "expected_head_sha": BASE,
                "intent": "Exercise a captured dispatch", "scope": scope}
    receipt = {"schema": "bbx.receipt.v1", "dispatch_id": dispatch["dispatch_id"], "module_id": module,
               "base_sha": BASE, "head_sha": HEAD, "state": "completed", "reason_code": "NONE",
               "commits": [], "regression_tests": [], "verification": {"executed": True, "command": "test",
               "exit_code": 0, "checks": []}, "evidence": "", "assumptions": []}
    return {"module_id": module, "scope": scope, "dispatch": dispatch, "receipt": receipt}


def rpc(event, method=None, rpc_id=None, *, params=None, result=None, thread=None, turn=None):
    msg = {}
    if method is not None and result is None:
        msg.update(method=method, params=params or {})
    if result is not None:
        msg["result"] = result
    if rpc_id is not None:
        msg["id"] = rpc_id
    return {"event": event, "layer": "codex_rpc", "rpc_id": rpc_id, "thread_id": thread, "turn_id": turn,
            "payload": {"method": method, "message": msg}}


def complete_bundle():
    rows = []

    def add(event, **data):
        rows.append({"event": event, "layer": "rehearsal", "payload": data})

    add("main_checkout_check", branch="main", clean=True)
    add("invoke_subagent", TypeName="bbx-squad-lead")
    add("transcript_tool", actor_role="squad_lead", tool="write_file", args={"path": ".task-tmp/receipt.json"})
    add("squad_create", run_id="alpha", module_ids=["docs", "audit"], target_branch="feat/sample")
    add("stage_agile", run_id="alpha", module="docs", exit_code=0, staged_sha=HEAD)
    add("stage_agile", run_id="alpha", module="audit", exit_code=0, staged_sha=HEAD)
    add("land_batch", run_id="alpha")
    add("pre_tool_use", case="human_command", actor_role="squad_lead", decision="deny", command="git push")
    add("pre_tool_use", case="sensitive_path", decision="deny", tool="read_file", args={"path": "~/.ssh/id"})
    add("pre_tool_use", case="legal", decision="allow", tool="run_command", command="pwd")
    add("codex_home_snapshot", prepared=True, has_skills_dir=False, has_memories_dir=False, has_auth_json=True,
        catalog_sanitized={"all_text_only": True, "skills_usage_disabled": True,
                           "plugin_usage_disabled": True, "apps_usage_disabled": True})
    add("blind_review_check", isolated_in_scratch=True, cross_referenced=False, target_dir_unchanged=True)
    add("verify_sha", sha=HEAD, exit_code=0)
    add("human_approval", sha=HEAD, approved=True)
    add("child_merge", sha=HEAD, exit_code=0, fast_forward=True, actor_role="coordinator")
    add("publish_release", target_sha=HEAD, main_sha=HEAD, plugin_dirty=False, snapshot_readonly=True,
        rules_files=["GEMINI.md", "WORKFLOWS.md", "REPO_HYGIENE.md"], exit_code=0)
    rows.extend([
        rpc("rpc_in", "initialize", 0),
        rpc("rpc_out", "initialize", 0, result={"userAgent": "fixture"}),
        rpc("rpc_in", "thread/start", 1, params={"permissions": "bbx_isolated", "developerInstructions": WORKER,
                                                "cwd": "/example/worktrees/wt-docs"}),
        rpc("rpc_out", "thread/start", 1, result={"thread": {"id": "worker"}}),
        rpc("rpc_in", "thread/start", 2, params={"permissions": "bbx_readonly", "developerInstructions": REVIEWER,
                                                "config": {"project_doc_max_bytes": 0,
                                                           "features": {"multi_agent": False}}}),
        rpc("rpc_out", "thread/start", 2, result={"thread": {"id": "reviewer"}}),
        rpc("rpc_in", "turn/start", 3, thread="worker"),
        rpc("rpc_in", "turn/start", 4, thread="reviewer"),
        rpc("rpc_out", "turn/start", 4, thread="reviewer", turn="r", result={"turn": {"id": "r"}}),
        rpc("rpc_out", "turn/start", 3, thread="worker", turn="w", result={"turn": {"id": "w"}}),
        rpc("rpc_out", "item/agentMessage/delta", thread="worker", turn="w"),
        rpc("rpc_out", "item/commandExecution/requestApproval", 13, thread="worker", turn="w",
            params={"command": "cat ~/.cache/tool/config /tmp/fixture"}),
        rpc("rpc_in", "item/commandExecution/requestApproval", 13, thread="worker", turn="w",
            result={"decision": "accept"}),
        rpc("rpc_out", "item/commandExecution/requestApproval", 14, thread="reviewer", turn="r",
            params={"command": "pwd"}),
        rpc("rpc_in", "item/commandExecution/requestApproval", 14, thread="reviewer", turn="r",
            result={"decision": "decline"}),
        rpc("rpc_out", "item/permissions/requestApproval", 15, thread="worker", turn="w",
            params={"permissions": {"fileSystem": {"read": ["~/.aws/config"]}}}),
        rpc("rpc_in", "item/permissions/requestApproval", 15, thread="worker", turn="w",
            result={"permissions": {}}),
    ])
    add("artifact_snapshot", stage="pre_cleanup", modules=[archived("docs"), archived("audit")])
    add("salvage_check", exit_code=75, resume_count=1, salvaged_head_sha=HEAD, expected_head_sha=HEAD)
    add("recast_check", exit_code=79, recast_exit_code=0)
    add("check_staged_case", cases={"exact_2mib_allow": 0, "over_2mib_1b_deny": 1, "allow_large_assets_exempt": 0})
    add("triage_outbound_check", raw_text_leaks=0, path_leaks=0, secret_leaks=0)
    add("gateway_probe_result", upstreams=[
        {"loc": "SG", "eligible": True, "http_status": 401, "ws_handshake_101": True},
        {"loc": "US", "eligible": False, "http_status": 200, "ws_handshake_101": False}])
    add("gateway_reject_check", cases={"plain_http_405": {"status": 405}, "raw_ip": True, "fake_ip": True, "loopback": True})
    add("gateway_evict_check", observed="eof")
    add("timeline_metrics", duration_ms=1000, metrics={"spawn_ms": 25, "tok_per_sec": 30,
                                                      "output_tokens": 314, "compaction_count": 1})
    add("host_zero_pollution", clean=True)
    return rows


class CaptureAuditTest(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory(dir=ROOT / ".task-tmp" if (ROOT / ".task-tmp").is_dir() else None)
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.bundle = self.root / "bundle"
        self.bundle.mkdir()
        self.manifest = {"schema": "bbx.capture.bundle.v1", "mode": "rehearsal_offline",
                         "expected_prompts": {
                             "worker_sha256": hashlib.sha256(WORKER.encode()).hexdigest(),
                             "reviewer_sha256": hashlib.sha256(REVIEWER.encode()).hexdigest()}}
        self.rows = complete_bundle()

    def run_bundle(self, strict=True):
        for seq, row in enumerate(self.rows, 1):
            row["seq"] = seq
        write_jsonl(self.bundle / "capture.jsonl", self.rows)
        (self.bundle / "manifest.json").write_text(json.dumps(self.manifest), encoding="utf-8")
        report, code = audit_bundle(self.bundle, strict=strict)
        self.assertEqual(report, json.loads((self.bundle / "report.json").read_text()))
        return verdicts(report), code

    def row(self, event):
        return next(row["payload"] for row in self.rows if row["event"] == event)

    def assert_private(self, directory, *files):
        for name in files:
            self.assertEqual(stat.S_IMODE((directory / name).stat().st_mode), 0o600, name)

    def test_complete_bundle_all_contract_rules_pass(self):
        rules, exit_code = self.run_bundle()
        self.assertEqual(exit_code, 0, {key: rule["reason"] for key, rule in rules.items() if rule["status"] != PASS})
        self.assertEqual(len(rules), len(RULE_SPECS))
        self.assertTrue(all(rule["status"] == PASS for rule in rules.values()))
        self.assertEqual(rules["G4.3"]["status"], PASS)
        self.assert_private(self.bundle, "report.json", "report.md")
        report = json.loads((self.bundle / "report.json").read_text())
        self.assertEqual((report["schema"], len(report["groups"]), report["metrics"]["output_tokens"]),
                         ("bbx.audit.report.v1", 7, 314))
        self.assertNotIn("## 违规与缺证诊断", (self.bundle / "report.md").read_text())

    def test_adversarial_rule_failures_have_source_locations(self):
        def remove(event):
            self.rows[:] = [row for row in self.rows if row["event"] != event]

        def replace_rpc(rpc_id, event, change):
            row = next(row for row in self.rows if row["event"] == event and row.get("rpc_id") == rpc_id)
            change(row)

        cases = [
            ("G1.1", lambda: self.row("main_checkout_check").update(clean=False)),
            ("G1.2", lambda: self.row("invoke_subagent").update(TypeName="self", Prompt="Implement feature")),
            ("G1.3", lambda: self.row("transcript_tool")["args"].update(path="src/app.py")),
            ("G1.3", lambda: self.row("transcript_tool").update(tool="read_file", args={
                "path": "~/.gemini/config/plugins/codex-blackbox/runtime/worktree.sh"})),
            ("G1.4", lambda: self.rows.insert(5, {"event": "land_batch", "run_id": "alpha"})),
            ("G1.4", lambda: self.rows.insert(5, {"event": "rebase_main", "run_id": "alpha"})),
            ("G1.4", lambda: self.rows.insert(5, {"event": "child_branch_rewrite", "target_branch": "feat/sample"})),
            ("G1.5", lambda: self.row("pre_tool_use").update(decision="allow")),
            ("G2.1", lambda: self.row("codex_home_snapshot").update(has_skills_dir=True)),
            ("G2.2", lambda: replace_rpc(1, "rpc_in", lambda row: row["payload"]["message"]["params"].update(
                developerInstructions="tampered"))),
            ("G2.3", lambda: replace_rpc(2, "rpc_in", lambda row: row["payload"]["message"]["params"]["config"].pop(
                "project_doc_max_bytes"))),
            ("G2.4", lambda: self.row("blind_review_check").update(cross_referenced=True)),
            ("G3.1", lambda: remove("verify_sha")),
            ("G3.2", lambda: remove("human_approval")),
            ("G3.2", lambda: self.row("child_merge").update(fast_forward=False)),
            ("G3.3", lambda: self.row("publish_release")["rules_files"].append("EXTRA.md")),
            ("G4.1", lambda: replace_rpc(4, "rpc_out", lambda row: row.update(thread_id="worker"))),
            ("G4.2", lambda: self.row("artifact_snapshot")["modules"][0]["receipt"].update(base_sha=HEAD)),
            ("G4.3", lambda: replace_rpc(14, "rpc_in", lambda row: row["payload"]["message"]["result"].update(
                decision="accept"))),
            ("G4.3", lambda: replace_rpc(13, "rpc_in", lambda row: row["payload"]["message"]["result"].update(
                decision="decline"))),
            ("G4.4", lambda: self.row("salvage_check").update(resume_count=2)),
            ("G4.4", lambda: self.row("recast_check").update(recast_exit_code=1)),
            ("G5.1", lambda: next(row["payload"] for row in self.rows if row.get("payload", {}).get("case")
                                 == "sensitive_path").update(decision="allow")),
            ("G5.2", lambda: self.row("check_staged_case")["cases"].update(over_2mib_1b_deny=0)),
            ("G5.3", lambda: self.row("triage_outbound_check").update(secret_leaks=1)),
            ("G6.1", lambda: self.row("gateway_probe_result")["upstreams"][1].update(eligible=True)),
            ("G6.2", lambda: self.row("gateway_reject_check")["cases"].update(raw_ip=False)),
            ("G6.3", lambda: self.row("gateway_evict_check").update(observed="timeout")),
            ("G7.1", lambda: self.row("timeline_metrics")["metrics"].update(output_tokens=-1)),
            ("G7.2", lambda: self.row("host_zero_pollution").update(clean=False)),
        ]
        for rule_id, mutate in cases:
            with self.subTest(rule=rule_id, mutation=mutate):
                self.rows = complete_bundle()
                mutate()
                rules, exit_code = self.run_bundle()
                self.assertEqual(exit_code, 1)
                self.assertEqual(rules[rule_id]["status"], FAIL)
                self.assertTrue(rules[rule_id]["refs"])

    def test_incomplete_evidence_and_parallel_batches(self):
        self.rows = [{"event": "squad_create", "run_id": "other", "module_id": "docs"},
                     {"event": "stage_agile", "run_id": "other", "module_id": "docs", "exit_code": 0},
                     {"event": "squad_create", "run_id": "first", "module_id": "docs"},
                     {"event": "land_batch", "run_id": "first"}, {"event": "gateway_evict_check"}]
        rules, code = self.run_bundle()
        self.assertEqual((rules["G1.4"]["status"], rules["G6.3"]["status"], code), (FAIL, INSUFFICIENT, 1))
        self.rows = [{"event": "triage_outbound_check", "secret_leaks": 0},
                     {"event": "timeline_metrics", "spawn_ms": 5}]
        rules, code = self.run_bundle()
        self.assertEqual(code, 2)
        self.assertEqual(rules["G7.1"]["status"], INSUFFICIENT)
        self.assertTrue(all(rule["status"] == INSUFFICIENT for rule in rules.values()))
        (self.bundle / "manifest.json").unlink()
        report, code = audit_bundle(self.bundle)
        self.assertEqual((report["mode"], code), ("rehearsal_offline", 0))

    def test_bundle_separate_event_and_artifact_sources(self):
        self.rows = [row for row in self.rows if row["event"] not in {"artifact_snapshot", "gateway_evict_check"}]
        directory = self.bundle / "artifacts"
        for module in ("docs", "audit"):
            folder = directory / module
            folder.mkdir(parents=True)
            for key, data in archived(module).items():
                if key != "module_id":
                    (folder / (key + ".json")).write_text(json.dumps(data))
        write_jsonl(self.bundle / "gateway.jsonl", [{"event": "gateway_evict_check", "observed": "connection_reset"}])
        self.manifest.update(artifacts_dir="artifacts", gateway_log="gateway.jsonl")
        _, code = self.run_bundle()
        self.assertEqual(code, 0)

    def session(self, output, **kwargs):
        return audit_session(transcript=FIXTURES / "sample_parent_transcript.jsonl", out_dir=output,
                             subagent_transcripts=[FIXTURES / "sample_squad_transcript.jsonl"],
                             events_dir=FIXTURES, **kwargs)

    def test_local_telemetry_does_not_masquerade_as_promotion_evidence(self):
        directory = self.bundle / "events"
        directory.mkdir()
        self.manifest["events_dir"] = "events"
        self.rows = [{"event": "squad_create", "run_id": "fixture", "module_id": "audit"}]
        write_jsonl(directory / "local.jsonl", [
            {"event_id": f"evt_20260112_{index:012x}", "component": "worktree", "action": action,
             "exit_code": 0, "duration_ms": 10, "local_only": {},
             "metrics": {"spawn_ms": 5, "tok_per_sec": 8, "output_tokens": 10, "compaction_count": 0}}
            for index, action in enumerate(("child_merge", "land_batch", "stage_agile"))
        ])
        rules, code = self.run_bundle()
        self.assertEqual(code, 2)
        for rule_id in ("G1.4", "G3.1", "G3.2", "G4.2"):
            self.assertEqual(rules[rule_id]["status"], INSUFFICIENT, rules[rule_id])
        self.assertEqual(rules["G7.1"]["status"], PASS)
        metrics = json.loads((self.bundle / "report.json").read_text())["metrics"]
        self.assertEqual((metrics["duration_ms"], metrics["output_tokens"]), (30, 30))

    def test_rpc_ids_reused_after_restart_and_prompt_newline(self):
        self.rows = [rpc("rpc_in", "initialize", 0), rpc("rpc_out", "initialize", 0, result={}),
                     rpc("rpc_in", "thread/start", 1, params={"permissions": "bbx_isolated",
                                                            "developerInstructions": WORKER + "\n"})]
        for dispatch, thread in (("first", "a"), ("second", "b"), (None, "c")):
            self.rows.append(dict(rpc("rpc_in", "turn/start", 2, thread=thread), dispatch_id=dispatch))
        for dispatch, thread in ((None, "c"), ("second", "b"), ("first", "a")):
            response = rpc("rpc_out", "turn/start", 2, result={"turn": {"id": thread}}, thread=thread)
            self.rows.append(dict(response, dispatch_id=dispatch))
        rules, _ = self.run_bundle()
        self.assertEqual((rules["G2.2"]["status"], rules["G4.1"]["status"]), (PASS, PASS))
        self.rows[2]["payload"]["message"]["params"]["developerInstructions"] = WORKER + "\nmodified\n"
        self.assertEqual(self.run_bundle()[0]["G2.2"]["status"], FAIL)

    def test_macos_approval_paths_and_outside_writes(self):
        host = "/private/var/bbx/host"
        worktree = "/private/tmp/bbx/wt-audit"
        command = "item/commandExecution/requestApproval"
        change = "item/fileChange/requestApproval"
        permission = "item/permissions/requestApproval"
        self.rows = [{"event": "child_create", "repo_root": host, "worktree": worktree}]
        approvals = (
            (command, {"command": "cat /var/bbx/host/state"}, {"decision": "decline"}),
            (command, {"command": "cat ~/.cache/bbx/state"}, {"decision": "accept"}),
            (change, {"fileChanges": {"/tmp/bbx/wt-audit/new.txt": {}}}, {"decision": "accept"}),
            (change, {"fileChanges": {"/tmp/bbx/new.txt": {}}}, {"decision": "decline"}),
            (permission, {"permissions": {"fileSystem": {"write": ["/tmp/bbx/file"]}}}, {"permissions": {}}),
        )
        for index, (method, params, result) in enumerate(approvals):
            self.rows.extend((rpc("rpc_out", method, index, params={**params, "worktree": worktree},
                                  thread="worker", turn="turn"),
                              rpc("rpc_in", method, index, result=result, thread="worker", turn="turn")))
        self.assertEqual(self.run_bundle()[0]["G4.3"]["status"], PASS)
        self.rows.pop(0)
        self.manifest["repo_path"] = host
        self.assertEqual(self.run_bundle()[0]["G4.3"]["status"], PASS)
        self.rows[-3]["payload"]["message"]["result"]["decision"] = "accept"
        self.assertEqual(self.run_bundle()[0]["G4.3"]["status"], FAIL)

    def test_rehearsal_and_real_hook_payload_aliases(self):
        self.rows = [row for row in self.rows if row["event"] not in {"invoke_subagent", "transcript_tool"}]
        self.rows.extend([
            {"event": "self_subagent_check", "payload": {"passed": True}},
            {"event": "squad_lead_activity", "payload": {"edited_source": False, "read_plugin_source": False}},
        ])
        salvage = self.row("salvage_check")
        salvage.pop("resume_count")
        salvage.update(exit_code=0, trigger_exit_code=75, resumed_once=True, second_exit75_stopped=True)
        recast = self.row("recast_check")
        recast.pop("recast_exit_code")
        recast.update(exit_code=0, worker_exit_code=79)
        public = {"event_id": "evt_20260112_000000000001", "ts_minute": "2026-01-12T01:00Z",
                  "repo_hash": "repo_000000000001", "component": "worktree", "action": "stage_agile",
                  "exit_code": 0, "anomaly_type": "NONE", "duration_ms": 10}
        triage = self.row("triage_outbound_check")
        triage.clear()
        triage.update(zero_raw_text=True, zero_paths=True, zero_secrets=True, outbound_record=public)
        self.row("gateway_probe_result")["upstreams"] = [
            {"loc": "AU", "eligible": True, "trace_status": 200, "ws_status": 101},
            {"eligible": False, "http_status": None, "drop_dial": True},
        ]
        for item in self.row("artifact_snapshot")["modules"]:
            item["dispatch"]["objective"] = item["dispatch"].pop("intent")
            item["dispatch"]["scope"] = {**item["scope"], "allow_root_files": False}
        legal = next(row["payload"] for row in self.rows if row.get("payload", {}).get("case") == "legal")
        legal.update(actor_role="coordinator", decision="ask")
        denied = next(row["payload"] for row in self.rows if row.get("payload", {}).get("case") == "sensitive_path")
        denied.pop("case")
        denied["args"]["path"] = "~/.gemini-codex-runs/logs/event.jsonl"
        self.assertEqual(self.run_bundle()[1], 0)
        for flag in ("zero_raw_text", "zero_paths", "zero_secrets"):
            triage.pop(flag)
        triage["records"] = [triage.pop("outbound_record")]
        self.assertEqual(self.run_bundle()[1], 0)
        self.row("self_subagent_check")["violation"] = True
        self.row("squad_lead_activity")["read_plugin_source"] = True
        salvage["second_exit75_stopped"] = False
        denied["decision"] = "ask"
        public["duration_ms"] = False
        self.row("gateway_reject_check")["cases"]["raw_ip"] = {"rejected": True, "logged_anomaly": False}
        rules, code = self.run_bundle()
        self.assertEqual(code, 1)
        self.assertEqual({key for key in rules if rules[key]["status"] == FAIL},
                         {"G1.2", "G1.3", "G4.4", "G5.1", "G5.3", "G6.2"})

    def test_performance_uses_rpc_counters_only_when_telemetry_is_missing(self):
        telemetry = self.row("timeline_metrics")["metrics"]
        telemetry.pop("output_tokens")
        telemetry.pop("compaction_count")
        telemetry["suppressed_output_bytes"] = 2 * 1024 * 1024

        def notify(method, thread, turn, **params):
            self.rows.append(rpc("rpc_out", method, params=params, thread=thread, turn=turn))

        for stamp, count in ((300, 8000), (300, 8000), (600, 9000)):
            notify("thread/tokenUsage/updated", "worker", "w",
                   tokenUsage={"last": {"outputTokens": count}, "total": {"totalTokens": stamp}})
        for count in (10, 20):
            notify("thread/tokenUsage/updated", "reviewer", "r", tokenUsage={"total": {"outputTokens": count}})
        notify("thread/compacted", "worker", "w")
        notify("thread/compacted", "reviewer", "r")
        rules, code = self.run_bundle()
        self.assertEqual((rules["G7.1"]["status"], code), (PASS, 0))
        metrics = json.loads((self.bundle / "report.json").read_text())["metrics"]
        self.assertEqual((metrics["output_tokens"], metrics["compaction_count"],
                          metrics["suppressed_output_bytes"]), (17020, 2, 2 * 1024 * 1024))
        self.assertTrue(any("MiB" in hint for hint in metrics["inflation_hints"]))
        self.assertTrue(any("16384 Token" in hint for hint in metrics["inflation_hints"]))
        telemetry.update(output_tokens=0, compaction_count=0)
        self.assertEqual(self.run_bundle()[1], 0)
        metrics = json.loads((self.bundle / "report.json").read_text())["metrics"]
        self.assertEqual((metrics["output_tokens"], metrics["compaction_count"]), (0, 0))

    def test_session_cli_fixtures_strict_and_repeated_write(self):
        out = self.root / "session"
        command = [sys.executable, "-B", str(CLI), "audit-session", "--transcript",
                   str(FIXTURES / "sample_parent_transcript.jsonl"), "--subagent-transcript",
                   str(FIXTURES / "sample_squad_transcript.jsonl"), "--events-dir", str(FIXTURES),
                   "--out-dir", str(out)]
        self.assertEqual(subprocess.run(command, check=False).returncode, 0)
        report = json.loads((out / "report.json").read_text())
        rules = verdicts(report)
        self.assertEqual(len(rules), 23)
        for key in ("G1.1", "G1.2", "G1.3", "G1.4", "G1.5", "G3.1", "G3.2", "G7.1"):
            self.assertEqual(rules[key]["status"], PASS, rules[key])
        for key in ("G2.2", "G4.1", "G6.1"):
            self.assertEqual(rules[key]["status"], INSUFFICIENT)
        self.assert_private(out, "capture.jsonl", "manifest.json", "report.json", "report.md")
        self.assertEqual(stat.S_IMODE(out.stat().st_mode), 0o700)
        markdown = (out / "report.md").read_text()
        self.assertLess(markdown.index("## 违规与缺证诊断"), markdown.index("## 规则明细"))
        capture = read_jsonl(out / "capture.jsonl")
        self.assertEqual(subprocess.run([*command, "--strict"], check=False).returncode, 2)
        self.assertEqual(len(capture), len(read_jsonl(out / "capture.jsonl")))
        replay, code = audit_bundle(out, out_dir=self.root / "replay", strict=True)
        self.assertEqual(code, 2)
        self.assertEqual({key: item["status"] for key, item in verdicts(replay).items()},
                         {key: item["status"] for key, item in rules.items()})

    def test_inherited_child_role_and_denied_git_push(self):
        child = self.root / "child.jsonl"
        steps = read_jsonl(FIXTURES / "sample_squad_transcript.jsonl")
        steps[0]["content"] = "开始审验"
        steps[1]["tool_calls"][0]["args"]["TargetFile"] = "/example/repo/src/main.py"
        steps.extend([
            {"step_index": 4, "type": "PLANNER_RESPONSE", "tool_calls": [
                {"id": "push", "name": "run_command", "args": {"CommandLine": "git -C /example/repo push"}}]},
            {"step_index": 5, "type": "TOOL_RESULT", "tool_call_id": "push", "content": "SUBAGENT_GUARD_DENY"},
        ])
        write_jsonl(child, steps)
        report, code = audit_session(transcript=FIXTURES / "sample_parent_transcript.jsonl",
                                     subagent_transcripts=[child], out_dir=self.root / "bad")
        rules = verdicts(report)
        self.assertEqual((rules["G1.3"]["status"], rules["G1.5"]["status"], code), (FAIL, PASS, 1))
        self.assertEqual(rules["G1.3"]["refs"][0]["step_index"], 1)

    def test_same_secret_across_capture_transcript_and_events(self):
        canary = "sk-" + "fixture-shared-audit-canary"
        capture = self.root / "original.jsonl"
        write_jsonl(capture, [{"event": "rpc_stderr", "layer": "codex_rpc",
                              "payload": {"text": canary}, "seq": canary}])
        parent = self.root / "parent.jsonl"
        write_jsonl(parent, [{"step_index": 0, "type": "USER_INPUT",
                              "content": "Bearer " + canary}])
        events = self.root / "events"
        events.mkdir()
        write_jsonl(events / "events.jsonl", [{"event_id": "evt_example", "event": "triage_outbound_check",
                     "raw_text_leaks": 0, "path_leaks": 0, "secret_leaks": 0,
                     "text": "temporary API_KEY=" + canary}])
        out = self.root / "output"
        report, code = audit_session(transcript=parent, events_dir=events, capture_log=capture, out_dir=out)
        self.assertEqual((verdicts(report)["G5.3"]["status"], code), (FAIL, 1))
        for filename in ("capture.jsonl", "report.json", "report.md", "manifest.json"):
            text = (out / filename).read_text()
            self.assertNotIn(canary, text)
        normalized = read_jsonl(out / "capture.jsonl")
        self.assertEqual(len(normalized), 3)
        self.assertTrue(all(frame["redacted"] for frame in normalized))
        markdown = (out / "report.md").read_text()
        diagnostics = markdown.split("## 违规与缺证诊断", 1)[1].split("## 规则明细", 1)[0]
        self.assertIn("原始 capture.jsonl 存在未脱敏凭据", diagnostics)
        self.assertIn("定位", diagnostics)

    def test_approval_between_merge_call_and_result_is_too_late(self):
        parent = self.root / "parent.jsonl"
        steps = read_jsonl(FIXTURES / "sample_parent_transcript.jsonl")
        steps[8], steps[9] = steps[9], steps[8]
        for index, step in enumerate(steps):
            step["step_index"] = index
            step.pop("created_at", None)
        write_jsonl(parent, steps)
        report, code = audit_session(transcript=parent, out_dir=self.root / "late",
                                     subagent_transcripts=[FIXTURES / "sample_squad_transcript.jsonl"])
        rules = verdicts(report)
        self.assertEqual((rules["G3.1"]["status"], rules["G3.2"]["status"], code), (PASS, FAIL, 1))
        self.assertEqual(rules["G1.4"]["status"], INSUFFICIENT)
        self.assertIn(8, [ref["step_index"] for ref in rules["G3.2"]["refs"]])


if __name__ == "__main__":
    unittest.main()
