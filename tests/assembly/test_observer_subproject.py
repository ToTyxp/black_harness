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
        return row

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

    def ledger_events(self):
        for path in self.log_dir.rglob("*.jsonl"):
            for line in path.read_text(encoding="utf-8").splitlines():
                yield json.loads(line)

    def ledger_turns(self, session):
        rows = []
        for event in self.ledger_events():
            if event.get("action") not in ("turn_complete", "turn_failed"):
                continue
            metrics = event["metrics"]
            if metrics.get("session_id") != session:
                continue
            self.assertIsNone(event.get("turn_id"))
            self.assertIsNone(metrics.get("turn_id"))
            self.assertNotIn("turn_started", metrics)
            rows.append(event)
        self.assertTrue(rows, session)
        return sorted(rows, key=lambda row: row["ts"])

    def rollout(self, config, session, cwd, turns, *, parent=None, spawn=None, usage=None):
        def stamp(value):
            return value.isoformat(timespec="milliseconds").replace("+00:00", "Z")

        first = turns[0][2]
        folder = config / "codex-home/sessions" / first.strftime("%Y/%m/%d")
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"rollout-{first:%Y-%m-%dT%H-%M-%S}-{session}.jsonl"
        meta = {"id": session, "cwd": str(cwd), "cli_version": "0.179.0"}
        if parent:
            meta["source"] = {"subagent": {"thread_spawn": {
                "parent_thread_id": parent[0], "depth": 1, "agent_nickname": "Scout", "agent_role": "explorer",
            }}}
        rows = [{"type": "session_meta", "timestamp": stamp(first), "payload": meta}]
        for turn_id, message, start, end in turns:
            started = {"type": "task_started", "turn_id": turn_id}
            if parent:
                started["root_turn_id"] = parent[1]
            rows.append({"type": "event_msg", "timestamp": stamp(start), "payload": started})
            if spawn:
                item = {"type": "collabAgentToolCall", "id": "call-scout", "tool": "spawnAgent",
                        "status": "completed", "senderThreadId": session, "receiverThreadIds": [spawn]}
                rows.append({"type": "event_msg", "timestamp": stamp(start), "payload": {
                    "type": "item_completed", "turn_id": turn_id, "item": item,
                }})
            if usage is not None:
                rows.append({"type": "event_msg", "timestamp": stamp(end), "payload": {
                    "type": "token_usage_record", "turn_id": turn_id, **usage,
                }})
            rows.append({"type": "event_msg", "timestamp": stamp(end), "payload": {
                "type": "task_complete", "turn_id": turn_id, "last_agent_message": message,
            }})
        path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        self.addCleanup(path.unlink, missing_ok=True)

    def rollout_turn(self, event, turn_id, message):
        end = datetime.fromisoformat(event["ts"].replace("Z", "+00:00"))
        start = end - timedelta(milliseconds=event["metrics"]["duration_ms"])
        return turn_id, message, start, end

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

    def submit_pair(self, repo, verify_cmd, *, max_attempts=None):
        self.init_repo(repo)
        common = (str(repo), "--branch", "feat/pair")
        budget = () if max_attempts is None else ("--max-attempts", str(max_attempts))
        opened = self._local_bbx(self.runtime, "branch", *common, "--goal", "Publish pair", "--gate", "true", *budget)
        specs = [{"slice_id": sid, "intent": f"Add {sid}", "scope": {"allowed": [sid + ".txt"]},
                  "verify_cmd": verify_cmd} for sid in ("a", "b")]
        with patch("assembly.bbx_cli.launch_jobs"):
            submitted = self._local_bbx(self.runtime, "submit", *common, "--request-id", "pair", "--run-id", "pair",
                                        *budget, "--slices", json.dumps(specs))
        first, second = submitted["tickets"]
        return common, first, second, Path(opened["child_wt"])

    def pair_worker(self, request, *, request_id, barrier=None):
        sid = json.loads(request.prompt)["slice_id"]
        request.confirm_start(request.budget.attempt_id)
        if sid == "b" and barrier:
            entered, release = barrier
            entered.set()
            self.assertTrue(release.wait(15), "first publication did not finish")
        path = sid + ".txt"
        return complete(request, path, contents={path: sid + "\n"}, session_id="worker-" + sid)

    def wait_pair_ticket(self, common, ticket, *, failed=False):
        receipt = self._local_bbx(self.runtime, "wait", *common, "--timeout-sec", "0",
                                  "--lease-ids", ticket["lease_id"], expected_code=int(failed))
        self.assertEqual(receipt["lease_id"], ticket["lease_id"])
        self.assertEqual(receipt["state"], "ESCALATED" if failed else "ABSORBED")
        return receipt

    def assert_pair_bill(self, repo, expected, *, replay_conflict=None):
        snapshot, details = self.trace(repo, "slice:pair/a/1", "slice:pair/b/1")
        graph, = (g for g in snapshot["traces"] if any(n.get("run_id") == "pair" for n in g["nodes"]))
        joins = [n for n in graph["nodes"] if n["kind"] == "join_gate"]
        self.assertEqual([n["id"] for n in joins], [f"join_gate:pair:pub{i + 1}" for i in range(len(expected))])
        self.assertEqual([n["status"] for n in joins], expected)
        raw = json.loads((repo / ".git/bbx/runs/pair.json").read_text(encoding="utf-8"))
        checks = []
        for detail in details:
            self.assertIs(detail["local_verify"]["ok"], True)
            local = raw["slices"][detail["slice_id"]]["rounds"][0]["local_verify"]
            for field in ("setup_ms", "exec_ms", "postcheck_ms"):
                self.assertEqual(detail["local_verify"][field], local[field])
            checks.append(local)
        for node, detail in zip(joins, details):
            sid = detail["slice_id"]
            row = raw["slices"][sid]["rounds"][0]
            edge = self.assert_edge(graph, f"local_gate:pair:{sid}:r1", node["id"], "candidate")
            self.assertEqual(edge["artifact_id"], row["pinned_oid"])
            metrics = node["det_metrics"]
            if sid == replay_conflict:
                lease = raw["slices"][sid]["lease"]
                self.assertEqual((lease["lease_id"], lease["generation"]), (row["lease_id"], row["generation"]))
                self.assertEqual((lease["state"], lease["detail"]), ("ESCALATED", "BATCH_CONFLICT"))
                self.assertEqual(lease["candidate_oid"], row["pinned_oid"])
                self.assertIs(row["ok"], True)
                self.assertIsNone(row.get("join_verify"))
                self.assertIsNone(row.get("failure_attribution"))
                self.assertIsNone(detail["join_verify"])
                self.assertEqual((node["slice_id"], node["status"]), (sid, "failed"))
                self.assertEqual(metrics["failure_class"], lease["detail"])
                self.assertIs(metrics.get("verify_ok"), False)
                for field in ("duration_ms", "setup_ms", "exec_ms", "postcheck_ms", "exit_code", "verify_exit_code"):
                    self.assertIsNone(metrics.get(field), field)
                continue
            verify = detail["join_verify"]
            self.assertIs(verify["ok"], node["status"] == "absorbed")
            checks.append(row["join_verify"])
            self.assertIs(metrics["verify_ok"], verify["ok"])
            for field in ("setup_ms", "exec_ms", "postcheck_ms"):
                self.assertEqual(metrics[field], row["join_verify"][field])
                self.assertEqual(metrics[field], verify[field])
            if node["status"] == "failed":
                attribution = row["failure_attribution"]
                self.assertEqual(node["slice_id"], sid)
                self.assertEqual(metrics["failure_class"], attribution["failure_class"])
                self.assertTrue(attribution["contributing_slices"])
                self.assertEqual(metrics["contributing_slices"], attribution["contributing_slices"])
                self.assertEqual(edge["failure_attribution"], attribution["contributing_slices"])
        for field in ("setup_ms", "exec_ms", "postcheck_ms"):
            self.assertEqual(graph["bill"]["det"][field], sum(v[field] for v in checks))
        self.assertEqual([a["node_id"] for a in graph["alerts"]["active"] if a["code"] == "HARD_EXEC_FAIL"],
                         [n["id"] for n in joins if n["status"] == "failed"])
        self.verify_trace(repo, snapshot, instances=1, runs=1, slice_rounds=2, started_attempts=2)
        return raw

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

    def check_group_failure(self, failed):
        repo = self.tmp / "repo"
        marker = self.tmp / "join-only"
        command = f"test ! -f '{marker}' || test ! -f {failed}.txt"
        common, first, second, _ = self.submit_pair(repo, command)
        with patch.object(self.runtime.runner, "run_turn", side_effect=self.pair_worker):
            for ticket in (first, second):
                self._run_ticket(repo, ticket)
        # The selected ticket controls the receipt. OCC absorbs all ready siblings together.
        marker.touch()
        self.wait_pair_ticket(common, first, failed=failed == "a")
        expected = ["failed"] if failed == "a" else ["absorbed", "failed"]
        raw = self.assert_pair_bill(repo, expected)
        landing = raw.get("landed") or raw.get("partial_landed")
        if failed == "a":
            self.assertIsNone(landing)
        else:
            self.assertEqual(set(landing["slice_heads"]), {"a"})
            self.assertNotIn("first_failure", landing)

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
        change(Path(opened["child_wt"]), "feature.txt")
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
            console.log(JSON.stringify(inputs));
        """
        self.assertEqual(self.node(script), [2])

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
