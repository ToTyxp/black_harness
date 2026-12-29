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
from contracts.ports.runner_contract import StopConfirmation, TurnResult
from tests.assembly._assembly_test_base import REPO_ROOT, RuntimeTestBase, review_for_merge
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

    def rollout(self, config, session):
        folder = config / "codex-home/sessions/2026/12/21"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"rollout-2026-12-21T12-00-00-{session}.jsonl"
        path.write_text(json.dumps({"type": "event_msg", "payload": {
            "type": "agent_message", "message": session,
        }}) + "\n")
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
        self.assertEqual(detail, dict(run_id="batch", slice_id="ready", intent=spec["intent"],
                                      summary="private-summary", assumptions=["private-assumption"]))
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
            turn = TurnResult(not code, code, session_id=mode, metrics=metrics, detail="private-diag")
            with patch.object(self.runtime.runner, "run_turn", return_value=turn):
                receipt = self._local_bbx(self.runtime, "exec", child, "--prompt-text", "Inspect",
                                          "--sandbox", mode, expected_code=code)
            expected.append(dict(metrics, branch=None, session_id=mode, event_id=receipt["preflight_event_id"],
                                 workspace=child, exit_code=code))
            self.rollout(self.cfg_dir, mode)
            detail = self.node("""
                import { readDetail } from './bbx-observer/reader.mjs';
                console.log(JSON.stringify(await readDetail(process.argv[1], 'codex:' + process.argv[2])));
            """, str(repo), mode)
            self.assertEqual(detail["steps"][0]["summary"], mode)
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
        proof = StopConfirmation(True, pool_instance_id="pool", thread_id="thread", turn_id="turn")
        with patch.object(self.runtime.runner, "recorded_stop", return_value=proof):
            self._local_bbx(self.runtime, "abort", *common, "--lease-id", ticket["lease_id"])
        status, workers, _ = self.snapshot(repo)
        self.assertEqual(status["leases"], [])
        self.assertTrue(workers[0][-1])

    def test_pool_status_frame(self):
        # Keep the socket fixture short even when the test home exceeds sun_path.
        root = Path(self.enterContext(TemporaryDirectory(dir=self.tmp.parent, prefix="")))
        path = new_socket_path(root)
        self.addCleanup(remove_socket, root, path)
        self.assertLessEqual(len(os.fsencode(path)), 103)
        config = path.parent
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
                const [, config, fd] = process.argv;
                process.env.BBX_CONFIG_DIR = config;
                const endpoint = config + '/pool.sock';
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
            result = self.node(script, str(config), str(client.fileno()), pass_fds=(client.fileno(),))
            response.result()
        self.assertEqual(result["live_turns"], [live])
        self.assertNotIn(pool.token, json.dumps(result))
        self.assertNotIn(pool.observer_token, json.dumps(result))
        for key in ("max_active_turns", "max_active_worker_turns", "active_worker_turns",
                    "active_read_turns", "queued_worker_turns", "queued_read_turns"):
            self.assertEqual(result[key], frame[key], key)
        pool._set_observer(None)
        self.assertTrue((config / STATE).is_file())
        self.assertEqual(self.node(script, str(config)), {"running": False, "live_turns": []})
