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


class _ObserverSubprojectBase(RuntimeTestBase):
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
