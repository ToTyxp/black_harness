"""Exercise the standalone Node reader against Python runtime facts."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

from boxes.codex_runner.daemon import Pool
from boxes.codex_runner.home import write_private
from boxes.codex_runner.transport import new_socket_path, remove_socket
from boxes.codex_runner.wire import STATE, decode, encode
from contracts.policies.guard_policy import get_guard_policy
from contracts.ports.runner_contract import ContextRead, PoolBinding, StopConfirmation, TurnResult
from tests.assembly._assembly_test_base import ISSUES, REPO_ROOT, RuntimeTestBase, review_for_merge
from tests.assembly.fixtures import change
from tests.contracts._occ_test_base import complete


class ObserverSubprojectTests(RuntimeTestBase):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.dict(os.environ, {
            "HOME": str(self.home), "BBX_CONFIG_DIR": str(self.cfg_dir), "BBX_LOG_DIR": str(self.log_dir),
        }))

    def node(self, script, *args, pass_fds=()):
        result = subprocess.run(
            ["node", "--input-type=module", "-e", script, *args], cwd=REPO_ROOT,
            capture_output=True, text=True, timeout=15, pass_fds=pass_fds,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def trace(self, repo, *keys):
        snapshot, details = self.node("""
            import { readTraceSnapshot, readDetail } from './bbx-observer/reader.mjs';
            import { assertTopologicalDag } from './bbx-observer/projection.mjs';
            const [, repo, ...keys] = process.argv;
            const snapshot = await readTraceSnapshot(repo);
            for (const graph of snapshot.traces) assertTopologicalDag(graph);
            const details = [];
            for (const key of keys) details.push(await readDetail(repo, key));
            console.log(JSON.stringify([snapshot, details]));
        """, str(repo), *keys)
        self.assertTrue(snapshot["traces"])
        public = json.dumps(snapshot)
        for field in ('"output_tail"', '"command"', '"verify_cmd"', 'private-summary', 'private-assumption'):
            self.assertNotIn(field, public)
        return snapshot, details

    def verify_trace(self, repo, snapshot, **expected):
        result = subprocess.run(
            ["node", "bbx-observer/bin/bbx-observer", "--verify", str(repo)], cwd=REPO_ROOT,
            capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
        report = json.loads(result.stdout)
        self.assertIs(report["ok"], True)
        row, = report["repos"]
        self.assertEqual(row["repo"], str(repo.resolve()))
        for field in ("ok", "idempotent", "dual_bill_ok"):
            self.assertIs(row[field], True, field)
        for field in ("dag_cycles", "mixed_exec_kind_nodes", "air_llm_nodes"):
            self.assertEqual(row[field], 0, field)
        for field in ("cold", "warm"):
            self.assertGreaterEqual(row["timing_ms"][field]["total"], 0)
        for field in ("raw_counts", "accounted_counts"):
            self.assertEqual(row[field], snapshot[field])
        self.assertGreater(row["raw_counts"]["ledger_events"], 0)
        self.assertGreater(row["connection_rate"], 0)
        for key, value in expected.items():
            self.assertEqual(row["raw_counts"][key], value, key)
            self.assertEqual(row["accounted_counts"][key], value, key)
        for key, value in row["accounted_counts"].items():
            self.assertEqual(value + row["orphan_counts"][key], row["raw_counts"][key], key)
        self.assertEqual(sum(row["orphan_reasons"].values()), len(snapshot["orphan_facts"]))
        for orphan in snapshot["orphan_facts"]:
            self.assertTrue(orphan["reason_code"])

    def assert_edge(self, graph, source, target, kind):
        matches = [edge for edge in graph["edges"] if (edge["from"], edge["to"], edge["kind"]) == (source, target, kind)]
        self.assertEqual(len(matches), 1, (source, target, kind, graph["edges"]))
        return matches[0]

    def assert_verification(self, verify, ok, marker):
        self.assertIs(verify["ok"], ok)
        self.assertEqual(verify["exit_code"] == 0, ok)
        self.assertNotIn("command", verify)
        for field in ("setup_ms", "exec_ms", "postcheck_ms"):
            self.assertGreaterEqual(verify[field], 0, field)
        self.assertIn(marker, verify["output_tail"])
        self.assertLessEqual(len(verify["output_tail"].encode("utf-8")), 8192)

    def snapshot(self, repo):
        return self.node("""
            import { readRepos, readStatus } from './bbx-observer/reader.mjs';
            import { sessions } from './bbx-observer/public/timeline.mjs';
            import { diagnose } from './bbx-observer/public/diagnose.mjs';
            const [ref] = await readRepos();
            const status = await readStatus(process.argv[1]);
            const now = Date.now();
            const { repos } = sessions([{ ref, status }], null, now, now);
            const workers = repos.flatMap(r => r.leads.flatMap(l => l.workers.map(w =>
                [l.name, w.kind, w.title, w.end])));
            console.log(JSON.stringify([status, workers, diagnose(repos).active.map(a => [a.code, a.reason])]));
        """, str(repo))

    def rollout(self, config, session, cwd, turns):
        folder = config / "codex-home/sessions/2026/12/21"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"rollout-2026-12-21T12-00-00-{session}.jsonl"
        rows = [{"type": "session_meta", "payload": {"id": session, "cwd": str(cwd), "cli_version": "0.179.0"}}]
        for turn_id, message in turns:
            rows.append({"type": "event_msg", "payload": {"type": "task_started", "turn_id": turn_id}})
            rows.append({"type": "event_msg", "payload": {"type": "task_complete", "turn_id": turn_id,
                                                         "last_agent_message": message}})
        path.write_text("".join(json.dumps(dict(row, timestamp=f"2026-12-21T12:00:{i:02d}Z")) + "\n"
                                for i, row in enumerate(rows)), encoding="utf-8")
        self.addCleanup(path.unlink, missing_ok=True)

    def test_runtime_facts_and_lazy_detail(self):
        repo = self.tmp / "repo"
        self.init_repo(repo)
        branch = "feat/plan"
        common = (str(repo), "--branch", branch)
        opened = self._local_bbx(self.runtime, "branch", *common, "--goal", "Plan",
                                 "--gate", "test -s ready.txt", "--max-attempts", "2")
        self._local_bbx(self.runtime, "review", *common, expected_code=1)
        self.assertEqual(self.snapshot(repo)[2], [["HARD_EXEC_FAIL", "REVIEW_GATE_FAILED"]])
        failed, _ = self.trace(repo)
        failure, = (n for graph in failed["traces"] for n in graph["nodes"]
                    if n["id"].startswith("rev_gate_fail:"))
        self.assertEqual((failure["kind"], failure["exec_kind"]), ("review_preflight", "det"))
        self.assertIn("HARD_EXEC_FAIL", [a["code"] for a in failed["alerts"]["active"]])

        def worker(request, *, request_id):
            request.confirm_start(request.budget.attempt_id)
            request.confirm_start(request.reserve_attempt(request.budget.attempt_id))
            return complete(request, "ready.txt", contents={"ready.txt": "ready"}, session_id="worker-session",
                            summary="private-summary", assumptions=("private-assumption",))

        spec = {"slice_id": "ready", "intent": "Add ready", "scope": {"allowed": ["ready.txt"]},
                "verify_cmd": "test -s ready.txt"}
        with patch.object(self.runtime.runner, "run_turn", side_effect=worker):
            batch = self._submit_wait(*common, "--request-id", "batch", "--run-id", "batch",
                                      "--max-attempts", "2", "--slices", json.dumps([spec]))
        tip = batch["landed_oid"]
        review_for_merge(self, repo, branch, tip)
        status, workers, alerts = self.snapshot(repo)
        self.assertEqual(alerts, [])
        current, = status["branches"]
        self.assertEqual(current["child_wt"], opened["child_wt"])
        self.assertTrue(current["created_at"])
        self.assertIsNone(current["merged_at"])
        review, = current["reviews"]
        self.assertTrue(review["started_at"] and review["ended_at"])
        self.assertTrue(any(name == branch and kind == "write" and end for name, kind, _, end in workers))
        self.assertTrue(any(name == branch and kind == "review" and end for name, kind, _, end in workers))
        ready, = status["runs"][0]["slices"]
        self.assertEqual(ready["tier_retries"], 1)
        self.assertIs(ready["verify_ok"], True)
        self.assertIsNone(ready["verify_reason"])
        self.assertEqual(sum(e["action"] == "tier_retry" for e in status["events"]), 1)
        self._local_bbx(self.runtime, "merge-main", str(repo), branch, tip, "--cleanup")
        active = (str(repo), "--branch", "feat/active")
        self._local_bbx(self.runtime, "branch", *active, "--goal", "Active", "--gate", "true")
        receipt = self._local_bbx(self.runtime, "delegate", *active, "--action", "open", "--deputy-id", "one",
                                  "--goal", "private-goal", "--gate", "true", "--allow", "private-scope/**")

        repos, status, detail = self.node("""
            import { readRepos, readStatus, readDetail } from './bbx-observer/reader.mjs';
            const repo = process.argv[1];
            console.log(JSON.stringify([await readRepos(), await readStatus(repo),
                                        await readDetail(repo, 'slice:batch/ready')]));
        """, str(repo))
        self.assertEqual([item["repo"] for item in repos], [str(repo)])
        self.assertNotIn("private-", json.dumps(status))
        for kind in ("events", "branches", "runs", "merges", "delegations"):
            self.assertEqual(status["corrupt_" + kind], 0, kind)
        branches = {row["branch"]: row for row in status["branches"]}
        merged = branches[branch]
        self.assertTrue(merged["created_at"] and merged["merged_at"])
        merge, = status["merges"]
        self.assertEqual(merge["instance_ref"], merged["instance_ref"])
        review, = merge["reviews"]
        self.assertEqual((review["reviewed_sha"], review["verdict"]), (tip, "PASS"))
        self.assertTrue(review["started_at"] and review["ended_at"])
        delegation, = status["delegations"]
        self.assertEqual(delegation["delegation_id"], receipt["delegation_id"])
        self.assertEqual(delegation["parent_instance_ref"], branches["feat/active"]["instance_ref"])
        self.assertEqual(delegation["child_instance_ref"], branches["feat/active--dep-one"]["instance_ref"])
        self.assertEqual(delegation["state"], "ACTIVE")
        self.assertTrue(delegation["created_at"])
        self.assertIsNone(delegation["ended_at"])
        run, = status["runs"]
        self.assertEqual(run["instance_ref"], merged["instance_ref"])
        self.assertEqual(run["run_id"], "batch")
        summary, = run["slices"]
        self.assertEqual(summary["session_id"], "worker-session")
        self.assertTrue(summary["started_at"] and summary["ended_at"])
        self.assertEqual(summary["exit_code"], 0)
        expected = dict(run_id="batch", slice_id="ready", round=1, intent=spec["intent"],
                        summary="private-summary", assumptions=["private-assumption"])
        self.assertEqual({key: detail[key] for key in expected}, expected)
        self.assertIn("ready.txt", detail["deliverables"])
        self.assertEqual(detail["dynamic_read_pins"], {})
        self.assertEqual(detail["reads"], [])
        self.assertIs(detail["ranges_unavailable"], True)
        snapshot, explicit = self.trace(repo, "slice:batch/ready/1")
        self.assertEqual(explicit, [detail])
        graph, = (g for g in snapshot["traces"] if any(n["id"] == failure["id"] for n in g["nodes"]))
        nodes = {n["id"]: n for n in graph["nodes"]}
        inference = nodes["worker_infer:batch:ready:r1"]
        self.assertEqual(inference["llm_metrics"]["tier_retries"], 1)
        # Both attempts started, but the runner returned no rollout turn ID.
        self.assertEqual(inference["llm_metrics"]["subturns"], [])
        self.assertEqual(sum(a["node_id"] == inference["id"] for a in graph["attempts"]), 2)
        self.assert_edge(graph, inference["id"], "local_gate:batch:ready:r1", "edits")
        candidate = self.assert_edge(graph, "local_gate:batch:ready:r1", "join_gate:batch:pub1", "candidate")
        self.assertTrue(candidate["artifact_id"])
        instance = merged["instance_ref"]
        verdict = self.assert_edge(graph, f"review_infer:{instance}:r1", f"merge_commit:{instance}", "review_verdict")
        self.assertEqual(verdict["artifact_id"], tip)
        self.assertIn("HARD_EXEC_FAIL", [a["code"] for a in graph["alerts"]["closed"]])
        self.verify_trace(repo, snapshot, runs=1, slice_rounds=1, started_attempts=2,
                          history_reviews=1, merges=1, delegations=1)
        deputy = Path(receipt["child_wt"])
        (deputy / "private-scope").mkdir()
        draft = change(deputy, "private-scope/result")
        self._local_bbx(self.runtime, "merge-branch", str(repo), receipt["child_branch"], draft, "--cleanup")
        status, _, alerts = self.snapshot(repo)
        self.assertEqual(alerts, [])
        self.assertEqual(status["corrupt_merges"], 0)
        closed, = status["delegations"]
        self.assertEqual(closed["state"], "ABSORBED")
        self.assertEqual(closed["ended_at"], closed["updated_at"])
        child, = (m for m in status["merges"] if m["instance_ref"] == closed["child_instance_ref"])
        self.assertEqual(child["child_wt"], str(deputy))
        self.assertEqual(child["parent_instance_ref"], closed["parent_instance_ref"])
        self.assertEqual(child["base_ref"], "refs/heads/feat/active")
        self.assertTrue(child["created_at"] and child["merged_at"])
        snapshot, _ = self.trace(repo)
        delegation_id = receipt["delegation_id"]
        graph, = (g for g in snapshot["traces"] if any(e.get("artifact_id") == delegation_id for e in g["edges"]))
        parent_id, child_id = closed["parent_instance_ref"], closed["child_instance_ref"]
        edge = self.assert_edge(graph, f"branch_open:{parent_id}", f"branch_open:{child_id}", "delegate")
        self.assertEqual(edge["artifact_id"], delegation_id)
        join, = (n for n in graph["nodes"] if n.get("delegation_id") == delegation_id)
        self.assertEqual((join["instance_id"], join["status"]), (parent_id, "ABSORBED"))
        self.assert_edge(graph, f"merge_commit:{child_id}", join["id"], "reduce_join")
        self.verify_trace(repo, snapshot, merges=2, delegations=1, runs=1, slice_rounds=1)

    def test_context_subturns_and_local_verification_rework(self):
        repo = self.tmp / "repo"
        self.init_repo(repo)
        guides = ("first.txt", "second.txt")
        for path in guides:
            change(repo, path)
        branch = "feat/context"
        common = (str(repo), "--branch", branch)
        self._local_bbx(self.runtime, "branch", *common, "--goal", "Use both guides",
                        "--gate", "test -s result.txt", "--max-attempts", "4")
        calls = []

        def worker(request, *, request_id):
            index = len(calls)
            session = request.session_id or "context-session"
            turn_id = f"context-{index}"
            request.on_pool_binding(PoolBinding("pool", session, turn_id, request.lease_id, request.generation))
            request.confirm_start(request.budget.attempt_id)
            calls.append(request.budget.attempt_id)
            identity = dict(session_id=session, turn_id=turn_id, pool_instance_id="pool")
            if index < len(guides):
                return TurnResult(True, 0, worker_state="need_context",
                                  reads=(ContextRead(guides[index], 1, 1),), **identity)
            value = "retry-marker" if index == len(guides) else "success-marker"
            return complete(request, "result.txt", contents={"result.txt": value + "\n"}, **identity)

        spec = {"slice_id": "result", "intent": "Read guides and write result",
                "scope": {"allowed": ["result.txt"]},
                "verify_cmd": "cat result.txt && grep -q success-marker result.txt"}
        with patch.object(self.runtime.runner, "run_turn", side_effect=worker):
            failed = self._submit_wait(*common, "--request-id", "context", "--run-id", "context",
                                       "--max-attempts", "4", "--slices", json.dumps([spec]), expected_code=1)
            self.assertEqual(failed["state"], "ESCALATED")
            self._local_bbx(self.runtime, "run", str(repo), "context", "result", "--continue", "--auto-stage",
                            "--max-attempts", "4")
        self._local_bbx(self.runtime, "land-batch", str(repo), "context")
        self.assertEqual(len(calls), 4)
        snapshot, (first, second, latest) = self.trace(
            repo, "slice:context/result/1", "slice:context/result/2", "slice:context/result")
        self.assertEqual(latest, second)
        self.assertEqual((first["round"], second["round"]), (1, 2))
        self.assertEqual(set(first["dynamic_read_pins"]), set(guides))
        for path in guides:
            oid = subprocess.check_output(["git", "-C", str(repo), "rev-parse", f"HEAD:{path}"], text=True).strip()
            self.assertEqual(first["dynamic_read_pins"][path], oid)
        self.assertIs(first["ranges_unavailable"], True)
        self.assert_verification(first["local_verify"], False, "retry-marker")
        self.assertIsNone(first["join_verify"])
        self.assert_verification(second["local_verify"], True, "success-marker")
        self.assertNotIn("retry-marker", json.dumps(snapshot))
        self.assertNotIn(spec["verify_cmd"], json.dumps(snapshot))
        graph, = (g for g in snapshot["traces"] if any(n.get("run_id") == "context" for n in g["nodes"]))
        nodes = {n["id"]: n for n in graph["nodes"]}
        metrics = nodes["worker_infer:context:result:r1"]["llm_metrics"]
        self.assertEqual(len(metrics["subturns"]), 3)
        self.assertEqual(metrics["tier_retries"], 0)
        gate = nodes["local_gate:context:result:r1"]
        self.assertEqual(gate["status"], "failed")
        self.assertEqual(gate["det_metrics"]["dynamic_read_pins_count"], 2)
        self.assert_edge(graph, gate["id"], "worker_infer:context:result:r2", "rework_r1")
        self.assert_edge(graph, "worker_infer:context:result:r2", "local_gate:context:result:r2", "edits")
        self.assertCountEqual([a["attempt_id"] for a in graph["attempts"]], calls)
        self.verify_trace(repo, snapshot, instances=1, runs=1, slice_rounds=2, started_attempts=4)

        with patch("tempfile.tempdir", str(self.tmp)), patch.object(self.runtime.runner, "run_turn", return_value=ISSUES):
            rejected = self._local_bbx(self.runtime, "review", *common)
        self.assertEqual(rejected["verdict"], "ISSUES_FOUND")
        prompts = []

        def repair(request, *, request_id):
            prompts.append(json.loads(request.prompt))
            request.confirm_start(request.budget.attempt_id)
            return complete(request, "feature.txt", contents={"feature.txt": "review-marker\n"},
                            session_id="repair-session", turn_id="repair-turn")

        repair_spec = {"slice_id": "feature", "intent": "Add missing output", "scope": {"allowed": ["feature.txt"]},
                       "verify_cmd": "cat feature.txt && test -s feature.txt"}
        with patch.object(self.runtime.runner, "run_turn", side_effect=repair):
            fixed = self._submit_wait(*common, "--request-id", "repair", "--run-id", "repair",
                                      "--slices", json.dumps([repair_spec]))
        self.assertIn("ISSUES_FOUND", json.dumps(prompts[0]["documents"]["prior_review"]))
        review_for_merge(self, repo, branch, fixed["landed_oid"])
        snapshot, (detail,) = self.trace(repo, "slice:repair/feature/1")
        self.assert_verification(detail["join_verify"], True, "review-marker")
        graph, = (g for g in snapshot["traces"] if g["reviews"])
        first_review, final_review = graph["reviews"]
        self.assertEqual([first_review["verdict"], final_review["verdict"]], ["ISSUES_FOUND", "PASS"])
        instance = first_review["instance_id"]
        self.assert_edge(graph, f"review_infer:{instance}:r1", "wave_dispatch:repair", "rework_r2")
        candidate = self.assert_edge(graph, "local_gate:repair:feature:r1", "join_gate:repair:pub1", "candidate")
        self.assertTrue(candidate["artifact_id"])
        review_input = self.assert_edge(graph, f"review_preflight:{instance}:r2", f"review_infer:{instance}:r2",
                                        "review_input")
        self.assertEqual(review_input["artifact_id"], fixed["landed_oid"])
        self.assertIn("UNRESOLVED_BLOCK", [a["code"] for a in graph["alerts"]["closed"]])
        self.verify_trace(repo, snapshot, instances=1, reviews=2, runs=2, slice_rounds=3, started_attempts=5)

    def test_exec_modes_bind_child_history_and_traces(self):
        repo = self.tmp / "repo"
        self.init_repo(repo)
        opened = self._local_bbx(self.runtime, "branch", str(repo), "--branch", "feat/read",
                                 "--goal", "Read", "--gate", "true")
        child = opened["child_wt"]
        expected = []
        for mode, code in (("readonly", 0), ("cow", 1)):
            metrics = {"policy_id": get_guard_policy().rpc_roles["exec"][mode].policy_id, "subagent_spawns": 2,
                       "approval_red": 1, "denial_rules": ["guard:rpc.escalation_denied"]}
            turn_id = f"turn-{mode}"
            turn = TurnResult(not code, code, session_id=mode, turn_id=turn_id if code else None,
                              metrics=dict(metrics, turn_started=True), detail="private-diag")
            with patch.object(self.runtime.runner, "run_turn", return_value=turn):
                receipt = self._local_bbx(self.runtime, "exec", child, "--prompt-text", "Inspect",
                                          "--sandbox", mode, expected_code=code)
            expected.append(dict(metrics, branch=None, session_id=mode, event_id=receipt["preflight_event_id"],
                                 workspace=child, exit_code=code))
            self.rollout(self.cfg_dir, mode, child, [(turn_id, mode)])
            snapshot, (detail, exact) = self.trace(repo, f"codex:{mode}", f"codex:{mode}/{turn_id}")
            self.assertEqual(detail["steps"], exact["steps"])
            self.assertEqual([step["kind"] for step in detail["steps"]], ["task_started", "task_complete"])
            self.assertEqual(detail["steps"][-1]["summary"], mode)
            self.assertEqual({step["turn_id"] for step in detail["steps"]}, {turn_id})
        self.verify_trace(repo, snapshot, instances=1, ledger_turns=2)
        status, workers, alerts = self.snapshot(repo)
        self.assertEqual(status["corrupt_events"], 0)
        self.assertEqual(alerts, [["HARD_EXEC_FAIL", "TURN_EXEC_ERROR"]])
        self.assertEqual([w[:3] for w in workers], [["feat/read", "read", "exec:" + m] for m in ("readonly", "cow")])
        for read, fields in zip(status["read_turns"], expected, strict=True):
            self.assertEqual({k: read[k] for k in fields}, fields)

    def test_lost_host_before_wait_retains_long_goal_run(self):
        repo = self.tmp / "repo"
        self.init_repo(repo)
        common = (str(repo), "--branch", "feat/lost")
        goal = "目标" + "🚀" * 5000
        self._local_bbx(self.runtime, "branch", *common, "--goal", goal, "--gate", "true")
        with patch("assembly.bbx_cli.launch_jobs"):
            ticket, = self._local_bbx(self.runtime, "submit", *common, "--request-id", "lost", "--run-id", "lost",
                                      "--allow", "result.txt", "--intent", "test", "--verify-cmd", "true")["tickets"]
        host = subprocess.run([sys.executable, "-B", "-c", """
import os, sys
from pathlib import Path
from unittest.mock import patch
from assembly.container import build_runtime
runtime = build_runtime()
with patch.object(runtime.runner, 'run_turn', side_effect=lambda *a, **kw: os._exit(17)):
    runtime.occ.run_job(Path(sys.argv[1]), lease_id=sys.argv[2], generation=int(sys.argv[3]))
""", str(repo), ticket["lease_id"], str(ticket["generation"])], cwd=REPO_ROOT, timeout=15)
        self.assertEqual(host.returncode, 17)
        path = repo / ".git/bbx/runs/lost.json"
        before = path.read_bytes()
        status, workers, alerts = self.snapshot(repo)
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(status["corrupt_runs"], 0)
        run, = status["runs"]
        self.assertTrue(run["goal"].endswith("…") and goal.startswith(run["goal"][:-1]))
        self.assertLessEqual(len(run["goal"].encode("utf-16-le")), 4096 * 2)
        self.assertEqual(run["total_slices"], 1)
        lease, = status["leases"]
        self.assertEqual((lease["lease_id"], lease["state"]), (ticket["lease_id"], "UNKNOWN"))
        self.assertEqual([a[0] for a in alerts], ["LEASE_UNKNOWN"])
        self.assertIsNone(workers[0][-1])

    def test_unknown_reply_ends_only_after_confirmed_abort(self):
        repo = self.tmp / "repo"
        self.init_repo(repo)
        common = (str(repo), "--branch", "feat/unknown")
        self._local_bbx(self.runtime, "branch", *common, "--goal", "Stop", "--gate", "true")
        with patch("assembly.bbx_cli.launch_jobs"):
            ticket, = self._local_bbx(self.runtime, "submit", *common, "--request-id", "unknown",
                                      "--allow", "result.txt", "--intent", "test", "--verify-cmd", "true")["tickets"]
        lost = TurnResult(False, 1, start_unknown=True, pool_instance_id="pool", session_id="thread", turn_id="turn")
        with patch.object(self.runtime.runner, "run_turn", return_value=lost):
            self._run_ticket(repo, ticket)
        status, workers, alerts = self.snapshot(repo)
        self.assertEqual(status["leases"][0]["state"], "UNKNOWN")
        self.assertEqual([a[0] for a in alerts], ["LEASE_UNKNOWN"])
        self.assertIsNone(workers[0][-1])
        snapshot, _ = self.trace(repo)
        self.assertIn("LEASE_UNKNOWN", [a["code"] for a in snapshot["alerts"]["active"]])
        gate, = (n for graph in snapshot["traces"] for n in graph["nodes"] if n["kind"] == "local_gate")
        self.assertEqual(gate["status"], "unknown")
        self.assertIsNone(gate["ended_at"])
        self.verify_trace(repo, snapshot, instances=1, runs=1, slice_rounds=1)
        proof = StopConfirmation(True, pool_instance_id="pool", thread_id="thread", turn_id="turn")
        with patch.object(self.runtime.runner, "recorded_stop", return_value=proof):
            self._local_bbx(self.runtime, "abort", *common, "--lease-id", ticket["lease_id"])
        status, workers, _ = self.snapshot(repo)
        self.assertEqual(status["leases"], [])
        self.assertTrue(workers[0][-1])
        settled, _ = self.trace(repo)
        self.assertNotIn("LEASE_UNKNOWN", [a["code"] for a in settled["alerts"]["active"]])

    def test_pool_status_frame(self):
        root = Path(self.enterContext(TemporaryDirectory(dir=self.tmp.parent, prefix="")))
        path = new_socket_path(root)
        self.addCleanup(remove_socket, root, path)
        self.assert_pool_status_frame(path.parent, path)

    def test_pool_status_frame_long_config_fallback(self):
        config = self.tmp / ("config-" + "x" * 104)
        config.mkdir(mode=0o700)
        self.assertGreater(len(os.fsencode(config / "pool.sock")), 103)
        path = new_socket_path(config)
        self.addCleanup(remove_socket, config, path)
        self.assertNotEqual(path.parent, config)
        self.assertRegex(str(path), r"^/(?:private/)?tmp/bbx-runner-[\w-]+/pool\.sock$")
        self.assert_pool_status_frame(config, path)

    def assert_pool_status_frame(self, config, path):
        self.assertLessEqual(len(os.fsencode(path)), 103)
        pool = Pool(config, {}, {}, pid=os.getpid())
        self.assertNotEqual(pool.token, pool.observer_token)
        live = {"role": "worker", "sandbox": "readonly", "is_worker": True, "repo_name": "repo",
                "branch": "feat/plan", "slice_id": "ready", "lease_id": "lease", "generation": 1}
        frame = pool.status(public=True)
        self.assertEqual(frame["active_worker_turns"], 0)
        self.assertEqual(frame["queued_worker_turns"], 0)
        frame.update(active_turns=1, active_worker_turns=1, queued_worker_turns=2, queued_read_turns=3,
                     live_turns=[dict(live, token=pool.observer_token)])
        address = {"socket_path": str(path)}
        write_private(config / STATE, encode({**address, "token": pool.token}))
        self.addCleanup((config / STATE).unlink, missing_ok=True)
        pool._set_observer(address)
        self.addCleanup(pool._set_observer, None)
        self.assertEqual(decode(pool.observer_path.read_bytes()), {**address, "token": pool.observer_token})
        path.touch(mode=0o600)
        self.addCleanup(path.unlink, missing_ok=True)

        def respond(server):
            server.settimeout(5)
            with server.makefile("rb") as stream:
                request = decode(stream.readline())
                self.assertEqual(request, {"action": "status", "token": pool.observer_token})
                server.sendall(encode(frame))

        # Substitute only the named socket endpoint with a connected Unix socket pair.
        server, client = socket.socketpair()
        with server, client, ThreadPoolExecutor(max_workers=1) as executor:
            response = executor.submit(respond, server)
            script = """
                import fs from 'node:fs/promises';
                import net from 'node:net';
                import assert from 'node:assert/strict';
                import { syncBuiltinESMExports } from 'node:module';
                const [, config, endpoint, fd] = process.argv;
                process.env.BBX_CONFIG_DIR = config;
                const opened = [];
                const open = fs.open;
                fs.open = (path, ...args) => {
                    opened.push(path);
                    return open(path, ...args);
                };
                const lstat = fs.lstat;
                fs.lstat = async path => {
                    const stat = await lstat(path);
                    if (path === endpoint) stat.isSocket = () => true;
                    return stat;
                };
                net.createConnection = options => {
                    assert.deepEqual(options, { path: endpoint });
                    return new net.Socket({ fd: Number(fd) });
                };
                syncBuiltinESMExports();
                const { readPool } = await import('./bbx-observer/reader.mjs');
                const result = await readPool();
                assert.deepEqual(opened, fd ? [config + '/pool-observer.json'] : []);
                console.log(JSON.stringify(result));
            """
            result = self.node(script, str(config), str(path), str(client.fileno()), pass_fds=(client.fileno(),))
            response.result()
        self.assertEqual(result["live_turns"], [live])
        self.assertNotIn(pool.token, json.dumps(result))
        self.assertNotIn(pool.observer_token, json.dumps(result))
        for key in ("max_active_turns", "max_active_worker_turns", "active_worker_turns",
                    "active_read_turns", "queued_worker_turns", "queued_read_turns"):
            self.assertEqual(result[key], frame[key], key)
        pool._set_observer(None)
        self.assertTrue((config / STATE).is_file())
        self.assertEqual(self.node(script, str(config), str(path)), {"running": False, "live_turns": []})
