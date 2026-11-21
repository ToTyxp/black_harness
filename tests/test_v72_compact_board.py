"""V7.2 receipt contracts and receipt rendering with real Git history."""

import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import uuid

if __package__:
    from .test_v71_prompt_and_schemas import BASE_SHA, PLUGIN_ROOT, legacy_dispatch, legacy_receipt
else:
    from test_v71_prompt_and_schemas import BASE_SHA, PLUGIN_ROOT, legacy_dispatch, legacy_receipt

import bbx_schema
from telemetry_store import append_event, latest_probe_metrics, summarize_probe_stats, to_outbound_allowlist_record


def compact_receipt(**fields):
    receipt = legacy_receipt()
    del receipt["risks"]
    return {**receipt, "evidence": "", "assumptions": [], **fields}


class TestCompactReceipt(unittest.TestCase):
    def assert_invalid(self, receipt, code, field):
        with self.assertRaisesRegex(bbx_schema.SchemaError, field) as failure:
            bbx_schema.validate_receipt_envelope(receipt)
        self.assertEqual(failure.exception.code, code)

    def test_schema_is_the_twelve_key_contract(self):
        schema_path = PLUGIN_ROOT / "schemas" / "receipt.schema.json"
        schema = json.loads(schema_path.read_text(encoding="utf-8"))
        keys = {
            "schema", "dispatch_id", "module_id", "base_sha", "head_sha", "state",
            "reason_code", "commits", "regression_tests", "verification", "evidence", "assumptions",
        }
        self.assertEqual(set(schema["properties"]), keys)
        self.assertEqual(set(schema["required"]), keys)
        self.assertEqual(len(schema["required"]), 12)
        self.assertEqual(schema["properties"]["state"]["enum"], ["completed", "input-required", "failed"])

    def test_completed_evidence_allows_empty_or_at_most_80_characters(self):
        for evidence in ("", "验" * 80):
            receipt = compact_receipt(evidence=evidence)
            self.assertEqual(bbx_schema.validate_receipt_envelope(receipt), receipt)
        self.assert_invalid(compact_receipt(evidence="验" * 81), "BAD_EVIDENCE", "evidence")

    def test_non_completed_evidence_is_required_and_has_a_200_character_limit(self):
        for state in ("failed", "input-required", "rejected"):
            for evidence in ("验", "验" * 200):
                with self.subTest(state=state, length=len(evidence)):
                    receipt = compact_receipt(state=state, evidence=evidence)
                    self.assertEqual(bbx_schema.validate_receipt_envelope(receipt), receipt)
            for evidence in ("", " \n", "验" * 201, "Traceback (most recent call last):"):
                with self.subTest(state=state, evidence=evidence):
                    self.assert_invalid(compact_receipt(state=state, evidence=evidence), "BAD_EVIDENCE", "evidence")

    def test_assumptions_require_non_blank_strings_of_at_most_60_characters(self):
        receipt = compact_receipt(assumptions=["界" * 60])
        self.assertEqual(bbx_schema.validate_receipt_envelope(receipt), receipt)
        for assumptions in (["界" * 61], [""], ["\t "], [None], "边界条件"):
            with self.subTest(assumptions=assumptions):
                self.assert_invalid(compact_receipt(assumptions=assumptions), "BAD_ASSUMPTIONS", "assumptions")

    def test_compact_fields_are_explicit_without_legacy_risks(self):
        for field in ("evidence", "assumptions"):
            for legacy in ({}, {"diff_summary": "旧版摘要"}):
                receipt = {**compact_receipt(), **legacy}
                del receipt[field]
                self.assert_invalid(receipt, "BAD_RECEIPT_KEYS", field)

    def test_legacy_migration_and_idempotence(self):
        receipt = {
            **legacy_receipt(), "state": "input-required", "reason_code": "BLOCKED_ON_DEPENDENCY",
            "risks": ["  ", " 默认边界 ", " " + "界" * 61 + " "], "diff_summary": "摘" * 800,
        }
        normalized = bbx_schema.validate_receipt_envelope(receipt)
        self.assertEqual(normalized, compact_receipt(
            state="input-required", reason_code="BLOCKED_ON_DEPENDENCY",
            evidence="BLOCKED_ON_DEPENDENCY", assumptions=["默认边界", "界" * 60],
        ))
        self.assertEqual(bbx_schema.validate_receipt_envelope(normalized), normalized)
        explicit = bbx_schema.validate_receipt_envelope({**receipt, "assumptions": []})
        self.assertEqual(explicit["assumptions"], [])
        self.assert_invalid({**receipt, "risks": [False]}, "BAD_RECEIPT_ARRAYS", "risks")
        for invalid in (False, "摘" * 801):
            self.assert_invalid({**receipt, "diff_summary": invalid}, "BAD_DIFF_SUMMARY", "diff_summary")

    def test_worker_prompt_defines_the_chinese_reef(self):
        prompt = (PLUGIN_ROOT / "runtime" / "prompts" / "WORKER_AGENTS.md").read_text(encoding="utf-8")
        for rule in (
            "严格复用既有依赖，未获派工明示不新增外部包", "中文暗礁",
            "`diff_summary` 仅供盒内不提交代码的 `explorer` 子代理向根编码线程内部汇报时使用",
            "completed | input-required | failed", "≤ 80", "≤ 200", "≤ 60",
            "3 准写", "极端边界默认行为", "方案或依赖取舍", "未测盲区",
            "3 禁写", "常识性环境前提", "已明写的事实", "上游真冲突",
        ):
            self.assertIn(rule, prompt)
        self.assertEqual(prompt.count("diff_summary"), 1)
        self.assertNotIn("risks", prompt)


class TestCompactBoard(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.workspace = self.root / "worker"
        self.output = self.workspace / ".task-tmp"
        self.output.mkdir(parents=True)
        self.logs = self.root / "logs"
        env = patch.dict(os.environ, {"CODEX_BLACKBOX_LOG_DIR": str(self.logs)})
        env.start()
        self.addCleanup(env.stop)

    def git(self, *args):
        return subprocess.check_output([
            "git", "-C", str(self.repo), "-c", "user.name=BBX Test", "-c", "user.email=test@bbx.local", *args,
        ], text=True).strip()

    def commit(self):
        self.git("add", ".")
        self.git("commit", "--quiet", "-m", "Board fixture")
        return self.git("rev-parse", "HEAD")

    def render(self, receipt, dispatch, *, copy_output=True, expected_exit=0, **meta):
        dispatch_path = self.root / "dispatch.json"
        dispatch_path.write_text(json.dumps(dispatch), encoding="utf-8")
        raw = self.root / "raw.json"
        data = json.dumps(receipt, ensure_ascii=False, indent=2).encode()
        raw.write_bytes(data)
        sid = self.root / "session"
        sid.write_text("session-fixture\n", encoding="utf-8")
        output, copy = self.output / "receipt.json", self.root / "copy.json"
        result = subprocess.run([
            sys.executable, "-B", str(PLUGIN_ROOT / "runtime" / "bbx_pool_bridge.py"), "render-receipt",
            "--wt-meta", json.dumps({"repo_real": str(self.repo), **meta}), "--dispatch", str(dispatch_path),
            "--raw-receipt", str(raw), "--receipt-out", str(output),
            "--out-file", str(copy) if copy_output else "", "--sid-file", str(sid),
        ], text=True, capture_output=True)
        self.assertEqual(result.returncode, expected_exit, result.stderr)
        if expected_exit:
            self.assertFalse(output.exists())
            self.assertFalse(copy.exists())
            return result
        self.assertEqual(output.read_bytes(), data)
        if copy_output:
            self.assertEqual(copy.read_bytes(), data)
        else:
            self.assertFalse(copy.exists())
        return json.loads(result.stdout)

    def test_board_uses_frozen_git_range_scoped_probe_and_local_only_fields(self):
        self.git("init", "--quiet")
        source = self.repo / "库存" / "余量.txt"
        source.parent.mkdir()
        source.write_text("一\n", encoding="utf-8")
        base = self.commit()
        source.write_text("一\n二\n", encoding="utf-8")
        expected = self.commit()
        source.write_text("一\n三\n四\n", encoding="utf-8")
        head = self.commit()

        probe = {"resolved_tier": "ultrafast", "spawn_ms": 12, "tok_per_sec": 4.5,
                 "compaction_count": 1, "suppressed_output_bytes": 64}
        for workspace, metrics in (
            (self.workspace, {"spawn_ms": 9}), (self.workspace, {**probe, "raw_diag": str(self.root)}),
            (self.repo, {"resolved_tier": "fast", "spawn_ms": 99}),
        ):
            append_event(component="codex_bridge", action="sol_worker_run", exit_code=0, is_anomaly=False,
                         workspace=str(workspace), metrics=metrics)

        receipt = compact_receipt(base_sha=base, head_sha=head, evidence="验证通过 8 项",
                                  assumptions=["  缺货\n沿用默认值 ", "旧库保留原值"])
        dispatch = {**legacy_dispatch(), "base_sha": base, "expected_head_sha": expected,
                    "intent": "恢复库存\n冻结意图"}
        stats = summarize_probe_stats()
        result = self.render(receipt, dispatch, goal="  库存\n回补\x1b  ")
        self.assertEqual(set(result), {"status", "head_sha", "session_id", "git_stat", "evidence", "assumptions", "board"})
        self.assertEqual((result["status"], result["head_sha"], result["session_id"]),
                         ("completed", head, "session-fixture"))
        self.assertEqual(result["evidence"], receipt["evidence"])
        self.assertEqual(result["assumptions"], receipt["assumptions"])
        shortstat = self.git("diff", "--shortstat", f"{expected}..{head}")
        self.assertEqual(result["git_stat"], f"{shortstat} (库存/余量.txt)")
        self.assertEqual(result["board"].splitlines(), [
            "🎯 发信冻结: [库存 回补] 恢复库存 冻结意图",
            f"📦 Git 真值: {result['git_stat']} | " + " ".join(f"{key}={value}" for key, value in probe.items()),
            "⚠️ 中文暗礁: 缺货 沿用默认值；旧库保留原值；验证通过 8 项",
        ])

        self.assertEqual(summarize_probe_stats(), stats)
        self.assertEqual(latest_probe_metrics(str(self.workspace)), probe)
        self.assertEqual(latest_probe_metrics(str(self.root / "unknown"))["spawn_ms"], 99)
        event_file, = (self.logs / "events").glob("*.jsonl")
        self.assertEqual(stat.S_IMODE(event_file.stat().st_mode), 0o600)
        event = next(
            row for line in event_file.read_text(encoding="utf-8").splitlines()
            if (row := json.loads(line))["action"] == "render_receipt"
        )
        self.assertNotIn("metrics", event)
        self.assertIs(event["is_anomaly"], False)
        local = event["local_only"]
        self.assertEqual(
            (local["workspace"], local["git_stat"], local["goal"], local["intent"]),
            (str(self.workspace), result["git_stat"], "库存 回补", "恢复库存 冻结意图"),
        )
        outbound = to_outbound_allowlist_record(event)
        self.assertFalse({"local_only", "workspace", "git_stat", "goal", "intent"} & outbound.keys())
        serialized = json.dumps(outbound, ensure_ascii=False)
        for field in ("workspace", "git_stat", "goal", "intent"):
            self.assertNotIn(local[field], serialized)

    def test_fallbacks_preserve_failed_evidence_and_three_lines(self):
        receipt = compact_receipt(state="failed", reason_code="VERIFICATION_FAILED", evidence="构建失败\n缺少契约")
        result = self.render(receipt, legacy_dispatch(), copy_output=False, goal=" ")
        self.assertEqual(result["git_stat"], "0 files changed")
        lines = result["board"].splitlines()
        self.assertEqual(len(lines), 3)
        self.assertEqual(lines[0], f"🎯 发信冻结: [orders] {legacy_dispatch()['objective']}")
        self.assertIn("resolved_tier=unknown", lines[1])
        self.assertEqual(lines[2], "⚠️ 中文暗礁: 无；构建失败 缺少契约")

    def test_board_renders_partial_receipt_with_empty_dispatch(self):
        receipt = {"state": "completed", "head_sha": BASE_SHA, "risks": ["  沿用默认值 ", " "]}
        result = self.render(receipt, {})
        self.assertEqual(
            {key: value for key, value in result.items() if key != "board"},
            {
                "status": "completed", "head_sha": BASE_SHA, "session_id": "session-fixture",
                "git_stat": "0 files changed", "evidence": "", "assumptions": ["沿用默认值"],
            },
        )
        lines = result["board"].splitlines()
        self.assertEqual(len(lines), 3)
        self.assertEqual(lines[0], "🎯 发信冻结: [无]")
        self.assertTrue(lines[1].startswith("📦 Git 真值: 0 files changed | "))
        self.assertEqual(lines[2], "⚠️ 中文暗礁: 沿用默认值")

    def test_board_still_validates_receipts_with_a_schema(self):
        receipt = {"schema": "bbx.receipt.v1", "state": "completed", "head_sha": BASE_SHA}
        dispatch = legacy_dispatch()
        receipt["dispatch_id"] = dispatch["dispatch_id"]
        result = self.render(receipt, dispatch, expected_exit=70, common_git=str(self.repo))
        self.assertIn("BAD_RECEIPT_KEYS", result.stderr)
        self.assertFalse((self.repo / "gate-receipts").exists())

    def test_render_archives_original_receipt_with_private_permissions(self):
        receipt = legacy_receipt()
        dispatch = {**legacy_dispatch(), "dispatch_id": str(uuid.uuid4())}
        self.render(receipt, dispatch, common_git=str(self.repo), copy_output=False)
        archive = self.repo / "gate-receipts" / "receipts" / f"{dispatch['dispatch_id']}.json"
        self.assertEqual(archive.read_bytes(), (self.root / "raw.json").read_bytes())
        self.assertEqual(stat.S_IMODE(archive.stat().st_mode), 0o600)
        self.assertFalse(archive.with_name(f"{receipt['dispatch_id']}.json").exists())

    def test_render_skips_archive_for_invalid_location_or_id(self):
        missing = self.root / "missing.git"
        self.render(compact_receipt(), legacy_dispatch(), common_git=str(missing))
        self.assertFalse(missing.exists())
        dispatch = legacy_dispatch()
        del dispatch["dispatch_id"]
        for candidate in (dispatch, {**dispatch, "dispatch_id": "../outside"}):
            with self.subTest(dispatch_id=candidate.get("dispatch_id")):
                self.render(compact_receipt(), candidate, common_git=str(self.repo))
                self.assertFalse((self.repo / "gate-receipts").exists())

    def test_render_skips_archive_for_schema_less_receipt(self):
        dispatch = legacy_dispatch()
        partial = {"state": "completed", "dispatch_id": dispatch["dispatch_id"]}
        self.render(partial, dispatch, common_git=str(self.repo))
        self.assertFalse((self.repo / "gate-receipts").exists())

    def test_render_succeeds_when_archive_write_fails(self):
        dispatch = legacy_dispatch()
        archive = self.repo / "gate-receipts" / "receipts" / f"{dispatch['dispatch_id']}.json"
        archive.mkdir(parents=True)
        result = self.render(compact_receipt(), dispatch, common_git=str(self.repo))
        self.assertEqual(result["status"], "completed")
        self.assertTrue(archive.is_dir())
        self.assertEqual(list(archive.parent.iterdir()), [archive])

    def test_git_stat_can_read_the_worker_step_repository_before_landing(self):
        self.git("init", "--quiet")
        source = self.repo / "stock.txt"
        source.write_text("one\n", encoding="utf-8")
        base = self.commit()
        source.write_text("one\ntwo\n", encoding="utf-8")
        head = self.commit()
        self.git("clone", "--quiet", "--bare", "--no-local", ".", str(self.output / "step-repo.git"))
        receipt = compact_receipt(base_sha=base, head_sha=head)
        dispatch = {**legacy_dispatch(), "base_sha": base, "expected_head_sha": base}
        result = self.render(receipt, dispatch, repo_real=str(self.root / "missing-repo"))
        shortstat = self.git("diff", "--shortstat", f"{base}..{head}")
        self.assertEqual(result["git_stat"], f"{shortstat} (stock.txt)")
        self.assertEqual(result["board"].splitlines()[2], "⚠️ 中文暗礁: 无")

    def test_bridge_and_telemetry_fit_the_line_budget(self):
        for path in ("runtime/bbx_pool_bridge.py", "scripts/telemetry_store.py"):
            with self.subTest(path=path):
                lines = (PLUGIN_ROOT / path).read_text(encoding="utf-8").splitlines()
                self.assertLessEqual(len(lines), 300)
