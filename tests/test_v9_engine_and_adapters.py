"""V9 orchestration tests with frozen host seams and isolated release fixtures."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, redirect_stdout
from copy import deepcopy
import asyncio
from datetime import datetime, timedelta
from hashlib import sha256
from io import StringIO
import json
import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import time
import unittest
from unittest.mock import AsyncMock, Mock, call, patch

ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT / "plugin" / "runtime"
sys.path.insert(0, str(RUNTIME))

import bbx
import atlas_interfaces
import bbx_adapters as adapters
import bbx_delivery
import bbx_git
import bbx_ledger
import bbx_pool_bridge
import bbx_review
import bbx_rounds
import telemetry_store
from bbx_schema import MAIN_REF, SchemaError, set_workspace_autopilot
from guards import defaults
from guards.defaults import (
    DEFAULT_WORKSPACE_AUTOPILOT,
    RELEASE_EXECUTABLE_FILES,
    RELEASE_REQUIRED_FILES,
    RELEASE_RULE_FILES,
)

BASE = "a" * 40
TIP = "b" * 40
LANDED = "c" * 40
SESSION = "12345678-1234-1234-1234-123456789abc"
REF = "refs/heads/feat/demo"
INSTANCE = "inst_" + "a" * 16
OTHER_INSTANCE = "inst_" + "b" * 16
RUN_ID = "demo-run"
SCOPE = {"allowed": ["src/**"], "protected": ["src/internal/**"]}
SPEC = {
    "intent": "Fix orders", "objective": "Correct totals", "scope": SCOPE, "verify_cmd": "python3 -m unittest",
    "context_refs": ["src/order.py"], "disambiguation": "Totals exclude tax",
    "tradeoff_bias": "Simplicity > speed", "acceptance": ["Totals match"],
}
RECEIPT = {"state": "completed", "summary": "Fixed orders", "assumptions": ["Totals are rounded"]}


class ReceiptGitStatTests(unittest.TestCase):
    def setUp(self):
        self.workspace = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.step_repo = self.workspace / bbx_git.STEP_DIR
        self.step_repo.mkdir(parents=True)

    def test_invalid_shas_and_identical_valid_shas_skip_git(self):
        with patch.object(bbx_git, "_git") as git:
            for expected, head in (("", ""), (None, TIP), (BASE, "HEAD"), ("g" * 40, TIP), (BASE, TIP[:-1])):
                with self.subTest(expected=expected, head=head):
                    self.assertEqual(bbx_git.receipt_git_stat("host", self.workspace, expected, head),
                                     "Git 统计不可用")
            self.assertEqual(bbx_git.receipt_git_stat("host", self.workspace, BASE, BASE), "0 files changed")
            self.assertEqual(bbx_git.receipt_git_stat("host", self.workspace, BASE.upper(), BASE), "0 files changed")
        git.assert_not_called()

    def test_prefers_host_and_formats_reported_and_omitted_paths(self):
        output = " src/订单.py | 3 +++\n src/a | b.py | 1 -\n ...\n 6 files changed, 3 insertions(+), 1 deletion(-)\n"
        with patch.object(bbx_git, "_git", return_value=SimpleNamespace(stdout=output)) as git:
            self.assertEqual(bbx_git.receipt_git_stat("host", self.workspace, BASE, TIP),
                             "6 files changed, 3 insertions(+), 1 deletion(-) (src/订单.py, src/a | b.py, …)")
        git.assert_called_once()
        self.assertEqual(git.call_args.args[0], "host")
        self.assertIn(f"{BASE}..{TIP}", git.call_args.args)

    def test_successful_empty_diff_returns_zero_without_retry(self):
        with patch.object(bbx_git, "_git", return_value=SimpleNamespace(stdout="")) as git:
            self.assertEqual(bbx_git.receipt_git_stat("host", self.workspace, BASE, TIP), "0 files changed")
        git.assert_called_once()

    def test_falls_back_to_step_repo_after_host_diff_fails(self):
        missing = subprocess.CalledProcessError(128, "git diff")
        output = SimpleNamespace(stdout=" src/order.py | 1 +\n 1 file changed, 1 insertion(+)\n")
        with patch.object(bbx_git, "_git", side_effect=[missing, output]) as git:
            self.assertEqual(bbx_git.receipt_git_stat("host", self.workspace, BASE, TIP),
                             "1 file changed, 1 insertion(+) (src/order.py)")
        self.assertEqual(git.call_count, 2)
        self.assertEqual(git.call_args.args[:2], (self.workspace, f"--git-dir={self.step_repo}"))

    def test_unavailable_when_no_diff_attempt_succeeds(self):
        errors = [subprocess.CalledProcessError(128, "git diff"), OSError("git unavailable")]
        with patch.object(bbx_git, "_git", side_effect=errors) as git:
            self.assertEqual(bbx_git.receipt_git_stat("host", self.workspace, BASE, TIP), "Git 统计不可用")
            self.assertEqual(git.call_count, 2)
            self.assertEqual(bbx_git.receipt_git_stat("", "", BASE, TIP), "Git 统计不可用")
            self.assertEqual(git.call_count, 2)


class AdaptersTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.repo = root / "repo"
        self.repo.mkdir()
        self.wt = root / "worker"
        self.wt.mkdir()
        self.config = root / "config"
        self.home = root / "home"
        self.req = adapters.TurnRequest("codex", "sol", str(self.wt), str(self.repo), "do work")
        self.preflight = self.enterContext(patch.object(adapters, "_codex_executable", return_value="/test/codex"))
        self.enterContext(patch.dict(os.environ, {
            "BBX_PROXY_HOST": defaults.DEFAULT_BBX_PROXY_HOST,
            "BBX_PROXY_PORT": str(defaults.DEFAULT_BBX_PROXY_PORT),
            "BBX_PROXY_TCP_TIMEOUT_MS": str(defaults.DEFAULT_PROXY_TCP_TIMEOUT_MS),
        }))
        self.proxy_connect = self.enterContext(patch.object(adapters.socket, "create_connection"))
        self.enterContext(patch.object(adapters, "get_config_dir", return_value=str(self.config)))
        self.prepare = self.enterContext(patch.object(adapters, "prepare_home", return_value=self.home))
        self.pool = self.enterContext(patch.object(adapters.bbx_codex_pool, "run_request"))
        self.record = self.enterContext(patch.object(adapters, "record"))

    def test_default_backend_uses_proxy_home_schema_and_turn_metrics(self):
        self.pool.return_value = {"status": 0, "session_id": SESSION, "final": json.dumps(RECEIPT),
                                  "metrics": {"tok_per_sec": 17}, "rollout": "rollout"}
        turn = adapters.run_turn(self.req)
        self.assertTrue(turn.ok)
        self.assertEqual((turn.session_id, turn.worker_state, turn.assumptions), (SESSION, "completed", RECEIPT["assumptions"]))
        config, binary, home, request = self.pool.call_args.args
        self.assertEqual((config, binary, home), (self.config, "/test/codex", self.home))
        self.assertIs(request["output_schema"], adapters.WORKER_RECEIPT_SCHEMA)
        self.prepare.assert_called_once()
        self.assertEqual(self.prepare.call_args.args[-1], {
            "bind_host": defaults.DEFAULT_BBX_PROXY_HOST, "proxy_port": defaults.DEFAULT_BBX_PROXY_PORT,
        })
        self.assertEqual(self.record.call_args.args[:2], ("sol_worker_run", 0))
        self.assertEqual(self.record.call_args.args[4], "rollout")
        for speed in (17, 42):
            board = adapters.format_board(goal="goal\nnext", intent="intent", git_stat="1 file changed",
                                          metrics={"tok_per_sec": speed}, assumptions=turn.assumptions, summary=turn.summary)
            self.assertEqual(len(board.splitlines()), 3)
            self.assertIn(f"tok_per_sec={speed}", board)
        self.assertEqual(turn.metrics["tok_per_sec"], 17)

    def test_transport_exit_zero_does_not_mask_inner_failure_or_trigger_implicit_fallback(self):
        for status, fallback, reason in ((75, False, "idle_timeout"), (0, 1, "session_busy"), (74, None, "session_busy")):
            with self.subTest(status=status, fallback=fallback):
                self.pool.return_value = {"status": status, "session_id": SESSION, "anomaly_reason": reason,
                                          "fallback": fallback}
                with patch.object(adapters.bbx_exec_supervisor, "fallback") as supervisor:
                    result = adapters.run_turn(self.req)
                self.assertFalse(result.ok)
                self.assertEqual((result.session_id, result.reason, result.exit_code), (SESSION, reason, status))
                supervisor.assert_not_called()

    def test_pool_request_carries_client_model_and_alias_tier(self):
        self.pool.return_value = {"status": 0, "final": json.dumps(RECEIPT)}
        with patch.dict(os.environ, CODEX_SOL_MODEL="client-model-v2", CODEX_ASTRA_MODEL="client-sol-preview"):
            for model, effective, tier in (
                (None, "client-model-v2", "ultrafast"),
                ("sol", "client-model-v2", "ultrafast"),
                ("astra", "client-sol-preview", "fast"),
                ("explicit-model", "explicit-model", "fast"),
            ):
                with self.subTest(model=model):
                    self.req.model = model
                    self.assertTrue(adapters.run_turn(self.req).ok)
                    request = self.pool.call_args.args[-1]
                    self.assertEqual((request["model"], request["service_tier"]), (effective, tier))

    def test_explicit_fallback_uses_supervisor_and_preserves_outputs(self):
        self.pool.return_value = {"status": 69, "fallback": True, "anomaly_reason": "app_server_unavailable",
                                  "anomaly_detail": "pool startup failed"}
        parent_home = str(self.repo / "original-codex-home")

        def fallback(args, home):
            self.assertEqual(home, self.home)
            self.assertEqual(os.environ.get("CODEX_HOME"), parent_home)
            self.assertEqual(args.prompt.read_text(), "do work")
            self.assertEqual(json.loads(args.schema.read_text()), adapters.WORKER_RECEIPT_SCHEMA)
            args.output.write_text(json.dumps(RECEIPT))
            args.sid_out.write_text(SESSION)
            return 0, "fallback-rollout", {"tok_per_sec": 9}

        with (patch.dict(os.environ, CODEX_HOME=parent_home),
              patch.object(adapters.bbx_exec_supervisor, "fallback", side_effect=fallback) as supervisor):
            result = adapters.run_turn(self.req)
            self.assertEqual(os.environ.get("CODEX_HOME"), parent_home)
        self.assertTrue(result.ok)
        self.assertEqual(result.session_id, SESSION)
        self.assertEqual(self.record.call_args.kwargs["raw_diag"], "")
        supervisor.assert_called_once()

    def test_exec_fallback_rejects_a_different_resume_session(self):
        self.req.session_id = SESSION
        self.pool.return_value = {"status": 69, "fallback": True}
        for reported, status, reason in (
            ("87654321-4321-4321-4321-cba987654321", 75, "session_id_mismatch"),
            (None, 75, "session_id_unconfirmed"),
            (SESSION.upper(), 0, ""),
        ):
            with self.subTest(reported=reported):
                def fallback(args, home):
                    if reported is not None:
                        args.sid_out.write_text(reported)
                    args.output.write_text(json.dumps(RECEIPT))
                    return 0, "exec-rollout", {}

                with patch.object(adapters.bbx_exec_supervisor, "fallback", side_effect=fallback):
                    result = adapters.run_turn(self.req)
                self.assertEqual((result.exit_code, result.reason), (status, reason))
                self.assertEqual(result.session_id.lower(), SESSION)
                if status:
                    self.assertEqual((result.raw_text, self.record.call_args.args[4]), ("", ""))

    def test_failed_exec_fallback_retains_both_diagnostics_within_telemetry_limit(self):
        self.pool.return_value = {"status": 69, "fallback": True, "anomaly_reason": "app_server_unavailable",
                                  "anomaly_detail": "pool startup failed", "pool_error_detail": "pool\nstartup failed"}
        metrics = {"anomaly_reason": "idle_timeout", "error_detail": "exec watchdog expired " + "x" * 5000}
        with patch.object(adapters.bbx_exec_supervisor, "fallback", return_value=(75, "", metrics)):
            result = adapters.run_turn(self.req)
        self.assertEqual((result.exit_code, result.reason), (75, "idle_timeout"))
        raw_diag = self.record.call_args.kwargs["raw_diag"]
        for detail in ("app_server_unavailable", "pool startup failed", "idle_timeout", "exec watchdog expired"):
            self.assertEqual(raw_diag.count(detail), 1)
        self.assertLessEqual(len(raw_diag), 4096)

    def test_explicit_output_schema_reaches_pool_and_fallback(self):
        schema = {**adapters.WORKER_RECEIPT_SCHEMA, "description": "Custom worker receipt"}
        self.req.output_schema = schema
        self.pool.return_value = {"status": 0, "final": json.dumps(RECEIPT)}
        self.assertTrue(adapters.run_turn(self.req).ok)
        self.assertIs(self.pool.call_args.args[-1]["output_schema"], schema)

        self.pool.return_value = {"status": 69, "fallback": True}
        with patch.object(adapters, "_fallback", return_value={"status": 0, "final": json.dumps(RECEIPT)}) as fallback:
            self.assertTrue(adapters.run_turn(self.req).ok)
        self.assertIs(fallback.call_args.args[-1]["output_schema"], schema)

    def test_missing_and_extra_receipt_fields_are_failures(self):
        for text in ("", json.dumps({**RECEIPT, "head_sha": TIP}), json.dumps({**RECEIPT, "assumptions": "wrong"})):
            self.pool.return_value = {"status": 0, "final": text}
            result = adapters.run_turn(self.req)
            self.assertFalse(result.ok)
            self.assertEqual(result.phase, "receipt")
            self.assertIsNone(result.worker_state)

    def test_compaction_extension_is_recorded_once_and_retry_is_capped(self):
        self.req.session_id = SESSION
        state = adapters.SessionState(self.config, SESSION, self.wt)
        state.begin("sol", resume=False)
        self.assertEqual([state.compact("sol"), state.compact("sol")], [0, 79])

        def pool_turn(*args):
            state.begin("sol", resume=True)
            return {"status": state.compact("sol"), "session_id": SESSION}

        self.pool.side_effect = pool_turn
        first = adapters.run_turn(self.req)
        self.assertTrue(first.compaction_exhausted)
        self.assertTrue(first.can_retry_salvage)
        self.assertEqual(first.metrics["compaction_extensions"], 1)
        self.req.compaction_extensions = 1
        result = adapters.run_turn(self.req)
        self.assertEqual(result.reason, "compaction_escalation")
        self.assertEqual(result.metrics["compaction_extensions"], 1)
        self.pool.assert_called_once()

    def test_fallback_spends_one_sol_extension_and_allows_astra_takeover(self):
        supervisor = adapters.bbx_exec_supervisor
        marker = self.wt / ".task-tmp" / "compaction-escalation.json"
        self.home.mkdir()
        (self.home / ".env").touch()
        args = SimpleNamespace(role="sol", effort=None, session=SESSION, cwd=str(self.wt),
                               codex="codex", output=self.wt / "output", schema=None,
                               prompt=self.wt / "prompt", sid_out=self.wt / "session")
        args.prompt.write_text("resume")
        self.pool.return_value = {"status": 69, "fallback": True}
        program = self.wt / "codex_fixture.py"
        program.write_text('''
import json
from pathlib import Path
import sys

home, output, session, receipt, events = sys.argv[1:]
rollout = Path(home) / "sessions/2026/01/01" / f"rollout-{session}.jsonl"
rollout.parent.mkdir(parents=True, exist_ok=True)
print(json.dumps({"type": "thread.started", "thread_id": session}), flush=True)
for source, event in json.loads(events):
    if source == "rollout":
        with rollout.open("a") as stream:
            print(json.dumps(event), file=stream)
    else:
        print(json.dumps(event), flush=True)
Path(output).write_text(receipt)
''', encoding="utf-8")
        item = {"type": "item.completed", "item": {"type": "compaction", "id": "compact-1"}}
        signal = ("stdout", {"type": "thread.compacted"})
        rollout = ("rollout", {"type": "compacted", "payload": {"message": "Compacted"}})
        mirror = ("rollout", {"type": "event_msg", "payload": {"type": "context_compacted"}})
        turns = iter([
            [("stdout", {**item, "type": "item.started"}), ("stdout", item), signal, rollout, mirror],
            [rollout, mirror],
            [("stdout", {"type": "context_compaction"})],
            [],
        ])

        def exec_fixture(codex, home, cwd, role, effort, session, output, schema, **_):
            return [sys.executable, "-B", str(program), str(home), str(output), SESSION,
                    json.dumps(RECEIPT), json.dumps(next(turns))]

        with (patch.object(supervisor, "get_config_dir", return_value=str(self.config)),
              patch.object(supervisor, "exec_arguments", side_effect=exec_fixture) as proc):
            first = adapters.run_turn(self.req)
            self.assertTrue(first.ok, first)
            self.assertEqual((first.session_id, first.metrics["compaction_count"]), (SESSION, 1))
            self.assertFalse(marker.exists())
            self.req.session_id = SESSION
            for count, allowed in ((2, 1), (3, 2)):
                escalated = adapters.run_turn(self.req)
                self.assertEqual((escalated.exit_code, escalated.reason), (79, "compaction_escalation"))
                self.assertEqual(escalated.metrics["compaction_count"], count)
                self.assertEqual(escalated.metrics["compaction_extensions"], allowed - 1)
                state = json.loads(marker.read_text())
                self.assertEqual((state["compaction_count"], state["allowed_compactions"]), (count, allowed))
            self.assertEqual(supervisor.fallback(args, self.home)[0], 79)
            self.assertEqual(proc.call_count, 3)
            args.role = "astra"
            self.assertEqual(supervisor.fallback(args, self.home)[0], 0)
            self.assertEqual(proc.call_count, 4)
            self.assertFalse(marker.exists())
            state = adapters.SessionState(self.config, SESSION, self.wt)
            self.assertEqual(state.resume_status("sol"), (0, 1))

    def test_backend_and_session_are_opaque_at_dispatch_boundary(self):
        self.req.backend, self.req.session_id = "acp-provider", "opaque/non-uuid"
        turn = adapters.run_turn(self.req)
        self.assertEqual((turn.backend, turn.session_id, turn.reason),
                         ("acp-provider", "opaque/non-uuid", "backend_unsupported"))
        self.req.backend = "codex"
        self.assertEqual(adapters.run_turn(self.req).reason, "invalid_codex_request")
        self.preflight.assert_not_called()

    def test_codex_rejects_cross_role_resume_even_if_pool_would_fallback(self):
        adapters.SessionState(self.config, SESSION, self.repo).begin("sol", resume=False)
        turn = adapters.run_review(backend="codex", repo_dir=str(self.repo), prompt_text="review",
                                   role="reviewer", session_id=SESSION)
        self.assertEqual(turn.reason, "invalid_codex_session")
        self.pool.assert_not_called()

    def test_review_model_aliases_validate_and_preserve_readonly_role(self):
        with patch.dict(os.environ, CODEX_SOL_MODEL="sol-alias", CODEX_ASTRA_MODEL="astra-alias"):
            for model, requested, tier, readonly in (
                (None, "astra-alias", "fast", False), ("sol", "sol-alias", "ultrafast", False),
                ("astra", "astra-alias", "fast", False), ("custom-sol:rev.1", "custom-sol:rev.1", "ultrafast", True),
            ):
                with self.subTest(model=model):
                    self.assertEqual(adapters.role_settings("reviewer", "high", model, readonly),
                                     (requested, "high", tier, readonly))
            self.assertTrue(adapters.role_settings("plan-audit", None, "sol", False)[-1])
        result = adapters.run_review(backend="codex", repo_dir=str(self.repo), prompt_text="review",
                                     role="reviewer", model="model with spaces")
        self.assertEqual(result.reason, "invalid_codex_request")
        self.preflight.assert_not_called()

    def test_readonly_review_stays_in_place_and_uses_reader_sessions(self):
        adapters.SessionState(self.config, SESSION, self.repo).begin("reviewer", resume=False, readonly=True)
        self.pool.return_value = {"status": 0, "final": "read-only review result", "session_id": SESSION}
        for readonly in (True, None):
            with self.subTest(readonly=readonly):
                turn = adapters.run_review(backend="codex", repo_dir=str(self.repo), prompt_text="review",
                                           session_id=SESSION.upper(), readonly=readonly)
                self.assertTrue(turn.ok, turn)
                request = self.pool.call_args.args[-1]
                self.assertEqual((request["cwd"], request["readonly"]), (str(self.repo), True))
        self.assertFalse((self.repo / ".task-tmp").exists())

        self.pool.reset_mock()
        for directory, readonly in ((self.repo, False), (self.wt, None)):
            with self.subTest(directory=directory, readonly=readonly):
                turn = adapters.run_review(backend="codex", repo_dir=str(directory), prompt_text="review",
                                           session_id=SESSION, readonly=readonly)
                self.assertEqual(turn.reason, "invalid_codex_session")
        self.pool.assert_not_called()

    def test_review_and_probe_keep_telemetry_actions(self):
        self.pool.return_value = {"status": 0, "final": "review result", "session_id": SESSION}
        for role, action in (("reviewer", "reviewer_run"), ("plan-audit", "plan_audit_run")):
            turn = adapters.run_review(backend="codex", repo_dir=str(self.repo), prompt_text="plan",
                                       role=role, effort="max")
            self.assertTrue(turn.ok)
            request = self.pool.call_args.args[-1]
            self.assertIsNone(request["output_schema"])
            self.assertEqual(request["role"], role)
            self.assertEqual(self.record.call_args.args[0], action)
        with (patch.object(adapters, "probe_status", return_value={"running": False}),
              patch.object(adapters, "summarize_probe_stats", return_value={"samples": 2})):
            result = adapters.probe_backend(include_stats=True)
        self.assertEqual(result["health"], {"cli": True, "proxy": True})
        self.assertEqual(result["samples"], 2)
        self.assertEqual(self.record.call_args.args[0], "pool_probe")

    def test_worker_and_reviewer_telemetry_share_primary_repo_hash(self):
        linked = self.repo.parent / "linked"
        for args in (
            ("init", "--quiet", "--template="),
            ("-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
             "-c", "commit.gpgsign=false", "commit", "--quiet", "--allow-empty", "-m", "Baseline"),
            ("worktree", "add", "--quiet", "--detach", str(linked), "HEAD"),
        ):
            subprocess.run(["git", *args], cwd=self.repo, check=True)
        self.req.repo = str(linked)
        self.record.side_effect = bbx_pool_bridge.record
        self.pool.side_effect = [
            {"status": 0, "final": json.dumps(RECEIPT)},
            {"status": 0, "final": "review result"},
        ]
        log_dir = self.repo.parent / "logs"
        with patch.dict(os.environ, CODEX_BLACKBOX_LOG_DIR=str(log_dir)):
            self.assertTrue(adapters.run_turn(self.req).ok)
            self.assertTrue(adapters.run_review(
                backend="codex", repo_dir=str(linked), prompt_text="review", readonly=True,
            ).ok)
            self.proxy_connect.side_effect = ConnectionRefusedError("Proxy unavailable")
            failed = adapters.run_turn(self.req)

        events = [json.loads(line) for path in (log_dir / "events").glob("*.jsonl")
                  for line in path.read_text(encoding="utf-8").splitlines()]
        self.assertCountEqual([(event["action"], event["exit_code"]) for event in events],
                              [("sol_worker_run", 0), ("reviewer_run", 0), ("sol_worker_run", 75)])
        for event in events:
            with self.subTest(action=event["action"], exit_code=event["exit_code"]):
                workspace = linked if event["action"] == "reviewer_run" else self.wt
                self.assertEqual(event["repo_hash"], telemetry_store.hash_repo(str(self.repo)))
                self.assertEqual(event["local_only"]["workspace"], str(workspace))
                if event["exit_code"]:
                    self.assertEqual(event["event_id"], failed.preflight_event_id)
        self.assertEqual((failed.phase, failed.reason), ("preflight", "proxy_port_unreachable"))


class ExecSupervisorTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        (self.home / ".env").touch()
        self.config = self.root / "config"
        self.prompt = self.root / "prompt"
        self.prompt.write_text("run")
        self.supervisor = adapters.bbx_exec_supervisor
        self.enterContext(patch.object(self.supervisor, "get_config_dir", return_value=str(self.config)))
        self.enterContext(patch.object(self.supervisor, "exec_arguments", side_effect=self.exec_fixture))

    @staticmethod
    def exec_fixture(program, *_args, **_options):
        return [sys.executable, "-B", "-c", program]

    def args(self, program, *, session=SESSION, name="turn"):
        directory = self.root / name
        directory.mkdir(exist_ok=True)
        return SimpleNamespace(codex=program, role="sol", effort=None, session=session, cwd=str(self.root),
                               output=directory / "output", schema=None, prompt=self.prompt,
                               sid_out=directory / "sid")

    def test_resume_exit_before_confirmation_does_not_create_binding(self):
        for rc in (1, 0):
            with self.subTest(rc=rc):
                event = json.dumps({"type": "thread.compacted"})
                args = self.args(f"print({event!r}); raise SystemExit({rc})")
                status, _, metrics = self.supervisor.fallback(args, self.home)
                self.assertEqual((status, metrics["anomaly_reason"]),
                                 (1, "turn_failed") if rc else (75, "session_id_unconfirmed"))
                self.assertFalse(args.sid_out.exists())
                self.assertEqual(list((self.config / "pool-sessions").glob("*.json")), [])

    def test_resume_rejects_invalid_or_wrong_ids_without_spending_extension(self):
        state = adapters.SessionState(self.config, SESSION, self.root)
        state.begin("sol", resume=False)
        self.assertEqual([state.compact("sol"), state.compact("sol")], [0, 79])
        state.data.update(pending={"request_id": "old"}, grant={"decision": "deny"})
        state.save()
        before = state.path.read_bytes()
        marker = self.root / ".task-tmp" / "compaction-escalation.json"
        before_marker = marker.read_bytes()
        other = "87654321-4321-4321-4321-cba987654321"
        for reported in (other, "bad-id"):
            event = json.dumps({"type": "thread.started", "thread_id": reported})
            for program in (f"print({event!r})", f"import sys; print('session id: {reported}', file=sys.stderr)"):
                with self.subTest(program=program):
                    args = self.args(program)
                    status, _, metrics = self.supervisor.fallback(args, self.home)
                    self.assertEqual((status, metrics["anomaly_reason"]), (75, "session_id_mismatch"))
                    self.assertFalse(args.sid_out.exists())
                    self.assertEqual(state.path.read_bytes(), before)
                    self.assertEqual(marker.read_bytes(), before_marker)
                    self.assertEqual(list(state.directory.glob("*.json")), [state.path])

        event = json.dumps({"type": "thread.started", "thread_id": SESSION})
        program = f"import sys; print('session id: {SESSION.upper()}', file=sys.stderr); print({event!r})"
        args = self.args(program, session=SESSION.upper())
        self.assertEqual(self.supervisor.fallback(args, self.home)[0], 0)
        self.assertEqual(args.sid_out.read_text().strip().lower(), SESSION)
        self.assertEqual(state.resume_status("sol"), (0, 1))
        self.assertFalse(marker.exists())

    def test_concurrent_exec_resume_uses_case_insensitive_session_lock(self):
        ready = self.root / "ready"
        release = self.root / "release"
        event = json.dumps({"type": "thread.started", "thread_id": SESSION})
        first = self.args(f"""
from pathlib import Path
import time
Path({str(ready)!r}).touch()
while not Path({str(release)!r}).exists():
    time.sleep(0.02)
print({event!r})
""")
        second = self.args(f"print({event!r})", session=SESSION.upper(), name="other-turn")
        with ThreadPoolExecutor(max_workers=2) as executor:
            running = executor.submit(self.supervisor.fallback, first, self.home)
            try:
                deadline = time.monotonic() + 5
                while not ready.exists() and time.monotonic() < deadline and not running.done():
                    time.sleep(0.02)
                self.assertTrue(ready.exists())
                concurrent = executor.submit(self.supervisor.fallback, second, self.home)
                status, rollout, metrics = concurrent.result(timeout=5)
                self.assertEqual((status, rollout, metrics["anomaly_reason"]), (74, "", "session_busy"))
                self.assertFalse(second.sid_out.exists())
            finally:
                release.touch()
            self.assertEqual(running.result(timeout=5)[0], 0)
        self.assertEqual(self.supervisor.fallback(second, self.home)[0], 0)

    def test_watchdog_waits_for_tool_cleanup_after_group_leader_exits(self):
        ready = self.root / "tool-ready"
        cleaned = self.root / "tool-cleaned"
        tool = f"""
from pathlib import Path
import signal
import time

def terminate(*_):
    time.sleep(0.25)
    Path({str(cleaned)!r}).touch()
    raise SystemExit(0)

signal.signal(signal.SIGTERM, terminate)
Path({str(ready)!r}).touch()
time.sleep(4)
"""
        args = self.args(f"""
from pathlib import Path
import subprocess
import sys
import time
subprocess.Popen([sys.executable, "-B", "-c", {tool!r}])
while not Path({str(ready)!r}).exists():
    time.sleep(0.02)
print("tool ready", flush=True)
""", session=None)
        with patch.dict(os.environ, CODEX_IDLE_TIMEOUT_SEC="1", CODEX_MAX_WALL_SEC="3"):
            status, _, metrics = self.supervisor.fallback(args, self.home)
        self.assertEqual((status, metrics["anomaly_reason"]), (75, "idle_timeout"))
        self.assertTrue(cleaned.is_file())

    def test_malformed_jsonl_preserves_metrics_and_cleans_up_failed_process_group(self):
        ready = self.root / "tool-ready"
        cleaned = self.root / "tool-cleaned"
        tool = f"""
from pathlib import Path
import signal
import time

def terminate(*_):
    Path({str(cleaned)!r}).touch()
    raise SystemExit(0)

signal.signal(signal.SIGTERM, terminate)
Path({str(ready)!r}).touch()
time.sleep(5)
"""
        events = [
            {"type": "turn.completed", "usage": {"output_tokens": 12, "input_tokens": 30}},
            {"type": "item.completed", "item": ["invalid"]},
            {"type": "item.started", "item": {"type": "command_execution", "id": ["invalid"]}},
            {"type": "item.completed", "item": {
                "type": "command_execution", "id": {"invalid": True}, "aggregated_output": "ignored",
            }},
            {"type": "process.output_delta", "params": ["invalid"]},
            {"type": "process.output_delta", "params": {"item_id": ["invalid"], "delta": "ignored"}},
            {"type": "turn.completed", "usage": ["invalid"]},
            {"type": "process.output_delta", "process_id": "valid", "delta": "saved"},
        ]
        args = self.args(f"""
import json
from pathlib import Path
import subprocess
import sys
import time

subprocess.Popen([sys.executable, "-B", "-c", {tool!r}], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
while not Path({str(ready)!r}).exists():
    time.sleep(0.02)
for event in {events!r}:
    print(json.dumps(event))
raise SystemExit(7)
""", session=None)
        with patch.dict(os.environ, CODEX_IDLE_TIMEOUT_SEC="4", CODEX_MAX_WALL_SEC="5"):
            status, _, metrics = self.supervisor.fallback(args, self.home)
        self.assertEqual((status, metrics["anomaly_reason"]), (7, "turn_failed"))
        self.assertEqual((metrics["output_tokens"], metrics["input_tokens"]), (12, 30))
        self.assertEqual(metrics["suppressed_output_bytes"], len("saved"))
        self.assertTrue(cleaned.is_file())
        self.assertTrue(args.output.with_name("fallback_metrics.json").is_file())


class PoolSnapshotTests(unittest.TestCase):
    def test_snapshot_replaced_before_launch_or_socket_connect_is_retryable_without_fallback(self):
        pool = adapters.bbx_codex_pool
        with TemporaryDirectory() as directory:
            config = Path(directory)
            active = config / "active"
            other = config / "other"
            other.mkdir()
            active.symlink_to(other)
            with patch.object(pool.sys, "argv", [str(active / "runtime" / "bbx.py")]):
                startup = pool.run_request(config, "codex", config, {})
            (config / pool.STATE).write_text(json.dumps({"snapshot_root": str(other)}))
            with patch.object(pool, "start_pool", return_value=True):
                connect = pool.run_request(config, "codex", config, {})
        for result in (startup, connect):
            self.assertEqual((result["status"], result["fallback"], result["anomaly_reason"]),
                             (75, False, "pool_snapshot_stale"))

    def test_broker_returns_retry_when_the_snapshot_changes_after_handshake(self):
        pool = adapters.bbx_codex_pool
        request = {"token": "test", "action": "run", "snapshot_root": "another snapshot"}
        reader = SimpleNamespace(readline=AsyncMock(return_value=json.dumps(request).encode()))
        writer = Mock(drain=AsyncMock(), wait_closed=AsyncMock())
        broker = SimpleNamespace(token="test", stopping=False, run_turn=AsyncMock())
        asyncio.run(pool.Broker.session(broker, reader, writer))
        result = json.loads(writer.write.call_args.args[0])
        self.assertEqual((result["status"], result["fallback"], result["anomaly_reason"]),
                         (75, False, "pool_snapshot_stale"))
        broker.run_turn.assert_not_called()

    def test_same_config_from_another_plugin_snapshot_drains_and_restarts(self):
        pool = adapters.bbx_codex_pool
        with TemporaryDirectory() as directory:
            config = Path(directory)
            status = {"running": True, "stopping": False, "active_turns": 1, "config_revision": [1, 2, 3]}
            old = {**status, "snapshot_root": str(config / "previous")}
            current = {**status, "snapshot_root": pool.SNAPSHOT_ROOT, "active_turns": 0}
            with (patch.object(pool, "control", side_effect=[old, old, current, current]) as control,
                  patch.object(pool, "config_revision", return_value=status["config_revision"]),
                  patch.object(pool, "wait_for_exit", return_value=True) as wait,
                  patch.object(pool.subprocess, "Popen") as start):
                self.assertIs(pool.start_pool(config, "codex", config), False)
                self.assertIs(pool.start_pool(config, "codex", config), True)
            self.assertEqual(control.call_args_list, [
                call(config, "status"), call(config, "stop"), call(config, "status"), call(config, "status"),
            ])
            wait.assert_called_once_with(config, pool.STARTUP_SEC)
            start.assert_called_once()


class HandoffPromptTests(unittest.TestCase):
    def test_squad_lead_invocation_starts_with_lock_and_coordinator_approves_patch(self):
        marker = "[SUBAGENT_LOCK role=squad_lead task=<slice_id> wt=<wt_real> repo=<repo_real>]"
        for name in ("rules/WORKFLOWS.md", "agents/bbx-squad-lead.md"):
            with self.subTest(name=name):
                prompt = (ROOT / "plugin" / name).read_text(encoding="utf-8")
                self.assertIn(f"```text\n{marker}\n```", prompt)
                self.assertRegex(prompt, r"主控[^。]*人工 `ask`[^。]*执行")
        lead = (ROOT / "plugin/agents/bbx-squad-lead.md").read_text(encoding="utf-8")
        self.assertNotRegex(lead, r"(?m)^python3 .*bbx\.py update-spec")


class PreflightTests(unittest.TestCase):
    def test_explicit_codex_path_does_not_fall_back_to_path_or_standard_directories(self):
        with (patch.dict(os.environ, {"CODEX_BIN": "missing-codex"}),
              patch.object(adapters.shutil, "which", return_value=None) as which):
            with self.assertRaises(adapters._PreflightError) as err:
                adapters._codex_executable()
        self.assertEqual(err.exception.reason, "codex_cli_missing")
        which.assert_called_once_with(str(Path("missing-codex").absolute()))

    def test_non_login_search_covers_standard_bin_directories(self):
        with (patch.dict(os.environ), patch.object(adapters.Path, "home", return_value=Path("/fixture-home")),
              patch.object(adapters.shutil, "which", side_effect=[None, "/fixture-home/Library/pnpm/codex"]) as which):
            os.environ.pop("CODEX_BIN", None)
            self.assertEqual(adapters._find_codex(), "/fixture-home/Library/pnpm/codex")
        self.assertEqual(which.call_args_list[0].args, ("codex",))
        self.assertEqual(which.call_args_list[1].kwargs["path"].split(os.pathsep),
                         ["/opt/homebrew/bin", "/usr/local/bin", "/fixture-home/.volta/bin",
                          "/fixture-home/.bun/bin", "/fixture-home/.local/bin", "/fixture-home/Library/pnpm"])

    def test_nvm_and_fnm_find_newest_executable_with_sibling_bin_on_path(self):
        home = Path(self.enterContext(TemporaryDirectory())).resolve()
        managers = (
            (home / ".nvm/versions/node", "bin"),
            (home / "Library/Application Support/fnm/node-versions", "installation/bin"),
            (home / ".local/share/fnm/node-versions", "installation/bin"),
        )
        which = shutil.which
        with (patch.dict(os.environ, {"PATH": os.defpath}, clear=True),
              patch.object(adapters.Path, "home", return_value=home),
              patch.object(adapters.shutil, "which", side_effect=lambda name, **kw: (
                  None if name == "codex" else which(name, **kw)
              ))):
            for root, layout in managers:
                with self.subTest(root=root):
                    for version in ("v22.9.0", "v22.10.0", "v23.0.0"):
                        binary = root / version / layout / "codex"
                        binary.parent.mkdir(parents=True)
                        binary.write_text("#!/usr/bin/env bbx-fixture-node\n", encoding="utf-8")
                        binary.chmod(0o600 if version == "v23.0.0" else 0o700)
                        node = binary.with_name("bbx-fixture-node")
                        node.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                        node.chmod(0o700)
                    self.assertEqual(adapters._codex_executable(), str(root / "v22.10.0" / layout / "codex"))
                    shutil.rmtree(root)

    def test_symlinked_codex_resolves_realpath_while_keeping_shim_bin_on_path(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        target = root / "pkg/releases/0.170.0/bin/codex"
        target.parent.mkdir(parents=True)
        target.write_text("#!/usr/bin/env bbx-fixture-node\n", encoding="utf-8")
        target.chmod(0o700)
        shim_dir = root / "shim/bin"
        shim_dir.mkdir(parents=True)
        shim = shim_dir / "codex"
        shim.symlink_to(target)
        node = shim_dir / "bbx-fixture-node"
        node.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        node.chmod(0o700)

        repo = root / "repo"
        wt = root / "worker"
        repo.mkdir()
        wt.mkdir()
        seen_paths = []

        def fake_prepare(config, source, executable, proxy):
            self.assertEqual(executable, str(target))
            seen_paths.append(os.environ.get("PATH", "").split(os.pathsep))
            return root / "home"

        def fake_pool(config, executable, home, request):
            self.assertEqual(executable, str(target))
            seen_paths.append(os.environ.get("PATH", "").split(os.pathsep))
            return {"status": 0, "session_id": SESSION, "final": json.dumps(RECEIPT)}

        with (patch.dict(os.environ, {"PATH": os.defpath, "CODEX_BIN": str(shim)}, clear=True),
              patch.object(adapters.socket, "create_connection"),
              patch.object(adapters, "get_config_dir", return_value=str(root / "config")),
              patch.object(adapters, "prepare_home", side_effect=fake_prepare),
              patch.object(adapters.bbx_codex_pool, "run_request", side_effect=fake_pool),
              patch.object(adapters, "record")):
            resolved = adapters._codex_executable()
            self.assertEqual(resolved, str(target))
            turn = adapters.run_turn(adapters.TurnRequest("codex", "sol", str(wt), str(repo), "do work"))
        self.assertTrue(turn.ok)
        self.assertEqual(len(seen_paths), 2)
        for entries in seen_paths:
            self.assertIn(str(target.parent), entries)
            self.assertIn(str(shim_dir), entries)


class ProxyPreflightTests(unittest.TestCase):
    def test_uses_default_endpoint_and_closes_connection(self):
        with (patch.dict(os.environ, clear=True),
              patch.object(adapters.socket, "create_connection") as connect):
            self.assertEqual(adapters._proxy_preflight(), {
                "bind_host": defaults.DEFAULT_BBX_PROXY_HOST, "proxy_port": defaults.DEFAULT_BBX_PROXY_PORT,
            })
        connect.assert_called_once_with(
            (defaults.DEFAULT_BBX_PROXY_HOST, defaults.DEFAULT_BBX_PROXY_PORT),
            timeout=defaults.DEFAULT_PROXY_TCP_TIMEOUT_MS / 1000,
        )
        connect.return_value.__exit__.assert_called_once_with(None, None, None)

    def test_uses_ipv6_overrides_and_minimum_probe_timeout(self):
        with (patch.dict(os.environ, BBX_PROXY_HOST=" [::1] ", BBX_PROXY_PORT="65535", BBX_PROXY_TCP_TIMEOUT_MS="1"),
              patch.object(adapters.socket, "create_connection") as connect):
            self.assertEqual(adapters._proxy_preflight(), {"bind_host": "::1", "proxy_port": 65535})
        connect.assert_called_once_with(("::1", 65535), timeout=0.05)

    def test_rejects_invalid_proxy_config_before_connecting(self):
        for key, value in (("BBX_PROXY_HOST", "localhost"), ("BBX_PROXY_HOST", "0.0.0.0"),
                           ("BBX_PROXY_PORT", "0"), ("BBX_PROXY_PORT", "65536"), ("BBX_PROXY_PORT", "one"),
                           ("BBX_PROXY_TCP_TIMEOUT_MS", "0"), ("BBX_PROXY_TCP_TIMEOUT_MS", "0.5"),
                           ("BBX_PROXY_TCP_TIMEOUT_MS", "1" + "0" * 400)):
            with (self.subTest(key=key, value=value), patch.dict(os.environ, {key: value}, clear=True),
                  patch.object(adapters.socket, "create_connection") as connect,
                  self.assertRaises(adapters._PreflightError) as err):
                adapters._proxy_preflight()
            self.assertEqual((err.exception.reason, err.exception.exit_code), ("invalid_proxy_config", 75))
            connect.assert_not_called()

    def test_unreachable_port_returns_retryable_preflight_error(self):
        with (patch.dict(os.environ, clear=True),
              patch.object(adapters.socket, "create_connection", side_effect=TimeoutError("timed out")),
              self.assertRaises(adapters._PreflightError) as err):
            adapters._proxy_preflight()
        self.assertEqual((err.exception.reason, err.exception.exit_code), ("proxy_port_unreachable", 75))
        self.assertIn("timed out", str(err.exception))


class LedgerFixture:
    """In-memory event log with the frozen signatures and the projected public shape."""

    def __init__(self):
        self.logs = {}
        self.busy = False
        self.locks = 0

    @contextmanager
    def run_lock(self, repo_dir, run_id):
        self.locks += 1
        try:
            yield
        finally:
            self.locks -= 1

    @contextmanager
    def slice_lock(self, repo_dir, run_id, slice_id, *, blocking=False):
        if self.busy:
            raise bbx_ledger.LedgerError("SLICE_LOCK_BUSY", slice_id)
        yield

    def append_event(self, repo_dir, run_id, event):
        if event["type"] in {"run_created", "round_started", "slice_staged", "batch_landing_prepared", "batch_landed"}:
            if not self.locks:
                raise AssertionError("compare and append need one run lock")
        self.logs.setdefault(run_id, []).append(deepcopy(event))
        return event

    def read_events(self, repo_dir, run_id):
        return deepcopy(self.logs.get(run_id, []))

    def load_run_state(self, repo_dir, run_id, *, readonly=False):
        return bbx_ledger.project_run(self.read_events(repo_dir, run_id))

    def list_run_ids(self, repo_dir):
        return sorted(self.logs)

    def run_log_complete_offset(self, repo_dir, run_id):
        if not self.locks:
            raise AssertionError("the run state and its cursor need one run lock")
        return sum(len((json.dumps(event, ensure_ascii=False) + "\n").encode()) for event in self.logs[run_id])


class EngineTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.repo = self.root / "repo"
        subprocess.run(["git", "init", "--quiet", "--template=", str(self.repo)], check=True)
        self.wt = self.root / "slice"
        self.wt.mkdir()
        self.db = LedgerFixture()
        resources = self.enterContext(ExitStack())
        resources.enter_context(patch.object(bbx_git, "RUNS", self.root / "managed"))
        for name in ("append_event", "read_events", "load_run_state", "list_run_ids", "run_lock", "slice_lock",
                     "run_log_complete_offset"):
            resources.enter_context(patch.object(bbx_ledger, name, autospec=True, side_effect=getattr(self.db, name)))
        self.read_merge_from_disk = bbx_ledger.read_merge_records
        self.write_merge_to_disk = bbx_ledger.write_merge_record
        self.merge_records = resources.enter_context(patch.object(bbx_ledger, "read_merge_records", autospec=True,
                                                                 return_value=[]))
        self.write_merge = resources.enter_context(patch.object(bbx_ledger, "write_merge_record", autospec=True,
                                                               return_value=self.root / "merge.json"))
        self.instance = resources.enter_context(patch.object(bbx_ledger, "read_branch_instance", autospec=True,
                                                              return_value=INSTANCE))
        self.intent_source = resources.enter_context(patch.object(bbx_ledger, "read_intent_source", autospec=True,
                                                                   return_value=None))
        self.read_reviews = resources.enter_context(patch.object(bbx_ledger, "read_review_records", autospec=True,
                                                                  return_value=[]))
        self.write_review = resources.enter_context(patch.object(bbx_ledger, "write_review_record", autospec=True))
        self.child = resources.enter_context(patch.object(bbx_git, "child_create", autospec=True,
            return_value={"base_sha": BASE, "branch": "feat/demo", "target_ref": REF, "instance_id": INSTANCE,
                          "child_wt": str(self.root / "child")}))
        resources.enter_context(patch.object(bbx_git, "branch_ref", autospec=True, return_value=REF))
        self.create = resources.enter_context(patch.object(bbx_git, "create_slice_clone", autospec=True, return_value=self.wt))
        self.config = resources.enter_context(patch.object(bbx_git, "update_step_round_config", autospec=True))
        self.audit = resources.enter_context(patch.object(bbx_git, "import_and_audit_round", autospec=True))
        self.verify = resources.enter_context(patch.object(bbx_git, "run_verified_sandbox_cmd", autospec=True,
                                                          return_value={"ok": True, "exit_code": 0, "vacuous": False}))
        self.pin = resources.enter_context(patch.object(bbx_git, "pin_staged_ref", autospec=True))
        self.remove = resources.enter_context(patch.object(bbx_git, "remove_clone", autospec=True))
        self.salvage = resources.enter_context(patch.object(bbx_git, "salvage_step_commits", autospec=True,
                                                           return_value={"salvaged_count": 1, "salvaged_head_sha": TIP}))
        self.recast = resources.enter_context(patch.object(bbx_git, "recast_slice_clone", autospec=True,
                                                          return_value="refs/bbx/v9/recast/demo"))
        self.recast_notes = resources.enter_context(patch.object(bbx_git, "read_recast_notes_excerpt", autospec=True,
                                                                return_value=""))
        resources.enter_context(patch.object(bbx_git, "locked_step_repo", autospec=True,
                                             side_effect=lambda wt, blocking=True: self.step_repo(wt)))
        self.step_tip = resources.enter_context(patch.object(bbx_git, "step_tip", autospec=True, return_value=TIP))
        self.clean = resources.enter_context(patch.object(bbx_git, "check_clean_against_step_tip", autospec=True,
                                                         return_value=[]))
        self.turn = resources.enter_context(patch.object(bbx_rounds, "run_turn", autospec=True))
        self.turn.return_value = adapters.TurnResult(True, 0, "codex", "opaque-session", "completed",
                                                      summary=RECEIPT["summary"], assumptions=RECEIPT["assumptions"],
                                                      raw_text=json.dumps(RECEIPT), metrics={"tok_per_sec": 12})
        self.audit.return_value = {"ok": True, "pinned_oid": TIP, "delta_commits": [TIP], "full_commits": [TIP],
                                   "touched_paths": ["src/order.py"], "dirty_paths": [], "violations": [],
                                   "smell_warnings": []}
        resources.enter_context(patch.object(bbx_git, "receipt_git_stat", return_value="1 file changed"))

    @contextmanager
    def step_repo(self, wt):
        yield wt / ".task-tmp" / "step-repo.git"

    def cli(self, command, *args, ok=True, repo=True, stdin=""):
        output = StringIO()
        with redirect_stdout(output), patch("sys.stdin", StringIO(stdin)):
            code = bbx.main([command, *([str(self.repo)] if repo else []), *args])
        lines = output.getvalue().splitlines()
        self.assertEqual(len(lines), 1, output.getvalue())
        result = json.loads(lines[0])
        self.assertIs(result["ok"], ok, result)
        self.assertEqual(code, 0 if ok else 1, result)
        return result

    def init(self, *slices, run_id=RUN_ID, ok=True):
        return self.cli("batch-init", "--branch", "feat/demo", "--goal", "Fix totals", "--run-id", run_id,
                        "--slices", "-", stdin=json.dumps(slices), ok=ok)

    def events(self):
        return self.db.read_events(self.repo, RUN_ID)

    def merge_run(self, run_id, created_at, *, instance=INSTANCE, target=REF, landed=None):
        self.db.logs[run_id] = [{
            "type": "run_created", "run_id": run_id, "ts": created_at, "target_ref": target,
            "instance_id": instance, "base_sha": BASE, "planned_slices": [],
        }]
        if landed is not None:
            self.db.logs[run_id].append({"type": "batch_landed", "landed_oid": landed})

    def merge_entry(self, run_id, evidence):
        with self.db.run_lock(self.repo, run_id):
            return {"run_id": run_id, "created_at": self.db.logs[run_id][0]["ts"],
                    "ledger_offset": self.db.run_log_complete_offset(self.repo, run_id),
                    "has_merged_evidence": evidence}

    def test_manifest_retry_after_partial_creation_and_conflict(self):
        def create(repo, *, run_id, slice_id, base_sha, target_ref, scope=None):
            self.assertEqual([event["type"] for event in self.events()][0], "run_created")
            if slice_id == "billing":
                raise OSError("early clone failure")
            return self.wt

        manifest = ({"slice_id": "orders", "spec": SPEC}, "billing")
        self.create.side_effect = create
        self.init(*manifest, ok=False)
        self.assertEqual([event["type"] for event in self.events()], ["run_created", "slice_created"])
        self.assertEqual(self.events()[0]["instance_id"], INSTANCE)
        self.instance.return_value = OTHER_INSTANCE
        self.assertEqual(self.init(*manifest, ok=False)["reason"], "BRANCH_INSTANCE_MISMATCH")
        self.instance.return_value = INSTANCE
        self.create.side_effect = None
        path = self.root / "slices.json"
        path.write_text(json.dumps(manifest), encoding="utf-8")
        result = self.cli("batch-init", "--branch", "feat/demo", "--goal", "Fix totals", "--run-id", RUN_ID,
                          "--slices-file", str(path))
        self.assertEqual(result["run"]["planned_slices"], ["orders", "billing"])
        self.assertEqual(self.create.call_count, 3)
        self.init(*manifest)
        self.assertEqual(self.create.call_count, 3)
        conflict = self.init(*reversed(manifest), ok=False)
        self.assertEqual(conflict["reason"], "RUN_MANIFEST_CONFLICT")

    def test_manifest_retry_normalizes_legacy_empty_scope(self):
        self.init("orders")
        self.db.logs[RUN_ID][0]["slice_manifest"][0]["spec"] = {"scope": {}}
        self.db.logs[RUN_ID][0].pop("instance_id")
        self.assertIsNone(self.init("orders")["run"]["instance_id"])
        self.instance.assert_not_called()
        self.create.assert_called_once()

    def test_busy_lock_and_missing_spec_write_no_round(self):
        self.init("orders")
        before = self.events()
        self.db.busy = True
        busy = self.cli("run", RUN_ID, "orders", ok=False)
        self.assertEqual((busy["phase"], busy["reason"]), ("lock", "SLICE_LOCK_BUSY"))
        self.db.busy = False
        invalid = self.cli("run", RUN_ID, "orders", ok=False)
        self.assertEqual((invalid["phase"], invalid["reason"]), ("spec", "SPEC_INCOMPLETE"))
        self.assertEqual(invalid["missing"], ["intent", "scope", "verify_cmd"])
        self.assertEqual(self.events(), before)
        self.turn.assert_not_called()

    def test_full_run_freezes_spec_verifies_pinned_oid_and_stages_before_cleanup(self):
        self.init({"slice_id": "orders", **SPEC})

        def remove(repo, wt, *, expected_tip):
            self.assertEqual(self.events()[-1]["type"], "slice_staged")
            self.pin.assert_called_once_with(self.repo, RUN_ID, "orders", TIP)
            self.clean.assert_called_once()
            self.assertEqual(expected_tip, TIP)

        self.remove.side_effect = remove
        result = self.cli("run", RUN_ID, "orders", "--auto-stage", "--note", "first round",
                          "--findings", '[{"issue":"tax rounding"}]')
        self.assertTrue(result["staged"])
        self.assertEqual(result["staged_oid"], TIP)
        self.assertIn("tok_per_sec=12", result["board"])
        finished = self.events()[-2]
        self.assertEqual(finished["worker_receipt"], RECEIPT)
        self.assertEqual(finished["turn"], {"ok": True, "exit_code": 0})
        self.assertEqual(finished["metrics"], {"tok_per_sec": 12})
        self.assertNotIn("spec", finished)
        started = self.events()[-3]
        self.assertEqual(started["spec"], SPEC)
        self.assertEqual(started["findings"], [{"issue": "tax rounding"}])
        self.assertEqual(started["note"], "first round")
        self.assertEqual(result["spec"], SPEC)
        self.assertEqual(result["turn"]["raw_text"], json.dumps(RECEIPT))
        self.verify.assert_called_once_with(self.repo, pinned_oid=TIP, verify_cmd=SPEC["verify_cmd"])
        self.config.assert_called_once_with(self.wt, run_id=RUN_ID, slice_id="orders", round_id="r1", scope=SCOPE)
        request = self.turn.call_args.args[0]
        self.assertEqual(request.backend, adapters.DEFAULT_BACKEND)
        self.assertEqual(json.loads(request.prompt.split("\n\n", 1)[1]), {
            "run_id": RUN_ID, "slice_id": "orders", "round_id": "r1", "goal": "Fix totals",
            "base_sha": BASE, "expected_head_sha": BASE, "spec_version": 1, **SPEC,
            "findings": [{"issue": "tax rounding"}], "note": "first round",
        })
        for value in ("first round", "tax rounding", "Totals match", "Totals exclude tax", "Simplicity > speed",
                      "Correct totals", "src/order.py", "The frozen verify_cmd is the verification ceiling for this slice",
                      "independently reruns verify_cmd against the imported commit"):
            self.assertIn(value, request.prompt)
        self.assertNotIn("先拆后改", request.prompt)

    def test_round_finished_uses_shared_compaction_extension_cap(self):
        self.init({"slice_id": "orders", **SPEC})
        self.turn.return_value.metrics["compaction_extensions"] = 3

        with patch.object(defaults, "DEFAULT_MAX_SOL_EXTENSIONS", 2):
            self.cli("run", RUN_ID, "orders")

        finished = self.events()[-1]
        self.assertEqual(finished["type"], "round_finished")
        self.assertEqual(finished["compaction_extensions"], 2)

    def test_non_codex_turn_request_keeps_inline_worker_rules(self):
        self.init({"slice_id": "orders", "backend": "acp", "spec": SPEC})
        self.turn.return_value = adapters.TurnResult(True, 0, "acp", worker_state="completed")
        self.cli("run", RUN_ID, "orders")

        request = self.turn.call_args.args[0]
        self.assertEqual(request.backend, "acp")
        worker_rules = (RUNTIME / "prompts" / "WORKER_AGENTS.md").read_text(encoding="utf-8")
        self.assertTrue(request.prompt.endswith("\n\n" + worker_rules))

    def test_manual_and_automatic_stage_reject_spec_or_head_changes(self):
        self.init({"slice_id": "orders", "spec": SPEC})

        def change_spec(req):
            self.assertEqual(self.db.locks, 0)
            result = self.cli("update-spec", RUN_ID, "orders", "--patch", '{"intent":"Updated"}')
            self.assertEqual(result["spec_version"], 2)
            return adapters.TurnResult(True, 0, "codex", worker_state="completed")

        self.turn.side_effect = change_spec
        result = self.cli("run", RUN_ID, "orders", "--auto-stage", ok=False)
        self.assertEqual(result["reason"], "SPEC_VERSION_CONFLICT")
        started = next(event for event in self.events() if event["type"] == "round_started")
        self.assertEqual(started["spec"]["intent"], "Fix orders")
        self.assertEqual(self.cli("stage", RUN_ID, "orders", ok=False)["reason"], "SPEC_VERSION_CONFLICT")
        self.pin.assert_not_called()
        self.remove.assert_not_called()
        self.turn.side_effect = None
        self.cli("run", RUN_ID, "orders")
        self.step_tip.return_value = "d" * 40
        stale = self.cli("stage", RUN_ID, "orders", ok=False)
        self.assertEqual(stale["reason"], "STEP_HEAD_CONFLICT")
        self.step_tip.return_value = TIP
        self.assertTrue(self.cli("stage", RUN_ID, "orders")["staged"])

    def test_base_only_fake_green_or_zero_test_verification_cannot_stage(self):
        self.init({"slice_id": "orders", "spec": SPEC})
        audit = self.audit.return_value
        self.audit.return_value = {**audit, "pinned_oid": BASE, "delta_commits": [], "full_commits": []}
        empty = self.cli("run", RUN_ID, "orders", "--auto-stage", ok=False)
        self.assertEqual(empty["reason"], "NO_STEP_PROGRESS")
        self.verify.assert_not_called()
        self.audit.return_value = audit
        self.verify.return_value = {"ok": True, "vacuous": True, "exit_code": 0}
        bad = self.cli("run", RUN_ID, "orders", "--auto-stage", ok=False)
        self.assertEqual(bad["reason"], "VERIFY_VACUOUS")
        self.assertTrue(bad["verify"]["vacuous"])
        self.pin.assert_not_called()
        self.remove.assert_not_called()

    def test_nonzero_host_exit_cannot_stage_even_if_verify_ok_is_true(self):
        self.init({"slice_id": "orders", "spec": SPEC})
        self.verify.return_value = {"ok": True, "vacuous": False, "exit_code": 2}
        result = self.cli("run", RUN_ID, "orders", "--auto-stage", ok=False)
        self.assertEqual(result["reason"], "VERIFY_FAILED")
        self.pin.assert_not_called()

    def test_worker_completion_alone_does_not_override_fence(self):
        self.init({"slice_id": "orders", "spec": SPEC})
        self.audit.return_value = {"ok": False, "pinned_oid": TIP, "violations": ["protected path"]}
        result = self.cli("run", RUN_ID, "orders", "--auto-stage", ok=False)
        self.assertEqual(result["reason"], "FENCE_REJECTED")
        self.assertEqual(result["head_sha"], BASE)
        self.verify.assert_not_called()
        self.pin.assert_not_called()

    def test_interruption_salvages_and_continuation_can_verify_existing_commits(self):
        self.init({"slice_id": "orders", "backend": "acp", "spec": SPEC})
        self.turn.return_value = adapters.TurnResult(False, 75, "acp", "opaque/non-uuid", reason="idle_timeout",
                                                      can_retry_salvage=True)
        interrupted = self.cli("run", RUN_ID, "orders", "--auto-stage", ok=False)
        self.assertEqual((interrupted["reason"], interrupted["head_sha"]), ("idle_timeout", TIP))
        self.salvage.assert_called_once_with(self.repo, self.wt, run_id=RUN_ID, slice_id="orders", round_id="r1",
                                             base_sha=BASE, expected_head_sha=BASE, scope=SCOPE)
        self.audit.assert_not_called()
        self.remove.assert_not_called()
        self.audit.return_value["delta_commits"] = []
        self.turn.return_value = adapters.TurnResult(True, 0, "acp", "opaque/non-uuid", worker_state="completed")
        result = self.cli("run", RUN_ID, "orders", "--continue", "--expect-round", "r1", "--auto-stage")
        self.assertEqual((result["round_id"], result["staged_oid"]), ("r2", TIP))
        self.assertTrue(self.audit.call_args.kwargs["allow_zero_delta"])
        self.assertEqual(self.audit.call_args.kwargs["expected_head_sha"], TIP)
        self.assertEqual(self.turn.call_args.args[0].session_id, "opaque/non-uuid")

    def test_failed_turns_preserve_backend_diagnostics_without_host_checks(self):
        self.init({"slice_id": "orders", "spec": SPEC})
        for status, phase, reason in ((75, "preflight", "proxy_port_unreachable"),
                                      (74, "turn", "session_busy"), (70, "receipt", "receipt_invalid")):
            with self.subTest(reason=reason):
                self.turn.return_value = adapters.TurnResult(
                    False, status, "codex", phase=phase, reason=reason, detail="backend explanation",
                    can_retry_salvage=status in (74, 75),
                )
                result = self.cli("run", RUN_ID, "orders", "--auto-stage", ok=False)
                self.assertEqual((result["phase"], result["reason"], result["detail"]),
                                 (phase, reason, "backend explanation"))
                self.assertIsNone(result["audit"])
                self.assertIsNone(result["verify"])
                self.assertEqual(self.events()[-1]["reason"], reason)
        self.audit.assert_not_called()
        self.salvage.assert_not_called()
        self.verify.assert_not_called()
        self.pin.assert_not_called()

    def test_blocked_worker_with_no_commits_keeps_worker_reason(self):
        self.init({"slice_id": "orders", "spec": SPEC})
        self.salvage.return_value = {"salvaged_count": 0, "salvaged_head_sha": BASE}
        receipt = {**RECEIPT, "state": "blocked", "summary": "Need interface contract"}
        self.turn.return_value = adapters.TurnResult(
            True, 0, "codex", worker_state="blocked", raw_text=json.dumps(receipt), summary=receipt["summary"],
        )
        result = self.cli("run", RUN_ID, "orders", "--auto-stage", ok=False)
        self.assertEqual((result["phase"], result["reason"], result["detail"]),
                         ("worker", "WORKER_NOT_COMPLETED", receipt["summary"]))
        self.assertEqual(result["worker_receipt"], receipt)
        self.assertEqual(result["head_sha"], BASE)
        self.audit.assert_not_called()
        self.verify.assert_not_called()

    def test_continuation_preflight_failure_does_not_reverify_existing_head(self):
        self.init({"slice_id": "orders", "spec": SPEC})
        self.cli("run", RUN_ID, "orders")
        self.audit.reset_mock()
        self.verify.reset_mock()
        self.turn.return_value = adapters.TurnResult(
            False, 75, "codex", "opaque-session", phase="preflight", reason="proxy_port_unreachable",
            detail="proxy unreachable",
        )
        result = self.cli("run", RUN_ID, "orders", "--continue", "--auto-stage", ok=False)
        self.assertEqual((result["phase"], result["reason"], result["head_sha"], result["session_id"]),
                         ("preflight", "proxy_port_unreachable", TIP, "opaque-session"))
        self.audit.assert_not_called()
        self.verify.assert_not_called()
        self.pin.assert_not_called()

    def test_continuation_recovers_crashed_round_using_missing_fields_from_slice(self):
        self.init({"slice_id": "orders", "backend": "acp", "spec": SPEC})
        with self.db.run_lock(self.repo, RUN_ID):
            self.db.append_event(self.repo, RUN_ID, {"type": "round_started", "slice_id": "orders", "round_id": "r1",
                                                    "session_id": "session/crashed"})
        self.audit.return_value["delta_commits"] = []
        self.turn.return_value = adapters.TurnResult(True, 0, "acp", "session/crashed", worker_state="completed")

        result = self.cli("run", RUN_ID, "orders", "--continue", "--expect-round", "r1")
        self.assertEqual(result["round_id"], "r2")
        self.salvage.assert_called_once_with(self.repo, self.wt, run_id=RUN_ID, slice_id="orders", round_id="r1",
                                             base_sha=BASE, expected_head_sha=BASE, scope=SCOPE)
        recovered = next(event for event in self.events() if event["type"] == "round_finished")
        self.assertEqual((recovered["backend"], recovered["session_id"], recovered["reason"]),
                         ("acp", "session/crashed", "TURN_INTERRUPTED"))
        self.assertEqual(self.turn.call_args.args[0].session_id, "session/crashed")

    def test_empty_scope_is_deferred_until_spec_is_populated(self):
        self.init({"slice_id": "orders", "scope": {}})
        self.assertIsNone(self.create.call_args.kwargs["scope"])

    def test_blocked_override_salvages_without_staging_and_resumes_same_backend(self):
        self.init({"slice_id": "orders", "spec": SPEC})
        self.turn.return_value = adapters.TurnResult(
            True, 0, "acp", "session/override", "blocked", summary="Need a contract",
        )
        blocked = self.cli("run", RUN_ID, "orders", "--backend", "acp", "--auto-stage", ok=False)
        self.assertEqual((blocked["reason"], blocked["head_sha"]), ("WORKER_NOT_COMPLETED", TIP))
        self.assertFalse(blocked["staged"])
        self.pin.assert_not_called()
        self.verify.assert_not_called()
        self.assertEqual(self.cli("stage", RUN_ID, "orders", ok=False)["reason"], "NO_VERIFIED_ROUND")
        self.assertEqual(self.cli("run", RUN_ID, "orders", "--continue", "--backend", "codex", ok=False)["reason"],
                         "BACKEND_CONFLICT")
        self.turn.return_value = adapters.TurnResult(True, 0, "acp", "session/override", "completed")
        self.audit.return_value["delta_commits"] = []
        resumed = self.cli("run", RUN_ID, "orders", "--continue", "--auto-stage")
        self.assertEqual((resumed["round_id"], resumed["staged_oid"]), ("r2", TIP))
        request = self.turn.call_args.args[0]
        self.assertEqual((request.backend, request.session_id), ("acp", "session/override"))
        self.assertEqual(self.audit.call_args.kwargs["expected_head_sha"], TIP)

    def test_unimported_cleanup_refs_warn_after_staging(self):
        self.init({"slice_id": "orders", "spec": SPEC})
        self.remove.side_effect = SchemaError("UNIMPORTED_STEP_REFS", "Step refs retained for recovery", 64)
        result = self.cli("run", RUN_ID, "orders", "--auto-stage")
        self.assertEqual((result["staged"], result["staged_oid"]), (True, TIP))
        self.assertEqual(result["warnings"][0]["reason"], "UNIMPORTED_STEP_REFS")
        self.assertTrue(self.wt.is_dir())

    def test_cleanup_error_keeps_staged_result_and_does_not_retry_internal_type_error(self):
        self.init({"slice_id": "orders", "spec": SPEC})
        self.remove.side_effect = TypeError("cleanup implementation failed")
        result = self.cli("run", RUN_ID, "orders", "--auto-stage")
        self.remove.assert_called_once_with(self.repo, self.wt, expected_tip=TIP)
        self.assertEqual(result["warnings"], [{"reason": "CLONE_CLEANUP_FAILED", "detail": "cleanup implementation failed"}])
        self.assertEqual((result["staged"], result["staged_oid"]), (True, TIP))
        self.assertTrue(self.wt.is_dir())

    def test_invalid_receipt_is_saved_once_in_round_finished(self):
        self.init({"slice_id": "orders", "spec": SPEC})
        raw = '{"state":"completed","summary":"Missing assumptions"}'
        self.turn.return_value = adapters.TurnResult(False, 70, "codex", raw_text=raw,
                                                     phase="receipt", reason="receipt_invalid")
        self.cli("run", RUN_ID, "orders", ok=False)
        finished = self.events()[-1]
        self.assertEqual((finished["reason"], finished["worker_receipt"]), ("receipt_invalid", raw))
        self.assertEqual(finished["turn"], {"ok": False, "exit_code": 70})

    def test_raised_interrupt_records_host_salvage(self):
        self.init({"slice_id": "orders", "spec": SPEC})
        self.turn.side_effect = KeyboardInterrupt
        result = self.cli("run", RUN_ID, "orders", ok=False)
        self.assertEqual((result["reason"], result["salvage"]["salvaged_count"]), ("TURN_INTERRUPTED", 1))
        self.assertEqual(self.events()[-1]["type"], "round_finished")

    def test_landing_reconciles_real_ref_after_crash_without_second_replay(self):
        self.init({"slice_id": "orders", "spec": SPEC})
        self.assertEqual(self.cli("land-batch", RUN_ID, ok=False)["missing"], ["orders"])
        self.cli("run", RUN_ID, "orders")
        self.cli("stage", RUN_ID, "orders")
        plan = {"current_tip": BASE, "landed_oid": LANDED, "slice_heads": {"orders": LANDED},
                "commit_map": [{"slice_id": "orders", "source_oid": TIP, "landed_oid": LANDED}]}

        def replay_locked(*args, **kwargs):
            self.assertGreater(self.db.locks, 0)
            return plan

        def advance_locked(*args, **kwargs):
            self.assertGreater(self.db.locks, 0)
            raise OSError("crash")

        with (patch.object(bbx_git, "prepare_and_replay_batch", autospec=True, side_effect=replay_locked) as replay,
              patch.object(bbx_delivery, "_branch_tip", return_value=LANDED),
              patch.object(bbx_git, "advance_target_branch", autospec=True, side_effect=advance_locked) as advance):
            self.cli("land-batch", RUN_ID, ok=False)
            self.assertEqual(self.events()[-1]["type"], "batch_landing_prepared")
            landed = self.cli("land-batch", RUN_ID)
            self.assertEqual(landed["commit_map"], plan["commit_map"])
            self.assertEqual(self.events()[-1]["type"], "batch_landed")
            replay.assert_called_once_with(self.repo, run_id=RUN_ID, target_ref=REF, base_sha=BASE,
                                           slices=[{"slice_id": "orders", "staged_oid": TIP, "commits": [TIP],
                                                    "touched_paths": ["src/order.py"]}], expected_instance_id=INSTANCE)
            advance.assert_called_once_with(self.repo, REF, BASE, LANDED, expected_instance_id=INSTANCE)

    def test_landing_retries_lock_contention_and_replays_after_competing_advance(self):
        self.init({"slice_id": "orders", "spec": SPEC})
        self.cli("run", RUN_ID, "orders")
        self.cli("stage", RUN_ID, "orders")
        competing, replayed = "d" * 40, "e" * 40

        def plan(old, new):
            return {"current_tip": old, "landed_oid": new, "slice_heads": {"orders": new},
                    "commit_map": [{"slice_id": "orders", "source_oid": TIP, "landed_oid": new}]}

        locked = subprocess.CalledProcessError(128, ["git", "update-ref"], stderr=b"fatal: cannot lock ref")
        race = subprocess.CalledProcessError(128, ["git", "update-ref"])
        with (patch.object(bbx_git, "prepare_and_replay_batch", side_effect=[plan(BASE, LANDED), plan(competing, replayed)]),
              patch.object(bbx_git, "advance_target_branch", side_effect=[locked, race, None]) as advance,
              patch.object(bbx_delivery, "_branch_tip", side_effect=[BASE, competing, competing]),
              patch.object(bbx_delivery, "_is_ancestor", return_value=False), patch.object(bbx_delivery.time, "sleep")):
            result = self.cli("land-batch", RUN_ID)
        self.assertEqual(result["landed_oid"], replayed)
        self.assertEqual(advance.call_args_list, [call(self.repo, REF, BASE, LANDED, expected_instance_id=INSTANCE)] * 2
                         + [call(self.repo, REF, competing, replayed, expected_instance_id=INSTANCE)])

        self.db.logs[RUN_ID].pop()  # Retry the prepared update with a persistent lock.
        with (patch.object(bbx_delivery, "_branch_tip", return_value=competing),
              patch.object(bbx_delivery, "_is_ancestor", return_value=False), patch.object(bbx_delivery.time, "sleep") as sleep,
              patch.object(bbx_git, "advance_target_branch", side_effect=locked) as advance):
            self.cli("land-batch", RUN_ID, ok=False)
        self.assertEqual((advance.call_count, sleep.call_count), (4, 3))
        self.assertEqual(self.events()[-1]["type"], "batch_landing_prepared")

    def test_pending_landing_replays_on_competing_tip_or_reconciles_ancestor(self):
        other, replayed = "d" * 40, "e" * 40
        for already_ancestor in (False, True):
            with self.subTest(already_ancestor=already_ancestor):
                self.db.logs.clear()
                self.init({"slice_id": "orders", "spec": SPEC})
                self.cli("run", RUN_ID, "orders")
                self.cli("stage", RUN_ID, "orders")
                prior = {"current_tip": BASE, "landed_oid": LANDED, "slice_heads": {"orders": LANDED},
                         "commit_map": [{"slice_id": "orders", "source_oid": TIP, "landed_oid": LANDED}]}
                replacement = {**prior, "current_tip": other, "landed_oid": replayed,
                               "slice_heads": {"orders": replayed},
                               "commit_map": [{**prior["commit_map"][0], "landed_oid": replayed}]}
                with self.db.run_lock(self.repo, RUN_ID):
                    bbx_rounds._event(self.repo, RUN_ID, "batch_landing_prepared", target_ref=REF, **prior)
                with (patch.object(bbx_delivery, "_branch_tip", return_value=other),
                      patch.object(bbx_delivery, "_is_ancestor", return_value=already_ancestor),
                      patch.object(bbx_git, "prepare_and_replay_batch", return_value=replacement) as replay,
                      patch.object(bbx_git, "advance_target_branch") as advance):
                    result = self.cli("land-batch", RUN_ID)
                self.assertEqual(result["landed_oid"], LANDED if already_ancestor else replayed)
                self.assertEqual([e["type"] for e in self.events()].count("batch_landing_prepared"),
                                 1 if already_ancestor else 2)
                if already_ancestor:
                    replay.assert_not_called()
                    advance.assert_not_called()
                else:
                    replay.assert_called_once()
                    advance.assert_called_once_with(self.repo, REF, other, replayed, expected_instance_id=INSTANCE)

    def test_merge_main_includes_all_ancestral_landed_runs(self):
        self.merge_run("z-first", "2026-11-25T03:00:00Z", landed=TIP)
        self.merge_run("a-second", "2026-11-25T05:00:00+01:00", landed=TIP)
        self.merge_run("different-branch", "2026-11-25T02:00:00Z", target="refs/heads/feat/other", landed=TIP)
        self.merge_run("different-instance", "2026-11-25T02:00:00Z", instance=OTHER_INSTANCE, landed=TIP)
        self.merge_run("unlanded", "2026-11-25T06:00:00Z")
        entries = [self.merge_entry("z-first", True), self.merge_entry("a-second", True),
                   self.merge_entry("unlanded", False)]
        runs = [entry["run_id"] for entry in entries]
        intent = {"kind": "user_confirmed", "excerpt": "audit text"}
        self.intent_source.return_value = intent
        reviews = [{"review_id": "rev_a", "instance_id": INSTANCE, "ts": "2026-11-25T04:00:00Z"},
                   {"review_id": "rev_z", "instance_id": INSTANCE, "ts": "2026-11-25T03:00:00Z"}]
        self.read_reviews.return_value = [*reviews, reviews[0]]
        merged_at = "2026-11-25T07:00:00+00:00"
        order = []
        pending = self.root / f".{LANDED}.pending"

        def advance(*args, **kwargs):
            self.assertEqual(self.db.locks, 0)
            self.assertEqual(json.loads(pending.read_text()), {
                "verified_sha": LANDED, "target_ref": REF, "main_before": BASE, "main_after": LANDED,
                "instance_id": INSTANCE, "merged_at": merged_at, "intent_source": intent,
                "runs": runs, "run_entries": entries, "reviews": ["rev_z", "rev_a"],
            })
            self.write_merge.assert_not_called()
            order.append("advance")
            return {"main_before": BASE, "main_after": LANDED, "target_ref": REF}

        def record(*args, **kwargs):
            self.assertTrue(pending.is_file())
            order.append("record")
            return self.root / "merge.json"

        def cleanup(*args, **kwargs):
            self.assertFalse(pending.exists())
            self.assertEqual(kwargs["expected_instance_id"], INSTANCE)
            order.append("cleanup")

        self.write_merge.side_effect = record
        with (patch.object(bbx_ledger, "merges_dir", return_value=self.root),
              patch.object(bbx_ledger, "_utc_now", return_value=merged_at),
              patch.object(bbx_delivery, "_branch_tip", side_effect=[BASE, LANDED]),
              patch.object(bbx_delivery, "require_direct_branch"), patch.object(bbx_delivery, "_git_ref_oid", return_value=LANDED),
              patch.object(bbx_delivery, "_is_ancestor", side_effect=lambda repo, ancestor, tip: tip == LANDED),
              patch.object(bbx_delivery, "_merge_run_trailers", return_value=set()),
              patch.object(bbx_git, "merge_child_to_main", autospec=True, side_effect=advance) as merge,
              patch.object(bbx_delivery, "_cleanup_merged_child", side_effect=cleanup)):
            result = self.cli("merge-main", "feat/demo", LANDED, "--cleanup")
        self.assertEqual(result["run_ids"], runs)
        self.assertEqual(result["merge_telemetry"], {
            "intent_source_kind": "user_confirmed", "instance_bound": True, "runs_landed": 2,
            "runs_unlanded": 1, "reviews_bound": 2, "pending_reentry": False,
        })
        self.assertEqual(order, ["advance", "record", "cleanup"])
        merge.assert_called_once_with(self.repo, "feat/demo", LANDED, cleanup=False,
                                      expected_main_before=BASE, expected_instance_id=INSTANCE)
        self.intent_source.assert_called_once_with(self.repo, REF, expected_instance_id=INSTANCE)
        self.read_reviews.assert_called_once_with(self.repo, target_ref=REF, instance_id=INSTANCE)
        self.write_merge.assert_called_once_with(self.repo, verified_sha=LANDED, target_ref=REF,
                                                main_before=BASE, main_after=LANDED, run_ids=runs, run_entries=entries,
                                                instance_id=INSTANCE, merged_at=merged_at, intent_source=intent,
                                                reviews=["rev_z", "rev_a"], canonical_order=True)

    def test_merge_main_recovers_pending_runs_even_if_child_ref_is_gone(self):
        self.intent_source.return_value = {"instance_id": OTHER_INSTANCE, "kind": "chief_summarized"}
        pending = self.root / f".{LANDED}.pending"
        pending.write_text(json.dumps({"verified_sha": LANDED, "target_ref": REF, "main_before": BASE,
                                       "main_after": LANDED, "runs": ["recorded"]}))
        merged_at = "2026-11-25T07:00:00+00:00"
        with (patch.object(bbx_ledger, "merges_dir", return_value=self.root),
              patch.object(bbx_ledger, "_utc_now", return_value=merged_at),
              patch.object(bbx_delivery, "_branch_tip", return_value=TIP),
              patch.object(bbx_delivery, "_is_ancestor", return_value=True),
              patch.object(bbx_delivery, "require_direct_branch") as require_direct,
              patch.object(bbx_delivery, "_git_ref_oid", return_value="") as child_tip,
              patch.object(bbx_delivery, "_merge_run_trailers", return_value=set()),
              patch.object(bbx_git, "merge_child_to_main") as merge):
            result = self.cli("merge-main", "feat/demo", LANDED)
        require_direct.assert_called_once_with(str(self.repo), MAIN_REF)
        self.instance.assert_not_called()
        child_tip.assert_not_called()
        merge.assert_not_called()
        self.write_merge.assert_called_once_with(self.repo, verified_sha=LANDED, target_ref=REF,
                                                main_before=BASE, main_after=LANDED, run_ids=["recorded"], run_entries=[],
                                                instance_id=None, merged_at=merged_at, intent_source=None, reviews=[],
                                                canonical_order=True)
        self.assertEqual(result["run_ids"], ["recorded"])
        self.assertTrue(result["merge_telemetry"]["pending_reentry"])
        self.assertFalse(pending.exists())

    def test_merge_main_skips_recorded_runs_and_pruned_commits(self):
        self.instance.return_value = None
        pruned_oid = "d" * 40
        prior = {"verified_sha": LANDED, "target_ref": REF, "main_before": BASE, "main_after": LANDED,
                 "run_ids": ["recorded"]}
        self.merge_records.return_value = [prior]
        for index, (run_id, oid) in enumerate((("recorded", BASE), ("pruned", pruned_oid), ("eligible", TIP))):
            self.merge_run(run_id, f"2026-11-25T0{index}:00:00Z", instance=None, landed=oid)

        merged_at = "2026-11-25T07:00:00+00:00"
        with (patch.object(bbx_ledger, "merges_dir", return_value=self.root),
              patch.object(bbx_ledger, "_utc_now", return_value=merged_at),
              patch.object(bbx_delivery, "_branch_tip", return_value=LANDED), patch.object(bbx_delivery, "require_direct_branch"),
              patch.object(bbx_delivery, "_git_is_ancestor", side_effect=lambda repo, ancestor, tip: ancestor != pruned_oid) as ancestry,
              patch.object(bbx_delivery, "_merge_run_trailers", return_value=set()),
              patch.object(bbx_git, "merge_child_to_main", autospec=True) as merge):
            result = self.cli("merge-main", "feat/demo", LANDED)
        merge.assert_not_called()
        self.assertEqual(result["run_ids"], ["eligible"])
        self.assertEqual(ancestry.call_count, 2)
        self.write_merge.assert_called_once_with(self.repo, verified_sha=LANDED, target_ref=REF, main_before=BASE,
                                                main_after=LANDED, run_ids=["recorded", "eligible"],
                                                run_entries=[self.merge_entry("recorded", True),
                                                             self.merge_entry("eligible", True)],
                                                instance_id=None, merged_at=merged_at, intent_source=None, reviews=[],
                                                canonical_order=True)

    def test_merge_main_preserves_legacy_membership_when_the_run_ledger_is_restored(self):
        self.instance.return_value = None
        self.merge_records.side_effect = self.read_merge_from_disk
        self.write_merge.side_effect = self.write_merge_to_disk
        historical = self.root / f"{TIP}.json"
        historical.write_text(json.dumps({"verified_sha": TIP, "target_ref": REF,
                                          "main_before": BASE, "main_after": TIP, "run_ids": ["restored"]}))
        with (patch.object(bbx_ledger, "merges_dir", return_value=self.root),
              patch.object(bbx_delivery, "_branch_tip", side_effect=[TIP, TIP, LANDED]),
              patch.object(bbx_delivery, "require_direct_branch"), patch.object(bbx_delivery, "_git_ref_oid", return_value=LANDED),
              patch.object(bbx_delivery, "_is_ancestor", side_effect=lambda repo, a, b: a == TIP and b == LANDED),
              patch.object(bbx_delivery, "_merge_run_trailers", return_value=set()),
              patch.object(bbx_git, "merge_child_to_main", autospec=True,
                           return_value={"main_before": TIP, "main_after": LANDED, "target_ref": REF})):
            self.cli("merge-main", "feat/demo", TIP)
            upgraded = json.loads(historical.read_text())
            self.assertEqual((upgraded["schema"], upgraded["runs"], upgraded["run_entries"]),
                             ("bbx.merge.v2", ["restored"], []))

            self.merge_run("restored", "2026-11-25T02:00:00Z", instance=None, landed=TIP)
            self.merge_run("new", "2026-11-25T03:00:00Z", instance=None, landed=LANDED)
            later = self.cli("merge-main", "feat/demo", LANDED)
        self.assertEqual(later["run_ids"], ["new"])
        self.assertEqual(json.loads(Path(later["merge_record"]).read_text())["run_entries"],
                         [self.merge_entry("new", True)])

    def test_merge_cas_rewrites_pending_interval_once_before_fast_forward(self):
        for error in ("MAIN_MOVED", "BRANCH_CAS_FAILED"):
            with self.subTest(error=error):
                self.merge_run("trailer", "2026-11-25T03:00:00Z")
                pending = self.root / f".{LANDED}.pending"
                attempts = []

                def advance(repo, branch, verified_sha, *, cleanup, expected_main_before, expected_instance_id):
                    snapshot = json.loads(pending.read_text())
                    attempts.append(snapshot)
                    self.assertEqual(snapshot["main_before"], expected_main_before)
                    self.assertEqual(expected_instance_id, INSTANCE)
                    if len(attempts) == 1:
                        raise SchemaError(error, "concurrent main advance", 78)
                    return {"main_before": expected_main_before, "main_after": verified_sha, "target_ref": REF}

                with (patch.object(bbx_ledger, "merges_dir", return_value=self.root),
                      patch.object(bbx_delivery, "_branch_tip", side_effect=[BASE, TIP, LANDED]),
                      patch.object(bbx_delivery, "require_direct_branch"), patch.object(bbx_delivery, "_git_ref_oid", return_value=LANDED),
                      patch.object(bbx_delivery, "_is_ancestor",
                                   side_effect=lambda repo, ancestor, tip: ancestor in (BASE, TIP) and tip == LANDED),
                      patch.object(bbx_delivery, "_merge_run_trailers",
                                   side_effect=lambda repo, before, verified: {"trailer"} if before == BASE else set()),
                      patch.object(bbx_git, "merge_child_to_main", autospec=True, side_effect=advance) as merge):
                    result = self.cli("merge-main", "feat/demo", LANDED)
                self.assertEqual([snapshot["main_before"] for snapshot in attempts], [BASE, TIP])
                self.assertEqual([snapshot["run_entries"][0]["has_merged_evidence"] for snapshot in attempts],
                                 [True, False])
                self.assertEqual(attempts[0]["merged_at"], attempts[1]["merged_at"])
                self.assertEqual((result["main_before"], merge.call_count), (TIP, 2))
                self.assertEqual(result["merge_telemetry"]["runs_unlanded"], 1)
                self.assertEqual(self.write_merge.call_args.kwargs["main_before"], TIP)
                self.assertFalse(pending.exists())

    def test_merge_cas_refuses_divergent_main_and_stops_after_one_retry(self):
        diverged = "d" * 40
        for actual, reason, attempts in ((diverged, "NON_FAST_FORWARD", 1), (TIP, "BRANCH_CAS_FAILED", 2)):
            with self.subTest(reason=reason):
                with (patch.object(bbx_ledger, "merges_dir", return_value=self.root),
                      patch.object(bbx_delivery, "_branch_tip", side_effect=[BASE, actual, actual]),
                      patch.object(bbx_delivery, "require_direct_branch"), patch.object(bbx_delivery, "_git_ref_oid", return_value=LANDED),
                      patch.object(bbx_delivery, "_is_ancestor",
                                   side_effect=lambda repo, ancestor, tip: ancestor in (BASE, TIP) and tip == LANDED),
                      patch.object(bbx_delivery, "_merge_run_trailers", return_value=set()),
                      patch.object(bbx_git, "merge_child_to_main", autospec=True,
                                   side_effect=SchemaError("BRANCH_CAS_FAILED", "CAS lost", 78)) as merge):
                    failure = self.cli("merge-main", "feat/demo", LANDED, ok=False)
                self.assertEqual((failure["reason"], merge.call_count), (reason, attempts))
                self.write_merge.assert_not_called()

    def test_merge_cas_recovers_original_interval_when_main_already_contains_verified(self):
        subsequent = "d" * 40
        intent = {"kind": "chief_summarized", "excerpt": "frozen"}
        self.intent_source.return_value = intent
        pending = self.root / f".{LANDED}.pending"

        def race(*args, **kwargs):
            frozen.update(json.loads(pending.read_text()))
            self.merge_run("late", "2026-11-25T03:00:00Z")
            raise SchemaError("MAIN_MOVED", "another actor sped ahead", 78)

        frozen = {}
        with (patch.object(bbx_ledger, "merges_dir", return_value=self.root),
              patch.object(bbx_delivery, "_branch_tip", side_effect=[BASE, subsequent]),
              patch.object(bbx_delivery, "require_direct_branch"), patch.object(bbx_delivery, "_git_ref_oid", return_value=LANDED),
              patch.object(bbx_delivery, "_is_ancestor",
                           side_effect=lambda repo, ancestor, tip: (ancestor, tip) in
                           [(BASE, LANDED), (LANDED, subsequent)]),
              patch.object(bbx_delivery, "_merge_run_trailers", return_value={"late"}),
              patch.object(bbx_git, "merge_child_to_main", autospec=True, side_effect=race) as merge):
            result = self.cli("merge-main", "feat/demo", LANDED)
        merge.assert_called_once()
        saved = self.write_merge.call_args.kwargs
        self.assertEqual((result["main_before"], saved["merged_at"], saved["intent_source"]),
                         (BASE, frozen["merged_at"], intent))
        self.assertEqual(saved["run_entries"], [self.merge_entry("late", True)])
        self.assertFalse(pending.exists())

    def test_merge_reentry_after_record_failure_uses_pending_identity_intent_and_late_evidence(self):
        self.merge_run("late-land", "2026-11-25T03:00:00Z")
        source = {"kind": "autopilot_accepted", "excerpt": "first intent"}
        self.intent_source.return_value = source
        self.write_merge.side_effect = OSError("record interrupted")
        pending = self.root / f".{LANDED}.pending"
        with (patch.object(bbx_ledger, "merges_dir", return_value=self.root),
              patch.object(bbx_delivery, "_branch_tip", side_effect=[BASE, LANDED, LANDED]),
              patch.object(bbx_delivery, "require_direct_branch"), patch.object(bbx_delivery, "_git_ref_oid", return_value=LANDED),
              patch.object(bbx_delivery, "_is_ancestor", side_effect=lambda repo, a, b: (a, b) in ((BASE, LANDED), (TIP, LANDED))),
              patch.object(bbx_delivery, "_merge_run_trailers", return_value=set()),
              patch.object(bbx_git, "merge_child_to_main", autospec=True,
                           return_value={"main_before": BASE, "main_after": LANDED, "target_ref": REF}) as merge):
            self.cli("merge-main", "feat/demo", LANDED, ok=False)
            frozen = json.loads(pending.read_text())
            self.assertFalse(frozen["run_entries"][0]["has_merged_evidence"])
            self.db.logs["late-land"].append({"type": "batch_landed", "landed_oid": TIP})
            self.instance.return_value = OTHER_INSTANCE
            self.intent_source.return_value = {"kind": "none"}
            self.write_merge.side_effect = self.write_merge_to_disk
            recovered = self.cli("merge-main", "feat/demo", LANDED)
        merge.assert_called_once()
        self.instance.assert_called_once_with(self.repo, REF)
        self.intent_source.assert_called_once_with(self.repo, REF, expected_instance_id=INSTANCE)
        self.assertFalse(pending.exists())
        record = json.loads(Path(recovered["merge_record"]).read_text())
        self.assertEqual((record["instance_id"], record["intent_source"], record["main_before"], record["merged_at"]),
                         (INSTANCE, source, BASE, frozen["merged_at"]))
        self.assertEqual(record["run_entries"], [self.merge_entry("late-land", True)])
        self.assertEqual(recovered["merge_telemetry"], {
            "intent_source_kind": "autopilot_accepted", "instance_bound": True, "runs_landed": 1,
            "runs_unlanded": 0, "reviews_bound": 0, "pending_reentry": True,
        })

    def test_merge_snapshot_uses_cursors_from_earlier_merges_and_sorts_late_additions(self):
        old_tip = "d" * 40
        later = "e" * 40
        for run_id in ("unchanged", "progressed", "promoted", "already-merged"):
            self.merge_run(run_id, "2026-11-25T02:00:00Z")
        earlier_entries = [self.merge_entry(run_id, run_id == "already-merged") for run_id in self.db.logs]
        stale_cursor = {**self.merge_entry("unchanged", False), "ledger_offset": 0}
        self.db.logs["progressed"].append({"type": "run_abandoned"})
        self.merge_run("new", "2026-11-25T04:00:00Z", landed=later)
        self.merge_run("other-instance", "2026-11-25T05:00:00Z", instance=OTHER_INSTANCE)
        self.read_reviews.return_value = [
            {"review_id": "recorded", "instance_id": INSTANCE, "ts": "2026-11-25T01:00:00Z"},
            {"review_id": "z-review", "instance_id": INSTANCE, "ts": "2026-11-25T03:00:00Z"},
            {"review_id": "foreign", "instance_id": OTHER_INSTANCE, "ts": "2026-11-25T04:00:00Z"},
        ]
        chain = [BASE, old_tip, TIP, LANDED, later]
        self.merge_records.side_effect = self.read_merge_from_disk
        self.write_merge.side_effect = self.write_merge_to_disk
        with (patch.object(bbx_ledger, "merges_dir", return_value=self.root),
              patch.object(bbx_delivery, "_branch_tip", side_effect=[TIP, LANDED, later, later]),
              patch.object(bbx_delivery, "require_direct_branch"), patch.object(bbx_delivery, "_git_ref_oid", return_value=LANDED),
              patch.object(bbx_delivery, "_is_ancestor",
                           side_effect=lambda repo, ancestor, tip: chain.index(ancestor) <= chain.index(tip)),
              patch.object(bbx_delivery, "_merge_run_trailers", return_value={"promoted", "already-merged"}),
              patch.object(bbx_git, "merge_child_to_main", autospec=True,
                           return_value={"main_before": TIP, "main_after": LANDED, "target_ref": REF}) as merge):
            self.write_merge_to_disk(
                self.repo, verified_sha=old_tip, target_ref=REF, main_before=BASE, main_after=old_tip,
                instance_id=INSTANCE, run_ids=[entry["run_id"] for entry in earlier_entries],
                run_entries=earlier_entries, reviews=["recorded"],
            )
            self.write_merge_to_disk(
                self.repo, verified_sha=TIP, target_ref=REF, main_before=old_tip, main_after=TIP,
                instance_id=INSTANCE, run_entries=[stale_cursor],
            )
            first = self.cli("merge-main", "feat/demo", LANDED)
            self.assertEqual(first["run_ids"], ["progressed", "promoted", "new"])
            self.assertEqual(first["merge_telemetry"]["runs_landed"], 1)
            record = Path(first["merge_record"])
            frozen = json.loads(record.read_text())
            self.assertEqual(frozen["schema"], "bbx.merge.v2")
            self.assertEqual(frozen["run_entries"], [self.merge_entry("progressed", False),
                                                     self.merge_entry("promoted", True), self.merge_entry("new", False)])
            self.assertEqual(frozen["reviews"], ["z-review"])
            self.merge_run("late-ledger", "2026-11-25T01:30:00Z", landed=LANDED)
            self.read_reviews.return_value.append(
                {"review_id": "a-late-review", "instance_id": INSTANCE, "ts": "2026-11-25T02:00:00Z"}
            )
            with (patch.object(os, "replace", wraps=os.replace) as replace,
                  patch.object(bbx_ledger, "_file_lock", wraps=bbx_ledger._file_lock) as locks):
                late = self.cli("merge-main", "feat/demo", LANDED)
            replace.assert_called_once()
            self.assertEqual(Path(replace.call_args.args[1]), record)
            self.assertEqual(locks.call_args_list.count(call(record.with_suffix(".lock"))), 1)
            updated = json.loads(record.read_text())
            again = self.cli("merge-main", "feat/demo", LANDED)
        merge.assert_called_once()
        self.assertEqual((late["run_ids"], again["run_ids"]), (["late-ledger"], []))
        self.assertEqual((updated["main_before"], updated["merged_at"]), (TIP, frozen["merged_at"]))
        self.assertEqual(updated["runs"], ["late-ledger", "progressed", "promoted", "new"])
        self.assertEqual(updated["run_entries"], [self.merge_entry("late-ledger", True), *frozen["run_entries"]])
        self.assertEqual(updated["reviews"], ["a-late-review", "z-review"])
        self.assertEqual(json.loads(record.read_text()), updated)

    def test_merge_cleanup_checks_identity_under_lock_and_preserves_reused_branch(self):
        child_path = self.root / "child"
        order = []

        @contextmanager
        def shared(repo):
            order.append("lock")
            yield
            order.append("unlock")

        def delete(repo, *args):
            self.assertEqual(order, ["lock"])
            self.assertEqual(args, ("update-ref", "--no-deref", "-d", REF, LANDED))
            order.append("delete")

        def remove_instance(repo, target_ref, *, expected_instance_id):
            self.assertEqual(order, ["lock", "delete"])
            self.assertEqual((repo, target_ref, expected_instance_id), (self.repo, REF, INSTANCE))
            order.append("remove-instance")

        with (patch.object(bbx_delivery, "acquire_shared_locks", side_effect=shared),
              patch.object(bbx_delivery, "require_direct_branch"), patch.object(bbx_delivery, "_branch_tip", return_value=LANDED),
              patch.object(bbx_delivery, "_git_ref_oid", return_value=LANDED), patch.object(bbx_delivery, "_is_ancestor", return_value=True),
              patch.object(bbx_git, "_managed_child", return_value=None),
              patch.object(bbx_git, "_git", autospec=True, side_effect=delete) as git,
              patch.object(bbx_ledger, "remove_branch_instance", autospec=True, side_effect=remove_instance) as remove):
            self.instance.return_value = OTHER_INSTANCE
            with self.assertRaises(bbx_ledger.LedgerError) as mismatch:
                bbx_delivery._cleanup_merged_child(self.repo, REF, LANDED, child_path, expected_instance_id=INSTANCE)
            self.assertEqual(mismatch.exception.code, "BRANCH_INSTANCE_MISMATCH")
            order.clear()
            bbx_delivery._cleanup_merged_child(self.repo, REF, LANDED, child_path, expected_instance_id=None)
            self.assertEqual(order, ["lock", "unlock"])
            git.assert_not_called()
            remove.assert_not_called()

            self.instance.return_value = None
            order.clear()
            bbx_delivery._cleanup_merged_child(self.repo, REF, LANDED, child_path, expected_instance_id=None)
            self.assertEqual(order, ["lock", "delete", "unlock"])
            remove.assert_not_called()

            self.instance.return_value = INSTANCE
            order.clear()
            bbx_delivery._cleanup_merged_child(self.repo, REF, LANDED, child_path, expected_instance_id=INSTANCE)
            self.assertEqual(order, ["lock", "delete", "remove-instance", "unlock"])

    def test_atlas_exports_the_public_projection_and_passes_scope(self):
        out = self.root / "atlas.json"
        projection = {"ok": True, "modules": [{"id": "orders"}], "markdown": "# Interfaces",
                      "diagnostics": {"pruned_count": 1}, "refresh_status": "refreshed"}
        with patch.object(atlas_interfaces, "inspect_workspace_atlas", return_value=projection) as inspect_atlas:
            result = self.cli("atlas", "--scope", "src, tests docs", "--diagnose", "--refresh",
                              "--json", "--out", str(out))
            self.assertEqual(result, {**projection, "out": str(out)})
            self.assertEqual(json.loads(out.read_text()), projection)
            inspect_atlas.assert_called_once_with(
                str(self.repo), scopes=("src", "tests", "docs"), diagnose=True, refresh=True,
            )
            result = self.cli("atlas", "--diagnose")
            self.assertEqual(result, {"ok": True, "markdown": "# Interfaces", "diagnostics": {"pruned_count": 1}})
            result = self.cli("atlas", "--refresh")
            self.assertEqual(result, {"ok": True, "markdown": "# Interfaces", "refresh_status": "refreshed"})

    def test_autopilot_sets_toggles_and_reads_workspace_state(self):
        with patch.dict(os.environ, CODEX_BLACKBOX_CONFIG_DIR=str(self.root / "config")):
            self.assertIs(self.cli("autopilot", "--state", "status")["autopilot"], DEFAULT_WORKSPACE_AUTOPILOT)
            expected = not DEFAULT_WORKSPACE_AUTOPILOT
            self.assertIs(self.cli("autopilot", "--state", "toggle")["autopilot"], expected)
            self.assertIs(self.cli("autopilot", "--state", "status")["autopilot"], expected)
            set_workspace_autopilot(str(self.repo), False)
            for flags, enabled in ((("--state", "status"), False), (("--state", "on"), True), ((), False),
                                   (("--state", "toggle"), True), (("--state", "off"), False)):
                with self.subTest(flags=flags):
                    self.assertIs(self.cli("autopilot", *flags)["autopilot"], enabled)
        self.assertEqual(self.cli("autopilot", "--state", "invalid", ok=False)["reason"], "INVALID_ARGUMENTS")

    def test_review_keeps_output_and_opaque_session_on_concurrent_changes(self):
        prompt = self.root / "prompt.md"
        prompt_text = "审" * 601
        prompt.write_text(prompt_text, encoding="utf-8")
        out = self.root / "new" / "reports" / "review.md"
        turn = adapters.TurnResult(True, 0, "acp", "session/opaque", raw_text="复" * 601)
        snapshots = [(BASE, json.dumps({"path": "file.txt", "staged": "", "unstaged": digest}))
                     for digest in ("a", "b")]
        with (patch.object(bbx_git, "review_tracked_snapshot", side_effect=snapshots),
              patch.object(bbx_review, "_git_ref_oid", return_value=BASE),
              patch.object(bbx_review, "_review_git", side_effect=[os.fsencode(self.repo) + b"\n", REF.encode() + b"\n"]),
              patch.object(bbx_review, "_review_status", return_value={"file.txt": b" M"}),
              patch.object(bbx_review, "_worktree_records", return_value=[(str(self.repo), "")]),
              patch.object(bbx_review, "_repo_common_git", return_value=str(self.repo / ".git")),
              patch.object(bbx_review, "run_review", autospec=True, return_value=turn) as review):
            result = self.cli("review", "--prompt", str(prompt), "--out", str(out), "--backend", "acp",
                              "--mode", "plan-audit", "--session", "session/old")
        review.assert_called_once_with(backend="acp", repo_dir=str(self.repo), prompt_text=prompt_text,
                                       role="plan-audit", effort=None, session_id="session/old")
        self.assertEqual(result["warning"]["reason"], "REVIEW_TREE_CHANGED")
        self.assertIn("file.txt", result["warning"]["paths"])
        self.assertEqual((out.read_text(), result["raw_text"], result["session_id"]),
                         (turn.raw_text, turn.raw_text, turn.session_id))
        self.instance.assert_called_once_with(self.repo, REF)
        repo, record = self.write_review.call_args.args
        self.assertEqual(repo, self.repo)
        self.assertRegex(record.pop("review_id"), r"^rev_[0-9a-f]{12}$")
        self.assertEqual(datetime.fromisoformat(record.pop("ts")).utcoffset(), timedelta(0))
        self.assertEqual(record, {
            "schema": "bbx.review_ref.v1", "target_ref": REF, "instance_id": INSTANCE, "head_sha": BASE,
            "mode": "plan-audit", "ok": True, "warning": result["warning"],
            "prompt_digest": sha256(prompt_text.encode()).hexdigest(), "prompt_excerpt": prompt_text[:600],
            "output_digest": sha256(turn.raw_text.encode()).hexdigest(), "output_excerpt": turn.raw_text[:600],
        })

    def test_detached_failed_review_uses_this_turn_with_stale_out_and_read_only_ledger(self):
        prompt = self.root / "prompt.md"
        prompt.write_text("current prompt", encoding="utf-8")
        out = self.root / "review.md"
        out.write_text("previous review", encoding="utf-8")
        turn = adapters.TurnResult(False, 70, "acp", raw_text="current failure", reason="review_failed")
        failures = (
            PermissionError("read-only workspace"),
            bbx_ledger.LedgerError("BAD_LEDGER_PATH", "read-only ledger"),
            SchemaError("BAD_LEDGER_PATH", "read-only metadata", 64),
        )
        for failure in failures:
            with self.subTest(failure=failure):
                self.write_review.side_effect = failure
                with (patch.object(bbx_git, "review_tracked_snapshot", return_value=(BASE, "")),
                      patch.object(bbx_review, "_git_ref_oid", return_value=BASE),
                      patch.object(bbx_review, "_review_git", side_effect=[
                          os.fsencode(self.repo) + b"\n", subprocess.CalledProcessError(1, "symbolic-ref"),
                      ]),
                      patch.object(bbx_review, "_review_status", return_value={}),
                      patch.object(bbx_review, "_worktree_records", return_value=[]),
                      patch.object(bbx_review, "_repo_common_git", return_value=None),
                      patch.object(bbx_review, "run_review", autospec=True, return_value=turn)):
                    result = self.cli("review", "--prompt", str(prompt), "--out", str(out), ok=False)
                self.assertEqual((result["reason"], result["raw_text"]), (turn.reason, turn.raw_text))
                record = self.write_review.call_args.args[1]
                self.assertEqual((record["target_ref"], record["instance_id"], record["head_sha"]), (None, None, BASE))
                self.assertFalse(record["ok"])
                self.assertEqual(record["output_excerpt"], turn.raw_text)
                self.assertEqual(record["output_digest"], sha256(turn.raw_text.encode()).hexdigest())
                self.assertEqual(out.read_text(), "previous review")
        self.instance.assert_not_called()

    def test_recast_clears_pending_marker_only_after_the_ledger_append(self):
        self.init("orders")
        pending = self.wt / ".task-tmp" / bbx_git.RECAST_PENDING_FILE
        pending.parent.mkdir()
        pending.write_text("{}")

        with patch.object(bbx_ledger, "append_event", side_effect=OSError("append interrupted")):
            self.cli("recast", RUN_ID, "orders", ok=False)
        self.assertTrue(pending.is_file())
        self.assertEqual(self.events()[-1]["type"], "slice_created")

        def append(repo, run_id, event):
            self.assertTrue(pending.is_file())
            return self.db.append_event(repo, run_id, event)

        with patch.object(bbx_ledger, "append_event", side_effect=append):
            self.cli("recast", RUN_ID, "orders")
        self.assertEqual(self.events()[-1]["type"], "slice_recast")
        self.assertFalse(pending.exists())

    def test_recast_audit_uses_notes_only_for_blank_reason_and_status_omits_audit_body(self):
        self.init({"slice_id": "orders", "spec": SPEC})
        self.cli("run", RUN_ID, "orders", "--note", "private note", "--findings", '["private finding"]')
        self.cli("recast", RUN_ID, "orders", "--reason", "explicit")
        self.recast_notes.assert_not_called()
        self.assertEqual(self.events()[-1]["reason"], "explicit")
        self.assertNotIn("recast_notes_excerpt", self.events()[-1])

        def worker_notes(wt, limit=600):
            self.assertEqual(self.recast.call_count, 1)
            return "private recast notes"

        self.recast_notes.side_effect = worker_notes
        self.cli("recast", RUN_ID, "orders", "--reason", "  ")
        self.recast_notes.assert_called_once_with(self.wt)
        self.assertEqual(self.events()[-1]["recast_notes_excerpt"], "private recast notes")
        self.recast_notes.side_effect = None
        self.cli("recast", RUN_ID, "orders")
        self.assertNotIn("recast_notes_excerpt", self.events()[-1])

        run = self.db.load_run_state(self.repo, RUN_ID)
        state = run["slices"]["orders"]
        state.update(recast_notes_excerpt="private recast notes",
                     recast={"archive_ref": "archive", "recast_notes_excerpt": "private recast notes"})
        self.merge_records.return_value = [{"verified_sha": LANDED, "intent_source": {"excerpt": "private intent"}}]
        with patch.object(bbx_ledger, "load_run_state", return_value=run):
            for status in (self.cli("status", RUN_ID), self.cli("status")):
                view = (status["run"] if "run" in status else status["runs"][0])["slices"]["orders"]
                self.assertEqual(view["recast"], {"archive_ref": "archive"})
                self.assertNotIn("recast_notes_excerpt", view)
                self.assertNotIn("note", view["rounds"][0])
                self.assertNotIn("findings", view["rounds"][0])
            self.assertEqual(status["merges"], [{"verified_sha": LANDED}])
        self.assertEqual(state["rounds"][0]["note"], "private note")
        self.assertEqual(state["recast"]["recast_notes_excerpt"], "private recast notes")
        self.assertIn("intent_source", self.merge_records.return_value[0])

    def test_recast_status_gc_probe_and_cli_errors(self):
        self.assertEqual(self.cli("child-create", "feat/demo")["target_ref"], REF)
        self.init({"slice_id": "orders", "spec": SPEC})
        self.cli("run", RUN_ID, "orders")
        recast = self.cli("recast", RUN_ID, "orders", "--reason", "retry")
        self.assertEqual(recast["head_sha"], BASE)
        self.assertEqual(self.cli("status", RUN_ID)["run"]["slices"]["orders"]["head_sha"], BASE)
        self.cli("run", RUN_ID, "orders", "--continue")
        self.assertIsNone(self.turn.call_args.args[0].session_id)
        self.assertEqual(len(self.cli("status")["runs"]), 1)
        with (patch.object(bbx_git, "gc_repo", autospec=True, return_value={"removed": []}) as gc,
              patch.object(adapters, "probe_backend", autospec=True, return_value={"ok": True}) as probe):
            self.cli("gc", "--apply")
            self.cli("probe", "--stats", repo=False)
        gc.assert_called_once_with(self.repo, apply=True)
        probe.assert_called_once_with("codex", include_stats=True)
        self.assertEqual(self.cli("made-up", repo=False, ok=False)["phase"], "arguments")
        self.assertIn("usage:", self.cli("--help", repo=False)["help"])
        with patch.object(bbx_git, "gc_repo", side_effect=SystemExit(0)):
            self.assertEqual(self.cli("gc", ok=False)["reason"], "UNEXPECTED_EXIT")

    def test_status_single_slice_projection_and_empty_run_id_validation(self):
        self.init({"slice_id": "orders", "spec": SPEC}, {"slice_id": "billing", "spec": SPEC})
        self.cli("run", RUN_ID, "orders", "--note", "private note", "--findings", '["private finding"]')
        run = self.db.load_run_state(self.repo, RUN_ID)
        run["slices"]["orders"].update(
            recast_notes_excerpt="private recast notes",
            recast={"archive_ref": "archive", "recast_notes_excerpt": "private recast notes"},
        )
        landing = {
            "type": "batch_landed",
            "landed_oid": LANDED,
            "current_tip": BASE,
            "commit_map": [
                {"slice_id": "orders", "source_oid": TIP, "landed_oid": LANDED},
                {"slice_id": "billing", "source_oid": "1" * 40, "landed_oid": "2" * 40},
            ],
            "slice_heads": {"orders": LANDED, "billing": "2" * 40},
        }
        run["pending_landing"] = {**landing, "type": "batch_landing_prepared"}
        run["landed"] = landing
        with patch.object(bbx_ledger, "load_run_state", return_value=run):
            result = self.cli("status", RUN_ID, "orders")["run"]
        self.assertEqual(list(result["slices"]), ["orders"])
        self.assertEqual(result["planned_slices"], ["orders"])
        for field in ("pending_landing", "landed"):
            self.assertEqual(result[field]["landed_oid"], LANDED)
            self.assertEqual(result[field]["commit_map"], [
                {"slice_id": "orders", "source_oid": TIP, "landed_oid": LANDED},
            ])
            self.assertEqual(result[field]["slice_heads"], {"orders": LANDED})
        order_view = result["slices"]["orders"]
        self.assertEqual(order_view["recast"], {"archive_ref": "archive"})
        self.assertNotIn("recast_notes_excerpt", order_view)
        self.assertNotIn("note", order_view["rounds"][0])
        self.assertNotIn("findings", order_view["rounds"][0])

        self.assertEqual(self.cli("status", RUN_ID, "missing", ok=False)["reason"], "SLICE_NOT_FOUND")
        for empty_args in (("", "orders"), ("",)):
            proc = subprocess.run(
                [sys.executable, "-B", bbx.__file__, "status", str(self.repo), *empty_args],
                capture_output=True, text=True,
            )
            self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
            self.assertEqual(json.loads(proc.stdout)["reason"], "BAD_ID")


TIMER_LABEL = defaults.TRIAGE_TIMER_LAUNCHD_LABEL

RELEASE_HELPERS = '''
import fcntl
import json
import os
from pathlib import Path
import sys

root = Path(os.environ["PUBLISH_FIXTURE"])
release = Path(__file__).resolve().parents[1].name
def record(step, **fields):
    if os.environ.get("PUBLISH_CHECK_LOCK") == "1":
        with (root / "config" / ".pool-launch.lock").open("rb+") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                pass
            else:
                raise AssertionError("Publish released the pool launch lock")
    with (root / "events.jsonl").open("a") as stream:
        print(json.dumps({"step": step, "release": release, **fields}), file=stream)

def install(label, directory, step, **fields):
    record(step, link=os.readlink(root / "active"), **fields)
    (directory / (label + ".plist")).write_text("new:" + release)
    (root / "loaded" / label).touch()
    if os.environ.get("PUBLISH_FAIL") == step:
        sys.exit(1)
'''

POOL_SCRIPT = RELEASE_HELPERS + '''
record("drain", args=sys.argv[1:], link=os.readlink(root / "active") if (root / "active").is_symlink() else None)
if sys.argv[1:3] != ["stop", "--wait"] or os.environ.get("PUBLISH_FAIL") == "drain":
    sys.exit(75)
'''

TIMER_SCRIPT = RELEASE_HELPERS + '''
def get_config_dir():
    return root / "config"

def ensure_triage_env_template(config):
    record("triage", link=os.readlink(root / "active"))
    if os.environ.get("PUBLISH_FAIL") == "triage":
        raise RuntimeError("triage fixture failure")
    return config / "triage.env"

if __name__ == "__main__":
    install(sys.argv[sys.argv.index("--label") + 1], Path(sys.argv[sys.argv.index("--plist-dir") + 1]), "timer")
    print("installed")
'''

LAUNCHCTL = "#!/usr/bin/env python3\n" + RELEASE_HELPERS + '''
action, *args = sys.argv[1:]
if action == "bootstrap":
    label = Path(args[1]).stem
    plist = Path(args[1]).read_text()
    record("bootstrap", label=label, plist=plist)
    if os.environ.get("PUBLISH_FAIL") == "timer" and str(root / "active" / "scripts") in plist:
        sys.exit(1)
    if os.environ.get("PUBLISH_FAIL_RESTORE") == label:
        sys.exit(1)
    (root / "loaded" / label).touch()
else:
    label = args[0].split("/")[-1]
    state = root / "loaded" / label
    if action == "bootout":
        state.unlink(missing_ok=True)
    elif action == "print":
        sys.exit(0 if state.exists() else 1)
    else:
        sys.exit(1)
'''


class PublisherTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.releases = self.root / "releases"
        self.releases.mkdir()
        self.plists = self.root / "plists"
        self.plists.mkdir()
        self.loaded = self.root / "loaded"
        self.loaded.mkdir()
        self.config = self.root / "config"
        self.link = self.root / "active"
        self.old = self.release(BASE)
        self.new = self.release(TIP)
        self.previous_link = f"releases/{BASE}"
        self.link.symlink_to(self.previous_link)
        launchctl = self.root / "launchctl"
        launchctl.write_text(LAUNCHCTL, encoding="utf-8")
        launchctl.chmod(0o700)
        self.env = dict(os.environ, PATH=f"{self.root}{os.pathsep}{os.environ['PATH']}",
                        PUBLISH_FIXTURE=str(self.root), TMPDIR=str(self.root), BBX_RELEASE_DRAIN_SEC="30",
                        CODEX_BLACKBOX_CONFIG_DIR=str(self.config))
        self.env.pop("BBX_RELEASE_LOCK_FD", None)
        control = self.root / "control"
        self.script = self.copy_publisher(control)
        shutil.copytree(ROOT / "plugin" / "guards", control / "plugin" / "guards")
        scripts = control / "plugin" / "scripts"
        scripts.mkdir()
        (scripts / "triage_mailer.py").symlink_to(ROOT / "plugin/scripts/triage_mailer.py")

    @staticmethod
    def copy_publisher(checkout):
        script = checkout / "scripts" / "publish-plugin-release.sh"
        script.parent.mkdir(parents=True)
        shutil.copyfile(ROOT / "scripts" / script.name, script)
        return script

    def release(self, sha):
        path = self.releases / sha
        for subdir in ("runtime", "rules", "scripts"):
            (path / subdir).mkdir(parents=True)
        for name in RELEASE_REQUIRED_FILES:
            entry = path / name
            entry.parent.mkdir(parents=True, exist_ok=True)
            entry.write_text("{}" if entry.suffix == ".json" else "", encoding="utf-8")
        for name in RELEASE_EXECUTABLE_FILES:
            (path / name).chmod(0o700)
        for rule in RELEASE_RULE_FILES:
            (path / "rules" / rule).touch()
        for name, script in (("runtime/bbx_codex_pool.py", POOL_SCRIPT),
                             ("scripts/triage_mailer.py", TIMER_SCRIPT)):
            (path / name).write_text(script, encoding="utf-8")
        for entry in [*path.rglob("*"), path]:
            entry.chmod(entry.stat().st_mode & ~0o222)
        self.addCleanup(self.make_writable, path)
        return path

    @staticmethod
    def make_writable(path):
        if path.is_dir():
            path.chmod(path.stat().st_mode | 0o700)
            for entry in path.rglob("*"):
                entry.chmod(entry.stat().st_mode | (0o700 if entry.is_dir() else 0o600))

    @staticmethod
    def git(checkout, *args):
        return subprocess.check_output(
            ["git", "-C", str(checkout), "-c", "user.name=Fixture", "-c",
             "user.email=fixture@example.test", *args], stderr=subprocess.PIPE, text=True,
        ).strip()

    def init_checkout(self):
        checkout = self.root / "checkout"
        self.copy_publisher(checkout)
        plugin = checkout / "plugin"
        shutil.copytree(self.new, plugin)
        self.make_writable(plugin)
        (plugin / "guards").mkdir()
        shutil.copyfile(ROOT / "plugin/guards/defaults.py", plugin / "guards/defaults.py")
        self.git(checkout, "init", "--template=", "--initial-branch=main")
        self.git(checkout, "add", "plugin")
        self.git(checkout, "commit", "-m", "release")
        return checkout

    def events(self):
        path = self.root / "events.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def timer_state(self, *, loaded):
        path = self.plists / (TIMER_LABEL + ".plist")
        path.write_bytes(plistlib.dumps({
            "Label": TIMER_LABEL, "StartInterval": 413, "RunAtLoad": False,
            "ProgramArguments": ["/usr/bin/python3", "-B", str(self.old / "scripts/triage_mailer.py"), "--run-once"],
            "EnvironmentVariables": {"PATH": "/usr/bin", "ALERT_COOLDOWN_SEC": "42"},
        }))
        if loaded:
            (self.loaded / TIMER_LABEL).touch()
        return path

    def publish(self, *args, fail="", script=None, drain_sec="30"):
        return subprocess.run(["sh", str(script or self.script), "--releases-root", str(self.releases),
                               "--plugin-link", str(self.link), "--plist-dir", str(self.plists), *args],
                              env=dict(self.env, PUBLISH_FAIL=fail, BBX_RELEASE_DRAIN_SEC=drain_sec),
                              capture_output=True, text=True, timeout=15)

    def test_explicit_rollback_drains_old_snapshot_before_switch_and_reuses_read_only_target(self):
        result = self.publish("--rollback", TIP, "--enable-timer")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.link.resolve(), self.new)
        drain, triage, timer = self.events()
        self.assertEqual(drain, {"step": "drain", "release": BASE, "args": ["stop", "--wait", "30"],
                                 "link": self.previous_link})
        self.assertEqual((triage["link"], timer["link"]), (str(self.new), str(self.new)))
        self.assertIn(f"PUBLISHED_SNAPSHOT={self.new}", result.stdout)
        self.assertIn("TIMER_STATUS=installed", result.stdout)
        self.assertEqual(list(self.root.glob("pub-rollback.*")), [])

    def test_drain_falls_back_to_target_if_previous_snapshot_has_no_pool_script(self):
        runtime = self.old / "runtime"
        mode = runtime.stat().st_mode
        runtime.chmod(0o700)
        (runtime / "bbx_codex_pool.py").unlink()
        runtime.chmod(mode)

        result = self.publish("--rollback", TIP)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.link.resolve(), self.new)
        self.assertEqual(self.events()[0], {"step": "drain", "release": TIP, "args": ["stop", "--wait", "30"],
                                            "link": self.previous_link})

    def test_transaction_rolls_back_triage_and_timer_failures(self):
        path = self.timer_state(loaded=True)
        original = path.read_bytes()
        self.env["PUBLISH_CHECK_LOCK"] = "1"
        for step, code in (("triage", 76), ("timer", 77)):
            with self.subTest(step=step):
                result = self.publish("--rollback", TIP, fail=step)
                self.assertEqual(result.returncode, code, result.stderr)
                self.assertIn("PUBLISH_ROLLBACK:", result.stderr)
                self.assertNotIn("PUBLISHED_SNAPSHOT", result.stdout)
                self.assertEqual(list(self.root.glob("pub-rollback.*")), [])
                self.assertEqual(os.readlink(self.link), self.previous_link)
                self.assertEqual(path.read_bytes(), original)
                self.assertTrue((self.loaded / TIMER_LABEL).is_file())

    def test_failed_timer_restore_retains_private_backup_and_original_exit_code(self):
        path = self.timer_state(loaded=True)
        original = path.read_bytes()
        self.env["PUBLISH_FAIL_RESTORE"] = TIMER_LABEL

        result = self.publish("--rollback", TIP, fail="timer")
        self.assertEqual(result.returncode, 77, result.stderr)
        self.assertIn(f"PUBLISH_ROLLBACK_FAILED: {TIMER_LABEL}", result.stderr)
        backup, = self.root.glob("pub-rollback.*")
        self.assertIn(f"PUBLISH_ROLLBACK_BACKUP={backup}\n", result.stderr)
        self.assertEqual(backup.stat().st_mode & 0o777, 0o700)
        self.assertEqual((backup / path.name).read_bytes(), original)
        self.assertEqual(os.readlink(self.link), self.previous_link)
        self.assertFalse((self.loaded / TIMER_LABEL).exists())

    def test_rollback_ignores_loaded_legacy_gateway(self):
        loaded = self.loaded / "com.codex-blackbox.net-gateway"
        loaded.touch()
        result = self.publish("--rollback", TIP)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.link.resolve(), self.new)
        self.assertEqual([row["step"] for row in self.events()], ["drain", "triage"])
        self.assertTrue(loaded.is_file())

    def test_rollback_updates_loaded_timer_entry_under_pool_launch_lock(self):
        path = self.timer_state(loaded=True)
        expected = plistlib.loads(path.read_bytes())
        expected["ProgramArguments"][2] = str(self.link / "scripts/triage_mailer.py")
        self.env["PUBLISH_CHECK_LOCK"] = "1"
        result = self.publish("--rollback", TIP)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(plistlib.loads(path.read_bytes()), expected)
        self.assertEqual([row["step"] for row in self.events()], ["drain", "triage", "bootstrap"])

    def test_timer_install_replaces_loaded_interval_and_environment(self):
        path = self.timer_state(loaded=True)
        script = ROOT / "plugin/scripts/triage_mailer.py"
        log_dir = str(self.root / "override-logs")
        result = subprocess.run(
            [sys.executable, "-B", str(script), "--install-timer", "--plist-dir", str(self.plists),
             "--interval-sec", "7"],
            env=dict(self.env, CODEX_BLACKBOX_LOG_DIR=log_dir), capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        installed = plistlib.loads(path.read_bytes())
        self.assertEqual(installed["StartInterval"], 7)
        self.assertEqual(installed["ProgramArguments"], [sys.executable, "-B", str(script), "--run-once"])
        self.assertTrue(installed["RunAtLoad"])
        self.assertEqual(installed["EnvironmentVariables"]["CODEX_BLACKBOX_LOG_DIR"], log_dir)
        self.assertNotIn("ALERT_COOLDOWN_SEC", installed["EnvironmentVariables"])

    def test_rollback_restores_existing_unloaded_plist_and_removes_first_link(self):
        self.link.unlink()
        path = self.timer_state(loaded=False)
        original = path.read_bytes()
        result = self.publish("--rollback", TIP, "--enable-timer", fail="timer")
        self.assertEqual(result.returncode, 77, result.stderr)
        self.assertFalse(self.link.is_symlink())
        self.assertEqual(path.read_bytes(), original)
        self.assertFalse((self.loaded / TIMER_LABEL).exists())

    def test_drain_failure_leaves_link_and_services_as_they_were(self):
        path = self.timer_state(loaded=True)
        original = path.read_bytes()
        result = self.publish("--rollback", TIP, fail="drain")
        self.assertEqual(result.returncode, 75, result.stderr)
        self.assertEqual(os.readlink(self.link), self.previous_link)
        self.assertEqual([row["step"] for row in self.events()], ["drain"])
        self.assertEqual(path.read_bytes(), original)
        self.assertTrue((self.loaded / TIMER_LABEL).is_file())
        self.assertNotIn("PUBLISHED_SNAPSHOT", result.stdout)
        self.assertEqual(self.publish("--rollback", TIP, drain_sec="0").returncode, 64)
        self.assertEqual(len(self.events()), 1)

    def test_rejects_unsafe_explicit_rollback_targets_before_draining(self):
        (self.releases / LANDED).symlink_to(self.new)
        self.assertEqual(self.publish("--rollback", LANDED).returncode, 72)
        self.assertEqual(self.publish("--rollback", "d" * 40).returncode, 72)
        self.assertEqual(self.publish("--rollback", "../wrong").returncode, 64)
        (self.new / "plugin.json").chmod(0o600)
        self.assertEqual(self.publish("--rollback", TIP).returncode, 72)
        self.assertEqual(os.readlink(self.link), self.previous_link)
        self.assertEqual(self.events(), [])

    def test_normal_publish_exports_only_main_snapshot_then_drains_old_release(self):
        checkout = self.init_checkout()
        script = checkout / "scripts" / self.script.name
        sha = self.git(checkout, "rev-parse", "HEAD")
        snapshot = self.releases / sha
        self.addCleanup(self.make_writable, snapshot)
        rejected = self.publish(BASE, script=script)
        self.assertEqual(rejected.returncode, 70, rejected.stderr)
        result = self.publish(script=script)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.link.resolve(), snapshot)
        self.assertFalse(snapshot.stat().st_mode & 0o222)
        self.assertTrue((snapshot / "runtime" / "bbx_codex_pool.py").stat().st_mode & 0o100)
        self.assertEqual(self.events()[0]["release"], BASE)
        self.assertEqual(self.events()[1]["release"], sha)

    def test_only_main_checkout_can_publish_and_rollback_still_works(self):
        checkout = self.init_checkout()
        script = checkout / "scripts" / self.script.name
        self.git(checkout, "checkout", "-b", "other")
        for ref in ("other", "detached"):
            with self.subTest(ref=ref):
                if ref == "detached":
                    self.git(checkout, "checkout", "--detach")
                rejected = self.publish(script=script)
                self.assertEqual(rejected.returncode, 70, rejected.stderr)
                self.assertIn("PUBLISH_REJECT:", rejected.stderr)
                self.assertIn("refs/heads/main", rejected.stderr)
        self.assertEqual(self.events(), [])
        result = self.publish("--rollback", TIP, script=script)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.link.resolve(), self.new)

    def test_missing_v9_entry_is_rejected_for_publish_and_rollback(self):
        checkout = self.init_checkout()
        script = checkout / "scripts" / self.script.name
        entry = "runtime/bbx_ledger.py"
        self.git(checkout, "rm", "plugin/" + entry)
        self.git(checkout, "commit", "-m", "Remove V9 entry")
        self.new.joinpath("runtime").chmod(0o700)
        (self.new / entry).unlink()
        self.new.joinpath("runtime").chmod(0o500)
        for result in (self.publish(script=script), self.publish("--rollback", TIP)):
            self.assertEqual(result.returncode, 72, result.stderr)
            self.assertIn(entry, result.stderr)
        self.assertEqual(self.events(), [])

    def test_nonexecutable_commit_hook_is_rejected_for_publish_and_rollback(self):
        checkout = self.init_checkout()
        script = checkout / "scripts" / self.script.name
        hook = "runtime/hooks/commit-msg"
        self.git(checkout, "update-index", "--chmod=-x", "plugin/" + hook)
        (checkout / "plugin" / hook).chmod(0o600)
        self.git(checkout, "commit", "-m", "Remove commit hook execute bit")
        (self.new / hook).chmod(0o400)
        for result in (self.publish(script=script), self.publish("--rollback", TIP)):
            self.assertEqual(result.returncode, 72, result.stderr)
            self.assertIn(hook, result.stderr)
        self.assertEqual(self.events(), [])


if __name__ == "__main__":
    unittest.main()
