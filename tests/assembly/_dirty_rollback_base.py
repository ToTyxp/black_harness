"""Shared release staging and runtime fixtures for dirty rollback tests."""

import json
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch

from assembly._defaults import STABLE_RELEASES
from assembly.build_release import build_release_snapshot
from boxes.codex_runner._stops import record_stop, record_unstarted
from boxes.codex_runner.home import write_private
from contracts.ports.runner_contract import AttemptIdentity, PoolBinding, TurnResult
from contracts.primitives.runtime_env import resolve_pool_socket_path
from tests.assembly._assembly_test_base import (
    REPO_ROOT, SHARED_RELEASE_DIR_ENV, SHARED_STABLE_RELEASES_DIR_ENV,
    RuntimeTestBase, copy_release_tree, review_for_merge,
)
from tests.contracts._occ_test_base import complete


class _DirtyRollbackBase(RuntimeTestBase):
    def setUp(self):
        # The case sandbox clears BBX_* variables inherited from the suite.
        self._shared_current = os.environ.get(SHARED_RELEASE_DIR_ENV)
        self._shared_stable = os.environ.get(SHARED_STABLE_RELEASES_DIR_ENV)
        super().setUp()

    def paths(self, home):
        self.releases = home / ".gemini-codex-runs/releases"
        self.plugins = home / ".gemini/config/plugins"
        self.runtime_dir = self.plugins / "bbx-runtime"
        for directory in (self.releases, self.plugins):
            directory.mkdir(parents=True)

    def stage_current_release(self, current: str = "a" * 40) -> Path:
        if self._shared_current and (source := Path(self._shared_current)).is_dir():
            return copy_release_tree(source, self.releases / current)
        return build_release_snapshot(REPO_ROOT, self.releases, current)

    def publish_current(self):
        if not (REPO_ROOT / ".git").exists():
            self.skipTest("Source export has no Git history")
        self.paths(self.home)
        current = self.stage_current_release().name
        self.publish("--target-sha", current)
        return current

    def publish(self, option, sha, *, reject=False, pending=False, cold_export=False):
        if (option == "--rollback" and not reject and not cold_export and sha in STABLE_RELEASES
                and not os.path.lexists(self.releases / sha) and self._shared_stable):
            source = Path(self._shared_stable) / sha
            if source.is_dir():
                copy_release_tree(source, self.releases / sha)
        proc = subprocess.run(
            ["bash", str(REPO_ROOT / "scripts/publish-release.sh"), "--releases-dir", str(self.releases),
             "--plugins-dir", str(self.plugins), option, sha],
            cwd=self.tmp, capture_output=True, text=True, timeout=90,
        )
        self.assertEqual(proc.returncode, int(reject or pending), proc.stderr)
        if pending:
            self.assertIn("CONTEXT_LEASE_PENDING", proc.stderr)
        elif reject:
            self.assertIn(f"{sha} is not in STABLE_RELEASES", proc.stderr)
        else:
            self.assertEqual((self.releases / "current").resolve(), self.releases / sha)
            self.assertEqual(self.runtime_dir.resolve(), self.releases / sha / "bbx-runtime")
            config = json.loads((self.runtime_dir / "mcp_config.json").read_bytes())
            expected = subprocess.check_output(
                [sys.executable, "-B", "-c", "from contracts.cli.cli_contract import MCP_HOST_TIMEOUT_SEC; "
                 "print(MCP_HOST_TIMEOUT_SEC)"], cwd=self.runtime_dir, timeout=15,
            )
            self.assertEqual(config["mcpServers"]["bbx"]["timeoutSeconds"], int(expected))

    def cli(self, command, *args, error=False):
        proc = subprocess.run(
            [sys.executable, "-B", str(self.runtime_dir / "bin/bbx"), command, str(self.repo), *args],
            cwd=self.runtime_dir, text=True, capture_output=True, timeout=60,
        )
        self.assertEqual(proc.returncode != 0, error, proc.stdout + proc.stderr)
        return json.loads(proc.stdout.strip().splitlines()[-1])

    def local(self, *args):
        return self._local_bbx(self.runtime, *args)

    def submit_and_wait(self, branch, name, verify, *, scope=None):
        def worker(request, *, request_id=None):
            return complete(request, name, contents={name: "delivered\n"})

        with patch.object(self.runtime.runner, "run_turn", side_effect=worker):
            return self._submit_wait(str(self.repo), "--branch", branch, "--request-id", name, "--allow", scope or name,
                                     "--intent", f"Deliver {name}", "--verify-cmd", verify,
                                     expected_code=int(verify == "false"))

    def interrupted(self, request, *, request_id=None):
        attempt = request.budget.attempt_id
        binding = PoolBinding("pool", "thread", "turn", request.lease_id, request.generation)
        request.on_pool_binding(binding)
        request.confirm_start(attempt)
        record_stop(self.cfg, request_id, attempt, binding)
        return TurnResult(False, 75, reason="pool_unavailable", started_attempt_ids=(attempt,),
                          stop_unconfirmed=True)

    def seed(self):
        branch = "feat/done"
        repo = str(self.repo)
        self.local("branch", repo, "--branch", branch, "--goal", "Deliver done", "--gate", "true")
        sha = self.submit_and_wait(branch, "done", "true")["landed_oid"]
        review_for_merge(self, self.repo, branch, sha)
        merged = self.local("merge-main", repo, branch, sha)
        state = self.repo / ".git/bbx"
        tombstone, = (state / "merges").glob("*.json")
        self.tombstones = {p: p.read_bytes() for p in (tombstone, tombstone.with_suffix(".history"))}
        self.merge_args = dict(repo=str(self.repo), branch=branch, verified_sha=sha)
        self.merge_id = merged["preflight_event_id"]

        self.branch = "feat/open"
        self.local("branch", repo, "--branch", self.branch, "--goal", "Recover work", "--gate", "true")
        failed = self.submit_and_wait(self.branch, "failed", "false")
        self.assertEqual(failed["state"], "ESCALATED")
        self.failed_run = failed["run_id"]
        self.runtime.occ.batch_init(
            self.repo, branch=self.branch, run_id="virtual",
            slices=[dict(slice_id="s1", scope={"allowed": ["unused"]}, intent="Unused", verify_cmd="true")],
        )
        self.args = ("--branch", self.branch, "--request-id", "lost", "--allow", "lost",
                     "--verify-cmd", "true", "--intent", "Deliver lost")
        with patch("assembly.bbx_cli.launch_jobs") as launch:
            result = self.local("submit", repo, *self.args)
        receipt = launch.call_args.args[-1]
        self.runtime.occ.handoff_camp(self.repo, receipt, job_pid=os.getpid())
        with patch.object(self.runtime.runner, "run_turn", side_effect=self.interrupted):
            self.runtime.occ.run_camp(self.repo, receipt)
        self.ticket, = result["tickets"]
        run = json.loads((state / "runs" / (result["run_id"] + ".json")).read_bytes())
        self.assertGreater(run["camp_pid"], 0)
        self.assertTrue(run["camp_started"])
        item = run["slices"]["s1"]
        self.assertIs(item["host_released"], True)
        lease = item["lease"]
        self.assertEqual(lease["state"], "UNKNOWN")
        keys = ("request_id", "attempt_id", "lease_id", "generation", "pool_instance_id", "thread_id", "turn_id")
        proof = {key: lease[key] for key in keys}
        self.assertTrue(all(proof.values()))
        stops = self.cfg / "turn-stops"
        self.assertIn(proof, [json.loads(p.read_bytes()) for p in stops.glob("*.json")])
        identity = AttemptIdentity("queued", "unused", "withdrawn", 1)
        record_unstarted(self.cfg, identity, lease["pool_instance_id"])
        self.proofs = {p: p.read_bytes() for p in stops.glob("*.json")}
        refund = self.runtime.runner.recorded_stop(identity.request_id, identity.attempt_id, identity.lease_id,
                                                   identity.generation, lease["pool_instance_id"], None, None)
        self.assertTrue(refund.proves_unstarted(identity))
        observer = dict(socket_path=str(resolve_pool_socket_path(self.cfg)), token="test")
        write_private(self.cfg / "pool-observer.json", json.dumps(observer).encode())
        self.assertEqual((self.cfg / "pool-observer.json").stat().st_mode & 0o777, 0o600)
