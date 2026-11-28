"""Exercise the retry engine against V9 audit, worker, and ledger records."""

import json
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest

PLUGIN = Path(__file__).resolve().parents[1] / "plugin"
sys.path[:0] = [str(PLUGIN), str(PLUGIN / "runtime"), str(PLUGIN / "scripts")]

import bbx_retries as retries
import bbx_ledger as ledger
from guards.defaults import RETRY_EVIDENCE_EXCERPT_LIMIT

BASE = "a" * 40
TIP = "b" * 40
NOW = "2026-11-28T12:00:00Z"
IN_WINDOW = "2026-11-27T11:00:00Z"
OUTSIDE_WINDOW = "2026-11-20T12:00:00Z"


def audit_failure(*, paths=(), violations=(), reason="FENCE_REJECTED", **fields):
    return dict(
        ok=False, fence_ok=False, phase="audit", reason=reason, pinned_oid=TIP,
        audit={"pinned_oid": TIP, "dirty_paths": list(paths), "violations": list(violations),
               "delta_commits": [TIP]},
        **fields,
    )


def verified(*, ok=True, dispatch="worker", delta=()):
    return dict(
        ok=ok, phase="finished" if ok else "verify", reason="" if ok else "VERIFY_NONZERO_EXIT",
        dispatch_kind=dispatch, pinned_oid=TIP, fence_ok=True, audit={"delta_commits": list(delta)},
    )


class ClassificationTests(unittest.TestCase):
    def test_dirty_path_segments_and_cascade_use_the_most_recent_earlier_round(self):
        stale = audit_failure(violations=["BAD_ROUND_TRAILER: BBX-Round must appear once and match r2"])
        expected = (
            ("packages/frontend/.pnpm-store/v10/cache", "dirty_worktree_cache"),
            ("_build/default/a.cmi", "dirty_worktree_cache"),
            ("pkg/targeted/.pnpm-store-backup/source.py", "dirty_worktree_other"),
        )
        for path, cause in expected:
            with self.subTest(path=path):
                dirty = audit_failure(paths=[path])
                self.assertEqual(retries.classify_retry_transition(dirty, stale)["trigger_cause"], cause)
                result = retries.classify_retry_transition(stale, verified(), earlier_rounds=(dirty,))
                self.assertEqual((result["trigger_cause"], result["cascade_from"]),
                                 ("stale_round_trailer_cascade", cause))
                intervening = audit_failure(violations=["SCOPE_VIOLATION: source.py"])
                result = retries.classify_retry_transition(stale, verified(), earlier_rounds=(dirty, intervening))
                self.assertIsNone(result["cascade_from"])

    def test_failure_precedence(self):
        cases = [
            (audit_failure(violations=["EMPTY_CHAIN: No commits"]), "empty_chain_misdispatch"),
            (audit_failure(reason="NO_STEP_PROGRESS"), "empty_chain_misdispatch"),
            (audit_failure(paths=[".cache/db"], violations=["ASSET_TOO_LARGE: image.png"]),
             "fence_scope_or_asset"),
            (audit_failure(violations=["OUT_OF_SCOPE: 'docs/EMPTY_CHAIN.md' is not covered by any Allowed Scope rule"]),
             "fence_scope_or_asset"),
            (audit_failure(violations=["[deadbeef01] OUT_OF_SCOPE: 'docs/BAD_ROUND_TRAILER.md'"]),
             "fence_scope_or_asset"),
            (audit_failure(violations=["[deadbeef01] BAD_ROUND_TRAILER: BBX-Round mismatch"]),
             "stale_round_trailer_cascade"),
            (dict(phase="verify", reason="VERIFY_TIMEOUT", verify={"output_tail": "command not found"}),
             "verify_vacuous_or_timeout"),
            (dict(phase="verify", verify={"vacuous": True}), "verify_vacuous_or_timeout"),
            (dict(phase="verify", reason="VERIFY_SETUP_FAILED"), "verify_env_or_sandbox"),
            (dict(phase="verify", verify={"reason": "SEATBELT_UNAVAILABLE"}), "verify_env_or_sandbox"),
            (dict(phase="verify", verify={"output_tail": "ModuleNotFoundError: No module named foo"}),
             "verify_env_or_sandbox"),
            (dict(phase="verify", verify={"output_tail": "AssertionError: 1 != 2"}), "verify_test_or_build_failed"),
            (dict(phase="verify", reason="HOST_CHECK_INTERRUPTED"), "upstream_timeout_or_interrupt"),
            (dict(phase="preflight", reason="proxy_port_unreachable"), "upstream_timeout_or_interrupt"),
            (dict(phase="turn", reason="receipt_invalid"), "upstream_turn_failed"),
            (dict(phase="preflight", reason="backend_unsupported"), "upstream_turn_failed"),
            (dict(phase="unexpected"), "other"),
        ]
        for previous, cause in cases:
            with self.subTest(cause=cause, previous=previous):
                self.assertEqual(retries.classify_retry_transition(previous, verified())["trigger_cause"], cause)

    def test_environment_and_upstream_diagnostics(self):
        diagnostics = (
            "command not found", "Cannot find module", "Operation not permitted", "fetch failed",
            "is unavailable", "ENOENT", "EPERM", "No module named", "mkdtemp failed",
        )
        for diagnostic in diagnostics:
            with self.subTest(diagnostic=diagnostic):
                previous = {"phase": "verify", "verify": {"output_tail": f"\x9b31m{diagnostic}\x9b0m"}}
                result = retries.classify_retry_transition(previous, verified())
                self.assertEqual(result["trigger_cause"], "verify_env_or_sandbox")
                self.assertEqual(result["evidence"]["prev_verify_tail"], diagnostic)
        reasons = {
            "upstream_timeout_or_interrupt": (
                "idle_timeout", "wall_clock_exceeded", "tool_deadlock_timeout", "TURN_INTERRUPTED",
                "app_server_disconnect", "app_server_timeout", "proxy_port_unreachable",
                "upstream_network_errors", "HOST_CHECK_INTERRUPTED",
            ),
            "upstream_turn_failed": ("turn_failed", "receipt_invalid", "session_busy", "compaction_escalation"),
        }
        for cause, codes in reasons.items():
            for code in codes:
                with self.subTest(code=code):
                    self.assertEqual(retries.classify_retry_transition({"reason": code}, verified())["trigger_cause"],
                                     cause)

    def test_worker_receipts_spec_diff_and_recast_evidence(self):
        blocked = dict(phase="worker", reason="WORKER_NOT_COMPLETED", spec={"objective": "before", "removed": True})
        current = dict(verified(), spec={"objective": "after", "scope": {"allowed": ["src/"]}})
        changes = [{"spec": {"objective": "before", "intermediate": True}}]
        result = retries.classify_retry_transition(
            blocked, current, spec_events_between=changes,
            recast_between={"reason": "\x1b[31m Restart \x1b[0m" + "r" * 500},
        )
        self.assertEqual(result["spec_changed_keys"], ["intermediate", "objective", "removed", "scope"])
        self.assertEqual(result["trigger_cause"], "worker_blocked_spec_or_scope")
        self.assertTrue(result["recast_between"])
        self.assertEqual(len(result["recast_reason"]), RETRY_EVIDENCE_EXCERPT_LIMIT)
        self.assertTrue(result["recast_reason"].startswith("Restart "))
        self.assertEqual(retries.classify_retry_transition(
            dict(blocked, worker_receipt=json.dumps({"state": "blocked", "summary": "pnpm is not installed"})),
            current,
        )["trigger_cause"], "worker_blocked_toolchain")
        self.assertEqual(retries.classify_retry_transition(
            dict(blocked, detail="The upstream contract is missing a field"), verified(),
        )["trigger_cause"], "worker_blocked_spec_or_scope")
        self.assertEqual(retries.classify_retry_transition(
            dict(blocked, worker_receipt={"assumptions": ["Network access is blocked."]}), verified(),
        )["trigger_cause"], "worker_blocked_toolchain")
        self.assertEqual(retries.classify_retry_transition(
            dict(blocked, detail="Could not finish"), verified(),
        )["trigger_cause"], "worker_not_completed_other")

    def test_action_depends_on_fence_pins_delta_and_dispatch(self):
        previous = audit_failure(paths=["_build/a"])
        cases = [
            (verified(), "worker_same_commit_wasted", True),
            (verified(ok=False), "worker_same_commit_wasted", True),
            (verified(dispatch="reverify"), "direct_reverify_pass", True),
            (verified(ok=False, dispatch="reverify"), "direct_reverify_fail", True),
            (dict(verified(ok=False), fence_ok=False), "worker_rework_fail", True),
            (verified(delta=[TIP]), "worker_rework_pass", False),
            (dict(verified(), audit={}), "worker_rework_pass", False),
        ]
        for current, action, same_commit in cases:
            with self.subTest(action=action, current=current):
                result = retries.classify_retry_transition(previous, current)
                self.assertEqual((result["retry_action"], result["same_commit"]), (action, same_commit))
        invalid = dict(verified(), pinned_oid="deadbeef")
        self.assertFalse(retries.classify_retry_transition(invalid, invalid)["same_commit"])

    def test_evidence_is_bounded_and_escapes_are_removed(self):
        previous = audit_failure(
            paths=[f"_build/{n}" for n in range(6)], violations=[f"VIOLATION: {n}" for n in range(4)],
            worker_receipt={"summary": "\x1b]8;;https://example.org\x1b\\summary\x1b]8;;\x07"},
            verify={"output_tail": "\x1b[0mline 1\nline 2 " + "x" * 500},
        )
        current = dict(verified(ok=False), turn={"summary": "new\tresult"})
        evidence = retries.classify_retry_transition(previous, current)["evidence"]
        self.assertEqual(set(evidence), {
            "prev_phase", "prev_reason", "prev_dirty_paths", "prev_dirty_count", "prev_violations",
            "prev_verify_tail", "prev_summary", "curr_summary", "curr_phase", "curr_reason", "curr_ok",
        })
        self.assertEqual((evidence["prev_dirty_count"], len(evidence["prev_dirty_paths"])), (6, 5))
        self.assertEqual(len(evidence["prev_violations"]), 3)
        self.assertEqual(len(evidence["prev_verify_tail"]), RETRY_EVIDENCE_EXCERPT_LIMIT)
        self.assertTrue(evidence["prev_verify_tail"].startswith("line 1 line 2 "))
        self.assertEqual((evidence["prev_summary"], evidence["curr_summary"], evidence["curr_ok"]),
                         ("summary", "new result", False))


def round_rows(round_id, finish, *, slice_id="build", spec=None, started=None, **fields):
    start = dict(type="round_started", slice_id=slice_id, round_id=round_id, **(started or {}))
    if spec is not None:
        start["spec"] = spec
    return [start, dict(type="round_finished", slice_id=slice_id, round_id=round_id, **{**finish, **fields})]


class LedgerFixture(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="bbx-retry-test-")
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.log = self.root / "logs"
        self.journal = self.log / "retries.jsonl"
        self.config = self.root / "config"
        self.config.mkdir()

    def make_repo(self, name):
        path = self.root / name
        path.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main", "--template=", str(path)], check=True)
        return path

    def write_run(self, repo, *events, run_id="batch", ts=None, slices=("build",)):
        created = {
            "type": "run_created", "target_ref": "refs/heads/main", "base_sha": BASE, "planned_slices": list(slices),
        }
        if ts is not None:
            created["ts"] = ts
        rows = [created, *(dict(type="slice_created", slice_id=name, wt_real=str(repo), spec={}) for name in slices)]
        rows.extend(events)
        rows = [dict(row, run_id=run_id) if row is not None else None for row in rows]
        path = ledger.run_log_path(repo, run_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(row) + "\n" if row is not None else "\n" for row in rows),
                        encoding="utf-8")
        return path, rows

    def report(self, **options):
        return retries.build_retry_report(log_dir=self.log, config_dir=self.config, now=NOW, **options)

    def set_workspaces(self, *paths):
        (self.config / "workspace_state.json").write_text(
            json.dumps({"workspaces": {str(path): {} for path in paths}}), encoding="utf-8",
        )


class JournalTests(LedgerFixture):
    def test_record_preserves_lines_metrics_recast_and_private_file_mode(self):
        repo = self.make_repo("primary")
        before = {"verify_cmd": "old"}
        after = {"verify_cmd": "new", "scope": {"allowed": ["src/"]}}
        path, _ = self.write_run(
            repo,
            *round_rows("r1", audit_failure(paths=["app/.pnpm-store/test"]), spec=before),
            None,
            dict(type="slice_recast", slice_id="build", reason="reset workspace"),
            dict(type="spec_updated", slice_id="build", spec=after),
            *round_rows(
                "r2", verified(delta=[TIP]), spec=after, ts="2026-11-28T08:00:00Z", duration_ms=0,
                metrics={"input_tokens": 120, "cached_input_tokens": 50, "output_tokens": 7, "extra": 5},
            ),
            *round_rows("r3", {key: value for key, value in verified().items() if key != "dispatch_kind"},
                        started={"dispatch_kind": "reverify"}, ts="2026-11-28T09:00:00Z"),
        )
        self.assertIsNone(retries.record_round_retry(repo, "batch", "build", "r1", log_dir=self.log))
        self.assertFalse(self.log.exists())
        record = retries.record_round_retry(repo, "batch", "build", "r2", log_dir=self.log)
        self.assertEqual(record["schema"], retries.RETRY_RECORD_SCHEMA)
        self.assertEqual(record["metrics"], {"output_tokens": 7, "input_tokens": 120, "cached_input_tokens": 50})
        self.assertEqual((record["ts"], record["duration_ms"]), ("2026-11-28T08:00:00Z", 0))
        self.assertEqual(record["spec_changed_keys"], ["scope", "verify_cmd"])
        self.assertTrue(record["recast_between"])
        self.assertEqual(record["recast_reason"], "reset workspace")
        self.assertEqual(record["local_only"], {
            "repo_root": str(repo), "repo_name": "primary", "target_ref": "refs/heads/main",
            "ledger_path": str(path), "prev_line": 4, "curr_line": 9,
        })
        self.assertEqual(record, retries.record_round_retry(repo, "batch", "build", "r2", log_dir=self.log))
        self.assertEqual(len(self.journal.read_bytes().splitlines()), 1)
        self.journal.chmod(0o644)
        self.assertEqual(record, retries.record_round_retry(repo, "batch", "build", "r2", log_dir=self.log))
        self.assertEqual(stat.S_IMODE(self.journal.stat().st_mode), 0o600)
        self.assertEqual(len(self.journal.read_bytes().splitlines()), 1)
        self.journal.chmod(0o644)
        with self.journal.open("ab") as stream:
            stream.write(b'{"torn":')
        later = retries.record_round_retry(repo, "batch", "build", "r3", log_dir=self.log)
        self.assertFalse(later["recast_between"])
        self.assertEqual(later["retry_action"], "direct_reverify_pass")
        self.assertEqual(stat.S_IMODE(self.journal.stat().st_mode), 0o600)
        self.assertEqual([json.loads(line) for line in self.journal.read_bytes().splitlines()], [record, later])

    def test_supplied_events_require_a_completed_predecessor_in_the_same_slice(self):
        repo = self.make_repo("primary")
        _, rows = self.write_run(
            repo,
            dict(type="round_started", slice_id="build", round_id="r1"),
            dict(type="slice_recast", slice_id="build", reason="interrupted"),
            *round_rows("r1", verified(), slice_id="other"),
            *round_rows("r2", verified()),
            *round_rows("r3", verified()),
            dict(type="round_started", slice_id="build", round_id="r4"),
            slices=("build", "other"),
        )
        self.assertIsNone(retries.record_round_retry(repo, "new", "build", "r3", events=rows, log_dir=self.log))
        for round_id in ("r2", "r4", "r5"):
            with self.subTest(round_id=round_id):
                self.assertIsNone(retries.record_round_retry(
                    repo, "batch", "build", round_id, events=rows, log_dir=self.log,
                ))
        record = retries.record_round_retry(repo, "batch", "build", "r3", events=rows, log_dir=self.log)
        self.assertEqual((record["prev_round_id"], record["round_id"]), ("r2", "r3"))


class ReportTests(LedgerFixture):
    def test_combines_cascades_and_counts_same_commit_pass_and_failure(self):
        first = self.make_repo("pnpm")
        second = self.make_repo("moonbit")
        self.set_workspaces(first, second)
        trailer = audit_failure(violations=["BAD_ROUND_TRAILER: Wrong BBX-Round"])

        def timed(round_id, result, *, output=0):
            return round_rows(round_id, result, ts=f"2026-11-27T{int(round_id[1:]):02d}:00:00Z",
                              duration_ms=12, metrics={"output_tokens": output})

        self.write_run(
            first,
            *timed("r1", audit_failure(paths=["web/.pnpm-store/index"])),
            *timed("r2", trailer),
            *timed("r3", verified(), output=800),
            *timed("r4", verified(ok=False), output=1500),
            *timed("r5", verified(ok=False, dispatch="reverify")),
            *timed("r6", verified(dispatch="reverify")),
            ts=IN_WINDOW,
        )
        self.write_run(
            second,
            *timed("r1", audit_failure(paths=["_build/module/core.mi"])),
            *timed("r2", trailer),
            *timed("r3", verified(ok=False), output=1500),
            *timed("r4", verified(ok=False), output=2000),
            *timed("r5", verified(), output=2300),
            ts=IN_WINDOW,
        )
        for repo in (first, second):
            retries.record_round_retry(repo, "batch", "build", "r3", log_dir=self.log)

        report = self.report()
        self.assertEqual(report["schema"], retries.RETRY_REPORT_SCHEMA)
        self.assertEqual(report["totals"], {
            "repos": 2, "batches": 2, "slices": 2, "rounds": 11, "retries": 9,
            "direct_reverify_count": 2, "direct_reverify_pass_count": 1, "same_commit_wasted_count": 5,
            "same_commit_wasted_output_tokens": 8100, "total_retry_output_tokens": 8100, "timed_sample_count": 9,
            "unknown_timestamp_count": 0, "unknown_timestamp_runs": 0,
            "duration_sample_count": 9, "unknown_duration_count": 0, "total_retry_duration_ms": 108,
        })
        self.assertEqual(report["by_retry_action"], {
            "direct_reverify_fail": 1, "direct_reverify_pass": 1,
            "worker_rework_fail": 2, "worker_same_commit_wasted": 5,
        })
        self.assertEqual(report["by_trigger_cause"]["dirty_worktree_cache"], 2)
        self.assertIn({
            "trigger_cause": "stale_round_trailer_cascade", "retry_action": "worker_same_commit_wasted", "count": 2,
        }, report["by_cause_and_action"])
        self.assertEqual(report["cascade_chains"], [{
            "cascade_from": "dirty_worktree_cache", "trigger_cause": "stale_round_trailer_cascade", "count": 2,
        }])
        self.assertEqual([(row["repo_name"], row["retries"]) for row in report["by_repo"]],
                         [("moonbit", 4), ("pnpm", 5)])
        self.assertEqual([row["ts"] for row in report["items"]],
                         sorted((row["ts"] for row in report["items"]), reverse=True))
        wasted = [row for row in report["items"] if row["retry_action"] == "worker_same_commit_wasted"]
        self.assertEqual({row["evidence"]["curr_ok"] for row in wasted}, {False, True})

        self.journal.unlink()
        self.assertEqual(self.report(), report)
        markdown = retries.render_retry_report_markdown(report)
        for fragment in ("BBX 重跑归因汇总", "直接复验 2 次", "同提交白派 5 次", "8100", "级联提醒",
                         "| 缓存或构建产物污染 |", "有效时长样本 9 个", "平均 12.0 毫秒", "| moonbit |"):
            with self.subTest(fragment=fragment):
                self.assertIn(fragment, markdown)

    def test_discovers_each_source_skips_invalid_repos_and_limits_explicit_repo(self):
        indexed, configured, telemetered, extra = (
            self.make_repo(name) for name in ("indexed", "configured", "telemetered", "extra")
        )
        missing = self.root / "missing"
        non_git = self.root / "non-git"
        non_git.mkdir()
        for repo in (indexed, configured, telemetered, extra):
            path, _ = self.write_run(repo, *round_rows("r1", verified(ok=False), ts=IN_WINDOW),
                                     *round_rows("r2", verified(dispatch="reverify"), ts=IN_WINDOW))
            if repo == indexed:
                row = retries.record_round_retry(repo, "batch", "build", "r2", log_dir=self.log)
                path.unlink()
                with self.journal.open("a", encoding="utf-8") as stream:
                    stale = {**row, "repo_hash": retries.telemetry.hash_repo(str(missing)),
                             "local_only": {"repo_root": str(missing)}}
                    stream.write(json.dumps(stale) + "\n")
        self.set_workspaces(configured, missing, non_git)
        events = self.log / "events"
        events.mkdir()
        (events / "2026-11-27.jsonl").write_text("".join(
            json.dumps({"local_only": {"workspace": str(repo)}}) + "\n"
            for repo in (telemetered, configured, non_git, missing)
        ), encoding="utf-8")
        report = self.report(extra_repos=(extra, missing, non_git))
        self.assertEqual(report["totals"]["retries"], 4)
        self.assertEqual({row["repo_name"]: row["ts_source"] for row in report["items"]}, {
            "indexed": "journal_ts", "configured": "round_ts", "telemetered": "round_ts", "extra": "round_ts",
        })
        subdir = indexed / "src"
        subdir.mkdir()
        explicit = self.report(repo=subdir, extra_repos=(extra,))
        self.assertEqual([row["repo_name"] for row in explicit["items"]], ["indexed"])
        self.assertEqual(explicit["totals"]["repos"], 1)
        self.assertEqual(self.report(repo=non_git)["totals"]["retries"], 0)

    def test_window_excludes_untimed_retries_and_keeps_timestamp_and_duration_provenance(self):
        repo = self.make_repo("legacy")
        self.write_run(
            repo, *round_rows("r1", audit_failure(violations=["EMPTY_CHAIN: No commits"])),
            *round_rows("r2", verified(delta=[TIP]), started={"ts": IN_WINDOW}, duration_ms=-1), run_id="unknown",
        )
        self.write_run(
            repo, *round_rows("r1", verified(ok=False)),
            *round_rows("r2", verified(dispatch="reverify"), ts="invalid", duration_ms=False),
            *round_rows("r3", verified(dispatch="reverify"), started={"duration_ms": 777}),
            run_id="fallback", ts=IN_WINDOW,
        )
        since = "2026-11-27T10:00:00-01:00"
        self.write_run(
            repo, *round_rows("r1", verified(ok=False), ts=OUTSIDE_WINDOW),
            *round_rows("r2", verified(ok=False), ts="2026-11-27T10:59:59Z", duration_ms=5),
            *round_rows("r3", verified(ok=False, dispatch="reverify"), ts=since, duration_ms=1.5),
            *round_rows("r4", verified(dispatch="reverify"), ts=NOW, duration_ms=0),
            *round_rows("r5", verified(), ts="2026-11-28T12:00:01Z", duration_ms=10),
            run_id="mixed", ts=OUTSIDE_WINDOW,
        )
        mixed = retries.record_round_retry(repo, "mixed", "build", "r3", log_dir=self.log)
        fallback = retries.record_round_retry(repo, "fallback", "build", "r3", log_dir=self.log)
        journal_ts = "2026-11-27T13:00:00Z"
        self.journal.write_text(
            json.dumps({**mixed, "ts": OUTSIDE_WINDOW, "trigger_cause": "other", "duration_ms": 50,
                        "metrics": {"output_tokens": 10}, "local_only": {"prev_line": 99}}) + "\n"
            + json.dumps({**fallback, "ts": journal_ts, "duration_ms": -5}) + "\n", encoding="utf-8",
        )
        report = self.report(repo=repo, since=since, until=NOW)
        self.assertEqual([(row["run_id"], row["round_id"], row["ts_source"], row["duration_ms"])
                          for row in report["items"]], [
            ("mixed", "r4", "round_ts", 0),
            ("fallback", "r3", "journal_ts", None),
            ("fallback", "r2", "run_created_fallback", None),
            ("mixed", "r3", "round_ts", 50),
        ])
        self.assertEqual(report["items"][1]["ts"], journal_ts)
        patched = report["items"][-1]
        self.assertEqual((patched["ts"], patched["prev_line"], patched["output_tokens"], patched["trigger_cause"]),
                         (since, 6, 10, "verify_test_or_build_failed"))
        self.assertEqual({key: report["totals"][key] for key in (
            "retries", "timed_sample_count", "unknown_timestamp_count", "unknown_timestamp_runs",
            "duration_sample_count", "unknown_duration_count", "total_retry_duration_ms",
        )}, {"retries": 4, "timed_sample_count": 4, "unknown_timestamp_count": 1, "unknown_timestamp_runs": 1,
             "duration_sample_count": 2, "unknown_duration_count": 2, "total_retry_duration_ms": 50})

        default_window = self.report(repo=repo)
        self.assertEqual(default_window["window"], {"days": 3, "since": None, "until": None})
        self.assertEqual(default_window["totals"]["retries"], 5)
        self.assertNotIn("unknown", {row["run_id"] for row in default_window["items"]})
        historical = self.report(repo=repo, days=None)
        unknown = historical["items"][-1]
        self.assertEqual((unknown["run_id"], unknown["ts"], unknown["ts_source"], unknown["duration_ms"]),
                         ("unknown", None, "unknown", None))
        rendered = retries.render_retry_report_markdown(report)
        for fragment in ("1 次使用批次创建时间", "1 次无时间戳", "1 个批次缺少时间戳", "平均 25.0 毫秒",
                         "无时间戳的重跑在窗口统计之外单列"):
            self.assertIn(fragment, rendered)

    def test_recast_and_spec_events_are_attached_only_to_their_slice(self):
        repo = self.make_repo("recast")
        blocked = dict(phase="worker", reason="WORKER_NOT_COMPLETED", ok=False)
        self.write_run(
            repo,
            *round_rows("r1", blocked, spec={"objective": "old"}),
            *round_rows("r1", blocked, slice_id="docs", spec={"objective": "docs"}),
            dict(type="spec_updated", slice_id="build", spec={"objective": "new"}),
            dict(type="slice_recast", slice_id="build", reason="archive old state"),
            *round_rows("r2", verified(delta=[TIP]), slice_id="docs", spec={"objective": "docs"}, ts=IN_WINDOW),
            *round_rows("r2", verified(delta=[TIP]), spec={"objective": "new"}, ts=IN_WINDOW),
            slices=("build", "docs"), ts=IN_WINDOW,
        )
        report = self.report(repo=repo)
        build, docs = report["items"]
        self.assertEqual(report["totals"]["retries"], 2)
        self.assertEqual((build["slice_id"], build["recast_between"], build["recast_reason"]),
                         ("build", True, "archive old state"))
        self.assertEqual((build["spec_changed_keys"], build["trigger_cause"]),
                         (["objective"], "worker_blocked_spec_or_scope"))
        self.assertEqual((docs["slice_id"], docs["recast_between"], docs["trigger_cause"]),
                         ("docs", False, "worker_not_completed_other"))

    def test_unbounded_report_sorts_multiple_untimed_retries_without_error(self):
        repo = self.make_repo("untimed")
        self.write_run(
            repo,
            *round_rows("r1", audit_failure(paths=[".pnpm-store/a"])),
            *round_rows("r2", verified(delta=[TIP])),
            run_id="old1",
        )
        self.write_run(
            repo,
            *round_rows("r1", verified(ok=False)),
            *round_rows("r2", verified(dispatch="reverify")),
            run_id="old2",
        )
        report = self.report(repo=repo, days=None)
        self.assertEqual(report["totals"]["retries"], 2)
        self.assertEqual(report["totals"]["unknown_timestamp_count"], 2)
        self.assertEqual([row["run_id"] for row in report["items"]], ["old1", "old2"])

    def test_spec_update_after_dispatch_applies_to_the_next_round(self):
        repo = self.make_repo("mid-round-spec")
        blocked = dict(phase="worker", reason="WORKER_NOT_COMPLETED", ok=False)
        before = {"intent": "same"}
        after = {"intent": "changed"}
        self.write_run(
            repo,
            *round_rows("r1", blocked, spec=before, ts="2026-11-27T10:00:00Z"),
            dict(type="round_started", slice_id="build", round_id="r2", spec=before),
            dict(type="spec_updated", slice_id="build", spec=after),
            dict(type="round_finished", slice_id="build", round_id="r2", **blocked, ts="2026-11-27T11:00:00Z"),
            *round_rows("r3", verified(delta=[TIP]), spec=after, ts="2026-11-27T12:00:00Z"),
            ts=IN_WINDOW,
        )
        report = self.report(repo=repo)
        by_round = {row["round_id"]: row for row in report["items"]}
        self.assertEqual(by_round["r2"]["spec_changed_keys"], [])
        self.assertEqual(by_round["r2"]["trigger_cause"], "worker_not_completed_other")
        self.assertEqual(by_round["r3"]["spec_changed_keys"], ["intent"])
        self.assertEqual(by_round["r3"]["trigger_cause"], "worker_blocked_spec_or_scope")
