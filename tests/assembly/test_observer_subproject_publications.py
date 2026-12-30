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


class ObserverSubprojectPublicationTests(_ObserverSubprojectBase):
    def test_sequential_absorption_bills_both_publications(self):
        repo = self.tmp / "repo"
        common, first, second, _ = self.submit_pair(repo, "sleep 0.02 && echo checked")
        entered, release = Event(), Event()

        def worker(request, *, request_id):
            return self.pair_worker(request, request_id=request_id, barrier=(entered, release))

        with patch.object(self.runtime.runner, "run_turn", side_effect=worker), ThreadPoolExecutor(max_workers=1) as pool:
            self._run_ticket(repo, first)
            pending = pool.submit(self._run_ticket, repo, second)
            try:
                self.assertTrue(entered.wait(10), "second worker did not start")
                first_tip = self.wait_pair_ticket(common, first)["landed_oid"]
                self.assertFalse(pending.done())
            finally:
                release.set()
            pending.result()
        second_tip = self.wait_pair_ticket(common, second)["landed_oid"]
        self.assertNotEqual(first_tip, second_tip)
        raw = self.assert_pair_bill(repo, ["absorbed", "absorbed"])
        landing = raw["landed"] or raw["partial_landed"]
        self.assertEqual([(c["slice_id"], c["landed_oid"]) for c in landing["commit_map"]],
                         [("a", first_tip), ("b", second_tip)])

    def test_group_absorption_retains_prefix_and_failure(self):
        self.check_group_failure("b")

    def test_group_first_failure_without_landing(self):
        self.check_group_failure("a")

    def test_group_and_isolation_failures_bill_both_execution_trees(self):
        repo = self.tmp / "repo"
        self.init_repo(repo)
        common = (str(repo), "--branch", "feat/crossed")
        self._local_bbx(self.runtime, "branch", *common, "--goal", "Check isolated replay", "--gate", "true")
        commands = {
            "prior": "test ! -f src/two.txt || test -f src/one.txt",
            "one": "test -f src/one.txt",
            "two": "test ! -f src/one.txt",
        }
        specs = [{"slice_id": sid, "intent": f"Add {sid}", "scope": {"allowed": [f"src/{sid}.txt"]},
                  "verify_cmd": command} for sid, command in commands.items()]
        with patch("assembly.bbx_cli.launch_jobs"):
            submitted = self._local_bbx(self.runtime, "submit", *common, "--request-id", "crossed",
                                        "--run-id", "crossed", "--slices", json.dumps(specs))
        tickets = {ticket["slice_id"]: ticket for ticket in submitted["tickets"]}
        self.assertEqual(set(tickets), set(commands))
        entered = {sid: Event() for sid in ("one", "two")}
        release = Event()

        def worker(request, *, request_id):
            sid = json.loads(request.prompt)["slice_id"]
            request.confirm_start(request.budget.attempt_id)
            if sid in entered:
                entered[sid].set()
                self.assertTrue(release.wait(15), "prior publication did not finish")
            path = f"src/{sid}.txt"
            return complete(request, path, contents={path: sid + "\n"}, session_id="worker-" + sid)

        with patch.object(self.runtime.runner, "run_turn", side_effect=worker), ThreadPoolExecutor(max_workers=2) as pool:
            self._run_ticket(repo, tickets["prior"])
            pending = [pool.submit(self._run_ticket, repo, tickets[sid]) for sid in entered]
            try:
                for sid, ready in entered.items():
                    self.assertTrue(ready.wait(10), sid)
                prior_tip = self.wait_pair_ticket(common, tickets["prior"])["landed_oid"]
                self.assertFalse(any(job.done() for job in pending))
            finally:
                release.set()
            for job in pending:
                job.result()
        # The group contains one and two. Replaying two alone on prior breaks prior's check.
        self.wait_pair_ticket(common, tickets["two"], failed=True)
        raw = json.loads((repo / ".git/bbx/runs/crossed.json").read_text(encoding="utf-8"))
        landing = raw.get("landed") or raw["partial_landed"]
        self.assertEqual(set(landing["slice_heads"]), {"prior", "one"})
        self.assertEqual(landing["slice_heads"]["prior"], prior_tip)
        self.assertEqual(raw["slices"]["one"]["lease"]["state"], "ABSORBED")
        rows = {}
        for sid in commands:
            rows[sid], = raw["slices"][sid]["rounds"]
            self.assertIs(rows[sid]["local_verify"]["ok"], True)
            self.assertIs(rows[sid]["join_verify"]["ok"], sid != "two")
        attribution = rows["two"]["failure_attribution"]
        probe = attribution["probe_failure"]
        group_check, probe_check = rows["two"]["join_verify"], probe["verify"]
        self.assertIs(probe_check["ok"], False)
        self.assertTrue(attribution["tree_oid"] and probe["tree_oid"])
        self.assertNotEqual(attribution["tree_oid"], probe["tree_oid"])
        self.assertEqual(group_check["command"], commands["two"])
        self.assertEqual(probe_check["command"], commands["prior"])
        snapshot, (detail,) = self.trace(repo, "slice:crossed/two/1")
        graph, = (g for g in snapshot["traces"] if any(n.get("run_id") == "crossed" for n in g["nodes"]))
        joins = [n for n in graph["nodes"] if n["kind"] == "join_gate"]
        self.assertEqual([n["status"] for n in joins], ["absorbed", "absorbed", "failed"])
        for sid, node in zip(commands, joins, strict=True):
            edge = self.assert_edge(graph, f"local_gate:crossed:{sid}:r1", node["id"], "candidate")
            self.assertEqual(edge["artifact_id"], rows[sid]["pinned_oid"])
        failed = joins[-1]
        self.assertEqual(failed["slice_id"], "two")
        self.assertEqual(failed["det_metrics"]["failure_class"], attribution["failure_class"])
        self.assertEqual([a["node_id"] for a in graph["alerts"]["active"] if a["code"] == "HARD_EXEC_FAIL"],
                         [failed["id"]])
        checks = [row[key] for row in rows.values() for key in ("local_verify", "join_verify")]
        checks.append(probe_check)
        for field in ("setup_ms", "exec_ms", "postcheck_ms"):
            self.assertEqual(detail["join_verify"][field], group_check[field])
            self.assertEqual(failed["det_metrics"][field], group_check[field] + probe_check[field], field)
            self.assertEqual(graph["bill"]["det"][field], sum(check[field] for check in checks), field)
        self.verify_trace(repo, snapshot, instances=1, runs=1, slice_rounds=3, started_attempts=3)

    def test_manual_handoffs_preserve_each_publication(self):
        repo = self.tmp / "repo"
        common, first, second, child = self.submit_pair(repo, "grep -qx delivered ./*.txt", max_attempts=4)
        with patch.object(self.runtime.runner, "run_turn", side_effect=self.pair_worker):
            for ticket in (first, second):
                self._run_ticket(repo, ticket)
        for ticket in (first, second):
            self.wait_pair_ticket(common, ticket, failed=True)

        def repair(request, *, request_id):
            sid = json.loads(request.prompt)["slice_id"]
            path = sid + ".txt"
            request.confirm_start(request.budget.attempt_id)
            return complete(request, path, contents={path: "delivered\n"}, session_id="worker-" + sid)

        heads = {}
        candidates = []
        for seq, sid in enumerate(("a", "b"), 1):
            with patch.object(self.runtime.runner, "run_turn", side_effect=repair):
                self._local_bbx(self.runtime, "run", str(repo), "pair", sid, "--continue", "--auto-stage",
                                "--max-attempts", "4")
            self._local_bbx(self.runtime, "land-batch", str(repo), "pair", "--handoff")
            tip = subprocess.check_output(["git", "-C", str(child), "rev-parse", "HEAD"], text=True).strip()
            self.assertNotIn(tip, heads.values())
            heads[sid] = tip
            raw = json.loads((repo / ".git/bbx/runs/pair.json").read_text(encoding="utf-8"))
            landing = raw.get("landed") or raw["partial_landed"]
            self.assertEqual(landing["landed_oid"], tip)
            self.assertEqual(landing["slice_heads"], heads)
            self.assertEqual([(c["slice_id"], c["landed_oid"]) for c in landing["commit_map"]], list(heads.items()))
            failed, staged = raw["slices"][sid]["rounds"]
            self.assertIs(failed["local_verify"]["ok"], False)
            self.assertIs(staged["local_verify"]["ok"], True)
            self.assertIsNone(staged.get("join_verify"))
            self.assertEqual(landing["commit_map"][-1]["source_oid"], staged["pinned_oid"])
            self.assertIn(staged["pinned_oid"], [pair[1] for pair in landing["staged_checks"]])
            candidates.append((f"local_gate:pair:{sid}:r2", f"join_gate:pair:pub{seq}", staged["pinned_oid"]))
            snapshot, (detail,) = self.trace(repo, f"slice:pair/{sid}/2")
            self.assertIs(detail["local_verify"]["ok"], True)
            self.assertIsNone(detail["join_verify"])
            graph, = (g for g in snapshot["traces"] if any(n.get("run_id") == "pair" for n in g["nodes"]))
            joins = [n for n in graph["nodes"] if n["kind"] == "join_gate"]
            self.assertEqual([(n["id"], n["status"]) for n in joins],
                             [(target, "absorbed") for _, target, _ in candidates])
            self.assertCountEqual([(e["from"], e["to"], e["artifact_id"]) for e in graph["edges"]
                                   if e["kind"] == "candidate"], candidates)
            if seq == 2:
                self.assertIsNone(joins[0]["det_metrics"].get("duration_ms"))
            self.verify_trace(repo, snapshot, instances=1, runs=1, slice_rounds=2 + seq, started_attempts=2 + seq)

    def test_group_replay_conflict_retains_prefix_and_failed_candidate(self):
        repo = self.tmp / "repo"
        common, first, second, child = self.submit_pair(repo, "echo checked")
        with patch.object(self.runtime.runner, "run_turn", side_effect=self.pair_worker):
            for ticket in (first, second):
                self._run_ticket(repo, ticket)
        # The second candidate and the new branch tip independently add the same path.
        change(child, "b.txt")
        self.assertNotEqual((child / "b.txt").read_text(encoding="utf-8"), "b\n")
        prefix = self.wait_pair_ticket(common, first)
        self.wait_pair_ticket(common, second, failed=True)
        raw = self.assert_pair_bill(repo, ["absorbed", "failed"], replay_conflict="b")
        landing = raw.get("landed") or raw["partial_landed"]
        self.assertEqual(landing["slice_heads"], {"a": prefix["landed_oid"]})
        self.assertNotIn("first_failure", landing)

    def test_unstarted_host_recovery_preserves_fixed_pins_without_an_origin_round(self):
        repo = self.tmp / "repo"
        self.init_repo(repo)
        change(repo, "fixed.txt")
        common = (str(repo), "--branch", "feat/recovery")
        self._local_bbx(self.runtime, "branch", *common, "--goal", "Recover an unstarted job", "--gate", "true",
                        "--max-attempts", "2")
        spec = {"slice_id": "result", "intent": "Use the pinned input", "scope": {"allowed": ["result.txt"]},
                "read_pins": ["fixed.txt"], "context_refs": ["fixed.txt"], "verify_cmd": "test -s result.txt"}
        # The CLI handles the launch error after OCC hands off the unclaimed ticket.
        with patch.object(sys, "executable", str(self.tmp / "missing-job-python")):
            failure = self._local_bbx(self.runtime, "submit", *common, "--request-id", "recovery",
                                      "--run-id", "recovery", "--max-attempts", "2", "--slices", json.dumps([spec]),
                                      expected_code=1)
        self.assertIn("JOB_HOST_START_FAILED", json.dumps(failure))
        path = repo / ".git/bbx/runs/recovery.json"
        item = json.loads(path.read_text(encoding="utf-8"))["slices"]["result"]
        self.assertEqual(item["rounds"], [])
        lease = item["lease"]
        self.assertEqual((lease["state"], lease["detail"]), ("ESCALATED", "JOB_HOST_START_FAILED"))
        self.assertEqual([pin["path"] for pin in lease["read_pins"]], ["fixed.txt"])
        self.wait_pair_ticket(common, lease, failed=True)
        before, _ = self.trace(repo)
        self.assertFalse([n for g in before["traces"] for n in g["nodes"]
                          if n["kind"] in ("worker_infer", "local_gate")])
        self.verify_trace(repo, before, instances=1, runs=1, slice_rounds=0, started_attempts=0)
        with patch.object(self.runtime.runner, "run_turn", side_effect=self.pair_worker):
            self._local_bbx(self.runtime, "run", str(repo), "recovery", "result", "--auto-stage",
                            "--max-attempts", "2")
        self._local_bbx(self.runtime, "land-batch", str(repo), "recovery")
        item = json.loads(path.read_text(encoding="utf-8"))["slices"]["result"]
        self.assertNotIn("lease", item)
        recovery = item["recovery"]
        for field in ("lease_id", "generation", "read_pins", "detail"):
            self.assertEqual(recovery[field], lease[field], field)
        resumed, = item["rounds"]
        self.assertNotEqual(resumed["lease_id"], recovery["lease_id"])
        self.assertGreater(resumed["generation"], recovery["generation"])
        snapshot, (detail,) = self.trace(repo, "slice:recovery/result/1")
        gate, = (n for g in snapshot["traces"] for n in g["nodes"] if n["kind"] == "local_gate")
        self.assertEqual(gate["id"], "local_gate:recovery:result:r1")
        self.assertEqual(gate["det_metrics"]["read_pins_count"], len(recovery["read_pins"]))
        self.assertEqual(len(detail["read_pins"]), 1)
        self.assertIn(json.dumps("fixed.txt"), json.dumps(detail["read_pins"]))
        self.assertIs(detail["local_verify"]["ok"], True)
        self.verify_trace(repo, snapshot, instances=1, runs=1, slice_rounds=1, started_attempts=1)

    def test_blocked_worker_alert_closes_after_successful_rework_before_publication(self):
        repo = self.tmp / "repo"
        self.init_repo(repo)
        common = (str(repo), "--branch", "feat/blocked")
        self._local_bbx(self.runtime, "branch", *common, "--goal", "Resolve worker block", "--gate", "true",
                        "--max-attempts", "2")
        spec = {"slice_id": "result", "intent": "Produce result", "scope": {"allowed": ["result.txt"]},
                "verify_cmd": "test -s result.txt"}

        def blocked(request, *, request_id):
            request.confirm_start(request.budget.attempt_id)
            return TurnResult(True, 0, worker_state="blocked", session_id="worker-result")

        with patch.object(self.runtime.runner, "run_turn", side_effect=blocked):
            receipt = self._submit_wait(*common, "--request-id", "blocked", "--run-id", "blocked",
                                        "--max-attempts", "2", "--slices", json.dumps([spec]), expected_code=1)
        self.assertEqual(receipt["state"], "ESCALATED")
        path = repo / ".git/bbx/runs/blocked.json"
        item = json.loads(path.read_text(encoding="utf-8"))["slices"]["result"]
        self.assertEqual(item["lease"]["detail"], "WORKER_NOT_COMPLETED")
        row, = item["rounds"]
        self.assertEqual(row["state"], "finished")
        self.assertIs(row["ok"], False)
        self.assertIs(row["turn"]["ok"], True)
        self.assertIsNone(row.get("local_verify"))
        gate_id = "local_gate:blocked:result:r1"
        infer_id = "worker_infer:blocked:result:r1"

        def check_alert(snapshot, bucket):
            graph, = (g for g in snapshot["traces"] if any(n["id"] == gate_id for n in g["nodes"]))
            nodes = {n["id"]: n for n in graph["nodes"]}
            self.assertEqual((nodes[infer_id]["status"], nodes[gate_id]["status"]), ("blocked", "blocked"))
            self.assertEqual(nodes[gate_id]["det_metrics"]["failure_class"], "WORKER_NOT_COMPLETED")
            for view in (graph, snapshot):
                alerts = [(state, a["code"], a["node_id"]) for state in ("active", "closed")
                          for a in view["alerts"][state] if a["code"] in ("UNRESOLVED_BLOCK", "HARD_EXEC_FAIL")]
                self.assertEqual(alerts, [(bucket, "UNRESOLVED_BLOCK", gate_id)])
            return graph

        initial, _ = self.trace(repo)
        check_alert(initial, "active")
        self.verify_trace(repo, initial, instances=1, runs=1, slice_rounds=1, started_attempts=1)
        with patch.object(self.runtime.runner, "run_turn", side_effect=self.pair_worker):
            self._local_bbx(self.runtime, "run", str(repo), "blocked", "result", "--continue", "--auto-stage",
                            "--max-attempts", "2")
        snapshot, (detail,) = self.trace(repo, "slice:blocked/result/2")
        self.assertIs(detail["local_verify"]["ok"], True)
        graph = check_alert(snapshot, "closed")
        self.assert_edge(graph, gate_id, "worker_infer:blocked:result:r2", "rework_r1")
        self.assertFalse(any(n["kind"] == "join_gate" for n in graph["nodes"]))
        self.verify_trace(repo, snapshot, instances=1, runs=1, slice_rounds=2, started_attempts=2)

    def test_fence_audit_closes_once_after_successful_rework(self):
        repo = self.tmp / "repo"
        self.init_repo(repo)
        common = (str(repo), "--branch", "feat/fence")
        self._local_bbx(self.runtime, "branch", *common, "--goal", "Stay in scope", "--gate", "true",
                        "--max-attempts", "2")
        spec = {"slice_id": "write", "intent": "Write inside", "scope": {"allowed": ["inside.txt"]},
                "verify_cmd": "test -s inside.txt"}
        with patch("assembly.bbx_cli.launch_jobs"):
            ticket, = self._local_bbx(self.runtime, "submit", *common, "--request-id", "fence", "--run-id", "fence",
                                      "--max-attempts", "2", "--slices", json.dumps([spec]))["tickets"]
        paths = iter(("outside.txt", "inside.txt"))

        def worker(request, *, request_id):
            request.confirm_start(request.budget.attempt_id)
            path = next(paths)
            return complete(request, path, contents={path: "result\n"}, session_id="fence-worker")

        gate_id = "local_gate:fence:write:r1"
        with patch.object(self.runtime.runner, "run_turn", side_effect=worker):
            self._run_ticket(repo, ticket)
            self.wait_pair_ticket(common, ticket, failed=True)
            audit, = (e for e in self.ledger_events() if e.get("action") == "verify_failed"
                      and ticket["lease_id"] in json.dumps(e))
            failed, _ = self.trace(repo)
            gate, = (n for g in failed["traces"] for n in g["nodes"] if n["id"] == gate_id)
            self.assertIs(gate["det_metrics"]["fence_ok"], False)
            self.assertEqual([(a["code"], a["node_id"]) for a in failed["alerts"]["active"]
                              if a["code"] in ("SECURITY_DENY", "HARD_EXEC_FAIL")], [("SECURITY_DENY", gate_id)])
            self.assertNotIn(audit["event_id"], json.dumps(failed["orphan_facts"]))
            self.verify_trace(repo, failed, instances=1, runs=1, slice_rounds=1, started_attempts=1)
            self._local_bbx(self.runtime, "run", str(repo), "fence", "write", "--continue", "--auto-stage",
                            "--max-attempts", "2")
        # Check closure before publication so absorption cannot hide an outstanding audit alert.
        snapshot, (detail,) = self.trace(repo, "slice:fence/write/2")
        self.assertIs(detail["local_verify"]["ok"], True)
        graph, = (g for g in snapshot["traces"] if any(n["id"] == gate_id for n in g["nodes"]))
        self.assert_edge(graph, gate_id, "worker_infer:fence:write:r2", "rework_r1")
        for alerts in (graph["alerts"], snapshot["alerts"]):
            self.assertFalse([a for a in alerts["active"] if a["code"] in ("SECURITY_DENY", "HARD_EXEC_FAIL")])
            self.assertEqual([(a["code"], a["node_id"]) for a in alerts["closed"]
                              if a["code"] in ("SECURITY_DENY", "HARD_EXEC_FAIL")], [("SECURITY_DENY", gate_id)])
        self.assertNotIn(audit["event_id"], json.dumps(snapshot["orphan_facts"]))
        self.verify_trace(repo, snapshot, instances=1, runs=1, slice_rounds=2, started_attempts=2)

    def test_gate_only_skip_review_refresh_anonymous_hook_keeps_tree_billing_e2e(self):
        from datetime import timezone
        from assembly.runtime_hook import handle_post_tool_use, handle_stop

        repo = self.tmp / "refresh-repo"
        self.init_repo(repo)
        (repo / "Makefile").write_text("check:\n\t@test -f feature.txt\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "Makefile"], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-m", "chore:add gate makefile"], check=True, capture_output=True)

        coord_cid = "coord-refresh-e2e"
        coord_transcript = self.home / ".gemini/antigravity/brain" / coord_cid / ".system_generated/logs/transcript.jsonl"
        coord_transcript.parent.mkdir(parents=True, exist_ok=True)
        branch = "feat/refresh-skip"
        opened = self._local_bbx(
            self.runtime, "branch", str(repo), "--branch", branch,
            "--goal", "Verify gate_only_skip anonymous hook billing", "--gate", "make check",
        )
        child_wt = Path(opened["child_wt"])
        (child_wt / "feature.txt").write_text("ready\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(child_wt), "add", "feature.txt"], check=True)
        subprocess.run(["git", "-C", str(child_wt), "commit", "-m", "feat:add feature"], check=True, capture_output=True)

        t_user = datetime.now(timezone.utc).isoformat()

        # Round 1: full trunk review PASS (with LLM turn & preflight_event_id).
        t_step1 = datetime.now(timezone.utc).isoformat()
        real_pass = replace(PASS, session_id="rev-sess-1",
                            metrics={"policy_id": "guard:rpc_roles.review.cow", "input_tokens": 21, "output_tokens": 5})
        with patch.object(self.runtime.runner, "run_turn", return_value=real_pass):
            rev1 = self._local_bbx(self.runtime, "review", str(repo), "--branch", branch, "--agy-session", coord_cid)
        self.assertIs(rev1["gate_only_refresh"], False)
        self.assertTrue(rev1.get("preflight_event_id"))
        handle_post_tool_use(json.dumps({
            "conversationId": coord_cid, "transcriptPath": str(coord_transcript), "cwd": str(repo),
            "toolCall": {"name": "bbx_review", "args": {"repo": str(repo), "branch": branch}},
            "toolResult": json.dumps(rev1),
        }), self.runtime)

        # Advance main on a zero-overlap file and sync child_wt so round 2 takes the real gate_only_skip route.
        (repo / "main_advance.txt").write_text("main\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "main_advance.txt"], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-m", "chore:advance main"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(child_wt), "merge", "--no-edit", "refs/heads/main"],
                       check=True, capture_output=True)

        t_step2 = datetime.now(timezone.utc).isoformat()
        with patch.object(self.runtime.runner, "run_turn", side_effect=AssertionError("gate_only_skip must skip LLM")):
            rev2 = self._local_bbx(self.runtime, "review", str(repo), "--branch", branch, "--agy-session", coord_cid)
        self.assertIs(rev2["gate_only_refresh"], True)
        self.assertIs(rev2.get("skipped_llm"), True)
        self.assertNotIn("preflight_event_id", rev2)
        handle_post_tool_use(json.dumps({
            "conversationId": coord_cid, "transcriptPath": str(coord_transcript), "cwd": str(repo),
            "toolCall": {"name": "bbx_review", "args": {"repo": str(repo), "branch": branch}},
            "toolResult": json.dumps(rev2),
        }), self.runtime)
        anon_hooks = [
            e for e in self.ledger_events()
            if e.get("action") == "post_tool_bbx"
            and not e.get("preflight_event_id")
            and not str(e.get("idempotency_key") or "").startswith("sess_ptr_")
        ]
        self.assertEqual(len(anon_hooks), 1)
        time.sleep(0.01)
        t_step3 = datetime.now(timezone.utc).isoformat()
        time.sleep(0.01)
        t_step4 = datetime.now(timezone.utc).isoformat()

        head_sha = subprocess.check_output(["git", "-C", str(child_wt), "rev-parse", "HEAD"], text=True).strip()
        with patch("assembly.bbx_cli.confirm_merge", return_value=None):
            merged = self._local_bbx(self.runtime, "merge-main", str(repo), branch, head_sha, "--cleanup")
        handle_post_tool_use(json.dumps({
            "conversationId": coord_cid, "transcriptPath": str(coord_transcript), "cwd": str(repo),
            "toolCall": {"name": "bbx_merge_main", "args": {"repo": str(repo), "branch": branch, "verified_sha": head_sha}},
            "toolResult": json.dumps(merged),
        }), self.runtime)
        t_step5 = (datetime.now(timezone.utc) + timedelta(seconds=1)).isoformat()

        foreign_repo = self.tmp / "foreign-refresh"
        self.init_repo(foreign_repo)
        coord_transcript.write_text(
            "\n".join(json.dumps(r) for r in [
                {"type": "USER_INPUT", "created_at": t_user, "content": "DELIVER_REFRESH_BRANCH"},
                {"type": "PLANNER_RESPONSE", "step_index": 1, "created_at": t_step1,
                 "input_tokens": 30, "output_tokens": 3, "content": "STEP1_INITIAL_REVIEW",
                 "tool_calls": [{"id": "r1", "name": "bbx_review", "arguments": {"repo": str(repo), "branch": branch}}]},
                {"type": "GENERIC", "created_at": t_step1, "tool_call_id": "r1", "content": json.dumps(rev1)},
                {"type": "PLANNER_RESPONSE", "step_index": 2, "created_at": t_step2,
                 "input_tokens": 40, "output_tokens": 4, "content": "STEP2_GATE_ONLY_REFRESH",
                 "tool_calls": [{"id": "r2", "name": "bbx_review", "arguments": {"repo": str(repo), "branch": branch}}]},
                {"type": "GENERIC", "created_at": t_step2, "tool_call_id": "r2", "content": json.dumps(rev2)},
                {"type": "PLANNER_RESPONSE", "step_index": 3, "created_at": t_step3,
                 "input_tokens": 55, "output_tokens": 5, "content": "STEP3_PR_SUMMARY_REASONING", "tool_calls": []},
                {"type": "PLANNER_RESPONSE", "step_index": 4, "created_at": t_step4,
                 "input_tokens": 65, "output_tokens": 6, "content": "STEP4_MERGE_MAIN",
                 "tool_calls": [{"id": "m4", "name": "bbx_merge_main", "arguments": {
                     "repo": str(repo), "branch": branch, "verified_sha": head_sha, "cleanup": True,
                 }}]},
                {"type": "GENERIC", "created_at": t_step4, "tool_call_id": "m4", "content": json.dumps(merged)},
                {"type": "PLANNER_RESPONSE", "step_index": 5, "created_at": t_step5,
                 "input_tokens": 17, "output_tokens": 2, "content": "STEP5_FOREIGN_STATUS",
                 "tool_calls": [{"id": "s5", "name": "bbx_status", "arguments": {"repo": str(foreign_repo)}}]},
            ]) + "\n",
            encoding="utf-8",
        )
        handle_stop(json.dumps({
            "conversationId": coord_cid, "transcriptPath": str(coord_transcript), "cwd": str(repo),
        }), self.runtime)

        snap, (coord_detail,) = self.trace(repo, f"agy:{coord_cid}")
        tree_graph, = (g for g in snap["traces"] if g["trace_id"] == f"tree:{opened['instance_id']}")
        review_tokens = rev1["metrics"]["input_tokens"]
        # Steps 1..4 (30 + 40 + 55 + 65) + round-1 Codex review turn all bill to the delivery tree; only foreign step 5 (17) is unbound!
        self.assertEqual(tree_graph["bill"]["llm"]["input_tokens"], review_tokens + 30 + 40 + 55 + 65)
        unbound_graph, = (g for g in snap["traces"] if g["trace_id"] == "unbound_stream")
        self.assertEqual(unbound_graph["bill"]["llm"]["input_tokens"], 17)
        self.assertEqual(
            [(s["step_index"], s["summary"]) for s in coord_detail["steps"]],
            [(1, "bbx_review"), (2, "bbx_review"), (4, "bbx_merge_main")],
        )
        self.verify_trace(repo, snap, instances=0, merges=1, history_reviews=2, runs=0, slice_rounds=0, started_attempts=0)

    def test_context_not_found_pre_start_failure_alerts_once_and_closes_on_rework_e2e(self):
        repo = self.tmp / "ctx-miss-repo"
        self.init_repo(repo)
        branch = "feat/ctx-miss"
        common = (str(repo), "--branch", branch)
        self._local_bbx(
            self.runtime, "branch", *common,
            "--goal", "Verify CONTEXT_NOT_FOUND alert lifecycle", "--gate", "true",
        )
        bad_spec = {
            "slice_id": "one",
            "intent": "Read missing line range",
            "context_refs": ["missing.txt:1-1"],
            "scope": {"allowed": ["result.txt"]},
            "verify_cmd": "test -s result.txt",
        }
        with patch("assembly.bbx_cli.launch_jobs"):
            ticket, = self._local_bbx(
                self.runtime, "submit", *common,
                "--request-id", "ctx-miss-req", "--run-id", "ctx-miss-run",
                "--slices", json.dumps([bad_spec]),
            )["tickets"]

        with patch.object(self.runtime.runner, "run_turn") as worker_mock:
            failed_res = self.runtime.occ.run_job(repo, lease_id=ticket["lease_id"], generation=ticket["generation"])
            worker_mock.assert_not_called()
        self.assertEqual(failed_res["reason"], "CONTEXT_NOT_FOUND")
        self.wait_pair_ticket(common, ticket, failed=True)

        # Before rework: exactly one HARD_EXEC_FAIL alert (on local_gate:r1), zero air LLM nodes, zero unbound HARD_EXEC_FAIL!
        failed_snap, (r1_detail,) = self.trace(repo, "slice:ctx-miss-run/one/1")
        self.assertIsNone(r1_detail["local_verify"])
        gate_r1 = "local_gate:ctx-miss-run:one:r1"
        all_failed_nodes = [n for g in failed_snap["traces"] for n in g["nodes"]]
        gate_node, = (n for n in all_failed_nodes if n["id"] == gate_r1)
        self.assertEqual(gate_node["det_metrics"]["failure_class"], "CONTEXT_NOT_FOUND")
        self.assertEqual(
            [(a["code"], a["node_id"]) for a in failed_snap["alerts"]["active"]],
            [("HARD_EXEC_FAIL", gate_r1)],
        )
        self.assertFalse(any(n["id"] == "worker_infer:ctx-miss-run:one:r1" for n in all_failed_nodes))
        self.verify_trace(repo, failed_snap, instances=1, runs=1, slice_rounds=1, started_attempts=0)

        # Rework: fix context_refs via update-spec and complete r2 -> HARD_EXEC_FAIL closes cleanly!
        fixed_patch = {
            "context_refs": [],
            "scope": {"allowed": ["result.txt"], "protected": []},
        }
        self._local_bbx(self.runtime, "update-spec", str(repo), "ctx-miss-run", "one", "--patch", json.dumps(fixed_patch))

        def ok_worker(request, *, request_id):
            request.confirm_start(request.budget.attempt_id)
            return replace(
                complete(request, "result.txt", contents={"result.txt": "fixed\n"}, session_id="ctx-rework-worker"),
                metrics={"policy_id": "guard:rpc_roles.worker.readonly", "input_tokens": 29, "output_tokens": 7},
            )

        with patch.object(self.runtime.runner, "run_turn", side_effect=ok_worker):
            self._local_bbx(self.runtime, "run", str(repo), "ctx-miss-run", "one", "--auto-stage")
        self._local_bbx(self.runtime, "land-batch", str(repo), "ctx-miss-run")

        fixed_snap, _ = self.trace(repo)
        self.assertEqual(fixed_snap["alerts"]["active"], [])
        self.assertEqual(
            [(a["code"], a["node_id"]) for a in fixed_snap["alerts"]["closed"]],
            [("HARD_EXEC_FAIL", gate_r1)],
        )
        tree_graph, = (g for g in fixed_snap["traces"] if g["trace_id"] != "unbound_stream")
        self.assertEqual(tree_graph["bill"]["llm"]["input_tokens"], 29)
        self.verify_trace(repo, fixed_snap, instances=1, runs=1, slice_rounds=2, started_attempts=1)
