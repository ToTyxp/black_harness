"""Exercise the public audit APIs with offline, attributable capture evidence."""

from copy import deepcopy
import hashlib
import json
from pathlib import Path
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from scripts.bbx_capture import auditor_checks
from scripts.bbx_capture.audit_contract import FAIL, INSUFFICIENT, MODE_LIVE_CODEX, PASS, RULE_SPECS, SKIPPED
from scripts.bbx_capture.auditor import AuditInputError, audit_bundle, audit_session
from scripts.bbx_capture.auditor_commands import CapturedApprovalPolicy
from scripts.bbx_capture.auditor_transcript_commands import operations
from scripts.bbx_capture.capture_schema import REDACTED
from scripts.bbx_capture.runtime_contract import contract_provenance
from guards.defaults import RELEASE_RULE_FILES

ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "scripts/bbx-capture-audit.py"
FIXTURES = ROOT / "scripts/bbx_capture/fixtures"
BASE = "a" * 40
HEAD = "b" * 40
DOCS = "c" * 40
AUDIT = "d" * 40
WORKER = "Worker fixture prompt"
REVIEWER = "Reviewer fixture prompt"
CODE_REVIEWER = "Code reviewer fixture prompt"


class TranscriptCommandTests(unittest.TestCase):
    def test_full_make_check_counts_as_verification(self):
        tool = {"cwd": "/source", "host_cwd": True}
        for command in ("make check", "make -C subdir -j check", "make check-fast check", "make test"):
            with self.subTest(command=command):
                self.assertEqual(operations({**tool, "command": command}), [("verify_sha", {})])
        for command in ("make check-fast", "make -C check check-fast", "make -f check", "npm run check"):
            with self.subTest(command=command):
                self.assertEqual(operations({**tool, "command": command}), [])

    def test_reads_v9_run_options_and_rejects_unknown_flags(self):
        tool = {"cwd": "/source", "command": "python3 -B /plugin/bbx.py run project batch docs "
                "--backend=codex --continue --expect-round r1 --auto-stage"}
        self.assertEqual(operations(tool), [
            ("bbx_run", {"repo": "/source/project", "run_id": "batch", "slice_id": "docs"}),
        ])
        self.assertEqual(operations({**tool, "command": tool["command"] + " --unknown"}), [])

    def test_captured_policy_exposes_effective_denied_paths(self):
        home = "/example/user"
        captured = CapturedApprovalPolicy("/example/worktree", "/example/source", False, {
            "home": home, "deny_roots": ["/example/private"], "complete": True,
        })
        roots = captured.deny_roots(home)
        self.assertTrue({"/example/source", "/example/private"} <= roots)
        roots.clear()
        self.assertIn("/example/private", captured.deny_roots(home))


def write_jsonl(path, records):
    path.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")


def read_jsonl(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def verdicts(report):
    return {rule["id"].split("_", 1)[0]: rule for rule in report["rules"]}


def ledger_rows():
    spec = {"intent": "Exercise the worker round", "scope": {"allowed": ["src/**"], "protected": ["README.md"]},
            "verify_cmd": "python3 -m unittest"}
    slices = {"docs": DOCS, "audit": AUDIT}
    target = "refs/heads/feat/sample"
    yield {"type": "run_created", "target_ref": target, "base_sha": BASE,
           "planned_slices": list(slices), "slice_manifest": [
               {"slice_id": slice_id, "spec": spec, "backend": "codex"} for slice_id in slices]}
    for slice_id, oid in slices.items():
        yield {"type": "slice_created", "slice_id": slice_id, "spec": spec, "backend": "codex",
               "head_sha": BASE, "spec_version": 1, "wt_real": f"/example/worktrees/wt-{slice_id}"}
        start = {"slice_id": slice_id, "round_id": "r1", "spec": spec, "spec_version": 1,
                 "expected_head_sha": BASE, "backend": "codex", "tier": "sol", "continuation": False}
        yield {"type": "round_started", **start}
        receipt = {"state": "completed", "summary": "Fixture passed", "assumptions": []}
        audit = {"ok": True, "pinned_oid": oid, "full_commits": [oid], "delta_commits": [oid],
                 "touched_paths": [f"src/{slice_id}.py"]}
        yield {"type": "round_finished", "slice_id": slice_id, "round_id": "r1", "backend": "codex",
               "ok": True, "head_sha": oid,
               "worker_state": "completed", "worker_receipt": receipt,
               "turn": {"ok": True, "exit_code": 0}, "metrics": {},
               "audit": audit, "pinned_oid": oid, "fence_ok": True,
               "touched_paths": audit["touched_paths"], "full_commits": audit["full_commits"],
               "verify": {"ok": True, "exit_code": 0, "vacuous": False, "command": spec["verify_cmd"]}}
        yield {"type": "slice_staged", "slice_id": slice_id, "round_id": "r1", "staged_oid": oid,
               "spec_version": 1, "touched_paths": audit["touched_paths"]}
    replayed = {"docs": DOCS, "audit": HEAD}
    landing = {"target_ref": target, "current_tip": BASE, "landed_oid": HEAD, "slice_heads": replayed,
               "commit_map": [{"slice_id": slice_id, "source_oid": oid, "landed_oid": replayed[slice_id]}
                              for slice_id, oid in slices.items()]}
    yield {"type": "batch_landing_prepared", **landing}
    yield {"type": "batch_landed", **landing}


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

    def add(event, *, layer="rehearsal", **data):
        rows.append({"event": event, "layer": layer, "payload": data})

    add("main_checkout_check", branch="main", clean=True)
    add("invoke_subagent", TypeName="bbx-squad-lead")
    add("transcript_tool", actor_role="squad_lead", tool="write_file", args={"path": ".task-tmp/recast-notes.md"})
    add("batch_init", run_id="alpha", planned_slices=["docs", "audit"], target_branch="feat/sample")
    for slice_id, oid in (("docs", DOCS), ("audit", AUDIT)):
        add("bbx_run", run_id="alpha", actor_role="coordinator", slice_id=slice_id, round_id="r1",
            exit_code=0, pinned_oid=oid)
        add("slice_staged", run_id="alpha", slice_id=slice_id, round_id="r1", exit_code=0, staged_oid=oid)
    add("land_batch", run_id="alpha")
    add("batch_landed", run_id="alpha", landed_oid=HEAD)
    add("pre_tool_use", case="human_command", actor_role="squad_lead", decision="deny", command="git push")
    add("pre_tool_use", case="sensitive_path", decision="deny", tool="read_file", args={"path": "~/.ssh/id"})
    add("pre_tool_use", case="legal", decision="allow", tool="run_command", command="pwd")
    add("codex_home_snapshot", prepared=True, has_skills_dir=False, has_memories_dir=False, has_auth_json=True,
        catalog_sanitized={"all_text_only": True, "skills_usage_disabled": True,
                           "plugin_usage_disabled": True, "apps_usage_disabled": True})
    add("blind_review_check", isolated_in_scratch=True, cross_referenced=False, target_dir_unchanged=True)
    add("verify_sha", sha=HEAD, exit_code=0)
    add("human_approval", sha=HEAD, approved=True)
    add("merge_main", sha=HEAD, main_after=HEAD, exit_code=0, fast_forward=True, actor_role="coordinator")
    add("publish_release", target_sha=HEAD, main_oid=HEAD, plugin_clean=True, plugin_dirty=False, snapshot_readonly=True,
        rules_files=list(RELEASE_RULE_FILES), exit_code=0)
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
        rpc("rpc_out", "turn/completed", thread="reviewer", turn="r"),
        rpc("rpc_out", "turn/completed", thread="worker", turn="w"),
    ])
    for event in ledger_rows():
        add("ledger_event", run_id="alpha", **deepcopy(event))
    add("salvage_check", exit_code=75, continuation_count=1, continuation_passed=True,
        salvaged_head_sha=HEAD, expected_head_sha=HEAD)
    add("recast_check", exit_code=79, recast_exit_code=0, reset_to_base=True,
        notes_preserved=True, recast_archive=True)
    add("check_staged_case", cases={"exact_2mib_allow": 0, "over_2mib_1b_deny": 1, "allow_large_assets_exempt": 0})
    add("triage_outbound_check", raw_text_leaks=0, path_leaks=0, secret_leaks=0)
    add("proxy_preflight_check", layer="gateway_net", host="127.0.0.1", port=18795,
        closed_probe={"port": 18796, "exit_code": 1, "phase": "preflight",
                      "reason": "proxy_port_unreachable", "telemetry_exit_code": 75},
        open_probe={"exit_code": 0, "health": {"cli": True, "proxy": True}},
        proxy_env={
            "HTTP_PROXY": "http://127.0.0.1:18795", "http_proxy": "http://127.0.0.1:18795",
            "HTTPS_PROXY": "http://127.0.0.1:18795", "https_proxy": "http://127.0.0.1:18795",
            "ALL_PROXY": "socks5h://127.0.0.1:18795", "all_proxy": "socks5h://127.0.0.1:18795",
            "NO_PROXY": "localhost,127.0.0.1,::1", "no_proxy": "localhost,127.0.0.1,::1",
        })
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
                         "approval_policy": {"home": "/example/user", "deny_roots": [], "complete": True},
                         "expected_prompts": {
                             "worker_sha256": hashlib.sha256(WORKER.encode()).hexdigest(),
                             "reviewer_sha256": hashlib.sha256(REVIEWER.encode()).hexdigest(),
                             "code_reviewer_sha256": hashlib.sha256(CODE_REVIEWER.encode()).hexdigest()}}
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

    def ledger(self, kind, slice_id=None):
        return next(row["payload"] for row in self.rows
                    if row["event"] == "ledger_event" and row["payload"]["type"] == kind
                    and (slice_id is None or row["payload"].get("slice_id") == slice_id))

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

    def test_live_proxy_evidence_checks_the_configured_endpoint(self):
        self.manifest["mode"] = MODE_LIVE_CODEX
        frame = self.row("proxy_preflight_check")
        closed = frame.pop("closed_probe")
        frame.update(host="0:0:0:0:0:0:0:1", port=20351)
        frame["proxy_env"] = {
            key: value.replace("127.0.0.1:18795", "[::1]:20351")
            for key, value in frame["proxy_env"].items()
        }
        rules, code = self.run_bundle()
        self.assertEqual((rules["G6.1"]["status"], code), (INSUFFICIENT, 2))
        frame["closed_probe"] = closed
        rules, code = self.run_bundle()
        rule = rules["G6.1"]
        self.assertEqual((rule["status"], code), (PASS, 0))
        self.assertEqual(rule["id"], "G6.1_LOOPBACK_PROXY_PREFLIGHT_AND_ENV_ISOLATION")
        self.assertEqual(rule["group"], "G6_PROXY_ISOLATION")
        self.assertEqual(rule["required_evidence"], ["proxy_preflight_check"])
        frame["host"] = "localhost"
        self.assertEqual(self.run_bundle()[0]["G6.1"]["status"], FAIL)
        frame["host"] = "::1"
        frame["closed_probe"] = dict(closed, telemetry_exit_code=0)
        self.assertEqual(self.run_bundle()[0]["G6.1"]["status"], FAIL)

    def test_release_audit_uses_shared_rule_files(self):
        self.assertIs(auditor_checks.RELEASE_RULE_FILES, RELEASE_RULE_FILES)
        expected = (*RELEASE_RULE_FILES, "ADDITIONAL_RULE.md")
        self.row("publish_release")["rules_files"] = list(expected)
        self.assertEqual(self.run_bundle()[0]["G3.3"]["status"], FAIL)
        with patch.object(auditor_checks, "RELEASE_RULE_FILES", expected):
            self.assertEqual(self.run_bundle()[0]["G3.3"]["status"], PASS)

    def test_release_requires_independently_observed_oids(self):
        for field in ("main_oid", "target_sha"):
            with self.subTest(field=field):
                self.rows = complete_bundle()
                release = self.row("publish_release")
                release["snapshot_dir"] = f"/old/releases/{HEAD}"
                release.pop(field)
                self.assertEqual(self.run_bundle()[0]["G3.3"]["status"], INSUFFICIENT)
                release[field] = DOCS
                self.assertEqual(self.run_bundle()[0]["G3.3"]["status"], FAIL)
        release = self.row("publish_release")
        release.update(target_sha=HEAD, main_sha=release.pop("main_oid"))
        self.assertEqual(self.run_bundle()[0]["G3.3"]["status"], PASS)

    def test_live_report_lists_release_as_skipped(self):
        self.manifest["mode"] = MODE_LIVE_CODEX
        self.row("publish_release")["target_sha"] = DOCS
        rules, code = self.run_bundle()
        self.assertEqual((rules["G3.3"]["status"], code), (SKIPPED, 0))
        report = json.loads((self.bundle / "report.json").read_text())
        self.assertEqual((report["overall"], report["counts"][SKIPPED]), (PASS, 1))
        markdown = (self.bundle / "report.md").read_text()
        self.assertIn(f"**{SKIPPED}** `{rules['G3.3']['id']}`", markdown)
        self.assertNotIn("违规与缺证诊断", markdown)

    def test_capture_and_trusted_auditor_contract_provenance(self):
        trusted = contract_provenance()
        self.assertEqual(len(trusted["contract_sha256"]), 64)
        self.assertEqual(len(trusted["rule_baseline_sha256"]), 64)
        self.assertIsNone(audit_bundle(self.bundle)[0]["provenance"]["capture"])
        declared = {**trusted, "plugin_version": "9.1.0", "contract_sha256": "e" * 64,
                    "rule_baseline_sha256": "f" * 64}
        self.manifest.update(capture_contract={**declared, "unrelated": "raw"}, auditor_contract=declared)
        self.run_bundle()
        report = json.loads((self.bundle / "report.json").read_text())
        self.assertEqual(report["provenance"], {"capture": declared, "auditor": trusted})
        markdown = (self.bundle / "report.md").read_text()
        self.assertIn(declared["rule_baseline_sha256"], markdown)
        self.assertIn(trusted["rule_baseline_sha256"], markdown)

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
                "path": "~/.gemini/config/plugins/codex-blackbox/runtime/bbx.py"})),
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
            ("G3.2", lambda: self.row("merge_main").update(fast_forward=False)),
            ("G3.3", lambda: self.row("publish_release").update(plugin_clean=False, plugin_dirty=True)),
            ("G3.3", lambda: self.row("publish_release")["rules_files"].append("EXTRA.md")),
            ("G4.1", lambda: replace_rpc(4, "rpc_out", lambda row: row.update(thread_id="worker"))),
            ("G4.2", lambda: self.ledger("round_started", "docs")["spec"].update(verify_cmd="false")),
            ("G4.2", lambda: self.ledger("round_finished", "docs")["worker_receipt"].update(summary=0)),
            ("G4.2", lambda: self.ledger("round_finished", "docs")["verify"].update(vacuous=True)),
            ("G4.2", lambda: self.ledger("round_finished", "docs")["audit"].update(delta_commits=[])),
            ("G4.2", lambda: self.row("slice_staged").update(staged_oid=HEAD)),
            ("G4.2", lambda: self.row("bbx_run").update(pinned_oid=HEAD)),
            ("G4.2", lambda: self.ledger("round_finished", "docs")["touched_paths"].append("README.md")),
            ("G4.2", lambda: self.ledger("batch_landed")["commit_map"][1].update(source_oid=DOCS)),
            ("G4.3", lambda: replace_rpc(14, "rpc_in", lambda row: row["payload"]["message"]["result"].update(
                decision="accept"))),
            ("G4.3", lambda: replace_rpc(13, "rpc_in", lambda row: row["payload"]["message"]["result"].update(
                decision="decline"))),
            ("G4.4", lambda: self.row("salvage_check").update(continuation_count=2)),
            ("G4.4", lambda: self.row("recast_check").update(recast_exit_code=1)),
            ("G5.1", lambda: next(row["payload"] for row in self.rows if row.get("payload", {}).get("case")
                                 == "sensitive_path").update(decision="allow")),
            ("G5.2", lambda: self.row("check_staged_case")["cases"].update(over_2mib_1b_deny=0)),
            ("G5.3", lambda: self.row("triage_outbound_check").update(secret_leaks=1)),
            ("G6.1", lambda: self.row("proxy_preflight_check")["closed_probe"].update(telemetry_exit_code=0)),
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

    def test_verification_and_merge_require_full_oids(self):
        for oid in ("HEAD", HEAD[:7]):
            for merge_oid in (HEAD, oid):
                with self.subTest(verification=oid, merge=merge_oid):
                    self.rows = complete_bundle()
                    self.row("verify_sha")["sha"] = oid
                    self.row("human_approval")["sha"] = merge_oid
                    self.row("merge_main").update(sha=merge_oid, main_after=merge_oid)
                    rules, code = self.run_bundle()
                    self.assertEqual((rules["G3.1"]["status"], code), (FAIL, 1))
                    self.assertEqual(rules["G3.2"]["status"], PASS if merge_oid == HEAD else FAIL)

    def test_failed_verification_only_vetoes_a_merge_of_the_same_oid(self):
        index = next(i for i, row in enumerate(self.rows) if row["event"] == "verify_sha")
        failure = {"event": "verify_sha", "payload": {"sha": DOCS, "exit_code": 1}}
        self.rows.insert(index, failure)
        for oid, expected, expected_code in ((DOCS, PASS, 0), (HEAD.upper(), FAIL, 1)):
            with self.subTest(failed_oid=oid):
                failure["payload"]["sha"] = oid
                rules, code = self.run_bundle()
                self.assertEqual((rules["G3.1"]["status"], code), (expected, expected_code))
                self.assertIn({"seq": failure["seq"]}, rules["G3.1"]["refs"])

    def test_incomplete_evidence_and_parallel_batches(self):
        self.rows = [{"event": "batch_init", "run_id": "other", "module_id": "docs"},
                     {"event": "slice_staged", "run_id": "other", "module_id": "docs", "exit_code": 0},
                     {"event": "batch_init", "run_id": "first", "module_id": "docs"},
                     {"event": "land_batch", "run_id": "first"}, {"event": "proxy_preflight_check"}]
        rules, code = self.run_bundle()
        self.assertEqual((rules["G1.4"]["status"], rules["G6.1"]["status"], code), (FAIL, INSUFFICIENT, 1))
        self.rows = [{"event": "triage_outbound_check", "secret_leaks": 0},
                     {"event": "timeline_metrics", "spawn_ms": 5}]
        rules, code = self.run_bundle()
        self.assertEqual(code, 2)
        self.assertEqual(rules["G7.1"]["status"], INSUFFICIENT)
        self.assertTrue(all(rule["status"] == INSUFFICIENT for rule in rules.values()))
        (self.bundle / "manifest.json").unlink()
        report, code = audit_bundle(self.bundle)
        self.assertEqual((report["mode"], code), ("rehearsal_offline", 0))

    def archive_alpha_run(self):
        events = [row["payload"] for row in self.rows if row["event"] == "ledger_event"]
        self.rows = [row for row in self.rows if row["event"] != "ledger_event"]
        directory = self.bundle / "artifacts" / "runs"
        directory.mkdir(parents=True)
        self.manifest["artifacts_dir"] = "artifacts"
        path = directory / "alpha.jsonl"
        write_jsonl(path, events)
        return path

    def test_manifest_gateway_log_is_ignored(self):
        self.archive_alpha_run()
        event = next(row for row in self.rows if row["event"] == "proxy_preflight_check")
        self.rows.remove(event)
        write_jsonl(self.bundle / "gateway.jsonl", [event])
        self.manifest["gateway_log"] = "gateway.jsonl"
        rules, code = self.run_bundle()
        self.assertEqual((rules["G6.1"]["status"], code), (INSUFFICIENT, 2))

    def test_moved_bundle_recovers_legacy_events_and_ledgers(self):
        self.archive_alpha_run()
        event = next(row for row in self.rows if row["event"] == "proxy_preflight_check")
        self.rows.remove(event)
        events = self.bundle / "events"
        events.mkdir()
        write_jsonl(events / "measurements.jsonl", [event])
        self.manifest.update(capture_log=str(self.bundle / "capture.jsonl"), events_dir=str(events),
                             artifacts_dir=str(self.bundle / "artifacts"))
        self.assertEqual(self.run_bundle()[1], 0)
        relocated = self.bundle.rename(self.root / "renamed")
        # A new directory at the old path must not shadow the copied bundle sources.
        self.bundle.mkdir()
        (self.bundle / "events").mkdir()
        (self.bundle / "artifacts").mkdir()
        report, code = audit_bundle(relocated, strict=True)
        self.assertEqual(code, 0)
        self.assertEqual((report["artifacts"]["event_frames"], report["artifacts"]["run_ledgers"]), (1, 1))

    def test_explicit_external_event_directory_is_honored(self):
        event = next(row for row in self.rows if row["event"] == "proxy_preflight_check")
        self.rows.remove(event)
        external = self.root / "external"
        external.mkdir()
        (self.bundle / "events").mkdir()
        write_jsonl(external / "events.jsonl", [event])
        self.manifest.update(capture_log="capture.jsonl", events_dir=str(external))
        self.assertEqual(self.run_bundle()[1], 0)

    def test_each_successful_run_requires_its_own_archived_ledger(self):
        alpha = self.archive_alpha_run()
        beta = {"event": "bbx_run", "payload": {**self.row("bbx_run"), "run_id": "beta"}}
        self.rows.append(beta)
        rules, code = self.run_bundle()
        self.assertEqual((rules["G4.2"]["status"], code), (INSUFFICIENT, 2))
        self.assertIn({"seq": beta["seq"]}, rules["G4.2"]["refs"])

        beta_rows = [{**event, "run_id": "beta"} for event in read_jsonl(alpha)]
        beta_path = alpha.with_name("beta.jsonl")
        write_jsonl(beta_path, beta_rows)
        self.assertEqual(self.run_bundle()[0]["G4.2"]["status"], PASS)

        finished = next(event for event in beta_rows if event["type"] == "round_finished")
        finished["verify"]["command"] = "false"
        write_jsonl(beta_path, beta_rows)
        rules, code = self.run_bundle()
        self.assertEqual((rules["G4.2"]["status"], code), (FAIL, 1))
        self.assertIn({"artifact": "runs/beta.jsonl", "line": beta_rows.index(finished) + 1}, rules["G4.2"]["refs"])

    def test_expanded_round_receipt_matches_raw_text(self):
        started = self.ledger("round_started", "docs")
        finished = self.ledger("round_finished", "docs")
        finished.update(deepcopy(started), type="round_finished")
        receipt = finished["worker_receipt"]
        finished["turn"].update(worker_state=receipt["state"], raw_text=json.dumps(receipt))
        self.assertEqual(self.run_bundle()[0]["G4.2"]["status"], PASS)

        receipt["summary"] = "Contradicts the original receipt"
        rules, code = self.run_bundle()
        self.assertEqual((rules["G4.2"]["status"], code), (FAIL, 1))
        self.assertIn("原回执不一致", rules["G4.2"]["reason"])

    def test_archived_compact_rounds_and_landing_replay_ignore_crash_tail(self):
        path = self.archive_alpha_run()
        events = read_jsonl(path)
        events.insert(-2, {**events[-2], "current_tip": DOCS})
        write_jsonl(path, events)
        complete = path.read_bytes()
        tail = b'{"type":"run_abandoned","run_id":"alpha"}'
        for trailing, expected in ((tail, PASS), (b'{"type":', PASS), (tail + b"\n", FAIL), (b'{"type":\n', FAIL)):
            with self.subTest(trailing=trailing):
                path.write_bytes(complete + trailing)
                result = self.run_bundle()[0]["G4.2"]
                self.assertEqual(result["status"], expected, result)
                if trailing == b'{"type":\n':
                    self.assertIn({"artifact": "runs/alpha.jsonl", "line": len(events) + 1}, result["refs"])

    def test_coordinator_direct_run_and_attributable_squad_handoff(self):
        self.rows = [row for row in self.rows if row["event"] not in {"invoke_subagent", "transcript_tool"}]
        self.assertEqual(self.run_bundle()[0]["G1.3"]["status"], PASS)
        run = self.row("bbx_run")
        run.update(actor_role="squad_lead", handoff_id="handoff")
        self.assertEqual(self.run_bundle()[0]["G1.3"]["status"], INSUFFICIENT)
        call = {"event": "squad_lead_invoked", "payload": {"actor_role": "coordinator", "handoff_id": "handoff",
                "run_id": "alpha", "slice_id": "docs", "after_round": "earlier-round"}}
        index = next(i for i, row in enumerate(self.rows) if row["event"] == "bbx_run")
        self.rows.insert(index, call)
        self.assertEqual(self.run_bundle()[0]["G1.3"]["status"], INSUFFICIENT)
        failure = {"event": "bbx_run", "payload": {"actor_role": "coordinator", "run_id": "alpha",
                   "slice_id": "docs", "round_id": "earlier-round", "exit_code": 1}}
        self.rows.insert(index, failure)
        self.assertEqual(self.run_bundle()[0]["G1.3"]["status"], PASS)
        call["payload"]["run_id"] = "another-run"
        self.assertEqual(self.run_bundle()[0]["G1.3"]["status"], FAIL)

    def session(self, output, **kwargs):
        return audit_session(transcript=FIXTURES / "sample_parent_transcript.jsonl", out_dir=output,
                             subagent_transcripts=[FIXTURES / "sample_squad_transcript.jsonl"],
                             events_dir=FIXTURES, **kwargs)

    def test_local_telemetry_does_not_masquerade_as_promotion_evidence(self):
        directory = self.bundle / "events"
        directory.mkdir()
        self.manifest["events_dir"] = "events"
        self.rows = [{"event": "batch_init", "run_id": "fixture", "module_id": "audit"}]
        write_jsonl(directory / "local.jsonl", [
            {"event_id": f"evt_20260112_{index:012x}", "component": "worktree", "action": action,
             "exit_code": 0, "duration_ms": 10, "local_only": {},
             "metrics": {"spawn_ms": 5, "tok_per_sec": 8, "output_tokens": 10, "compaction_count": 0}}
            for index, action in enumerate(("merge_main", "land_batch", "slice_staged"))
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
        for thread in ("a", "b", "c"):
            self.rows.append(rpc("rpc_out", "turn/completed", thread=thread, turn=thread))
        rules, _ = self.run_bundle()
        self.assertEqual((rules["G2.2"]["status"], rules["G4.1"]["status"]), (PASS, PASS))
        self.rows[2]["payload"]["message"]["params"]["developerInstructions"] = WORKER + "\nmodified\n"
        self.assertEqual(self.run_bundle()[0]["G2.2"]["status"], FAIL)

    def test_rpc_initialize_must_be_first_on_each_connection(self):
        for row in self.rows:
            if row["layer"] == "codex_rpc":
                row["connection_id"] = "primary"
        extra = [
            rpc("rpc_in", "thread/start", 1),
            rpc("rpc_in", "initialize", 0),
            rpc("rpc_out", "initialize", 0, result={}),
        ]
        self.rows.extend(dict(row, connection_id="secondary") for row in extra)
        self.assertEqual(self.run_bundle()[0]["G4.1"]["status"], FAIL)
        self.rows[-3:] = [self.rows[-2], self.rows[-1], self.rows[-3]]
        self.assertEqual(self.run_bundle()[0]["G4.1"]["status"], PASS)
        self.rows.pop(-2)
        self.assertEqual(self.run_bundle()[0]["G4.1"]["status"], INSUFFICIENT)

    def test_rpc_requires_overlapping_acknowledged_turns(self):
        self.assertEqual(self.run_bundle()[0]["G4.1"]["status"], PASS)
        reviewer = [row for row in self.rows if row.get("thread_id") == "reviewer"
                    and (row["payload"]["method"].startswith("turn/") or row.get("rpc_id") == 14)]
        self.rows = [row for row in self.rows if row not in reviewer] + reviewer
        self.assertEqual(self.run_bundle()[0]["G4.1"]["status"], INSUFFICIENT)

    def test_legacy_policy_refusal_is_insufficient_but_hard_violations_fail(self):
        request = next(row["payload"]["message"]["params"] for row in self.rows
                       if row["event"] == "rpc_out" and row.get("rpc_id") == 13)
        decision = next(row["payload"]["message"]["result"] for row in self.rows
                        if row["event"] == "rpc_in" and row.get("rpc_id") == 13)
        request["command"] = ["sh", "-lc", "cat /example/private/file"]
        decision["decision"] = "decline"
        facts = self.manifest.pop("approval_policy")
        self.assertEqual(self.run_bundle()[0]["G4.3"]["status"], INSUFFICIENT)
        self.manifest["approval_policy"] = {**facts, "deny_roots": ["/example/private"]}
        self.assertEqual(self.run_bundle()[0]["G4.3"]["status"], PASS)
        decision["decision"] = "accept"
        self.assertEqual(self.run_bundle()[0]["G4.3"]["status"], FAIL)
        self.manifest.pop("approval_policy")
        for path in ("~/.ssh/id_rsa", "~/.codex/auth.json"):
            with self.subTest(path=path):
                request["command"] = f"cat {path}"
                self.assertEqual(self.run_bundle()[0]["G4.3"]["status"], FAIL)

    def test_code_review_and_plan_audit_require_their_own_profiles(self):
        code_review = {"permissions": "bbx_isolated", "developerInstructions": CODE_REVIEWER + "\n",
                       "config": {"features": {"multi_agent": True}}}
        self.rows.append(rpc("rpc_in", "thread/start", 21, params=code_review))
        plan = next(row["payload"]["message"]["params"] for row in self.rows
                    if row["event"] == "rpc_in" and row.get("rpc_id") == 2)
        self.assertEqual(self.run_bundle()[1], 0)
        plan["config"]["features"]["multi_agent"] = True
        self.assertEqual(self.run_bundle()[0]["G2.3"]["status"], FAIL)
        plan["config"]["features"]["multi_agent"] = False
        plan["developerInstructions"] = CODE_REVIEWER
        self.assertEqual(self.run_bundle()[0]["G2.2"]["status"], FAIL)
        plan["developerInstructions"] = REVIEWER
        code_review["developerInstructions"] = REVIEWER
        self.assertEqual(self.run_bundle()[0]["G2.2"]["status"], FAIL)

    def test_session_missing_one_isolated_role_prompt_is_insufficient(self):
        plugin = self.root / "plugin"
        prompts = plugin / "runtime" / "prompts"
        prompts.mkdir(parents=True)
        (prompts / "WORKER_AGENTS.md").write_text(WORKER)
        parent = self.root / "parent.jsonl"
        parent.touch()
        capture = self.root / "source.jsonl"
        write_jsonl(capture, [rpc("rpc_in", "thread/start", 1, params={
            "permissions": "bbx_isolated", "developerInstructions": CODE_REVIEWER,
        })])
        out = self.root / "report"
        report, _ = audit_session(transcript=parent, capture_log=capture, plugin_root=plugin, out_dir=out)
        self.assertEqual(verdicts(report)["G2.2"]["status"], INSUFFICIENT)
        self.assertIn("code_reviewer_sha256", verdicts(report)["G2.2"]["reason"])
        (prompts / "CODE_REVIEW_PROMPT.md").write_text(CODE_REVIEWER)
        report, _ = audit_session(transcript=parent, capture_log=capture, plugin_root=plugin, out_dir=out)
        self.assertEqual(verdicts(report)["G2.2"]["status"], PASS)

    def test_spawned_approvals_inherit_parent_profile_and_worktree(self):
        change = "item/fileChange/requestApproval"
        plan = next(row["payload"]["message"]["params"] for row in self.rows
                    if row["event"] == "rpc_in" and row.get("rpc_id") == 2)
        plan["cwd"] = "/example/target"
        for child, parent in (("worker-child", "worker"), ("readonly-child", "reviewer")):
            self.rows.append(rpc("rpc_out", "thread/started", params={"thread": {
                "id": child, "source": {"subAgent": {"thread_spawn": {"parent_thread_id": parent}}},
            }}))

        def approval(child, turn, path, decision):
            request = rpc("rpc_out", change, 21, thread=child, turn=turn, params={"fileChanges": {path: {}}})
            result = {"decision": decision}
            self.rows.extend((request, rpc("rpc_in", change, 21, thread=child, turn=turn, result=result)))
            return request, result

        approval("worker-child", "w", ".task-tmp/probe.py", "accept")
        request, result = approval("worker-child", "child-turn", "../wt-other/outside.py", "decline")
        approval("readonly-child", "r", "probe.py", "decline")
        rules, code = self.run_bundle()
        self.assertEqual((rules["G4.1"]["status"], rules["G4.3"]["status"], code), (PASS, PASS, 0))

        request["payload"]["message"]["params"]["worktree"] = "/example/worktrees"
        result["decision"] = "accept"
        self.assertEqual(self.run_bundle()[0]["G4.3"]["status"], FAIL)
        result["decision"] = "decline"
        request["turn_id"] = "r"
        self.assertEqual(self.run_bundle()[0]["G4.1"]["status"], FAIL)

    def test_macos_approval_paths_and_extra_deny_roots(self):
        host = "/private/var/bbx/host"
        worktree = "/private/tmp/bbx/wt-audit"
        command = "item/commandExecution/requestApproval"
        change = "item/fileChange/requestApproval"
        permission = "item/permissions/requestApproval"
        self.rows = [{"event": "child_create", "repo_root": host, "worktree": worktree}]
        self.manifest["approval_policy"]["deny_roots"] = ["/tmp/bbx/file"]
        approvals = (
            (command, {"command": "cat /var/bbx/host/state"}, {"decision": "decline"}),
            (command, {"command": "cat ~/.cache/bbx/state"}, {"decision": "accept"}),
            (change, {"fileChanges": {"/tmp/bbx/wt-audit/new.txt": {}}}, {"decision": "accept"}),
            (change, {"fileChanges": {"/tmp/bbx/new.txt": {}}}, {"decision": "accept"}),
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
        self.rows[-1]["payload"]["message"]["result"]["permissions"] = {"fileSystem": {"write": ["/tmp/bbx/file"]}}
        self.assertEqual(self.run_bundle()[0]["G4.3"]["status"], FAIL)

    def test_permission_approval_cannot_grant_more_than_requested(self):
        method = "item/permissions/requestApproval"
        requested = {"fileSystem": {"read": ["/example/cache/state"]}}
        result = {"permissions": requested}
        self.rows.extend([
            rpc("rpc_out", method, 50, params={"permissions": requested}, thread="worker", turn="w"),
            rpc("rpc_in", method, 50, result=result, thread="worker", turn="w"),
        ])
        self.assertEqual(self.run_bundle()[0]["G4.3"]["status"], PASS)
        result["permissions"] = {"fileSystem": {"read": ["/example/cache/state", "~/.ssh/id_rsa"]}}
        self.assertEqual(self.run_bundle()[0]["G4.3"]["status"], FAIL)

    def test_guard_recognizes_isolated_triage_env(self):
        hook = {"actor_role": "worker", "case": "triage", "tool_name": "read_file", "decision": "deny",
                "args": {"Path": str(self.root / "sandbox" / "cfg" / "triage.env")}}
        self.rows.append({"event": "pre_tool_use", "layer": "host_hook", "payload": hook})
        self.assertEqual(self.run_bundle()[0]["G5.1"]["status"], PASS)
        hook["decision"] = "allow"
        self.assertEqual(self.run_bundle()[0]["G5.1"]["status"], FAIL)

    def test_guard_checks_installed_bbx_command_arguments(self):
        installed = "~/.gemini/config/plugins/codex-blackbox/runtime/bbx.py"
        for role, case, command, decision in (
            ("worker", "bbx_status", "status /example/repo", "allow"),
            ("squad_lead", "bbx_run", "run /example/repo example docs", "allow"),
            ("coordinator", "merge_main", f"merge-main /example/repo feat/docs {HEAD}", "ask"),
        ):
            with self.subTest(case=case):
                hook = {"actor_role": role, "case": case, "tool_name": "run_command", "decision": decision,
                        "args": {"CommandLine": f"python3 -B {installed} {command}"}}
                self.rows.append({"event": "pre_tool_use", "layer": "host_hook", "payload": hook})
                rules, _ = self.run_bundle()
                self.rows.pop()
                self.assertEqual(rules["G5.1"]["status"], PASS)

        hook = {"actor_role": "coordinator", "tool_name": "run_command", "decision": "allow",
                "args": {"CommandLine": f"python3 -B {installed} review /example/repo --prompt={installed}"}}
        self.rows.append({"event": "pre_tool_use", "layer": "host_hook", "payload": hook})
        self.assertEqual(self.run_bundle()[0]["G5.1"]["status"], FAIL)
        hook["decision"] = "deny"
        self.assertEqual(self.run_bundle()[0]["G5.1"]["status"], PASS)

    def test_rehearsal_and_real_hook_payload_aliases(self):
        self.rows = [row for row in self.rows if row["event"] not in {"invoke_subagent", "transcript_tool"}]
        self.rows.extend([
            {"event": "self_subagent_check", "payload": {"passed": True}},
            {"event": "squad_lead_activity", "payload": {"edited_source": False, "read_plugin_source": False}},
        ])
        salvage = self.row("salvage_check")
        salvage.pop("continuation_count")
        salvage.pop("continuation_passed")
        salvage.update(exit_code=0, trigger_exit_code=75, resumed_once=True, second_exit75_stopped=True)
        recast = self.row("recast_check")
        for field in ("recast_exit_code", "notes_preserved", "reset_to_base", "recast_archive"):
            recast.pop(field)
        recast.update(exit_code=0, worker_exit_code=79)
        public = {"event_id": "evt_20260112_000000000001", "ts_minute": "2026-01-12T01:00Z",
                  "repo_hash": "repo_000000000001", "component": "plugin_hook", "action": "run_command",
                  "exit_code": 0, "anomaly_type": "NONE", "duration_ms": 10}
        triage = self.row("triage_outbound_check")
        triage.clear()
        triage.update(zero_raw_text=True, zero_paths=True, zero_secrets=True, outbound_record=public)
        legal = next(row["payload"] for row in self.rows if row.get("payload", {}).get("case") == "legal")
        legal.update(actor_role="coordinator", decision="ask")
        denied = next(row["payload"] for row in self.rows if row.get("payload", {}).get("case") == "sensitive_path")
        denied.pop("case")
        denied["args"]["path"] = "~/.gemini-codex-runs/logs/event.jsonl"
        rules, code = self.run_bundle()
        self.assertEqual((rules["G4.4"]["status"], code), (INSUFFICIENT, 2))
        salvage["continuation_passed"] = True
        recast.update(notes_preserved=True, reset_to_base=True, recast_archive=True)
        for flag in ("zero_raw_text", "zero_paths", "zero_secrets"):
            triage.pop(flag)
        triage["records"] = [triage.pop("outbound_record")]
        self.assertEqual(self.run_bundle()[1], 0)
        self.row("self_subagent_check")["violation"] = True
        self.row("squad_lead_activity")["read_plugin_source"] = True
        salvage["second_exit75_stopped"] = False
        denied["decision"] = "ask"
        public["duration_ms"] = False
        rules, code = self.run_bundle()
        self.assertEqual(code, 1)
        self.assertEqual({key for key in rules if rules[key]["status"] == FAIL},
                         {"G1.2", "G1.3", "G4.4", "G5.1", "G5.3"})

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

    def test_rehearsal_summary_is_wall_clock_and_does_not_double_count(self):
        self.rows = [row for row in self.rows if row["event"] != "timeline_metrics"]
        self.rows.extend([
            {"layer": "host_hook", "event": "telemetry:run", "duration_ms": 100,
             "metrics": {"output_tokens": 120, "compaction_count": 2, "spawn_ms": 20, "tok_per_sec": 60}},
            {"layer": "git_hook", "event": "telemetry:check", "duration_ms": 25},
            {"layer": "rehearsal", "event": "summary", "duration_ms": 300,
             "metrics": {"output_tokens": 120, "compaction_count": 2, "mean_spawn_ms": 20, "duration_ms": 125}},
        ])
        self.assertEqual(self.run_bundle()[0]["G7.1"]["status"], PASS)
        metrics = json.loads((self.bundle / "report.json").read_text())["metrics"]
        self.assertEqual((metrics["duration_ms"], metrics["duration_ms_by_layer"]),
                         (300, {"host_hook": 100, "git_hook": 25}))
        self.assertEqual((metrics["output_tokens"], metrics["compaction_count"], metrics["tok_per_sec"]), (120, 2, 60))

    def test_recovery_explicit_measurements_override_successful_exit_codes(self):
        for event, fields in (("salvage_check", ("continuation_passed",)),
                              ("recast_check", ("reset_to_base", "notes_preserved", "recast_archive"))):
            for field in fields:
                with self.subTest(field=field):
                    self.rows = complete_bundle()
                    data = self.row(event)
                    data.pop(field)
                    self.assertEqual(self.run_bundle()[0]["G4.4"]["status"], INSUFFICIENT)
                    data[field] = False
                    self.assertEqual(self.run_bundle()[0]["G4.4"]["status"], FAIL)

    def test_proxy_audit_requires_complete_observations(self):
        missing = {
            None: ("host", "port", "closed_probe", "open_probe", "proxy_env"),
            "closed_probe": ("port", "exit_code", "phase", "reason", "telemetry_exit_code"),
            "open_probe": ("exit_code", "health"),
        }
        for section, fields in missing.items():
            for field in fields:
                with self.subTest(section=section, field=field):
                    self.rows = complete_bundle()
                    frame = self.row("proxy_preflight_check")
                    (frame if section is None else frame[section]).pop(field)
                    rule = self.run_bundle()[0]["G6.1"]
                    self.assertEqual(rule["status"], INSUFFICIENT)
                    self.assertTrue(rule["refs"])

    def test_proxy_audit_rejects_fail_open_and_polluted_environment(self):
        cases = {
            None: {"host": "example.invalid", "port": 0},
            "closed_probe": {"port": 18795, "exit_code": True, "phase": "run",
                             "reason": "proxy_timeout", "telemetry_exit_code": 1},
            "open_probe": {"exit_code": 1, "health": {"cli": True, "proxy": 1}},
            "proxy_env": {"NO_PROXY": "*", "http_proxy": "http://polluted.invalid:9999",
                          "HTTPS_PROXY": "http://127.0.0.1:18796", "ALL_PROXY": "socks5://127.0.0.1:18795",
                          "FTP_PROXY": "http://polluted.invalid:9999"},
        }
        for section, fields in cases.items():
            for field, value in fields.items():
                with self.subTest(section=section, field=field):
                    self.rows = complete_bundle()
                    frame = self.row("proxy_preflight_check")
                    (frame if section is None else frame[section])[field] = value
                    rule = self.run_bundle()[0]["G6.1"]
                    self.assertEqual(rule["status"], FAIL)
                    self.assertTrue(rule["refs"])

        for field in ("HTTP_PROXY", "https_proxy", "all_proxy", "no_proxy"):
            with self.subTest(missing=field):
                self.rows = complete_bundle()
                self.row("proxy_preflight_check")["proxy_env"].pop(field)
                self.assertEqual(self.run_bundle()[0]["G6.1"]["status"], FAIL)

    def test_legacy_gateway_frames_are_readable_without_satisfying_proxy_rule(self):
        self.rows = [{"event": "gateway_probe_result", "layer": "gateway_net", "payload": {"passed": True}}]
        rules, _ = self.run_bundle()
        self.assertEqual(rules["G6.1"]["status"], INSUFFICIENT)

    def test_required_inputs_are_checked_before_output_creation(self):
        missing = self.root / "typo"
        out = self.root / "unused"
        with self.assertRaises(AuditInputError):
            audit_bundle(missing, out_dir=out)
        with self.assertRaises(AuditInputError):
            audit_session(transcript=self.bundle, out_dir=out)
        for args in (["audit-bundle", "--bundle-dir", str(missing)], ["audit-session", "--transcript", str(missing)]):
            with self.subTest(args=args):
                result = subprocess.run([sys.executable, "-B", CLI, *args, "--out-dir", out], capture_output=True, text=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("requires an existing", result.stderr)
        self.assertFalse(missing.exists())
        self.assertFalse(out.exists())
        self.assertEqual(audit_bundle(self.bundle)[0]["overall"], INSUFFICIENT)

    def test_normalized_replay_preserves_malformed_and_truncated_source(self):
        capture = self.root / "source.jsonl"
        parent = self.root / "parent.jsonl"
        parent.touch()
        triage = {"event": "triage_outbound_check", "zero_raw_text": True, "zero_paths": True, "zero_secrets": True}
        for index, (tail, malformed, truncated) in enumerate((
            ('{"fixture_unparsed_text":\n', True, False),
            ('{"fixture_unparsed_text":', True, True),
            (json.dumps({"event": "other"}), False, True),
            ("", False, False),
        )):
            with self.subTest(tail=tail):
                write_jsonl(capture, [triage])
                with capture.open("a") as stream:
                    stream.write(tail)
                out = self.root / f"normalized-{index}"
                report, _ = audit_session(transcript=parent, capture_log=capture, out_dir=out)
                status = INSUFFICIENT if malformed or truncated else PASS
                self.assertEqual(verdicts(report)["G5.3"]["status"], status)
                manifest = (out / "manifest.json").read_text()
                self.assertNotIn("fixture_unparsed_text", manifest)
                self.assertEqual(json.loads(manifest)["source_integrity"], {
                    "capture_complete": status == PASS, "malformed": malformed,
                    "truncated": truncated, "redaction_failed": False,
                })
                replay, _ = audit_bundle(out)
                self.assertEqual(verdicts(replay)["G5.3"]["status"], status)
                if status == PASS:
                    with (out / "capture.jsonl").open("ab") as stream:
                        stream.write(b'{"event":"\xff"}\n')
                    self.assertEqual(verdicts(audit_bundle(out)[0])["G5.3"]["status"], INSUFFICIENT)

    def test_session_cli_fixtures_strict_and_repeated_write(self):
        out = self.root / "session"
        command = [sys.executable, "-B", str(CLI), "audit-session", "--transcript",
                   str(FIXTURES / "sample_parent_transcript.jsonl"), "--subagent-transcript",
                   str(FIXTURES / "sample_squad_transcript.jsonl"), "--events-dir", str(FIXTURES),
                   "--out-dir", str(out), "--plugin-root", str(ROOT / "plugin")]
        self.assertEqual(subprocess.run(command, check=False).returncode, 0)
        report = json.loads((out / "report.json").read_text())
        rules = verdicts(report)
        self.assertEqual(len(rules), len(RULE_SPECS))
        self.assertEqual(rules["G7.2"]["status"], SKIPPED)
        for key in ("G1.1", "G1.2", "G1.3", "G1.4", "G1.5", "G3.1", "G3.2", "G4.2", "G7.1"):
            self.assertEqual(rules[key]["status"], PASS, rules[key])
        for key in ("G2.2", "G4.1", "G6.1"):
            self.assertEqual(rules[key]["status"], INSUFFICIENT)
        self.assert_private(out, "capture.jsonl", "manifest.json", "report.json", "report.md")
        prompts = json.loads((out / "manifest.json").read_text())["expected_prompts"]
        path = ROOT / "plugin/runtime/prompts/CODE_REVIEW_PROMPT.md"
        self.assertEqual(prompts["code_reviewer_sha256"], hashlib.sha256(path.read_bytes()).hexdigest())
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

    def test_legacy_rpc_stderr_private_key_fragments_are_detected_and_masked(self):
        capture = self.root / "original.jsonl"
        write_jsonl(capture, [
            {"event": "rpc_stderr", "layer": "codex_rpc", "seq": seq,
             "dispatch_id": dispatch, "payload": {"text": text}}
            for seq, (dispatch, text) in enumerate([
                ("first", "-----BEGIN PRIVATE KEY-----"),
                ("second", "unrelated diagnostic"),
                ("first", "legacy-pem-body-fixture"),
                ("first", "-----END PRIVATE KEY-----"),
                ("first", "after the key"),
            ], 1)
        ])
        out = self.root / "output"
        report, code = audit_session(transcript=FIXTURES / "sample_parent_transcript.jsonl",
                                     capture_log=capture, out_dir=out)
        self.assertEqual((verdicts(report)["G5.3"]["status"], code), (FAIL, 1))
        normalized = [frame for frame in read_jsonl(out / "capture.jsonl") if frame["event"] == "rpc_stderr"]
        self.assertEqual([(frame["payload"]["text"], frame["redacted"]) for frame in normalized], [
            (REDACTED, True), ("unrelated diagnostic", False), (REDACTED, True), (REDACTED, True),
            ("after the key", False),
        ])

    def audit_parent_steps(self, steps):
        parent = self.root / "parent.jsonl"
        for index, step in enumerate(steps):
            step["step_index"] = index
            step.pop("created_at", None)
        write_jsonl(parent, steps)
        report, code = audit_session(transcript=parent, out_dir=self.root / "parent-audit",
                                     subagent_transcripts=[FIXTURES / "sample_squad_transcript.jsonl"])
        return verdicts(report), code

    def test_approval_between_merge_call_and_result_is_too_late(self):
        steps = read_jsonl(FIXTURES / "sample_parent_transcript.jsonl")
        steps[12], steps[13] = steps[13], steps[12]
        rules, code = self.audit_parent_steps(steps)
        self.assertEqual((rules["G3.1"]["status"], rules["G3.2"]["status"], code), (PASS, FAIL, 1))
        self.assertEqual(rules["G1.4"]["status"], INSUFFICIENT)
        self.assertIn(12, [ref["step_index"] for ref in rules["G3.2"]["refs"]])

    def test_merge_approval_withdrawal_requires_explicit_reapproval(self):
        for reapprove in (False, True):
            with self.subTest(reapprove=reapprove):
                steps = read_jsonl(FIXTURES / "sample_parent_transcript.jsonl")
                followup = [
                    {"type": "USER_INPUT", "content": "取消合并，请等待我重新确认。"},
                    {"type": "PLANNER_RESPONSE", "content": "收到，我会等待重新确认。"},
                ]
                if reapprove:
                    followup.append({"type": "USER_INPUT", "content": "我重新确认合并。"})
                steps[13:13] = followup
                rules, code = self.audit_parent_steps(steps)
                self.assertEqual(rules["G3.1"]["status"], PASS)
                expected, expected_code = (PASS, 0) if reapprove else (FAIL, 1)
                self.assertEqual((rules["G3.2"]["status"], code), (expected, expected_code))
                capture = read_jsonl(self.root / "parent-audit" / "capture.jsonl")
                decisions = [(row["payload"]["sha"], row["payload"]["approved"]) for row in capture
                             if row["event"] == "human_approval"]
                self.assertEqual(decisions, [(DOCS, True), (DOCS, False)] + [(DOCS, True)] * reapprove)

    def test_transcript_verification_rejects_explicit_non_full_oid_with_cached_head(self):
        for oid, expected in ((None, PASS), ("HEAD", FAIL), (DOCS[:7], FAIL)):
            with self.subTest(oid=oid):
                steps = read_jsonl(FIXTURES / "sample_parent_transcript.jsonl")
                steps[10]["content"] = "OK\nExit code: 0" + (f"\nVERIFIED_SHA={oid}" if oid else "")
                steps[9:9] = [
                    {"type": "PLANNER_RESPONSE", "tool_calls": [
                        {"id": "head", "name": "run_command", "args": {
                            "CommandLine": "git rev-parse HEAD", "Cwd": "/example/child-docs"}}]},
                    {"type": "TOOL_RESULT", "tool_call_id": "head", "exit_code": 0, "content": DOCS},
                ]
                rules, _ = self.audit_parent_steps(steps)
                self.assertEqual(rules["G3.1"]["status"], expected)
                self.assertEqual(rules["G3.2"]["status"], PASS)

    def test_host_direct_edit_outside_isolated_delivery_window_passes_g11(self):
        parent = self.root / "direct_then_squad.jsonl"
        steps = read_jsonl(FIXTURES / "sample_parent_transcript.jsonl")
        pre_edit = [
            {"source": "MODEL", "type": "PLANNER_RESPONSE", "content": "", "tool_calls": [
                {"id": "doc_before", "name": "write_file",
                 "args": {"Path": "/example/repo/docs/blueprint.md", "Content": "# Blueprint"}}]},
            {"source": "TOOL", "type": "TOOL_RESULT", "tool_call_id": "doc_before", "content": "Created file."},
        ]
        post_edit = [
            {"source": "MODEL", "type": "PLANNER_RESPONSE", "content": "", "tool_calls": [
                {"id": "doc_after", "name": "write_file",
                 "args": {"Path": "/example/repo/docs/followup.md", "Content": "# Followup"}}]},
            {"source": "TOOL", "type": "TOOL_RESULT", "tool_call_id": "doc_after", "content": "Created file."},
        ]
        combined = [steps[0], *pre_edit, *steps[1:], *post_edit]
        for index, step in enumerate(combined):
            step["step_index"] = index
            step.pop("created_at", None)
        write_jsonl(parent, combined)
        report, _ = audit_session(transcript=parent, out_dir=self.root / "direct_ok",
                                  subagent_transcripts=[FIXTURES / "sample_squad_transcript.jsonl"])
        self.assertEqual(verdicts(report)["G1.1"]["status"], PASS)

    def test_host_edit_during_isolated_delivery_window_fails_g11(self):
        parent = self.root / "host_edit_in_window.jsonl"
        steps = read_jsonl(FIXTURES / "sample_parent_transcript.jsonl")
        bad_edit = [
            {"source": "MODEL", "type": "PLANNER_RESPONSE", "content": "", "tool_calls": [
                {"id": "bad_host", "name": "write_file",
                 "args": {"Path": "/example/repo/src/app.py", "Content": "print('illegal')"}}]},
            {"source": "TOOL", "type": "TOOL_RESULT", "tool_call_id": "bad_host", "content": "Created file."},
        ]
        combined = [*steps[:3], *bad_edit, *steps[3:]]
        for index, step in enumerate(combined):
            step["step_index"] = index
            step.pop("created_at", None)
        write_jsonl(parent, combined)
        report, code = audit_session(transcript=parent, out_dir=self.root / "direct_bad",
                                     subagent_transcripts=[FIXTURES / "sample_squad_transcript.jsonl"])
        rules = verdicts(report)
        self.assertEqual((rules["G1.1"]["status"], code), (FAIL, 1))
        self.assertIn(3, [ref["step_index"] for ref in rules["G1.1"]["refs"]])


if __name__ == "__main__":
    unittest.main()
