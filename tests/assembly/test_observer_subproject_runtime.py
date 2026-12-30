"""Exercise the standalone Node reader against Python runtime facts."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event
import time
from unittest.mock import patch

from boxes.codex_runner.daemon import Pool
from boxes.codex_runner.home import write_private
from boxes.codex_runner.transport import new_socket_path, remove_socket
from boxes.codex_runner.wire import STATE, decode, encode
from contracts.policies.guard_policy import get_guard_policy
from contracts.ports.runner_contract import ContextRead, PoolBinding, StopConfirmation, TurnResult
from tests.assembly._assembly_test_base import ISSUES, PASS, REPO_ROOT, RuntimeTestBase, review_for_merge
from tests.assembly.fixtures import change
from tests.contracts._occ_test_base import complete


from tests.assembly._observer_subproject_base import _ObserverSubprojectBase


class ObserverSubprojectRuntimeTests(_ObserverSubprojectBase):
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
            usage = {"input_tokens": 31, "cached_input_tokens": 7, "output_tokens": 11, "reasoning_tokens": 3}
            turn = TurnResult(not code, code, session_id=mode, turn_id=turn_id,
                              metrics=dict(metrics, duration_ms=100, **usage), detail="private-diag")
            with patch.object(self.runtime.runner, "run_turn", return_value=turn):
                receipt = self._local_bbx(self.runtime, "exec", child, "--prompt-text", "Inspect",
                                          "--sandbox", mode, expected_code=code)
            expected.append(dict(metrics, branch=None, session_id=mode, event_id=receipt["preflight_event_id"],
                                 workspace=child, exit_code=code))
            event, = self.ledger_turns(mode)
            self.assertEqual(event["action"], "turn_failed" if code else "turn_complete")
            self.rollout(self.cfg_dir, mode, child, [self.rollout_turn(event, turn_id, mode)])
            if code:
                snapshot, _ = self.trace(repo)
                graph, = (g for g in snapshot["traces"] if any(n.get("session_id") == mode for n in g["nodes"]))
                failed, = (n for n in graph["nodes"] if n.get("session_id") == mode)
                self.assertEqual((failed["kind"], failed["exec_kind"]), ("exec_infer", "llm"))
                self.assertIsNone(failed.get("turn_id"))
                for field, amount in usage.items():
                    self.assertEqual(failed["llm_metrics"][field], amount)
                    self.assertEqual(graph["bill"]["llm"][field], 2 * amount)
                continue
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

    def test_resumed_exec_matches_each_ledger_interval(self):
        repo = self.tmp / "repo"
        self.init_repo(repo)
        session = "019b0000-0000-7000-8000-000000000001"
        policy = get_guard_policy().rpc_roles["exec"]["readonly"].policy_id
        for index in range(2):
            if index:
                time.sleep(0.15)
            result = TurnResult(True, 0, session_id=session, turn_id=f"exec-{index}",
                                metrics={"policy_id": policy, "duration_ms": 100, "input_tokens": index + 1})
            resume = ("--session", session) if index else ()
            with patch.object(self.runtime.runner, "run_turn", return_value=result) as runner:
                self._local_bbx(self.runtime, "exec", str(repo), "--prompt-text", f"Inspect {index}",
                                "--sandbox", "readonly", *resume)
                if index:
                    self.assertEqual(runner.call_args.args[0].session_id, session)
        events = self.ledger_turns(session)
        self.assertEqual(len(events), 2)
        turns = [self.rollout_turn(event, f"exec-{i}", f"answer-{i}") for i, event in enumerate(events)]
        self.rollout(self.cfg_dir, session, repo, turns)
        key = "codex:" + session
        snapshot, (whole, first, second) = self.trace(repo, key, key + "/exec-0", key + "/exec-1")
        self.assertEqual(whole["steps"], first["steps"] + second["steps"])
        for i, detail in enumerate((first, second)):
            self.assertEqual([s["turn_id"] for s in detail["steps"]], [f"exec-{i}"] * 2)
            self.assertEqual(detail["steps"][-1]["summary"], f"answer-{i}")
        self.assertCountEqual([(n["turn_id"], n["llm_metrics"]["input_tokens"]) for g in snapshot["traces"]
                               for n in g["nodes"] if n["kind"] == "exec_infer"], [("exec-0", 1), ("exec-1", 2)])
        report = self.verify_trace(repo, snapshot, ledger_turns=2)
        self.assertEqual(report["codex_root_turns"], 2)

    def test_review_rollout_inherits_child_without_rebilling(self):
        repo = self.tmp / "repo"
        self.init_repo(repo)
        common = (str(repo), "--branch", "feat/scout")
        opened = self._local_bbx(self.runtime, "branch", *common, "--goal", "Inspect changes", "--gate", "true")
        direct_tip = change(Path(opened["child_wt"]), "feature.txt")
        session, child = "review-session", "scout-session"
        policy = next(iter(get_guard_policy().rpc_roles["review"].values())).policy_id
        result = replace(PASS, session_id=session, turn_id="review-turn", metrics={
            "policy_id": policy, "duration_ms": 100, "input_tokens": 41, "output_tokens": 13, "subagent_spawns": 1,
        })
        with patch("tempfile.tempdir", str(self.tmp)), patch.object(self.runtime.runner, "run_turn", return_value=result):
            self._local_bbx(self.runtime, "review", *common)
        event, = self.ledger_turns(session)
        turn = self.rollout_turn(event, "review-turn", "Reviewed")
        isolated = self.tmp / "review-checkout"
        isolated.mkdir()
        self.rollout(self.cfg_dir, session, isolated, [turn], spawn=child)
        child_usage = {"input_tokens": 17, "output_tokens": 5}
        self.rollout(self.cfg_dir, child, isolated, [("scout-turn", "Inspected", *turn[2:])],
                     parent=(session, turn[0]), usage=child_usage)
        snapshot, (detail,) = self.trace(repo, f"codex:{child}/scout-turn")
        self.assertEqual(detail["steps"][-1]["summary"], "Inspected")
        graph, = (g for g in snapshot["traces"] if g["reviews"])
        inst_id = opened["instance_id"]
        direct_edge = self.assert_edge(graph, f"branch_open:{inst_id}", f"review_preflight:{inst_id}:r1", "reduce_join")
        self.assertEqual(direct_edge["artifact_id"], direct_tip)
        review, = (n for n in graph["nodes"] if n["kind"] == "review_infer")
        self.assertEqual((review["session_id"], review["turn_id"]), (session, "review-turn"))
        derived, = review["llm_metrics"]["child_turns"]
        self.assertEqual((derived["session_id"], derived["turn_id"]), (child, "scout-turn"))
        self.assertEqual({field: derived[field] for field in child_usage}, child_usage)
        for field in child_usage:
            self.assertEqual(review["llm_metrics"][field], event["metrics"][field])
        self.assertEqual(graph["bill"]["llm"]["input_tokens"], 41)
        self.assertEqual(graph["bill"]["llm"]["output_tokens"], 13)
        report = self.verify_trace(repo, snapshot, reviews=1, ledger_turns=1)
        self.assertEqual((report["codex_root_turns"], report["child_turns"]), (1, 1))

    def test_submitter_exit_before_first_round_alerts_on_dispatch(self):
        repo = self.tmp / "repo"
        self.init_repo(repo)
        common = (str(repo), "--branch", "feat/unclaimed")
        self._local_bbx(self.runtime, "branch", *common, "--goal", "Unclaimed ticket", "--gate", "true")
        # Let the actual submitting process exit without launching or claiming the job.
        host = subprocess.run([sys.executable, "-B", "-c", """
import json, sys
from unittest.mock import patch
from assembly.container import build_runtime
from tests.assembly._assembly_test_base import RuntimeTestBase
case = RuntimeTestBase()
try:
    with patch('assembly.bbx_cli.launch_jobs'):
        receipt = case._local_bbx(build_runtime(), 'submit', *sys.argv[1:])
    print(json.dumps(receipt))
finally:
    case.doCleanups()
""", *common, "--request-id", "unclaimed", "--run-id", "unclaimed", "--allow", "result.txt",
                               "--intent", "Write result", "--verify-cmd", "true"],
                              cwd=REPO_ROOT, capture_output=True, text=True, timeout=15)
        self.assertEqual(host.returncode, 0, (host.stdout, host.stderr))
        ticket, = json.loads(host.stdout)["tickets"]
        path = repo / ".git/bbx/runs/unclaimed.json"
        before = path.read_bytes()
        item, = json.loads(before)["slices"].values()
        self.assertFalse(item["rounds"])
        self.assertEqual((item["lease"]["lease_id"], item["lease"]["state"]), (ticket["lease_id"], "ACTIVE"))
        status, _, alerts = self.snapshot(repo)
        lease, = status["leases"]
        self.assertEqual((lease["lease_id"], lease["state"]), (ticket["lease_id"], "UNKNOWN"))
        self.assertEqual([a[0] for a in alerts], ["LEASE_UNKNOWN"])
        snapshot, _ = self.trace(repo)
        dispatch = "wave_dispatch:unclaimed"
        graph, = (g for g in snapshot["traces"] if any(n["id"] == dispatch for n in g["nodes"]))
        self.assertFalse([n for n in graph["nodes"] if n["kind"] in ("worker_infer", "local_gate", "join_gate")])
        for view in (graph, snapshot):
            self.assertEqual([(a["code"], a["node_id"]) for a in view["alerts"]["active"]],
                             [("LEASE_UNKNOWN", dispatch)])
        self.verify_trace(repo, snapshot, instances=1, runs=1, slice_rounds=0, started_attempts=0)
        self.assertEqual(path.read_bytes(), before)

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
        snapshot, _ = self.trace(repo)
        graph, = (g for g in snapshot["traces"] if any(n.get("run_id") == "lost" for n in g["nodes"]))
        gate, = (n for n in graph["nodes"] if n["kind"] == "local_gate")
        self.assertEqual((gate["run_id"], gate["status"], gate["ended_at"]), ("lost", "unknown", None))
        self.assertEqual([(a["code"], a["node_id"]) for a in graph["alerts"]["active"]],
                         [("LEASE_UNKNOWN", gate["id"])])
        self.assertFalse(any(n["kind"] == "join_gate" for n in graph["nodes"]))
        self.verify_trace(repo, snapshot, instances=1, runs=1, slice_rounds=1)
        self.assertEqual(path.read_bytes(), before)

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
        self.verify_trace(repo, settled, instances=1, runs=1, slice_rounds=1)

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

    def test_staged_publication_first_covered_after_intervening_review(self):
        script = r"""
            const { correlateFacts } = await import('./bbx-observer/correlator.mjs');
            const { reduceTraceGraphs } = await import('./bbx-observer/reducer.mjs');
            const repo = '/repo';
            const at = n => new Date(Date.UTC(2026, 0, 1, 0, 0, n)).toISOString();
            const reviews = ['before', 'landed'].map((reviewed_sha, i) => ({
                round: i + 1, reviewed_sha, started_at: at(4 + i * 4), ended_at: at(5 + i * 4),
                mode: 'gate_only_skip', verdict: 'PASS', intent_aligned: true,
            }));
            const instance = { instance_id: 'i', target_ref: 'refs/heads/feat/ui', created_at: at(0), reviews };
            const staged = { round_id: 'r1', started_at: at(1), ended_at: at(2), pinned_oid: 'pin', ok: true };
            const run = { run_id: 'batch', instance_id: 'i', created_at: at(1),
                slices: { s: { staged_oid: 'pin', staged_round_id: 'r1', rounds: [staged] } },
                landed: { mode: 'full', current_tip: 'before', landed_oid: 'landed', slice_heads: { s: 'landed' },
                    commit_map: [{ slice_id: 's', source_oid: 'pin', landed_oid: 'landed' }] } };
            const facts = [instance, run].map((payload, i) => ({ repo, payload, source: 'occ',
                fact_id: `occ${i}`, kind: i ? 'occ_run' : 'occ_instance' }));
            const graphs = reduceTraceGraphs(correlateFacts({ repo, facts }));
            const inputs = graphs.flatMap(g => g.edges.filter(e => e.kind === 'reduce_join' &&
                e.from === 'join_gate:batch:pub1').map(e => g.nodes.find(n => n.id === e.to).round));
            const r1Sources = graphs.flatMap(g => g.edges.filter(e => e.kind === 'reduce_join' &&
                e.to === 'review_preflight:i:r1').map(e => [e.from, e.to, e.artifact_id]));
            console.log(JSON.stringify([inputs, r1Sources]));
        """
        self.assertEqual(self.node(script), [[2], [["branch_open:i", "review_preflight:i:r1", "before"]]])

    def test_handoff_recast_restage_and_aborted_sync_recast_e2e(self):
        repo = self.tmp / "repo"
        self.init_repo(repo)
        (repo / "writer.txt").write_text("old\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "writer.txt"], check=True)
        subprocess.run(["git", "-C", str(repo), "-c", "user.name=Test", "-c", "user.email=t@e.org",
                        "-c", "commit.gpgsign=false", "commit", "-q", "-m", "seed"], check=True)
        branch = "feat/handoff-recast"
        common = (str(repo), "--branch", branch)
        self._local_bbx(self.runtime, "branch", *common, "--goal", "Handoff recast", "--gate", "true", "--max-attempts", "4")
        specs = [
            {"slice_id": "writer", "intent": "Write writer", "scope": {"allowed": ["writer.txt"]}, "verify_cmd": "true"},
            {"slice_id": "reader", "intent": "Read writer and write reader", "scope": {"allowed": ["reader.txt"]},
             "context_refs": ["writer.txt"], "verify_cmd": "true"},
            {"slice_id": "aborted", "intent": "Interrupt then recast", "scope": {"allowed": ["aborted.txt"]}, "verify_cmd": "true"},
        ]
        self.runtime.occ.batch_init(repo, branch=branch, goal="Handoff recast", run_id="handoff", slices=specs)

        def edit_worker(request, *, request_id):
            sid = json.loads(request.prompt)["slice_id"]
            request.confirm_start(request.budget.attempt_id)
            dest = f"{sid}.txt"
            return complete(request, dest, contents={dest: f"{sid}\n"}, session_id=f"sess-{sid}")

        with patch.object(self.runtime.runner, "run_turn", side_effect=edit_worker):
            for sid in ("writer", "reader"):
                self._local_bbx(self.runtime, "run", str(repo), "handoff", sid, "--auto-stage", "--max-attempts", "2")
        partial = self._local_bbx(self.runtime, "land-batch", str(repo), "handoff", "--handoff")
        self.assertEqual(partial["conflicted_slices"], ["reader"])
        self._local_bbx(self.runtime, "recast", str(repo), "handoff", "reader", "--reason", "pin drift")
        with patch.object(self.runtime.runner, "run_turn", side_effect=edit_worker):
            self._local_bbx(self.runtime, "run", str(repo), "handoff", "reader", "--rebase-target",
                            "--auto-stage", "--max-attempts", "2")
        # Between first and second handoff publication: r1 owns API_PIN_DRIFT; rebased r2 has null join_verify.
        mid_snap, (r1_detail, r2_detail) = self.trace(repo, "slice:handoff/reader/1", "slice:handoff/reader/2")
        self.assertEqual(r1_detail["join_verify"]["reason"], "API_PIN_DRIFT")
        self.assertIsNone(r2_detail["join_verify"])
        mid_graph, = (g for g in mid_snap["traces"] if any(n.get("run_id") == "handoff" for n in g["nodes"]))
        failed_join, = (n for n in mid_graph["nodes"] if n["kind"] == "join_gate" and n["status"] == "failed")
        self.assert_edge(mid_graph, "local_gate:handoff:reader:r1", failed_join["id"], "candidate")
        self.assertFalse(any(e["from"] == "local_gate:handoff:reader:r2" and e["to"] == failed_join["id"]
                             for e in mid_graph["edges"]))
        self.verify_trace(repo, mid_snap, instances=1, runs=1, slice_rounds=3, started_attempts=3)

        # Synchronous worker confirms start, gets interrupted, confirms stop via abort, then recasts.
        def crash_after_start(request, *, request_id):
            request.on_pool_binding(PoolBinding("pool", "sync-sess", "sync-turn", request.lease_id, request.generation))
            request.confirm_start(request.budget.attempt_id)
            raise KeyboardInterrupt("simulated sync interrupt")

        with patch.object(self.runtime.runner, "run_turn", side_effect=crash_after_start):
            with self.assertRaises(KeyboardInterrupt):
                self.runtime.occ.run_slice(repo, "handoff", "aborted", max_attempts=2)
        raw_run = json.loads((repo / ".git/bbx/runs/handoff.json").read_text(encoding="utf-8"))
        aborted_lease = raw_run["slices"]["aborted"]["lease"]
        self.assertEqual(aborted_lease["state"], "UNKNOWN")
        proof = StopConfirmation(True, pool_instance_id="pool", thread_id="sync-sess", turn_id="sync-turn")
        with patch.object(self.runtime.runner, "recorded_stop", return_value=proof):
            self._local_bbx(self.runtime, "abort", *common, "--lease-id", aborted_lease["lease_id"])
        self._local_bbx(self.runtime, "recast", str(repo), "handoff", "aborted", "--reason", "reset stopped sync worker")
        after_recast, _ = self.trace(repo)
        recast_graph, = (g for g in after_recast["traces"] if any(n.get("run_id") == "handoff" for n in g["nodes"]))
        recast_nodes = {n["id"]: n for n in recast_graph["nodes"]}
        self.assertEqual(recast_nodes["worker_infer:handoff:aborted:r1"]["status"], "cancelled")
        self.assertEqual(recast_nodes["local_gate:handoff:aborted:r1"]["status"], "cancelled")
        self.verify_trace(repo, after_recast, instances=1, runs=1, slice_rounds=4, started_attempts=4)

    def test_agy_meter_same_step_distinct_timestamps_and_128_char_session_boundaries(self):
        from datetime import datetime, timedelta, timezone
        from assembly.container import AGY_SESSION_ID_RE
        from assembly.runtime_hook import handle_stop

        repo = self.tmp / "repo"
        self.init_repo(repo)
        now_iso = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        t1 = (datetime.now(timezone.utc).replace(microsecond=0) - timedelta(seconds=20)).isoformat().replace("+00:00", "Z")
        t2 = (datetime.now(timezone.utc).replace(microsecond=0) - timedelta(seconds=10)).isoformat().replace("+00:00", "Z")

        # 1. Same conversation_id + same step_index=0 with distinct created_at timestamps from Python handle_stop / iter_agy_events
        dup_cid = "conv-same-step-distinct-ts"
        dup_transcript = self.home / ".gemini/antigravity/brain" / dup_cid / ".system_generated/logs/transcript.jsonl"
        dup_transcript.parent.mkdir(parents=True, exist_ok=True)
        dup_transcript.write_text(
            "\n".join(json.dumps(r) for r in [
                {"type": "USER_INPUT", "created_at": t1, "content": "INITIAL_PROMPT"},
                {"type": "PLANNER_RESPONSE", "step_index": 0, "created_at": t1,
                 "input_tokens": 101, "cache_read_tokens": 40, "output_tokens": 9, "content": "first try"},
                {"type": "PLANNER_RESPONSE", "step_index": 0, "created_at": t2,
                 "input_tokens": 203, "cache_read_tokens": 60, "output_tokens": 11, "content": "rewound retry"},
            ]) + "\n",
            encoding="utf-8",
        )
        handle_stop(json.dumps({
            "conversationId": dup_cid, "transcriptPath": str(dup_transcript), "cwd": str(repo),
        }), self.runtime)

        # 2. Boundary AGY session ID lengths: 120, 121, 128 (valid in Python & observer) vs 129 (rejected)
        cid_120 = "a" * 120
        cid_121 = "b" * 121
        cid_128 = "c" * 128
        cid_129 = "d" * 129
        for valid_cid in (cid_120, cid_121, cid_128):
            self.assertIsNotNone(AGY_SESSION_ID_RE.fullmatch(valid_cid))
        self.assertIsNone(AGY_SESSION_ID_RE.fullmatch(cid_129))

        for idx, cid in enumerate((cid_120, cid_121, cid_128, cid_129), start=1):
            tpath = self.home / ".gemini/antigravity/brain" / cid / ".system_generated/logs/transcript.jsonl"
            tpath.parent.mkdir(parents=True, exist_ok=True)
            tpath.write_text(
                "\n".join(json.dumps(r) for r in [
                    {"type": "USER_INPUT", "created_at": now_iso, "content": f"PROMPT_{len(cid)}"},
                    {"type": "PLANNER_RESPONSE", "step_index": 1, "created_at": now_iso,
                     "input_tokens": 50 * idx, "cache_read_tokens": 10 * idx, "output_tokens": 5 * idx,
                     "content": f"BODY_{len(cid)}"},
                ]) + "\n",
                encoding="utf-8",
            )
            handle_stop(json.dumps({
                "conversationId": cid, "transcriptPath": str(tpath), "cwd": str(repo),
            }), self.runtime)

        # Verify all 5 physical valid responses (2 from dup_cid + 3 from 120/121/128) are conserved in raw_counts & DualBill
        snap, (det_120, det_121, det_128) = self.trace(repo, f"agy:{cid_120}", f"agy:{cid_121}", f"agy:{cid_128}")
        self.assertEqual(snap["raw_counts"]["agy_steps"], 5)
        self.assertEqual(snap["accounted_counts"]["agy_steps"], 5)
        self.assertEqual(snap["corrupt"]["events"], 0)
        self.assertEqual(snap["orphan_facts"], [])
        unbound, = (g for g in snap["traces"] if g["trace_id"] == "unbound_stream")
        dup_nodes = [n for n in unbound["nodes"] if n.get("session_id") == dup_cid]
        self.assertEqual(len(dup_nodes), 2)
        self.assertEqual(len({n["id"] for n in dup_nodes}), 2)
        self.assertEqual(unbound["bill"]["llm"]["input_tokens"], 101 + 203 + 50 + 100 + 150)
        self.assertEqual(unbound["bill"]["llm"]["output_tokens"], 9 + 11 + 5 + 10 + 15)
        self.assertIn("BODY_120", json.dumps(det_120))
        self.assertIn("BODY_121", json.dumps(det_121))
        self.assertIn("BODY_128", json.dumps(det_128))
        verified = self.verify_trace(repo, snap, instances=0, runs=0, slice_rounds=0, started_attempts=0)
        self.assertEqual(verified["billed_agy_steps"], 5)

        # Append a raw 129-char conversation_id record directly to daily ledger JSONL and confirm observer rejects it as corrupt
        daily, = (self.log_dir / "events").glob("*.jsonl")
        bad_row = json.loads(daily.read_text(encoding="utf-8").splitlines()[-1])
        bad_row["event_id"] = "evt_bad_129"
        bad_row["idempotency_key"] = f"agy:{cid_129}:{now_iso}:1"
        bad_row["local_only"] = {**bad_row["local_only"], "conversation_id": cid_129}
        with daily.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(bad_row) + "\n")
        after_bad, _ = self.trace(repo)
        self.assertEqual(after_bad["corrupt"]["events"], 1)
        self.assertEqual(after_bad["raw_counts"]["agy_steps"], 5)
        self.assertEqual(after_bad["accounted_counts"]["agy_steps"], 5)
        valid_check = self.node(f"""
            const {{ validDetail }} = await import('./bbx-observer/reader.mjs');
            console.log(JSON.stringify([validDetail('agy:{cid_128}'), validDetail('agy:{cid_129}')]));
        """)
        self.assertEqual(valid_check, [True, False])

    def test_128_char_locked_branch_denials_and_cli_merge_commands_e2e(self):
        from datetime import datetime, timezone
        import shlex
        from assembly.container import record_hook_verdict
        from assembly.runtime_hook import handle_stop
        from contracts.ports.guard_contract import GuardVerdict, HostToolRequest

        repo = self.tmp / "repo"
        self.init_repo(repo)

        # 1. Open trunk and plan sub-branch, commit on sub-branch, merge-branch via real CLI, review PASS, merge-main via real CLI
        trunk = "feat/cli-merge-e2e"
        sub = "feat/cli-merge-e2e--sub"
        trunk_open = self._local_bbx(self.runtime, "branch", str(repo), "--branch", trunk, "--goal", "CLI merge E2E",
                                     "--gate", "true", "--max-attempts", "2")
        sub_open = self._local_bbx(self.runtime, "branch", str(repo), "--branch", sub, "--base", trunk,
                                   "--goal", "Subbranch", "--gate", "true", "--max-attempts", "2")
        sub_wt = Path(sub_open["child_wt"])
        (sub_wt / "sub_cli.txt").write_text("sub-cli\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(sub_wt), "add", "sub_cli.txt"], check=True)
        subprocess.run(["git", "-C", str(sub_wt), "-c", "user.name=Test", "-c", "user.email=t@e.org",
                        "-c", "commit.gpgsign=false", "commit", "-q", "-m", "feat:sub cli"], check=True)
        sub_sha = subprocess.check_output(["git", "-C", str(sub_wt), "rev-parse", "HEAD"], text=True).strip()
        now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")

        # 125-char locked squad lead session + 3 pre_tool_deny strikes on that 125-char session
        long_lead_cid = "lead_" + ("x" * 120)
        self.assertEqual(len(long_lead_cid), 125)
        lead_transcript = self.home / ".gemini/antigravity/brain" / long_lead_cid / ".system_generated/logs/transcript.jsonl"
        lead_transcript.parent.mkdir(parents=True, exist_ok=True)
        lead_transcript.write_text(
            "\n".join(json.dumps(r) for r in [
                {"type": "USER_INPUT", "created_at": now_iso,
                 "content": f"[SUBAGENT_LOCK role=squad_lead branch={trunk} repo={repo}]"},
                {"type": "PLANNER_RESPONSE", "step_index": 1, "created_at": now_iso,
                 "input_tokens": 77, "output_tokens": 8, "content": "LONG_LEAD_BODY"},
            ]) + "\n",
            encoding="utf-8",
        )
        handle_stop(json.dumps({
            "conversationId": long_lead_cid, "transcriptPath": str(lead_transcript), "cwd": str(repo),
        }), self.runtime)
        for strike in range(3):
            record_hook_verdict(
                self.runtime.ledger,
                HostToolRequest(
                    tool_name="run_command", workspace=str(repo),
                    conversation_id=long_lead_cid, transcript_path=str(lead_transcript),
                    args={"CommandLine": f"denied-{strike}"},
                ),
                GuardVerdict(action="deny", rule="guard:test_deny", reason="blocked"),
                provider="agy", fallback="denied",
            )

        # Before merging trunk: readStatus must retain the branch (corrupt_branches == 0) with 125-char agy_lead_session_id
        pre_merge_status = self.node("""
            import { readStatus } from './bbx-observer/reader.mjs';
            console.log(JSON.stringify(await readStatus(process.argv[1])));
        """, str(repo))
        self.assertEqual(pre_merge_status["corrupt_branches"], 0)
        trunk_status = next(b for b in pre_merge_status["branches"] if b["branch"] == trunk)
        self.assertEqual(trunk_status["agy_lead_session_id"], long_lead_cid)

        # Execute real bbx submit (for wrapped CLI run_id attribution), bbx merge-branch (mixed-case OID), review PASS, and bbx merge-main (mixed-case OID)
        sub_spec = [{"slice_id": "s_cli", "intent": "CLI wrapped submit", "scope": {"allowed": ["sub_cli.txt"]},
                     "edits": [{"op": "replace", "path": "sub_cli.txt", "new": "cli-ok\n"}], "verify_cmd": "test -s sub_cli.txt"}]
        with patch("assembly.bbx_cli.launch_jobs"):
            sub_batch = self._local_bbx(
                self.runtime, "submit", str(repo), "--branch", sub, "--request-id", "req-cli-wrap",
                "--run-id", "run-cli-wrap", "--slices", json.dumps(sub_spec),
            )
        sub_ticket, = sub_batch["tickets"]
        self._run_ticket(repo, sub_ticket)
        self.wait_pair_ticket((str(repo), "--branch", sub), sub_ticket)
        sub_sha = subprocess.check_output(["git", "-C", str(sub_wt), "rev-parse", "HEAD"], text=True).strip()
        mixed_sub_sha = sub_sha[:20].upper() + sub_sha[20:]
        merge_sub_receipt = self._local_bbx(self.runtime, "merge-branch", str(repo), sub, mixed_sub_sha, "--cleanup")
        self.assertEqual(merge_sub_receipt["verified_sha"], sub_sha)
        trunk_wt = Path(trunk_open["child_wt"])
        trunk_sha = subprocess.check_output(["git", "-C", str(trunk_wt), "rev-parse", "HEAD"], text=True).strip()
        mixed_trunk_sha = trunk_sha.upper()
        with patch.object(self.runtime.runner, "run_turn", return_value=PASS):
            rev_receipt = self._local_bbx(self.runtime, "review", str(repo), "--branch", trunk, "--agy-session", long_lead_cid)
        self.assertIn(long_lead_cid, rev_receipt["out_path"])
        self.assertEqual(rev_receipt["verdict"], "PASS")
        with patch("assembly.bbx_cli.confirm_merge", return_value=None):
            merge_main_receipt = self._local_bbx(self.runtime, "merge-main", str(repo), trunk, mixed_trunk_sha, "--cleanup")
        self.assertEqual(merge_main_receipt["verified_sha"], trunk_sha)

        def wrap_cli_out(payload):
            return (
                "Created At: 2026-12-30T18:00:00Z\nCompleted At: 2026-12-30T18:00:01Z\n"
                "Command exited with code 0.\n\nCommand output:\n" + json.dumps(payload) + "\n"
            )

        quoted_slices = shlex.quote(json.dumps(sub_spec))
        real_submit_cli = (
            f"~/.gemini/config/plugins/bbx-runtime/bin/bbx submit {repo} "
            f"--branch {sub} --request-id req-cli-wrap --slices {quoted_slices}"
        )

        # Coordinator conversation:
        # - step 1: Full valid CLI bbx submit with single-quoted JSON --slices containing \n, wrapped Command output receipt!
        # - step 2: Parallel CLI merge-branch (mixed-case OID) + CLI merge-main (uppercase OID) in one step, wrapped CLI output!
        coord_cid = "coord_" + ("y" * 119)
        self.assertEqual(len(coord_cid), 125)
        coord_transcript = self.home / ".gemini/antigravity/brain" / coord_cid / ".system_generated/logs/transcript.jsonl"
        coord_transcript.parent.mkdir(parents=True, exist_ok=True)
        coord_transcript.write_text(
            "\n".join(json.dumps(r) for r in [
                {"type": "USER_INPUT", "created_at": now_iso, "content": "MERGE_VIA_CLI"},
                {"type": "PLANNER_RESPONSE", "step_index": 1, "created_at": now_iso,
                 "input_tokens": 90, "output_tokens": 10, "content": "CLI_WRAPPED_SUBMIT_STEP",
                 "tool_calls": [{"id": "sb1", "name": "run_command", "arguments": {
                     "CommandLine": real_submit_cli,
                 }}]},
                {"type": "GENERIC", "created_at": now_iso, "tool_call_id": "sb1",
                 "content": wrap_cli_out(sub_batch)},
                {"type": "PLANNER_RESPONSE", "step_index": 2, "created_at": now_iso,
                 "input_tokens": 110, "output_tokens": 12, "content": "CLI_MERGE_BRANCH_STEP",
                 "tool_calls": [
                     {"id": "mb2a", "name": "run_command", "arguments": {
                         "CommandLine": f"~/.gemini/config/plugins/bbx-runtime/bin/bbx merge-branch {repo} {sub} {mixed_sub_sha} --cleanup",
                     }},
                     {"id": "mb2b", "name": "run_command", "arguments": {
                         "CommandLine": f"bbx merge-main {repo} {trunk} {mixed_trunk_sha} --cleanup",
                     }},
                 ]},
                {"type": "GENERIC", "created_at": now_iso, "tool_call_id": "mb2a", "content": wrap_cli_out(merge_sub_receipt)},
                {"type": "GENERIC", "created_at": now_iso, "tool_call_id": "mb2b", "content": wrap_cli_out(merge_main_receipt)},
            ]) + "\n",
            encoding="utf-8",
        )
        handle_stop(json.dumps({
            "conversationId": coord_cid, "transcriptPath": str(coord_transcript), "cwd": str(repo),
        }), self.runtime)

        # Also exercise restricted-coordinator tool summary view for real single-quoted --slices CLI submit + mixed-case merges
        foreign_repo = self.tmp / "foreign-cli"
        self.init_repo(foreign_repo)
        shared_cid = "shared-cli-merge-coord"
        shared_transcript = self.home / ".gemini/antigravity/brain" / shared_cid / ".system_generated/logs/transcript.jsonl"
        shared_transcript.parent.mkdir(parents=True, exist_ok=True)
        shared_submit_receipt = {k: v for k, v in sub_batch.items() if k not in ("preflight_event_id", "instance_id")}
        shared_transcript.write_text(
            "\n".join(json.dumps(r) for r in [
                {"type": "USER_INPUT", "created_at": now_iso, "content": "SHARED_PRIVATE_PROMPT"},
                {"type": "PLANNER_RESPONSE", "step_index": 1, "created_at": now_iso,
                 "input_tokens": 15, "output_tokens": 2, "content": "SHARED_WRAPPED_SUBMIT_PROSE",
                 "tool_calls": [{"id": "ss0", "name": "run_command", "arguments": {
                     "CommandLine": real_submit_cli,
                 }}]},
                {"type": "GENERIC", "created_at": now_iso, "tool_call_id": "ss0",
                 "content": wrap_cli_out(shared_submit_receipt)},
                {"type": "PLANNER_RESPONSE", "step_index": 2, "created_at": now_iso,
                 "input_tokens": 20, "output_tokens": 2, "content": "SHARED_LOCAL_MERGE_PROSE",
                 "tool_calls": [
                     {"id": "sm1", "name": "run_command", "arguments": {
                         "CommandLine": f"bbx merge-branch {repo} {sub} {mixed_sub_sha} --cleanup",
                     }},
                     {"id": "sm2", "name": "bbx_merge_main", "arguments": {
                         "repo": str(repo), "branch": trunk, "verified_sha": mixed_trunk_sha,
                     }},
                 ]},
                {"type": "GENERIC", "created_at": now_iso, "tool_call_id": "sm1",
                 "content": wrap_cli_out({k: v for k, v in merge_sub_receipt.items() if k != "preflight_event_id"})},
                {"type": "GENERIC", "created_at": now_iso, "tool_call_id": "sm2",
                 "content": json.dumps({k: v for k, v in merge_main_receipt.items() if k != "preflight_event_id"})},
                {"type": "PLANNER_RESPONSE", "step_index": 3, "created_at": now_iso,
                 "input_tokens": 30, "output_tokens": 3, "content": "SHARED_FOREIGN_PROSE",
                 "tool_calls": [{"id": "sf3", "name": "run_command", "arguments": {
                     "CommandLine": f"bbx status {foreign_repo}",
                 }}]},
            ]) + "\n",
            encoding="utf-8",
        )
        handle_stop(json.dumps({
            "conversationId": shared_cid, "transcriptPath": str(shared_transcript), "cwd": str(repo),
        }), self.runtime)
        handle_stop(json.dumps({
            "conversationId": shared_cid, "transcriptPath": str(shared_transcript), "cwd": str(foreign_repo),
        }), self.runtime)

        # Re-check restricted summary + full coordinator tree attribution + SECURITY_DENY + 125-char reviewDetail
        snap, (coord_detail, shared_detail, rev_detail) = self.trace(
            repo, f"agy:{coord_cid}", f"agy:{shared_cid}", f"review:{trunk_open['instance_id']}/1",
        )
        tree_graph, = (g for g in snap["traces"] if g["trace_id"] == f"tree:{trunk_open['instance_id']}")
        # Wrapped CLI submit (90 + 15) + parallel mixed-case merge steps (110 + 20) + locked 125-char squad lead step (77) are ALL billed on the delivery tree!
        self.assertEqual(tree_graph["bill"]["llm"]["input_tokens"], 77 + 90 + 110 + 15 + 20)
        self.assertIn("CLI_WRAPPED_SUBMIT_STEP", json.dumps(coord_detail))
        self.assertIn("CLI_MERGE_BRANCH_STEP", json.dumps(coord_detail))
        self.assertEqual(
            [(s["step_index"], s["summary"]) for s in shared_detail["steps"]],
            [(1, "bbx_submit"), (2, "bbx_merge_branch"), (2, "bbx_merge_main")],
        )
        self.assertNotIn("SHARED_PRIVATE_PROMPT", json.dumps(shared_detail))
        self.assertIn('"verdict": "PASS"', rev_detail["report"])
        # 3 host denials on the 125-char session emit SECURITY_DENY alert
        self.assertIn("SECURITY_DENY", [a["code"] for a in snap["alerts"]["active"]])
        self.verify_trace(repo, snap, instances=0, merges=2, reviews=0, runs=1, slice_rounds=1, started_attempts=0)
