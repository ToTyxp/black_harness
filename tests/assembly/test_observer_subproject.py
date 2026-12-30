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


class ObserverSubprojectTests(_ObserverSubprojectBase):
    def test_review_covers_multiple_publications_in_both_git_object_formats(self):
        for algorithm, width in (("sha1", 40), ("sha256", 64)):
            with self.subTest(algorithm=algorithm), TemporaryDirectory() as directory:
                repo = Path(directory).resolve()

                def git(*args):
                    return subprocess.run(
                        ["git", "-c", "user.name=Observer", "-c", "user.email=observer@example.org",
                         "-c", "commit.gpgsign=false", *args], cwd=repo, check=True,
                        capture_output=True, text=True, timeout=15,
                    ).stdout.strip()

                git("init", "--quiet", "--object-format=" + algorithm)
                commits = []
                for message in ("base", "first", "second"):
                    git("commit", "--quiet", "--allow-empty", "-m", message)
                    commits.append(git("rev-parse", "HEAD"))
                self.assertEqual([len(oid) for oid in commits], [width] * 3)
                result = self.node("""
                    import { reviewAncestors } from './bbx-observer/reader.mjs';
                    import { reduceTraceGraphs } from './bbx-observer/reducer.mjs';
                    const [, common, base, first, second] = process.argv;
                    const instance = { instance_id: 'delivery', trace_id: 'delivery', facts: [],
                      main_base_sha: base, target_ref: 'delivery', reviews: [{ round: 1,
                        mode: 'gate_only_skip', reviewed_sha: second, started_at: '2026-01-01T00:03:00Z',
                        ended_at: '2026-01-01T00:04:00Z' }] };
                    const runs = new Map();
                    for (const [i, oid] of [first, second].entries()) {
                      const id = 'batch' + i, row = { pinned_oid: oid, ok: true };
                      runs.set(id, { run_id: id, instance_id: 'delivery', fact_id: id,
                        slices: { work: { rounds: [row] } }, rounds: [{ row, round: 1, slice_id: 'work' }],
                        unknown_leases: [], landed: { landed_oid: oid, slice_heads: { work: oid },
                          landed_at: `2026-01-01T00:0${i + 1}:00Z` } });
                    }
                    const linked = { instances: new Map([['delivery', instance]]), runs, delegations: [],
                      children: new Map(), steps: [], events: [], live: [] };
                    const cache = new Map(), results = [];
                    for (let i = 0; i < 2; i++) {
                      const ancestors = await reviewAncestors(common, linked, cache);
                      const [graph] = reduceTraceGraphs(linked, { ancestors });
                      results.push(graph.edges.filter(e => e.kind === 'reduce_join' &&
                        e.to === 'review_preflight:delivery:r1').map(e => e.artifact_id));
                    }
                    console.log(JSON.stringify(results));
                """, str(repo / ".git"), *commits)
                self.assertEqual(result, [commits[1:], commits[1:]])

    def test_handoff_diagnostic_and_child_merge_receipt_accounting(self):
        first, failed, retry = (letter * 40 for letter in "abc")
        verify = {"ok": False, "exit_code": 1, "reason": "VERIFY_NONZERO_EXIT", "vacuous": False,
                  "setup_ms": 3, "exec_ms": 11, "postcheck_ms": 5,
                  "output_tail": "private-handoff-tail", "command": "private-handoff-command"}
        run = {
            "run_id": "batch", "instance_id": "child", "planned_slices": ["one", "two"],
            "slices": {
                "one": {"rounds": [{"ok": True, "pinned_oid": first}]},
                "two": {"rounds": [
                    {"ok": True, "pinned_oid": failed, "ended_at": "2026-01-01T00:01:00Z"},
                    {"ok": True, "pinned_oid": retry, "ended_at": "2026-01-01T00:03:00Z"},
                ]},
            },
            "partial_landed": {
                "mode": "handoff", "landed_oid": first, "landed_at": "2026-01-01T00:02:00Z",
                "slice_heads": {"one": first}, "conflicted_slices": ["two"],
                "commit_map": [{"slice_id": "one", "source_oid": first, "landed_oid": first}],
                "staged_checks": [["refs/heads/one", first]],
                "conflict_diagnostics": {"two": {"code": "VERIFY_NONZERO_EXIT", "verify": verify}},
            },
        }
        receipt = {
            "instance_id": "child", "parent_instance_id": "parent", "verified_sha": first,
            "main_after": first, "run_ids": ["batch"], "timing": {"child_gate_ms": 37},
            "slice_dispositions": {"batch": {"one": "engine_landed", "two": "coordinator_resolved"}},
        }
        result = self.node("""
            import assert from 'node:assert/strict';
            import { joinVerification, reduceTraceGraphs } from './bbx-observer/reducer.mjs';
            import { auditReplay } from './bbx-observer/cli.mjs';
            const raw = JSON.parse(process.argv[1]), receipt = JSON.parse(process.argv[2]);
            const item = raw.slices.two;
            const detail = joinVerification(raw, 'two', item.rounds[0], item);
            assert.equal(joinVerification(raw, 'two', item.rounds[1], item), null);
            const ambiguous = structuredClone(raw);
            delete ambiguous.partial_landed.landed_at;
            for (const row of ambiguous.slices.two.rounds) {
              assert.equal(joinVerification(ambiguous, 'two', row, ambiguous.slices.two), null);
            }
            function replay(merge) {
              const child = { instance_id: 'child', trace_id: 'parent', parent_instance_id: 'parent',
                target_ref: 'child', facts: ['child'], reviews: [], merge };
              const parent = { instance_id: 'parent', trace_id: 'parent', target_ref: 'parent',
                facts: ['parent'], reviews: [] };
              const facts = [child, parent].map(row => ({ kind: 'occ_instance', fact_id: row.instance_id,
                payload: { instance_id: row.instance_id, reviews: [] } }));
              if (merge) {
                child.facts.push('receipt');
                facts.push({ kind: 'occ_merge', fact_id: 'receipt', payload: merge });
              }
              const run = { ...raw, fact_id: 'batch', unknown_leases: [], rounds: [] };
              for (const [slice_id, part] of Object.entries(raw.slices)) {
                part.rounds.forEach((row, i) => run.rounds.push({ slice_id, row, round: i + 1 }));
              }
              facts.push({ kind: 'occ_run', fact_id: 'batch', payload: raw });
              const delegation = { delegation_id: 'delegate', fact_id: 'delegate', parent, child,
                state: merge ? 'MERGED' : 'ACTIVE', merged_oid: merge?.main_after };
              facts.push({ kind: 'occ_delegation', fact_id: 'delegate', payload: { delegation_id: 'delegate' } });
              const linked = { instances: new Map([['parent', parent], ['child', child]]),
                runs: new Map([['batch', run]]), delegations: [delegation], children: new Map(),
                steps: [], events: [], live: [] };
              const counts = { instances: 2, runs: 1, slice_rounds: 3, delegations: 1, merges: merge ? 1 : 0 };
              const snapshot = { traces: reduceTraceGraphs(linked), raw_counts: counts,
                accounted_counts: counts, orphan_facts: [] };
              const data = { snapshot, linked, facts };
              assert.equal(auditReplay(data).dual_bill_ok, true);
              if (merge) {
                const altered = structuredClone(facts);
                altered.find(f => f.kind === 'occ_merge').payload.timing.child_gate_ms++;
                assert.throws(() => auditReplay({ ...data, facts: altered }));
              }
              const missing = structuredClone(facts);
              delete missing.find(f => f.kind === 'occ_run').payload.partial_landed.conflict_diagnostics;
              assert.throws(() => auditReplay({ ...data, facts: missing }));
              return snapshot.traces[0];
            }
            const other = structuredClone(receipt);
            other.slice_dispositions = { batch: { one: 'coordinator_resolved' },
              unrelated: { two: 'coordinator_resolved' } };
            console.log(JSON.stringify({ detail: detail.output_tail, graphs: [replay(null), replay(other), replay(receipt)] }));
        """, json.dumps(run), json.dumps(receipt))
        self.assertEqual(result["detail"], verify["output_tail"])
        for index, graph in enumerate(result["graphs"]):
            self.assertNotIn("private-handoff", json.dumps(graph))
            joins = [node for node in graph["nodes"] if node["kind"] == "join_gate" and node.get("run_id") == "batch"]
            self.assertEqual([node["status"] for node in joins], ["absorbed", "failed"])
            failure = joins[1]
            edge = self.assert_edge(graph, "local_gate:batch:two:r1", failure["id"], "candidate")
            self.assertEqual(edge["artifact_id"], failed)
            self.assertEqual(edge["failure_attribution"], ["two"])
            self.assertIs(failure["det_metrics"]["verify_ok"], False)
            self.assertEqual(failure["det_metrics"]["verify_reason"], verify["reason"])
            for field in ("setup_ms", "exec_ms", "postcheck_ms"):
                self.assertEqual(failure["det_metrics"][field], verify[field])
                self.assertEqual(graph["bill"]["det"][field], verify[field])
            for bucket in ("active", "closed"):
                alerts = [a for a in graph["alerts"][bucket]
                          if a["code"] == "HARD_EXEC_FAIL" and a["node_id"] == failure["id"]]
                self.assertEqual(len(alerts), int((bucket == "closed") == (index == 2)))
            self.assertEqual(graph["bill"]["det"]["child_gate_ms"], 37 if index else None)
            charged = [node["id"] for node in graph["nodes"]
                       if node.get("det_metrics", {}).get("child_gate_ms") is not None]
            self.assertEqual(charged, ["merge_commit:child"] if index else [])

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
        covered = self.assert_edge(graph, "join_gate:batch:pub1", f"review_preflight:{instance}:r1", "reduce_join")
        self.assertEqual(covered["artifact_id"], tip)
        self.assertEqual(nodes["local_gate:batch:ready:r1"]["det_metrics"]["deliverables"], detail["deliverables"])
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
        direct_edge = self.assert_edge(graph, f"branch_open:{child_id}", f"merge_commit:{child_id}", "reduce_join")
        self.assertEqual(direct_edge["artifact_id"], draft)
        self.assert_edge(graph, f"merge_commit:{child_id}", join["id"], "reduce_join")
        self.verify_trace(repo, snapshot, merges=2, delegations=1, runs=1, slice_rounds=1)

    def test_context_subturns_and_local_verification_rework(self):
        repo = self.tmp / "repo"
        self.init_repo(repo)
        guides = ("first.txt", "second.txt")
        for path in (*guides, "fixed.txt"):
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
                "scope": {"allowed": ["result.txt"]}, "context_refs": ["fixed.txt"],
                "read_pins": ["fixed.txt"],
                "verify_cmd": "cat result.txt && grep -q success-marker result.txt"}
        run_path = repo / ".git/bbx/runs/context.json"
        with patch("assembly.bbx_cli.launch_jobs"):
            submitted = self._local_bbx(self.runtime, "submit", *common, "--request-id", "context", "--run-id", "context",
                                        "--max-attempts", "4", "--slices", json.dumps([spec]))
        ticket, = submitted["tickets"]
        self.assertEqual(ticket["generation"], 1)
        with patch.object(self.runtime.runner, "run_turn", side_effect=worker):
            self._run_ticket(repo, ticket)
            initial, (initial_detail,) = self.trace(repo, "slice:context/result/1")
            initial_gate, = (n for g in initial["traces"] for n in g["nodes"] if n["kind"] == "local_gate")
            metrics = initial_gate["det_metrics"]
            self.assertEqual(metrics["deliverables"], initial_detail["deliverables"])
            self.assertIn("result.txt", metrics["deliverables"])
            self.assertEqual(metrics["dynamic_read_pins_count"], len(initial_detail["dynamic_read_pins"]))
            lease = json.loads(run_path.read_text(encoding="utf-8"))["slices"]["result"]["lease"]
            self.assertEqual((lease["lease_id"], lease["generation"]), (ticket["lease_id"], 1))
            self.assertIn("fixed.txt", [pin["path"] for pin in lease["read_pins"]])
            self.assertEqual(metrics["read_pins_count"], len(lease["read_pins"]))
            failed = self._local_bbx(self.runtime, "wait", *common, "--timeout-sec", "0",
                                     "--lease-ids", ticket["lease_id"], expected_code=1)
            self.assertEqual(failed["state"], "ESCALATED")
            self._local_bbx(self.runtime, "run", str(repo), "context", "result", "--continue", "--auto-stage",
                            "--max-attempts", "4")
        self._local_bbx(self.runtime, "land-batch", str(repo), "context")
        self.assertEqual(len(calls), 4)
        snapshot, (first, second, latest) = self.trace(
            repo, "slice:context/result/1", "slice:context/result/2", "slice:context/result")
        self.assertEqual(latest, second)
        self.assertEqual((first["round"], second["round"]), (1, 2))
        self.assertEqual(set(first["dynamic_read_pins"]), {*guides, "fixed.txt"})
        for path in (*guides, "fixed.txt"):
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
        item = json.loads(run_path.read_text(encoding="utf-8"))["slices"]["result"]
        self.assertNotIn("lease", item)
        recovery = item["recovery"]
        self.assertEqual((recovery["lease_id"], recovery["generation"]), (ticket["lease_id"], ticket["generation"]))
        self.assertEqual(recovery["read_pins"], lease["read_pins"])
        self.assertEqual([pin["path"] for pin in recovery["read_pins"]], ["fixed.txt"])
        origin, resumed = item["rounds"]
        self.assertEqual((origin["lease_id"], origin["generation"]), (recovery["lease_id"], recovery["generation"]))
        self.assertNotEqual(resumed["lease_id"], origin["lease_id"])
        self.assertGreaterEqual(resumed["generation"], origin["generation"])
        for number, detail in enumerate((first, second), 1):
            with self.subTest(round=number):
                metrics = nodes[f"local_gate:context:result:r{number}"]["det_metrics"]
                self.assertEqual(metrics["read_pins_count"], 1)
                self.assertEqual(metrics["dynamic_read_pins_count"], len(detail["dynamic_read_pins"]))
                self.assertEqual(metrics["deliverables"], detail["deliverables"])
        self.assertEqual(first["dynamic_read_pins"], initial_detail["dynamic_read_pins"])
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
        self.assertCountEqual(
            [(e["from"], e["to"], e["artifact_id"]) for e in graph["edges"] if e["kind"] == "reduce_join"],
            [("join_gate:context:pub1", f"review_preflight:{instance}:r1", first_review["reviewed_sha"]),
             ("join_gate:repair:pub1", f"review_preflight:{instance}:r2", fixed["landed_oid"])],
        )
        self.assert_edge(graph, f"review_infer:{instance}:r1", "wave_dispatch:repair", "rework_r2")
        candidate = self.assert_edge(graph, "local_gate:repair:feature:r1", "join_gate:repair:pub1", "candidate")
        self.assertTrue(candidate["artifact_id"])
        review_input = self.assert_edge(graph, f"review_preflight:{instance}:r2", f"review_infer:{instance}:r2",
                                        "review_input")
        self.assertEqual(review_input["artifact_id"], fixed["landed_oid"])
        self.assertIn("UNRESOLVED_BLOCK", [a["code"] for a in graph["alerts"]["closed"]])
        self.verify_trace(repo, snapshot, instances=1, reviews=2, runs=2, slice_rounds=3, started_attempts=5)

    def test_first_review_covers_three_waves_after_another_submission(self):
        repo = self.tmp / "repo"
        self.init_repo(repo)
        common = (str(repo), "--branch", "feat/chain")
        self._local_bbx(self.runtime, "branch", *common, "--goal", "Publish consecutive changes",
                        "--gate", "true", "--max-attempts", "4")

        def submit(sid):
            run_id = "wave-" + sid
            spec = {"slice_id": sid, "intent": f"Add {sid}", "scope": {"allowed": [sid + ".txt"]},
                    "verify_cmd": f"test -s {sid}.txt"}
            with patch("assembly.bbx_cli.launch_jobs"):
                submitted = self._local_bbx(self.runtime, "submit", *common, "--request-id", run_id,
                                            "--run-id", run_id, "--max-attempts", "4", "--slices", json.dumps([spec]))
            ticket, = submitted["tickets"]
            return ticket

        tips = {}
        with patch.object(self.runtime.runner, "run_turn", side_effect=self.pair_worker):
            for sid in ("a", "b", "c"):
                ticket = submit(sid)
                self._run_ticket(repo, ticket)
                tip = self.wait_pair_ticket(common, ticket)["landed_oid"]
                if tips:
                    previous = tips[next(reversed(tips))]
                    subprocess.run(["git", "-C", str(repo), "merge-base", "--is-ancestor", previous, tip], check=True)
                self.assertNotIn(tip, tips.values())
                tips[sid] = tip
        # Advance main and make a direct thin-wiring/sync commit D on child_wt before the first review
        (repo / "main_advance.txt").write_text("main-advance\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "main_advance.txt"], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-m", "chore:advance main"], check=True)
        snap = self._local_bbx(self.runtime, "status", str(repo))
        branch_info = next(b for b in snap["branches"] if b["branch"] == "feat/chain")
        instance_file = repo / ".git" / "bbx" / "instances"
        inst_doc = json.loads(next(instance_file.glob("*.json")).read_text(encoding="utf-8"))
        child_wt = Path(inst_doc["gate_evidence"]["child_wt"])
        (child_wt / "thin_wire.txt").write_text("direct-commit-D\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(child_wt), "add", "thin_wire.txt"], check=True)
        subprocess.run(["git", "-C", str(child_wt), "commit", "-m", "chore:direct thin wiring D"], check=True)
        direct_tip = subprocess.check_output(["git", "-C", str(child_wt), "rev-parse", "HEAD"], text=True).strip()
        self.assertNotIn(direct_tip, tips.values())
        self.assertEqual(branch_info["branch"], "feat/chain")
        with patch("tempfile.tempdir", str(self.tmp)), patch.object(self.runtime.runner, "run_turn", return_value=ISSUES):
            review = self._local_bbx(self.runtime, "review", *common)
        self.assertEqual((review["reviewed_sha"], review["verdict"]), (direct_tip, "ISSUES_FOUND"))

        def coverage(snapshot):
            graph, = (g for g in snapshot["traces"] if g["reviews"])
            archived, = graph["reviews"]
            self.assertEqual(archived["reviewed_sha"], direct_tip)
            target = f"review_preflight:{archived['instance_id']}:r1"
            edges = [(e["from"], e["to"], e["artifact_id"]) for e in graph["edges"] if e["kind"] == "reduce_join"]
            self.assertCountEqual(edges, [(f"join_gate:wave-{sid}:pub1", target, oid) for sid, oid in tips.items()])
            return edges

        before, _ = self.trace(repo)
        original = coverage(before)
        self.verify_trace(repo, before, instances=1, reviews=1, runs=3, slice_rounds=3, started_attempts=3)
        fourth = submit("d")
        registered, registered_warm = self.trace(repo), self.trace(repo)
        self.assertCountEqual(coverage(registered[0]), original)
        self.assertCountEqual(coverage(registered_warm[0]), original)
        self.verify_trace(repo, registered[0], instances=1, reviews=1, runs=4, slice_rounds=3, started_attempts=3)
        with patch.object(self.runtime.runner, "run_turn", side_effect=self.pair_worker):
            self._run_ticket(repo, fourth)
        self.assertNotIn(self.wait_pair_ticket(common, fourth)["landed_oid"], tips.values())
        published, published_warm = self.trace(repo), self.trace(repo)
        self.assertCountEqual(coverage(published[0]), original)
        self.assertCountEqual(coverage(published_warm[0]), original)
        self.verify_trace(repo, published[0], instances=1, reviews=1, runs=4, slice_rounds=4, started_attempts=4)
