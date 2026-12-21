"""Exercise the standalone Node reader against Python runtime facts."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import socket
import subprocess
import time
from unittest.mock import patch

from assembly.container import record_codex_turn_event
from boxes.codex_runner.daemon import Pool
from boxes.codex_runner.home import write_private
from boxes.codex_runner.transport import new_socket_path, remove_socket
from boxes.codex_runner.wire import STATE, decode, encode
from contracts.ports.runner_contract import TurnResult
from tests.assembly._assembly_test_base import REPO_ROOT, RuntimeTestBase
from tests.assembly.test_assembly_branch_review import review_for_merge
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

    def test_runtime_facts_and_lazy_detail(self):
        repo = self.tmp / "repo"
        self.init_repo(repo)
        branch = "feat/plan"
        common = (str(repo), "--branch", branch)
        self._local_bbx(self.runtime, "branch", *common, "--goal", "Plan", "--gate", "true")

        def worker(request, *, request_id):
            (Path(request.cwd) / "ready.txt").write_text("ready")
            return complete(request, "ready.txt", session_id="worker-session", summary="private-summary",
                            assumptions=("private-assumption",))

        spec = {"slice_id": "ready", "intent": "Add ready", "scope": {"allowed": ["ready.txt"]},
                "verify_cmd": "test -s ready.txt"}
        with patch.object(self.runtime.runner, "run_turn", side_effect=worker):
            batch = self._submit_wait(*common, "--request-id", "batch", "--run-id", "batch",
                                      "--slices", json.dumps([spec]))
        tip = batch["landed_oid"]
        review_for_merge(self, repo, branch, tip)
        self._local_bbx(self.runtime, "merge-main", str(repo), branch, tip, "--cleanup")
        active = (str(repo), "--branch", "feat/active")
        self._local_bbx(self.runtime, "branch", *active, "--goal", "Active", "--gate", "true")
        receipt = self._local_bbx(self.runtime, "delegate", *active, "--action", "open", "--deputy-id", "one",
                                  "--goal", "private-goal", "--gate", "true", "--allow", "private-scope/**")
        metrics = {"policy_id": "guard:rpc_roles.exec.readonly", "subagent_spawns": 2,
                   "approval_red": 1, "denial_rules": ["guard:rpc.escalation_denied"]}
        turn = TurnResult(True, 0, session_id="read-session", metrics=metrics, detail="private-diag")
        event_id = record_codex_turn_event(self.runtime.ledger, repo, turn, time.monotonic(), branch=branch)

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
        run, = status["runs"]
        self.assertEqual(run["instance_ref"], merged["instance_ref"])
        self.assertEqual(run["run_id"], "batch")
        summary, = run["slices"]
        self.assertEqual(summary["session_id"], "worker-session")
        self.assertTrue(summary["started_at"] and summary["ended_at"])
        self.assertEqual(summary["exit_code"], 0)
        self.assertEqual(detail, dict(run_id="batch", slice_id="ready", intent=spec["intent"],
                                      summary="private-summary", assumptions=["private-assumption"]))
        read, = status["read_turns"]
        for key, value in dict(metrics, branch=branch, session_id=turn.session_id, event_id=event_id,
                               workspace=str(repo), exit_code=0).items():
            self.assertEqual(read[key], value, key)

    def test_pool_status_frame(self):
        pool = Pool(self.cfg_dir, {}, {}, pid=os.getpid())
        live = {"role": "worker", "sandbox": "worktree", "is_write": True, "repo_name": "repo",
                "branch": "feat/plan", "slice_id": "ready", "lease_id": "lease", "generation": 1}
        frame = pool.status()
        frame.update(active_turns=1, active_write_turns=1, queued_write_turns=2, queued_read_turns=3,
                     live_turns=[dict(live, token=pool.token)])
        # Use the runner's short socket directory when the fixture root exceeds sun_path.
        path = new_socket_path(self.tmp)
        self.addCleanup(remove_socket, self.tmp, path)
        self.assertLessEqual(len(os.fsencode(path)), 103)
        config = path.parent
        write_private(config / STATE, encode({"socket_path": str(path), "token": pool.token}))
        self.addCleanup((config / STATE).unlink, missing_ok=True)
        path.touch(mode=0o600)
        self.addCleanup(path.unlink, missing_ok=True)

        def respond(server):
            server.settimeout(5)
            with server.makefile("rb") as stream:
                request = decode(stream.readline())
                self.assertEqual(request, {"action": "status", "token": pool.token})
                server.sendall(encode(frame))

        # Substitute only the named socket endpoint with a connected Unix socket pair.
        server, client = socket.socketpair()
        with server, client, ThreadPoolExecutor(max_workers=1) as executor:
            response = executor.submit(respond, server)
            result = self.node("""
                import fs from 'node:fs/promises';
                import net from 'node:net';
                import assert from 'node:assert/strict';
                import { syncBuiltinESMExports } from 'node:module';
                const [, config, fd] = process.argv;
                process.env.BBX_CONFIG_DIR = config;
                const endpoint = config + '/pool.sock';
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
                console.log(JSON.stringify(await readPool()));
            """, str(config), str(client.fileno()), pass_fds=(client.fileno(),))
            response.result()
        self.assertEqual(result["live_turns"], [live])
        self.assertNotIn(pool.token, json.dumps(result))
        for key in ("max_active_turns", "max_active_write_turns", "active_write_turns",
                    "active_read_turns", "queued_write_turns", "queued_read_turns"):
            self.assertEqual(result[key], frame[key], key)
