"""Regression coverage for retained worker commits and same-commit verification."""

from contextlib import redirect_stdout
from dataclasses import replace
from datetime import datetime, timedelta
from io import StringIO
import json
import os
from pathlib import Path
import shlex
import stat
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import call, patch

from tests import test_v9_e2e_lifecycle as lifecycle

sys.path[:0] = [str(lifecycle.PLUGIN), str(lifecycle.PLUGIN / "scripts"), str(lifecycle.CLI.parent)]

import bbx
import bbx_git
import bbx_ledger
import bbx_retries
import bbx_rounds
from bbx_hook_events import VALID_ACTIONS, classify_post_tool
from bbx_pool_home import worker_shell_env
from guards import defaults, policy, shell_guard
import plugin_hook


def cli(test, *args, ok=True):
    stdout = StringIO()
    with redirect_stdout(stdout):
        exit_code = bbx.main(list(map(str, args)))
    result = json.loads(stdout.getvalue())
    test.assertEqual(exit_code, 0 if ok else 1, result)
    test.assertIs(result["ok"], ok, result)
    return result


class WorkerShellEnvironmentTests(unittest.TestCase):
    def test_shell_environment_uses_private_scratch_directories(self):
        scratch = Path(self.enterContext(TemporaryDirectory())).resolve()
        tmp = scratch / ".task-tmp" / ".tmp"
        env = worker_shell_env(scratch)
        directories = {
            "PYTHONPYCACHEPREFIX", "XDG_CACHE_HOME", "XDG_STATE_HOME", "npm_config_cache",
            "npm_config_cache_dir", "npm_config_state_dir", "npm_config_store_dir",
        }
        self.assertEqual(set(env), {"TMPDIR", "PYTHONDONTWRITEBYTECODE"} | directories)
        self.assertEqual(env["TMPDIR"], str(tmp))
        self.assertEqual(env["PYTHONDONTWRITEBYTECODE"], "1")
        self.assertEqual(stat.S_IMODE(tmp.stat().st_mode), 0o700)
        for key in directories:
            with self.subTest(key=key):
                path = Path(env[key])
                self.assertEqual(path.parent, tmp)
                self.assertTrue(path.is_dir())
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o700)
        self.assertEqual(worker_shell_env(scratch), env)

    def test_shell_environment_rejects_symlink_without_changing_target_mode(self):
        scratch = Path(self.enterContext(TemporaryDirectory())).resolve()
        outside = Path(self.enterContext(TemporaryDirectory())).resolve()
        outside.chmod(0o755)
        tmp = scratch / ".task-tmp" / ".tmp"
        tmp.mkdir(parents=True)
        (tmp / "npm-cache").symlink_to(outside)
        with self.assertRaises(OSError):
            worker_shell_env(scratch)
        self.assertEqual(stat.S_IMODE(outside.stat().st_mode), 0o755)


class ReverifyLifecycleTests(lifecycle.LifecycleFixture):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.dict(os.environ, self.env))
        self.enterContext(patch.object(bbx_git, "RUNS", self.root / "managed"))
        self.worker = self.enterContext(patch.object(bbx_rounds, "run_turn", side_effect=self.completed))
        self.verify = self.enterContext(patch.object(
            bbx_git, "run_verified_sandbox_cmd", return_value={"ok": True, "exit_code": 0, "vacuous": False},
        ))
        self.wt = Path(self.batch("batch", "left")["left"]["wt_real"])

    def cli(self, command, *args, ok=True):
        return cli(self, command, self.repo, *args, ok=ok)

    def completed(self, request, *, action="commit"):
        return lifecycle.worker_turn(request, action=action, name="left", rendezvous=None)

    def state(self):
        return bbx_ledger.load_run_state(self.repo, "batch")["slices"]["left"]

    def test_dirty_worktree_retains_audited_head_and_allows_next_round(self):
        cache = self.wt / "build-cache"

        def dirty_worker(request):
            turn = self.completed(request)
            cache.write_text("fixture cache")
            return turn

        self.worker.side_effect = dirty_worker
        first = self.cli("run", "batch", "left", "--auto-stage", ok=False)
        pinned = first["pinned_oid"]
        self.assertNotEqual(pinned, self.base)
        self.assertEqual((first["phase"], first["reason"]), ("audit", "FENCE_REJECTED"))
        self.assertEqual(first["audit"]["dirty_paths"], [cache.name])
        self.assertEqual(first["audit"]["violations"], [])
        self.assertTrue(first["audit"]["commits_audited"])
        self.assertEqual(first["salvage"], {
            "salvaged_count": 1, "previous_head_sha": self.base, "salvaged_head_sha": pinned,
            "rejected_reason": None,
        })
        self.assertEqual(self.state()["head_sha"], pinned)
        self.assertEqual(self.git("rev-parse", bbx_git.imported_ref("batch", "left")), pinned)
        self.assertFalse(first["fence_ok"])
        self.assertFalse(first["staged"])
        self.assertIsNone(first["verify"])
        self.verify.assert_not_called()

        cache.unlink()
        self.worker.side_effect = lambda request: self.completed(request, action="next")
        second = self.cli("run", "batch", "left", "--continue", "--expect-round", "r1")
        self.assertEqual(second["expected_head_sha"], pinned)
        self.assertEqual(second["audit"]["violations"], [])
        self.assertEqual(second["audit"]["delta_commits"], [second["pinned_oid"]])
        self.assertEqual(second["full_commits"], [pinned, second["pinned_oid"]])
        self.assert_trailers(pinned, "batch", "left", "r1")
        self.assert_trailers(second["pinned_oid"], "batch", "left", "r2")

    def test_bad_commit_trailer_keeps_head_and_explains_mismatch_to_worker(self):
        def stale_worker(request):
            bbx_git.update_step_round_config(self.wt, run_id="batch", slice_id="left", round_id="r0",
                                             scope=self.state()["spec"]["scope"])
            return self.completed(request)

        self.worker.side_effect = stale_worker
        first = self.cli("run", "batch", "left", ok=False)
        self.assertEqual(first["reason"], "FENCE_REJECTED")
        self.assertIn("BAD_ROUND_TRAILER", " ".join(first["audit"]["violations"]))
        self.assertFalse(first["audit"]["commits_audited"])
        self.assertIsNone(first["salvage"])
        self.assertEqual(self.state()["head_sha"], self.base)
        self.verify.assert_not_called()

        self.worker.side_effect = lambda request: self.completed(request, action="resume")
        self.cli("run", "batch", "left", "--continue", ok=False)
        task = json.loads(self.worker.call_args.args[0].prompt.split("\n\n", 1)[1])
        self.assertEqual(task["step_head_mismatch"], {
            "step_tip": first["pinned_oid"], "expected_head_sha": self.base, "ahead_count": 1,
        })
        self.assertEqual(self.state()["head_sha"], self.base)

    def test_reverify_rejects_base_and_worker_blocked_salvage(self):
        result = self.cli("reverify", "batch", "left", ok=False)
        self.assertEqual(result["reason"], "NO_COMPLETED_CANDIDATE")
        self.worker.assert_not_called()
        self.assertEqual(self.state()["rounds"], [])

        self.worker.side_effect = lambda request: replace(
            self.completed(request), worker_state="blocked", raw_text="",
        )
        blocked = self.cli("run", "batch", "left", ok=False)
        self.assertEqual(blocked["worker_state"], "blocked")
        self.assertNotEqual(blocked["head_sha"], self.base)
        result = self.cli("reverify", "batch", "left", "--auto-stage", ok=False)
        self.assertEqual(result["reason"], "NO_COMPLETED_CANDIDATE")
        self.worker.assert_called_once()
        self.verify.assert_not_called()
        self.assertEqual([row["round_id"] for row in self.state()["rounds"]], ["r1"])

    def test_reverify_rejects_nonzero_delta_under_step_lock(self):
        first = self.cli("run", "batch", "left")
        bbx_git.update_step_round_config(self.wt, run_id="batch", slice_id="left", round_id="r2",
                                         scope=self.state()["spec"]["scope"])
        request = self.worker.call_args.args[0]
        self.completed(replace(request, session_id=lifecycle.SESSION), action="next")
        self.verify.reset_mock()
        step_tip = bbx_git.step_tip

        def read_locked_tip(step_repo):
            with self.assertRaises(BlockingIOError), bbx_ledger._file_lock(
                step_repo / ".bbx-step.lock", blocking=False, create=False,
            ):
                pass
            return step_tip(step_repo)

        with patch.object(bbx_git, "step_tip", side_effect=read_locked_tip):
            result = self.cli("reverify", "batch", "left", "--auto-stage", ok=False)
        self.assertEqual((result["phase"], result["reason"]), ("audit", "STEP_HEAD_CONFLICT"))
        self.assertEqual(result["audit"]["delta_commits"], [])
        self.assertIsNone(result["pinned_oid"])
        self.assertEqual(self.state()["head_sha"], first["pinned_oid"])
        self.assertEqual(self.git("rev-parse", bbx_git.imported_ref("batch", "left")), first["pinned_oid"])
        self.assertFalse(result["staged"])
        self.worker.assert_called_once()
        self.verify.assert_not_called()

    def test_findings_require_new_commits_before_verification_and_auto_stage(self):
        first = self.cli("run", "batch", "left")
        pinned = first["pinned_oid"]
        self.worker.side_effect = lambda request: self.completed(request, action="resume")
        self.verify.reset_mock()
        findings = json.dumps([{"id": "f1", "summary": "Update the tracked fixture"}])
        result = self.cli("run", "batch", "left", "--continue", "--findings", findings, "--auto-stage", ok=False)
        self.assertEqual((result["phase"], result["reason"]), ("audit", "FENCE_REJECTED"))
        self.assertTrue(result["audit"]["violations"][0].startswith("EMPTY_CHAIN:"))
        self.assertIn("bbx.py reverify", result["detail"])
        self.assertEqual(result["head_sha"], pinned)
        self.assertFalse(result["staged"])
        self.verify.assert_not_called()

        self.worker.side_effect = lambda request: self.completed(request, action="next")
        retry = self.cli("run", "batch", "left", "--continue", "--findings", findings, "--auto-stage")
        repaired = self.assert_staged(retry, "batch", "left", self.wt)
        self.assertNotEqual(repaired, pinned)
        self.assertEqual(retry["audit"]["delta_commits"], [repaired])

    def test_continuation_without_findings_can_verify_unchanged_head(self):
        first = self.cli("run", "batch", "left")
        self.worker.side_effect = lambda request: self.completed(request, action="resume")
        self.verify.reset_mock()
        second = self.cli("run", "batch", "left", "--continue")
        self.assertEqual(second["pinned_oid"], first["pinned_oid"])
        self.assertEqual(second["audit"]["delta_commits"], [])
        self.verify.assert_called_once_with(
            self.repo, pinned_oid=first["pinned_oid"], verify_cmd=self.state()["spec"]["verify_cmd"],
        )

    def test_verify_cmd_only_reverify_auto_stages_and_records_zero_cost(self):
        observed = []

        def record_retry(repo, run_id, slice_id, round_id):
            event = bbx_ledger.read_events(repo, run_id)[-1]
            self.assertEqual((event["type"], event["slice_id"], event["round_id"]),
                             ("round_finished", slice_id, round_id))
            observed.append(event)

        with patch.object(bbx_retries, "record_round_retry", side_effect=record_retry) as record:
            self.verify.return_value = {"ok": False, "exit_code": 1}
            first = self.cli("run", "batch", "left", "--tier", "astra", ok=False)
            self.assertEqual(first["reason"], "VERIFY_FAILED")
            rejected = self.cli("reverify", "batch", "left", "--expect-round", "r0", ok=False)
            self.assertEqual(rejected["reason"], "ROUND_CONFLICT")
            command = "grep -F 'updated left' src/left.txt"
            self.cli("update-spec", "batch", "left", "--patch", json.dumps({"verify_cmd": command}))
            self.verify.return_value = {"ok": True, "exit_code": 0, "vacuous": False}
            result = self.cli("reverify", "batch", "left", "--expect-round", "r1", "--note", "verification updated",
                              "--auto-stage")

        self.worker.assert_called_once()
        self.verify.assert_called_with(self.repo, pinned_oid=first["pinned_oid"], verify_cmd=command)
        self.assertEqual(self.assert_staged(result, "batch", "left", self.wt), first["pinned_oid"])
        self.assertEqual(result["audit"]["delta_commits"], [])
        self.assertEqual(record.call_args_list, [
            call(self.repo, "batch", "left", "r1"), call(self.repo, "batch", "left", "r2"),
        ])
        self.assertEqual(len(observed), 2)
        for event in observed:
            self.assertEqual(datetime.fromisoformat(event["ts"]).utcoffset(), timedelta(0))
            self.assertIs(type(event["duration_ms"]), int)
            self.assertGreaterEqual(event["duration_ms"], 0)
        started = next(event for event in self.events("batch")
                       if event["type"] == "round_started" and event["round_id"] == "r2")
        self.assertEqual(started["tier"], "astra")
        self.assertEqual(started["note"], "verification updated")
        self.assertEqual(started["findings"], [])
        self.assertTrue(started["continuation"])
        self.assertEqual(started["spec_version"], 2)
        self.assertEqual(started["dispatch_kind"], "reverify")
        finished = observed[-1]
        self.assertEqual(finished["dispatch_kind"], "reverify")
        self.assertEqual(finished["worker_state"], "completed")
        self.assertEqual(finished["turn"], {"ok": True, "exit_code": 0, "skipped_worker": True})
        self.assertEqual(finished["metrics"], {"output_tokens": 0, "input_tokens": 0, "cached_input_tokens": 0})
        self.assertEqual(finished["audit"], result["audit"])
        self.assertEqual(finished["verify"], result["verify"])

    def test_failed_reverify_preserves_session_for_worker_continuation(self):
        first = self.cli("run", "batch", "left")
        self.verify.return_value = {"ok": False, "exit_code": 2}
        with patch.object(bbx_retries, "record_round_retry", side_effect=OSError("journal unavailable")):
            result = self.cli("reverify", "batch", "left", "--auto-stage", ok=False)
        self.assertEqual(result["reason"], "VERIFY_FAILED")
        self.assertEqual(result["session_id"], lifecycle.SESSION)
        self.assertEqual(self.state()["session_id"], lifecycle.SESSION)
        self.assertEqual(self.state()["backend"], first["backend"])
        self.assertFalse(result["staged"])
        self.worker.assert_called_once()

        self.worker.side_effect = lambda request: self.completed(request, action="resume")
        self.verify.return_value = {"ok": True, "exit_code": 0}
        resumed = self.cli("run", "batch", "left", "--continue", "--expect-round", "r2")
        self.assertEqual(resumed["pinned_oid"], first["pinned_oid"])
        self.assertEqual(self.worker.call_args.args[0].session_id, lifecycle.SESSION)

    def test_dirty_salvage_and_reverify_end_to_end_journal_and_report(self):
        log_dir = self.root / "retry-logs"
        cache = self.wt / ".pnpm-store" / "v11" / "index.db"

        def dirty_worker(request):
            turn = self.completed(request)
            cache.parent.mkdir(parents=True, exist_ok=True)
            cache.write_text("store index")
            return turn

        with patch.dict(os.environ, {"CODEX_BLACKBOX_LOG_DIR": str(log_dir)}):
            self.worker.side_effect = dirty_worker
            first = self.cli("run", "batch", "left", "--auto-stage", ok=False)
            self.assertEqual((first["phase"], first["reason"]), ("audit", "FENCE_REJECTED"))
            self.assertEqual(self.state()["head_sha"], first["pinned_oid"])
            cache.unlink()
            cache.parent.rmdir()
            cache.parent.parent.rmdir()

            reverified = self.cli("reverify", "batch", "left", "--expect-round", "r1", "--auto-stage")
            self.assertEqual(self.assert_staged(reverified, "batch", "left", self.wt), first["pinned_oid"])
            self.worker.assert_called_once()

            journal = log_dir / defaults.RETRY_JOURNAL_FILENAME
            self.assertTrue(journal.is_file())
            self.assertEqual(stat.S_IMODE(journal.stat().st_mode), 0o600)
            report = cli(self, "retry-report", "--json", "--repo", self.repo, "--days", "3")
            self.assertEqual(report["totals"]["retries"], 1)
            self.assertEqual(report["totals"]["direct_reverify_pass_count"], 1)
            self.assertEqual(report["totals"]["same_commit_wasted_count"], 0)
            self.assertEqual(report["totals"]["unknown_timestamp_count"], 0)
            self.assertEqual(report["totals"]["duration_sample_count"], 1)
            self.assertEqual(report["by_trigger_cause"], {"dirty_worktree_cache": 1})
            self.assertEqual(report["by_retry_action"], {"direct_reverify_pass": 1})

    def test_orphaned_reverify_recovers_without_worker_and_preserves_unknown_duration_and_zero_metrics(self):
        self.verify.return_value = {"ok": False, "exit_code": 1}
        first = self.cli("run", "batch", "left", ok=False)
        bbx_ledger.append_event(self.repo, "batch", {
            "type": "round_started", "slice_id": "left", "round_id": "r2", "dispatch_kind": "reverify",
            "spec": self.state()["spec"], "spec_version": 1, "backend": first["backend"],
            "tier": "sol", "expected_head_sha": first["pinned_oid"], "session_id": first["session_id"],
            "compaction_extensions": 0, "continuation": True, "findings": [], "note": "",
        })
        self.verify.return_value = {"ok": True, "exit_code": 0, "vacuous": False}
        recovered = self.cli("reverify", "batch", "left", "--expect-round", "r2", "--auto-stage")
        self.assertEqual(recovered["round_id"], "r3")
        self.assertEqual(self.assert_staged(recovered, "batch", "left", self.wt), first["pinned_oid"])
        self.worker.assert_called_once()
        r2_finished = next(event for event in self.events("batch")
                           if event["type"] == "round_finished" and event["round_id"] == "r2")
        self.assertIsNone(r2_finished["duration_ms"])
        self.assertEqual(r2_finished["dispatch_kind"], "reverify")
        self.assertEqual(r2_finished["metrics"], {"output_tokens": 0, "input_tokens": 0, "cached_input_tokens": 0})
        self.assertEqual(r2_finished["turn"], {"ok": False, "exit_code": 75, "skipped_worker": True})

    def test_orphaned_worker_round_still_blocks_reverify_and_recovers_with_unknown_duration(self):
        first = self.cli("run", "batch", "left")
        bbx_ledger.append_event(self.repo, "batch", {
            "type": "round_started", "slice_id": "left", "round_id": "r2",
            "spec": self.state()["spec"], "spec_version": 1, "backend": first["backend"],
            "tier": "sol", "expected_head_sha": first["pinned_oid"], "session_id": first["session_id"],
            "compaction_extensions": 0, "continuation": True, "findings": [], "note": "",
        })
        rejected = self.cli("reverify", "batch", "left", "--expect-round", "r2", ok=False)
        self.assertEqual((rejected["phase"], rejected["reason"]), ("round", "ROUND_INTERRUPTED"))
        self.worker.side_effect = lambda request: self.completed(request, action="resume")
        resumed = self.cli("run", "batch", "left", "--continue", "--expect-round", "r2")
        self.assertEqual(resumed["round_id"], "r3")
        r2_finished = next(event for event in self.events("batch")
                           if event["type"] == "round_finished" and event["round_id"] == "r2")
        self.assertIsNone(r2_finished["duration_ms"])


class RetryReportAndGuardTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()

    def test_retry_report_cli_delegates_filters_and_writes_requested_format(self):
        repo = self.root / "repo"
        repo.mkdir()
        json_path, md_path = (self.root / "reports" / name for name in ("summary.json", "summary.md"))
        since, until = "2026-01-01", "2026-01-04"
        report = {"schema": bbx_retries.RETRY_REPORT_SCHEMA, "totals": {"retries": 2}}
        with patch.object(bbx_retries, "build_retry_report", return_value=report) as build:
            result = cli(self, "retry-report", "--json", "--repo", repo, "--days", "7", "--since", since,
                         "--until", until, "--out", json_path)
            self.assertEqual(result, {"ok": True, **report})
            self.assertEqual(json.loads(json_path.read_text()), report)
            self.assertEqual(stat.S_IMODE(json_path.stat().st_mode), 0o600)
            build.assert_called_once_with(repo=repo, days=7, since=since, until=until)
            build.reset_mock()
            markdown = bbx_retries.render_retry_report_markdown(report)
            result = cli(self, "retry-report", "--out", md_path)
            self.assertEqual(result, {"ok": True, "markdown": markdown, "totals": report["totals"]})
            self.assertEqual(md_path.read_text(), markdown)
            build.assert_called_once_with(repo=None, days=defaults.DEFAULT_RETRY_REPORT_DAYS, since=None, until=None)
            build.reset_mock()
            cli(self, "retry-report", "--json", "--since", since)
            build.assert_called_once_with(repo=None, days=None, since=since, until=None)
            build.reset_mock()
            for days in ("0", "-1", "1.5", "bad"):
                with self.subTest(days=days):
                    self.assertEqual(cli(self, "retry-report", "--days", days, ok=False)["reason"], "INVALID_ARGUMENTS")
            build.assert_not_called()
        self.assertEqual(cli(self, "retry-report", "--since", "not-a-date", ok=False)["reason"], "INVALID_ARGUMENTS")

    def test_coordinator_and_slice_bound_permissions_and_hook_actions(self):
        repo, wt, other = (self.root / name for name in ("repo", "wt", "other"))
        for path in (repo, wt, other):
            path.mkdir()
        script = self.root / policy.BBX_INSTALLED_PLUGIN.removeprefix("~/") / "runtime/bbx.py"
        script.parent.mkdir(parents=True)
        script.touch()
        call_bbx = f"python3 -B {shlex.quote(str(script))}"
        reverify = f"{call_bbx} reverify {shlex.quote(str(repo))} batch left --auto-stage --expect-round r1"
        report = f"{call_bbx} retry-report --json --repo {shlex.quote(str(other))}"
        lock = {"task": "left", "repo": str(repo), "wt": str(wt)}

        def denial(command, role):
            return shell_guard.locked_bbx_command_denial(
                command, str(repo), {**lock, "role": role}, home=self.root,
                slice_matcher=lambda *binding: binding == (str(repo), "batch", "left", str(wt)),
            )

        for command, action in ((reverify, "reverify_slice"), (report, "retry_report")):
            self.assertTrue(shell_guard.is_trusted_coordinator_bbx_command(command, str(repo), home=self.root))
            self.assertEqual(shell_guard.host_command_denial(command, str(repo), (), False, home=self.root), "")
            self.assertIn(action, VALID_ACTIONS)
            result = classify_post_tool("run_command", {"CommandLine": command}, "", 0, cwd=str(repo))
            self.assertEqual(result[:2], ("worktree", action))
        self.assertEqual(denial(reverify, "squad_lead"), "")
        self.assertTrue(denial(reverify.replace("batch left", "batch right"), "squad_lead"))
        self.assertTrue(denial(reverify.replace("batch left", "other left"), "squad_lead"))
        for role in ("squad_lead", "worker", "reviewer"):
            with self.subTest(role=role):
                self.assertTrue(denial(report, role))
        for role in ("worker", "reviewer"):
            self.assertTrue(denial(reverify, role))
        self.assertIn("reverify", plugin_hook.BBX_EXEC_UNLOCK_SUBCMDS)
