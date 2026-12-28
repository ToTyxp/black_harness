"""Exercise installed entry points across both directions of a dirty rollback."""

from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from unittest.mock import patch
from uuid import uuid4

from assembly._defaults import STABLE_RELEASES
from assembly.build_release import build_release_snapshot
from assembly.container import build_runtime
from assembly.runtime_hook import handle_pre_tool_use
from boxes.codex_runner._stops import record_stop, record_unstarted
from boxes.codex_runner.home import write_private
from boxes.worktree_occ import _candidate_tree, _git, _landing, _legacy_jj_gc, _verify
from contracts.policies.model_policy import get_worker_context_policy
from contracts.primitives.batch_edits import ContextRead
from contracts.ports.worktree_contract import STATUS_RUNS_LIMIT, SliceScope, SliceSpec
from contracts.ports.runner_contract import AttemptIdentity, PoolBinding, StopConfirmation, TurnResult
from contracts.primitives.atomic_io import file_lock
from contracts.primitives.runtime_env import lead_binding_key, resolve_pool_socket_path
from tests._support.lease import crash_before_connect
from tests._support.sandbox import reap_sandbox, sandbox_env
from tests.assembly._assembly_test_base import REPO_ROOT, RuntimeTestBase, review_for_merge
from tests.assembly.fixtures import change, git, ledger_rows
from tests.contracts._occ_test_base import OccTestBase, complete
from vocab import BbxError, WORKTREE_ROOT_PREFIX


SYNTHETIC_PREFIXES = ("merge_cli_", "merge_sess_", "sess_ptr_", "plan_sess_", "post_error_")


class _DirtyRollbackBase(RuntimeTestBase):
    def paths(self, home):
        self.releases = home / ".gemini-codex-runs/releases"
        self.plugins = home / ".gemini/config/plugins"
        self.runtime_dir = self.plugins / "bbx-runtime"
        for directory in (self.releases, self.plugins):
            directory.mkdir(parents=True)

    def publish(self, option, sha, *, reject=False, pending=False):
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


class DirtyRollbackWorkspaceTests(_DirtyRollbackBase):
    def test_refuse_unlisted_before_git_export(self):
        self.paths(self.home)
        old = self.releases / "existing"
        old.mkdir()
        current = self.releases / "current"
        current.symlink_to(old.name)
        unlisted = "a" * 40
        self.assertNotIn(unlisted, STABLE_RELEASES)
        self.publish("--rollback", unlisted, reject=True)
        self.assertEqual(current.readlink(), Path(old.name))
        self.assertFalse((self.releases / unlisted).exists())

    def test_linked_lead_round_trip(self):
        self._linked_lead_round_trip(case_alias=False)

    def test_linked_lead_case_alias_round_trip(self):
        self._linked_lead_round_trip(case_alias=True)

    def _linked_lead_round_trip(self, *, case_alias):
        if not (REPO_ROOT / ".git").exists():
            self.skipTest("Source export has no Git history")
        self.paths(self.home)
        agy = self.tmp / "agy"
        agy.write_text("""#!/usr/bin/env python3
import json, os, sys
request = json.loads(sys.argv[-1])
session, recipient = os.environ["SESSION"], os.environ["RECIPIENT"]
print(json.dumps(dict(event="init", conversation_id=session, init=dict(agent="bbx-relay"))))
if "--conversation" in sys.argv:
    assert sys.argv[6] == session and request["recipient"] == recipient
    params = dict(Recipient=recipient, Message=request["message"])
    call = dict(tool_name="send_message", tool_info=dict(parameters=params))
else:
    assert request["bbx_relay"] == "start"
    lead = dict(type_name="bbx-squad-lead", initial_prompt=request["lock"], conversation_id=recipient)
    call = dict(tool_name="invoke_subagent", subagent_info=dict(subagents=[lead]))
print(json.dumps(dict(event="step_update", step_update=dict(state="DONE", conversation_id=session, **call))))
result = dict(status="SUCCESS", conversation_id=session, response=json.dumps(dict(error="paused")))
print(json.dumps(dict(event="result", result=result)))
""")
        agy.chmod(0o700)
        os.environ["PATH"] = str(self.tmp) + os.pathsep + os.environ["PATH"]
        for stable in STABLE_RELEASES:
            with self.subTest(stable=stable):
                self.publish("--rollback", stable)
                primary = self.tmp / stable
                self.init_repo(primary)
                for old_first in (True, False):
                    branch = "feat/old" if old_first else "feat/new"
                    snapshot = self.local("branch", str(primary), "--branch", branch, "--goal", "Lead",
                                          "--gate", "true", "--coordinator", "codex")
                    self.repo = Path(snapshot["child_wt"])
                    if case_alias:
                        alternate = self.repo.with_name(self.repo.name.swapcase())
                        if alternate == self.repo or not alternate.exists() or not alternate.samefile(self.repo):
                            self.skipTest("Linked worktree has no case alias")
                        self.repo = alternate
                    args = ("--branch", branch, "--tier", "flash")
                    os.environ["SESSION"], os.environ["RECIPIENT"] = str(uuid4()), str(uuid4())
                    resume = ("--conversation", os.environ["SESSION"], "--action", "sync")

                    def current(repo, *extra):
                        return self._local_bbx(self.runtime, "lead", str(repo), *args, *extra, expected_code=1)["code"]

                    if old_first:
                        self.assertEqual(self.cli("lead", *args, error=True)["code"], "LEAD_BLOCKED")
                        if case_alias:
                            self.assertEqual(current(self.repo), "LEAD_ALREADY_BOUND")
                        else:
                            self.assertEqual(current(primary), "LEAD_ALREADY_BOUND")
                        self.assertEqual(current(self.repo, *resume), "LEAD_BLOCKED")
                        if case_alias:
                            self.assertEqual(current(primary), "LEAD_ALREADY_BOUND")
                    else:
                        leads = self.cfg_dir / "leads"
                        before = set(leads.glob("*"))
                        self.assertEqual(current(self.repo), "LEAD_BLOCKED")
                        key = lead_binding_key(primary, snapshot["instance_id"])
                        self.assertEqual(set(leads.glob("*")) - before, {leads / key, leads / (key + ".lock")})
                        self.assertEqual(json.loads((leads / key).read_bytes())["primary_key"], key)
                    wrong = ("--conversation", str(uuid4()), "--action", "sync")
                    self.assertEqual(current(primary, *wrong), "RELAY_SESSION_MISMATCH")
                    self.assertEqual(self.cli("lead", *args, *wrong, error=True)["code"], "RELAY_SESSION_MISMATCH")
                    self.assertEqual(self.cli("lead", *args, error=True)["code"], "LEAD_ALREADY_BOUND")
                    self.assertEqual(self.cli("lead", *args, *resume, error=True)["code"], "LEAD_BLOCKED")
                    self.assertEqual(current(primary, *resume), "LEAD_BLOCKED")
                    self.repo = primary
                    self.assertEqual(self.cli("lead", *args, *resume, error=True)["code"], "LEAD_BLOCKED")

    def test_archived_state_preserves_tickets_and_literal_deputy_scope_through_gc(self):
        self.repo = self.tmp / "project"
        self.init_repo(self.repo)
        repo, branch = str(self.repo), "feat/archive"
        state = self.repo / ".git/bbx"
        state.mkdir()
        workspace = "Moved_repo-123456"
        identity = state / "workspace_id"
        identity.write_text(workspace + "\n")
        parent = self.local("branch", repo, "--branch", branch, "--goal", "Deliver UI", "--gate", "true")
        self.assertIn(WORKTREE_ROOT_PREFIX + workspace, Path(parent["child_wt"]).parts)
        args = ("--branch", branch, "--request-id", "Repeat", "--allow", "docs/**",
                "--verify-cmd", "true", "--intent", "Write docs")
        with patch("assembly.bbx_cli.launch_jobs"):
            submitted = self.local("submit", repo, *args)
        ticket, = submitted["tickets"]
        self.local("abort", repo, "--branch", branch, "--lease-id", ticket["lease_id"])
        scope = "app/[locale]/**"
        deputy = self.local("delegate", repo, "--action", "open", "--branch", branch, "--deputy-id", "ui",
                            "--allow", scope, "--goal", "Localize UI", "--gate", "true")

        run_id = submitted["run_id"]
        hot_run = state / "runs" / f"{run_id}.json"
        hot_lease = state / "delegations" / (deputy["delegation_id"] + ".json")
        run = state / "archive/runs" / hot_run.name
        lease = state / "archive/delegations" / hot_lease.name
        request = state / "requests" / (sha256(b"Repeat").hexdigest() + ".json")
        original = json.loads(hot_run.read_bytes())
        self.assertEqual(json.loads(request.read_bytes()), original["request"])
        child = Path(deputy["child_wt"])
        binding = self.runtime.occ.resolve_child_worktree(self.repo, deputy["child_branch"])
        self.assertTrue(binding.registered)
        self.assertEqual((binding.child_wt, binding.allowed_scope), (child, (scope,)))
        for segment, expected in (("[locale]", "allow"), ("l", "deny")):
            target = child / "app" / segment / "page.tsx"
            payload = dict(workspace=repo, cwd=repo, lastUserInput=deputy["lock_header"],
                           toolCall=dict(name="edit_file", args=dict(TargetFile=str(target))))
            verdict = handle_pre_tool_use(json.dumps(payload), self.runtime)
            self.assertEqual(verdict["decision"], expected, verdict)
            if expected == "deny":
                self.assertIn("deputy.outside_allow", verdict["reason"])

        lead = f'[SUBAGENT_LOCK role=squad_lead branch={branch} repo="{repo}"]'
        target = Path(parent["child_wt"]) / "app/[locale]/page.tsx"
        payload = dict(workspace=repo, cwd=repo, lastUserInput=lead,
                       toolCall=dict(name="edit_file", args=dict(TargetFile=str(target))))
        verdict = handle_pre_tool_use(json.dumps(payload), self.runtime)
        self.assertEqual(verdict["decision"], "deny", verdict)
        self.assertIn("host.branch_protect", verdict["reason"])

        page = "app/[locale]/page.tsx"
        tip = self.submit_and_wait(deputy["child_branch"], page, "true", scope=scope)["landed_oid"]
        self.assertEqual((child / page).read_text(), "delivered\n")
        sha = self.local("merge-branch", repo, deputy["child_branch"], tip)["parent_after"]
        review_for_merge(self, self.repo, branch, sha)
        self.local("merge-main", repo, branch, sha)
        os.utime(hot_run, ns=(1, 1))
        for number in range(STATUS_RUNS_LIMIT):
            rid = f"recent{number}"
            record = dict(original, run_id=rid, slices={}, planned_slices=[])
            del record["request"]
            (state / "runs" / f"{rid}.json").write_text(json.dumps(record))
        self.assertFalse(self.local("gc", repo)["warnings"])
        self.assertTrue(hot_run.exists() and hot_lease.exists())
        self.assertFalse(self.local("gc", repo, "--apply")["warnings"])
        self.assertFalse(hot_run.exists() or hot_lease.exists())
        self.assertEqual(json.loads(run.read_bytes()), original)
        self.assertEqual(json.loads(lease.read_bytes())["state"], "ABSORBED")
        name = state / "archive/run-names" / hot_run.name.casefold()
        self.assertEqual(json.loads(name.read_bytes()), {"run_id": run_id})
        archived = self.local("status", repo, run_id)["run"]
        self.assertEqual(archived["slices"][ticket["slice_id"]]["lease"]["state"], "ABORTED")
        if (REPO_ROOT / ".git").exists():
            self.paths(self.home)
            for stable in STABLE_RELEASES:
                self.publish("--rollback", stable)
                self.assertEqual(self.cli("status", run_id)["run"], archived)
                self.assertEqual(self.cli("submit", *args)["tickets"], [ticket])
                self.assertEqual(self.cli("submit", *args[:-1], "Changed", error=True)["code"], "REQUEST_CONFLICT")
                self.assertFalse(self.cli("gc")["children"])
        self.local("branch", repo, "--branch", branch, "--goal", "Next", "--gate", "true")
        replay = self.local("submit", repo, *args)
        self.assertTrue(replay["replayed"])
        self.assertEqual((replay["run_id"], replay["tickets"]), (run_id, [ticket]))
        conflict = self._local_bbx(self.runtime, "submit", repo, *args[:-1], "Changed", expected_code=1)
        self.assertEqual(conflict["code"], "REQUEST_CONFLICT")
        self.assertFalse(hot_run.exists())

    def test_workspace_move_repairs_child_and_copy_is_rejected(self):
        repo = self.tmp / "project"
        self.init_repo(repo)
        args = ("--branch", "feat/move", "--goal", "Move", "--gate", "true")
        child = Path(self.local("branch", str(repo), *args)["child_wt"])
        key = (repo / ".git/bbx/workspace_id").read_text().strip()
        binding = self.tmp / (WORKTREE_ROOT_PREFIX + key) / ".bbx-workspace.json"
        before = binding.read_bytes()
        copy = self.tmp / "copy"
        subprocess.run(["cp", "-R", repo, copy], check=True)
        with patch.object(self.runtime.relay, "dispatch") as dispatch:
            denied = self._local_bbx(self.runtime, "lead", str(copy), "--branch", "feat/move",
                                     "--tier", "flash", expected_code=1)
            self.assertEqual(denied["code"], "WORKSPACE_ROOT_CONFLICT")
            dispatch.assert_not_called()
        for checkout, decision in ((repo, "allow"), (copy, "deny")):
            lead = f'[SUBAGENT_LOCK role=squad_lead branch=feat/move repo="{checkout}"]'
            payload = dict(workspace=str(checkout), cwd=str(checkout), lastUserInput=lead,
                           toolCall=dict(name="edit_file", args=dict(TargetFile=str(child / "example.txt"))))
            verdict = handle_pre_tool_use(json.dumps(payload), self.runtime)
            self.assertEqual(verdict["decision"], decision, verdict)
        denied = self._local_bbx(self.runtime, "branch", str(copy), *args, expected_code=1)
        self.assertEqual(denied["code"], "WORKSPACE_ROOT_CONFLICT")
        self.assertEqual(binding.read_bytes(), before)
        moved = self.tmp / "renamed"
        os.rename(repo, moved)
        self.assertEqual(self.local("branch", str(moved), *args)["child_wt"], str(child))
        self.assertEqual(json.loads(binding.read_bytes())["common_git"], str(moved / ".git"))
        common = git(child, "rev-parse", "--path-format=absolute", "--git-common-dir").stdout.strip()
        self.assertEqual(Path(common), moved / ".git")
        self.assertEqual(git(moved, "config", "core.repositoryformatversion").stdout.strip(), "0")

    def test_request_index_failure_preserves_one_host_launch(self):
        repo = self.tmp / "project"
        self.init_repo(repo)
        self.local("branch", str(repo), "--branch", "feat/index", "--goal", "Ticket", "--gate", "true")
        args = ("submit", str(repo), "--branch", "feat/index", "--request-id", "once", "--allow", "file",
                "--verify-cmd", "true", "--intent", "Write")
        state = repo / ".git/bbx"
        index = state / "requests" / (sha256(b"once").hexdigest() + ".json")
        index.parent.mkdir()
        with patch("assembly.bbx_job_host.subprocess") as host:
            host.Popen.return_value.pid = os.getpid()
            index.parent.chmod(0o500)
            try:
                first = self.local(*args)
                replay = self.local(*args)
                self.assertFalse(index.exists())
                conflict = self._local_bbx(self.runtime, *args[:-1], "Changed", expected_code=1)
                self.assertEqual(conflict["code"], "REQUEST_CONFLICT")
            finally:
                index.parent.chmod(0o700)
            recovered = self.local(*args)
            host.Popen.assert_called_once()
            host.Popen.return_value.stdin.write.assert_called_once_with(b"GO\n")
        self.assertFalse(first["replayed"])
        self.assertIn("REQUEST_INDEX_WRITE_FAILED", first["lease_index_warning"])
        self.assertEqual(replay["lease_index_warning"], first["lease_index_warning"])
        self.assertIsNone(recovered["lease_index_warning"])
        for result in (replay, recovered):
            self.assertTrue(result["replayed"])
            self.assertEqual(result["tickets"], first["tickets"])
        run = json.loads((state / "runs" / (first["run_id"] + ".json")).read_bytes())
        self.assertEqual(json.loads(index.read_bytes()), run["request"])

    def test_gc_proves_legacy_worker_ownership_before_removing_graph(self):
        self.repo = self.tmp / "project"
        self.init_repo(self.repo)
        repo, branch = str(self.repo), "feat/legacy"
        snapshot = self.local("branch", repo, "--branch", branch, "--goal", "Deliver", "--gate", "true")
        sha = self.submit_and_wait(branch, "done", "true")["landed_oid"]
        review_for_merge(self, self.repo, branch, sha)
        self.local("merge-main", repo, branch, sha)
        state = self.repo / ".git/bbx"
        path, = (state / "runs").glob("*.json")
        run = json.loads(path.read_bytes())
        worker = Path(run["slices"]["s1"]["wt_real"])
        root = worker.parent.parent
        graph = root / ".branches" / snapshot["instance_id"] / "branch_jj"
        journal = state / "jj" / (snapshot["instance_id"] + ".json")
        # Reconstruct a linked Git checkout and supply the legacy metadata and read-only query results.
        graph.mkdir(parents=True)
        git(graph, "init", "--quiet", "--template=")
        git(graph, "fetch", str(self.repo), run["base_sha"])
        git(graph, "worktree", "add", "--detach", str(worker), run["base_sha"])
        (worker / "done").write_text("delivered\n")
        journal.parent.mkdir(exist_ok=True)
        journal.write_text(json.dumps({"expected_op_id": "current"}))
        name = _legacy_jj_gc.workspace_name(run, run["slices"]["s1"])
        metadata = {graph / ".jj/repo/store/git_target": "../../../.git", worker / ".jj/repo": str(graph / ".jj/repo")}
        read = _legacy_jj_gc._file

        def query(cwd, flag, *args):
            self.assertEqual((cwd, flag), (graph, "--ignore-working-copy"))
            return {("op", "log"): "current", ("workspace", "list"): f"default\n{name}",
                    ("workspace", "root"): str(worker)}[args[:2]]

        self.enterContext(patch.object(_legacy_jj_gc, "_jj", side_effect=query))
        self.enterContext(patch.object(_legacy_jj_gc, "_file",
                                       side_effect=lambda path: metadata[path] if path in metadata else read(path)))
        # Keep the registered graph and workers at their original absolute paths.
        (state / "workspace_id").write_text("0123456789abcdef")
        binding = root / ".bbx-workspace.json"
        owner = json.loads(binding.read_bytes())
        binding.write_text(json.dumps(dict(owner, common_ino=owner["common_ino"] + 1)))
        denied = self.local("gc", repo, "--apply")
        self.assertTrue(denied["warnings"])
        self.assertTrue(worker.exists() and graph.exists() and journal.exists())
        binding.unlink()
        proof = journal.read_bytes()
        journal.write_text(json.dumps(dict(json.loads(proof), expected_op_id="stale")))
        denied = self.local("gc", repo, "--apply")
        self.assertTrue(any("JJ_OP_CONFLICT" in row["detail"] for row in denied["warnings"]), denied)
        self.assertTrue(worker.exists() and graph.exists() and journal.exists())
        journal.write_bytes(proof)
        dirty = worker / "outside"
        dirty.write_text("unclaimed")
        blocked = self.local("gc", repo, "--apply")
        self.assertNotIn(str(worker), blocked["removed_clones"])
        self.assertTrue(dirty.exists() and graph.exists() and journal.exists())
        dirty.unlink()
        dry = self.local("gc", repo)
        self.assertIn(str(worker), [r["wt_real"] for r in dry["clones"] if r["reclaimable"]], dry)
        self.assertTrue(worker.exists())
        applied = self.local("gc", repo, "--apply")
        self.assertIn(str(worker), applied["removed_clones"])
        self.assertFalse(graph.exists() or journal.exists() or worker.parent.exists())

    def test_hot_paths_bound_json_decodes_with_cold_history(self):
        repo = self.tmp / "project"
        self.init_repo(repo)
        branch = "feat/live"
        self.local("branch", str(repo), "--branch", branch, "--goal", "Live", "--gate", "true")
        with patch("assembly.bbx_cli.launch_jobs"):
            submitted = self.local("submit", str(repo), "--branch", branch, "--request-id", "live",
                                   "--allow", "live", "--intent", "Live", "--verify-cmd", "true")
        ticket, = submitted["tickets"]
        state = repo / ".git/bbx"
        cold = state / "archive/runs"
        cold.mkdir(parents=True)
        run = json.loads((state / "runs" / (submitted["run_id"] + ".json")).read_bytes())
        del run["request"]
        for number in range(2000):
            rid = f"cold{number}"
            record = dict(run, run_id=rid, slices={}, planned_slices=[])
            (cold / f"{rid}.json").write_text(json.dumps(record))
        with patch.object(json, "loads", wraps=json.loads) as decode:
            binding = self.runtime.occ.resolve_child_worktree(repo, branch)
            self.assertEqual(binding.active_worker_scopes, (("live",),))
            lead = f'[SUBAGENT_LOCK role=squad_lead branch={branch} repo="{repo}"]'
            target = binding.child_wt / "live"
            payload = dict(workspace=str(repo), cwd=str(repo), lastUserInput=lead,
                           toolCall=dict(name="edit_file", args=dict(TargetFile=str(target))))
            verdict = handle_pre_tool_use(json.dumps(payload), self.runtime)
            self.assertEqual(verdict["decision"], "deny", verdict)
            pending = self.runtime.occ.wait_any(repo, branch=branch, lease_ids=[ticket["lease_id"]], timeout_sec=0)
            self.assertEqual(pending["pending"], [ticket["lease_id"]])
            self.assertLess(decode.call_count, STATUS_RUNS_LIMIT)
            decode.reset_mock()
            status = self.local("status", str(repo))
            self.assertEqual(status["total_runs"], 2001)
            self.assertEqual(len(status["runs"]), STATUS_RUNS_LIMIT)
            self.assertLess(decode.call_count, 2 * STATUS_RUNS_LIMIT)

    def test_rollback_allows_aborted_verification_and_superseded_inline_edits_across_move(self):
        if not (REPO_ROOT / ".git").exists():
            self.skipTest("Source export has no Git history")
        self.paths(self.home)
        current = "a" * 40
        stable, = STABLE_RELEASES
        build_release_snapshot(REPO_ROOT, self.releases, current)
        self.publish("--target-sha", current)
        parent = self.tmp / "project"
        parent.mkdir()
        self.repo = parent / "repo"
        self.init_repo(self.repo)
        branch = "feat/recovery"
        args = ("--branch", branch, "--goal", "Recover", "--gate", "true")
        child = Path(self.cli("branch", *args)["child_wt"])
        occ = self.runtime.occ
        spec = dict(slice_id="one", intent="Edit", scope=dict(allowed=["one"]), verify_cmd="true",
                    context_refs=["README.md"])
        occ.batch_init(self.repo, branch=branch, run_id="verify", slices=[spec])
        script = """
import os
import sys
from unittest.mock import patch
from boxes.worktree_occ import WorktreeOccEngine, _verify
from tests.contracts._occ_test_base import complete

with patch.object(_verify, "verify", side_effect=lambda *args: os._exit(17)):
    WorktreeOccEngine(lambda request: complete(request, "one")).run_slice(sys.argv[1], "verify", "one")
"""
        process = subprocess.run([sys.executable, "-B", "-c", script, self.repo], cwd=REPO_ROOT, timeout=30)
        self.assertEqual(process.returncode, 17)
        lease, = occ.open_leases(self.repo, branch)
        aborted = occ.abort_lease(self.repo, branch=branch, lease_id=lease.lease_id,
                                  confirm_stopped=lambda _: StopConfirmation(True, "stopped"))
        self.assertEqual(aborted["state"], "ABORTED")
        change(child, "README.md", "drift")
        self.publish("--rollback", stable)
        self.publish("--target-sha", current)
        self.cli("reverify", "verify", "one", "--auto-stage")
        self.assertEqual(self.cli("land-batch", "verify", error=True)["code"], "API_PIN_DRIFT")
        self.cli("recast", "verify", "one")
        self.assertFalse((child / "one").exists())

        def edits(text):
            return [dict(op="create", path="one", new=text)]

        occ.batch_init(self.repo, branch=branch, run_id="inline", slices=[dict(spec, edits=edits("A"))])
        first = occ.run_slice(self.repo, "inline", "one")
        self.assertTrue(first["ok"])
        self.assertEqual(first["dynamic_read_pins"], [])
        occ.update_spec(self.repo, "inline", "one", patch={"edits": edits("B")})
        self.publish("--rollback", stable)
        denied = self.cli("reverify", "inline", "one", "--auto-stage", error=True)
        self.assertEqual(denied["reason"], "GIT_FENCE_DENY")
        self.publish("--target-sha", current)
        self.assertEqual(self.cli("reverify", "inline", "one", "--auto-stage", error=True)["code"],
                         "CANDIDATE_REBUILD_REQUIRED")
        self.cli("run", "inline", "one", "--auto-stage")
        self.cli("land-batch", "inline")
        self.assertEqual((child / "one").read_text(), "B")

        occ.batch_init(self.repo, branch=branch, run_id="move", slices=[
            dict(spec, scope=dict(allowed=["other"]))])
        with patch.object(self.runtime.runner, "run_turn", side_effect=lambda request, **kw: complete(request, "other")):
            self.assertTrue(occ.run_slice(self.repo, "move", "one", auto_stage=True)["staged"])
        self.cli("branch", *args, "--reset")
        self.repo = parent.rename(self.tmp / "moved") / "repo"
        self.cli("branch", *args)
        self.publish("--rollback", stable)
        self.assertFalse(list((self.cfg_dir / "context-leases").glob("*.json")))

    def test_stable_audit_rejects_submitted_staged_and_rebasing_exports(self):
        if not (REPO_ROOT / ".git").exists():
            self.skipTest("Source export has no Git history")
        self.paths(self.home)
        current = "a" * 40
        stable, = STABLE_RELEASES
        build_release_snapshot(REPO_ROOT, self.releases, current)
        self.publish("--target-sha", current)
        self.repo = self.tmp / "project"
        self.init_repo(self.repo)
        branch = "feat/context"
        self.cli("branch", "--branch", branch, "--goal", "Recover", "--gate", "true")
        occ = self.runtime.occ
        spec = dict(slice_id="one", intent="Edit", scope=dict(allowed=["one"]), verify_cmd="true",
                    context_refs=["README.md"])

        def worker(request, *, request_id):
            return complete(request, "one")

        with patch.object(self.runtime.runner, "run_turn", worker):
            ticket, = occ.submit(self.repo, branch=branch, request_id="first", slices=[spec]).tickets
            self.assertTrue(occ.run_job(self.repo, lease_id=ticket.lease_id, generation=ticket.generation)["ok"])
            child = Path(occ.status(self.repo, ticket.run_id)["run"]["child_wt"])
            change(child, "README.md", "drift")
            self.publish("--rollback", stable)
            denied = self.cli("wait", "--branch", branch, "--lease-ids", ticket.lease_id, "--timeout-sec", "0",
                              error=True)
            self.assertEqual(denied["code"], "GIT_FENCE_DENY")
            self.publish("--target-sha", current)
            self.assertEqual(self.cli("wait", "--branch", branch, "--lease-ids", ticket.lease_id,
                                      "--timeout-sec", "0", error=True)["reason"], "API_PIN_DRIFT")
            self.cli("recast", ticket.run_id, "one")
            occ.batch_init(self.repo, branch=branch, run_id="manual", slices=[spec])
            self.assertTrue(occ.run_slice(self.repo, "manual", "one", auto_stage=True)["staged"])
        change(child, "README.md", "more drift")
        self.publish("--rollback", stable)
        self.assertEqual(self.cli("land-batch", "manual", error=True)["code"], "GIT_FENCE_DENY")
        self.publish("--target-sha", current)
        self.assertEqual(self.cli("land-batch", "manual", error=True)["code"], "API_PIN_DRIFT")
        self.assertFalse((child / "one").exists())
        change(child, "README.md", "drift")
        self.cli("land-batch", "manual")
        inline = dict(spec, edits=[dict(op="create", path="one-more", new="inline")],
                      scope=dict(allowed=["one-more"]))
        occ.batch_init(self.repo, branch=branch, run_id="inline", slices=[inline])
        first = occ.run_slice(self.repo, "inline", "one", auto_stage=True)
        self.assertTrue(first["staged"])
        self.assertEqual(first["dynamic_read_pins"], [])
        change(child, "README.md", "advance")
        with patch.object(_candidate_tree, "export", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            occ.run_slice(self.repo, "inline", "one", rebase_target=True)
        self.publish("--rollback", stable)
        before = self.cli("status", "inline")["run"]["slices"]["one"]
        self.assertIsNone(before["pending_rebase"])
        self.assertTrue(before["pending_f3_rebase"])
        denied = self.cli("run", "inline", "one", "--rebase-target", error=True)
        self.assertEqual(denied["code"], "WORKER_GIT_DENY")
        self.assertEqual(self.cli("status", "inline")["run"]["slices"]["one"], before)
        self.assertFalse(Path(before["wt_real"]).exists())
        self.publish("--target-sha", current)
        self.cli("run", "inline", "one", "--continue", "--auto-stage")
        self.cli("land-batch", "inline")
        self.assertEqual((child / "one-more").read_text(), "inline")
        submitted = dict(spec, edits=[dict(op="create", path="pending", new="unpublished")],
                         scope=dict(allowed=["pending"]))
        ticket, = occ.submit(self.repo, branch=branch, request_id="pending", slices=[submitted]).tickets
        self.assertTrue(occ.run_job(self.repo, lease_id=ticket.lease_id, generation=ticket.generation)["ok"])
        with OccTestBase().interrupt_after_checkout(child), self.assertRaises(KeyboardInterrupt):
            occ.wait_any(self.repo, branch=branch, lease_ids=[ticket.lease_id], timeout_sec=0)
        self.assertTrue((child / "pending").exists())
        self.publish("--rollback", stable)
        self.assertEqual(self.cli("abort", "--branch", branch, "--lease-id", ticket.lease_id)["state"], "ABORTED")
        self.assertFalse((child / "pending").exists())
        self.assertFalse(git(child, "status", "--porcelain").stdout)
        self.assertFalse(list((self.cfg_dir / "context-leases").glob("*.json")))


class DirtyRollbackRecoveryTests(_DirtyRollbackBase):
    def test_failed_candidate_allows_rollback_before_and_after_cleanup(self):
        if not (REPO_ROOT / ".git").exists():
            self.skipTest("Source export has no Git history")
        self.paths(self.home)
        current = "a" * 40
        stable, = STABLE_RELEASES
        build_release_snapshot(REPO_ROOT, self.releases, current)
        self.publish("--target-sha", current)
        self.repo = self.tmp / "project"
        self.init_repo(self.repo, {"AGENTS.md": "Rules\n"})
        branch = "feat/cleanup"
        self.local("branch", str(self.repo), "--branch", branch, "--goal", "Deliver", "--gate", "true")
        failed = self.submit_and_wait(branch, "old", "false")
        self.assertEqual(failed["state"], "ESCALATED")
        self.publish("--rollback", stable)
        self.publish("--target-sha", current)
        tip = self.submit_and_wait(branch, "new", "true")["landed_oid"]
        review_for_merge(self, self.repo, branch, tip)
        self.local("merge-main", str(self.repo), branch, tip, "--cleanup")
        self.publish("--rollback", stable)
        self.assertFalse(list((self.cfg_dir / "context-leases").glob("*.json")))

    def test_rollback_preserves_unpublishable_stages_for_explicit_withdrawal(self):
        if not (REPO_ROOT / ".git").exists():
            self.skipTest("Source export has no Git history")
        self.paths(self.home)
        current = "a" * 40
        stable, = STABLE_RELEASES
        build_release_snapshot(REPO_ROOT, self.releases, current)
        self.publish("--target-sha", current)
        self.repo = self.tmp / "project"
        base = self.init_repo(self.repo, {"AGENTS.md": "Rules\n", "one": "base\n"})
        occ = self.runtime.occ
        spec = dict(slice_id="one", intent="Edit", scope=dict(allowed=["one"]), verify_cmd="true")

        def worker(request, *, request_id):
            return complete(request, "one")

        for case, code in (("protected", "GIT_FENCE_DENY"), ("oversize", "CONTEXT_ROUNDS_EXCEEDED"),
                           ("exhausted", "BUDGET_ATTEMPTS_EXHAUSTED")):
            with self.subTest(case=case):
                branch = f"feat/{case}"
                args = ("--branch", branch, "--goal", "Recover", "--gate", "true",
                        "--max-attempts", "1" if case == "exhausted" else "2")
                child = Path(self.cli("branch", *args)["child_wt"])
                occ.batch_init(self.repo, branch=branch, run_id=case, slices=[spec])
                with patch.object(self.runtime.runner, "run_turn", worker):
                    first = occ.run_slice(self.repo, case, "one", auto_stage=True)
                self.assertTrue(first["staged"])
                self.assertEqual(first["dynamic_read_pins"][0]["path"], "AGENTS.md")
                if case == "protected":
                    self.cli("branch", *args, "--protect", "one")
                    target = base
                else:
                    content = "x" * get_worker_context_policy().max_initial_bytes if case == "oversize" else "other\n"
                    target = change(child, "one", content)
                failure = self.cli("land-batch", case, error=True)
                self.assertEqual(failure["code"], code if case == "protected" else "BATCH_CONFLICT")
                self.publish("--rollback", stable)
                self.assertEqual(self.cli("land-batch", case, error=True)["code"], "GIT_FENCE_DENY")
                self.publish("--target-sha", current)
                reset = self.cli("recast", case, "one", "--reason", "Withdraw")
                self.assertEqual(reset["old_staged_oid"], first["staged_oid"])
                self.assertEqual(git(child, "rev-parse", "HEAD").stdout.strip(), target)
        self.publish("--rollback", stable)
        self.assertFalse(list((self.cfg_dir / "context-leases").glob("*.json")))

    def test_session_export_survives_stable_reverify_and_interrupted_batch_publication(self):
        if not (REPO_ROOT / ".git").exists():
            self.skipTest("Source export has no Git history")
        self.paths(self.home)
        current = "a" * 40
        stable, = STABLE_RELEASES
        build_release_snapshot(REPO_ROOT, self.releases, current)
        self.publish("--target-sha", current)
        self.repo = self.tmp / "project"
        base = self.init_repo(self.repo)
        branch = "feat/session"
        child = Path(self.cli("branch", "--branch", branch, "--goal", "Recover", "--gate", "true")["child_wt"])
        occ = self.runtime.occ
        occ.batch_init(self.repo, branch=branch, run_id="batch", slices=[dict(
            slice_id="one", intent="Edit", scope=dict(allowed=["one"]), verify_cmd="true",
            context_refs=["README.md"])])

        def worker(request, *, request_id):
            return complete(request, "one", session_id="session")

        with patch.object(self.runtime.runner, "run_turn", side_effect=worker) as dispatch:
            first = occ.run_slice(self.repo, "batch", "one")
            self.assertTrue(first["dynamic_read_pins"])
            oid = first["pinned_oid"]
            self.publish("--rollback", stable)
            denied = self.cli("reverify", "batch", "one", "--auto-stage", error=True)
            self.assertEqual(denied["reason"], "GIT_FENCE_DENY")
            item = self.cli("status", "batch")["run"]["slices"]["one"]
            self.assertEqual(item["session_id"], "session")
            self.assertNotIn("dynamic_read_pins", item["rounds"][-1])
            self.publish("--target-sha", current)
            checked = occ.reverify_slice(self.repo, "batch", "one", auto_stage=True, expect_round=2)
            self.assertEqual(checked["staged_oid"], oid)
            self.assertEqual(checked["candidate_round_id"], first["round_id"])
            self.assertEqual(checked["dynamic_read_pins"], first["dynamic_read_pins"])
            dispatch.assert_called_once()
        with OccTestBase().interrupt_after_checkout(child), self.assertRaises(KeyboardInterrupt):
            occ.land_batch(self.repo, "batch")
        before = occ.status(self.repo, "batch")["run"]
        self.assertIsNone(before["pending_landing"])
        self.assertEqual(before["pending_f3_landing"]["landed_oid"], oid)
        self.assertTrue(before["publication_leases"])
        self.assertEqual((child / "one").read_text(), "one\n")
        self.publish("--rollback", stable)
        self.assertEqual(self.cli("land-batch", "batch", error=True)["code"], "GIT_FENCE_DENY")
        self.assertEqual(git(child, "rev-parse", "HEAD").stdout.strip(), base)
        self.assertEqual(self.cli("status", "batch")["run"], before)
        self.publish("--target-sha", current)
        self.assertEqual(self.cli("land-batch", "batch")["landed_oid"], oid)
        self.assertEqual(git(child, "rev-parse", "HEAD").stdout.strip(), oid)
        after = occ.status(self.repo, "batch")["run"]
        self.assertIsNone(after["pending_f3_landing"])
        self.assertNotIn("publication_leases", after)
        self.assertEqual(after["slices"]["one"]["attempts_used"], item["attempts_used"])

    def recovery_branch(self):
        if not (REPO_ROOT / ".git").exists():
            self.skipTest("Source export has no Git history")
        self.paths(self.home)
        current = "a" * 40
        build_release_snapshot(REPO_ROOT, self.releases, current)
        self.publish("--target-sha", current)
        self.repo = self.tmp / "project"
        self.init_repo(self.repo)
        branch = "feat/interrupted"
        result = self.cli("branch", "--branch", branch, "--goal", "Recover", "--gate", "true", "--max-attempts", "2")
        return current, branch, Path(result["child_wt"])

    def test_absorb_group_rollback_after_checkout_publishes_once_on_wait(self):
        self.check_group_rollback(published=False)

    def test_absorb_group_rollback_after_ref_update_settles_all_on_abort(self):
        self.check_group_rollback(published=True)

    def interrupt_group_publication(self, names, *, published, recovery=None):
        current, branch, child = self.recovery_branch()
        occ = self.runtime.occ
        base = git(child, "rev-parse", "HEAD").stdout.strip()
        specs = [dict(slice_id=name, intent=f"Add {name}", scope=dict(allowed=[name]),
                      verify_cmd=f"test -s {name}") for name in names]
        if names[-1] == "bad":
            specs[0]["verify_cmd"] += " && test ! -f bad"
        if recovery is not None:
            self.assertEqual(names[-1], recovery)
            specs[-1]["verify_cmd"] = "false"
        batch = occ.submit(self.repo, branch=branch, request_id="group", slices=specs)
        ids = [ticket.lease_id for ticket in batch.tickets]
        self.assertEqual([ticket.slice_id for ticket in batch.tickets], list(names))

        def worker(request, *, request_id):
            name, = json.loads(request.prompt)["scope"]["allowed"]
            return complete(request, name, contents={name: name + "\n"})

        with patch.object(self.runtime.runner, "run_turn", side_effect=worker):
            for ticket in reversed(batch.tickets):
                result = occ.run_job(self.repo, lease_id=ticket.lease_id, generation=ticket.generation)
                if ticket.slice_id == recovery:
                    self.assertFalse(result["local_verify"]["ok"])
                    self.assertFalse(occ.reverify_slice(self.repo, batch.run_id, recovery)["ok"])
                    occ.update_spec(self.repo, batch.run_id, recovery, patch={"verify_cmd": f"test -s {recovery}"})
                    staged = occ.reverify_slice(self.repo, batch.run_id, recovery, auto_stage=True)
                    self.assertEqual(staged["staged_oid"], result["pinned_oid"])
                else:
                    self.assertTrue(result["ok"], result)

        # The checkout precedes the ref commit. Group settlement follows it.
        interrupt = (patch("boxes.worktree_occ._absorb._settle", side_effect=KeyboardInterrupt)
                     if published else OccTestBase().interrupt_after_checkout(child))
        with interrupt, self.assertRaises(KeyboardInterrupt):
            occ.wait_any(self.repo, branch=branch, lease_ids=[ids[0]], timeout_sec=0)
        before = occ.status(self.repo, batch.run_id)["run"]
        return current, branch, child, base, batch, ids, before

    def check_group_rollback(self, *, published):
        stable, = STABLE_RELEASES
        occ = self.runtime.occ
        names = ("one", "two")
        current, branch, child, base, batch, ids, before = self.interrupt_group_publication(
            names, published=published)
        pending = before["pending_f3_landing"]
        tip = pending["landed_oid"]
        prepared = _landing.prepared_ref(before)
        ref = before["target_ref"]
        self.assertNotEqual(tip, base)
        self.assertEqual((pending["current_tip"], before["prepared_oid"]), (base, tip))
        self.assertIsNone(before["pending_landing"])
        self.assertEqual((pending["mode"], pending["lease_ids"]), ("absorb_group", ids))
        self.check_group_reservations(before, ids)
        self.assertEqual(set(pending["group_verifies"]), set(names))
        for name in names:
            check = pending["group_verifies"][name]
            self.assertEqual((check["command"], check["ok"]), (f"test -s {name}", True))
            self.assertEqual((child / name).read_text(), name + "\n")

        def check_interruption():
            self.assertEqual(_git.ref_oid(self.repo, prepared), tip)
            self.assertEqual(_git.ref_oid(self.repo, ref), tip if published else base)
            self.assertTrue(_git.clean(child, expected=tip))

        check_interruption()
        self.publish("--rollback", stable)
        self.check_group_locked(branch, ids, before)
        wait = ("wait", "--branch", branch, "--lease-ids", ids[0], "--timeout-sec", "0")
        abort = ("abort", "--branch", branch, "--lease-id", ids[1])
        land = ("land-batch", batch.run_id)
        for args in (wait, abort, land):
            self.check_group_denied(args)
            self.check_group_locked(branch, ids, before)
            check_interruption()

        self.publish("--target-sha", current)
        self.assertEqual(self.cli(*land, error=True)["code"], "LEASE_REQUIRED")
        check_interruption()
        first = self.cli(*(abort if published else wait))
        self.assertEqual((first["state"], first["lease_id"]), ("ABSORBED", ids[1 if published else 0]))
        self.assertEqual((first["group_lease_ids"], first["group_landed_oid"]), (ids, tip))
        settled = self.cli("status", batch.run_id)["run"]
        self.assertIsNone(settled["pending_f3_landing"])
        self.assertIsNone(settled["pending_landing"])
        self.assertNotIn("publication_leases", settled)
        self.assertNotIn("prepared_oid", settled)
        self.assertIsNone(_git.ref_oid(self.repo, prepared))
        self.assertFalse(occ.open_leases(self.repo, branch))
        self.assertEqual(settled["landed"]["slice_heads"], pending["slice_heads"])
        self.assertNotIn("anchor_lease", settled["landed"])
        if published:
            self.assertEqual(settled["landed"], {k: v for k, v in pending.items() if k != "anchor_lease"})
        for name, lid in zip(names, ids):
            item = settled["slices"][name]
            self.assertEqual((item["lease"]["lease_id"], item["lease"]["state"]), (lid, "ABSORBED"))
            self.assertEqual(item["attempts_used"], before["slices"][name]["attempts_used"])
            check = settled["landed"]["group_verifies"][name]
            self.assertEqual((check["command"], check["ok"]), (f"test -s {name}", True))
            self.assertEqual(item["rounds"][-1]["join_verify"], check)
            args = ("wait", "--branch", branch, "--lease-ids", lid, "--timeout-sec", "0")
            receipt = self.cli(*args)
            self.assertEqual((receipt["state"], receipt["lease_id"]), ("ABSORBED", lid))
            self.assertEqual((receipt["group_lease_ids"], receipt["group_landed_oid"]), (ids, tip))
            self.assertEqual(receipt["landed_oid"], pending["slice_heads"][name])
            self.assertEqual(receipt["join_verify"], check)
            repeated = self.cli(*args)
            receipt.pop("preflight_event_id", None)
            repeated.pop("preflight_event_id", None)
            self.assertEqual(repeated, receipt)
        self.assertEqual(git(child, "rev-parse", "HEAD").stdout.strip(), tip)
        self.assertFalse(git(child, "status", "--porcelain").stdout)
        self.assertEqual(git(child, "rev-list", "--reverse", f"{base}..HEAD").stdout.splitlines(),
                         [pending["slice_heads"][name] for name in names])
        self.assertEqual(git(child, "reflog", "show", "--format=%H", ref).stdout.splitlines().count(tip), 1)

    def test_failed_member_is_reserved_across_rollback_before_ref_update(self):
        self.check_failed_group_rollback(("one", "bad"), published=False)

    def test_failed_member_is_reserved_across_rollback_after_ref_update(self):
        self.check_failed_group_rollback(("one", "two", "bad"), published=True)

    def test_single_prefix_and_failure_cannot_be_partially_settled_after_ref_update(self):
        self.check_failed_group_rollback(("one", "bad"), published=True)

    def check_failed_group_rollback(self, names, *, published):
        stable, = STABLE_RELEASES
        current, branch, child, base, batch, ids, before = self.interrupt_group_publication(
            names, published=published)
        pending = before["pending_f3_landing"]
        tip = pending["landed_oid"]
        self.assertIsNone(before["pending_landing"])
        self.assertEqual(pending["lease_ids"], ids[:-1])
        self.assertEqual(set(pending["group_verifies"]), set(names[:-1]))
        self.check_group_reservations(before, ids)
        self.assertNotIn("lease", before["slices"]["bad"])
        evidence = pending["first_failure"]
        self.assertEqual(evidence["lease_id"], ids[-1])
        self.assertEqual(evidence["failure_attribution"]["failure_class"], "multi_candidate_interaction")
        self.publish("--rollback", stable)
        self.check_group_locked(branch, ids, before)
        for args in (("abort", "--branch", branch, "--lease-id", ids[-1]),
                     ("wait", "--branch", branch, "--lease-ids", ids[0], "--timeout-sec", "0"),
                     ("land-batch", batch.run_id)):
            self.check_group_denied(args)
            self.check_group_locked(branch, ids, before)
            self.assertEqual(_git.ref_oid(self.repo, before["target_ref"]), tip if published else base)
        self.publish("--target-sha", current)
        occ = self.runtime.occ
        if published:
            with (patch("boxes.worktree_occ._verify.verify_many", side_effect=AssertionError("duplicate verify")),
                  patch.object(_git, "advance", side_effect=AssertionError("duplicate CAS"))):
                receipt = occ.abort_lease(self.repo, branch=branch, lease_id=ids[-1])
            self.assertEqual(receipt["failure_attribution"], evidence["failure_attribution"])
            self.assertEqual(receipt["join_verify"], evidence["join_verify"])
        else:
            receipt = occ.wait_any(self.repo, branch=branch, lease_ids=[ids[-1]], timeout_sec=0)
        self.assertEqual(receipt["state"], "ESCALATED")
        self.assertEqual(receipt["failure_attribution"]["failure_class"], "multi_candidate_interaction")
        settled = occ.status(self.repo, batch.run_id)["run"]
        self.assertIsNone(settled["pending_f3_landing"])
        self.assertNotIn("publication_leases", settled)
        self.assertNotIn("first_failure", settled["partial_landed"])
        self.assertNotIn("anchor_lease", settled["partial_landed"])
        self.assertFalse(occ.open_leases(self.repo, branch))
        self.assertFalse((child / "bad").exists())
        self.assertEqual([settled["slices"][name]["lease"]["state"] for name in names],
                         [*(["ABSORBED"] * (len(names) - 1)), "ESCALATED"])
        self.assertEqual(git(child, "rev-list", "--count", f"{base}..HEAD").stdout.strip(), str(len(names) - 1))
        if published:
            self.assertEqual(_git.ref_oid(self.repo, before["target_ref"]), tip)

    def test_stable_single_ticket_reconciliation_preserves_outstanding_failure_on_upgrade(self):
        stable, = STABLE_RELEASES
        record = _landing.record_landing

        def single_journal(repo, state, run, prepared):
            # The single-ticket format keeps both leases on their slices.
            if (anchor := prepared.pop("anchor_lease", None)) is not None:
                run["slices"][anchor["slice_id"]]["lease"] = anchor
            for row in run.pop("publication_leases"):
                run["slices"][row["slice_id"]]["lease"] = row
            prepared["lease_id"], = prepared.pop("lease_ids")
            del prepared["mode"], prepared["group_verifies"]
            record(repo, state, run, prepared)

        with patch.object(_landing, "record_landing", side_effect=single_journal):
            current, branch, child, base, batch, ids, before = self.interrupt_group_publication(
                ("one", "bad"), published=True)
        pending = before["pending_landing"]
        evidence = pending["first_failure"]
        self.publish("--rollback", stable)
        delivered = self.cli("wait", "--branch", branch, "--lease-ids", ids[0], "--timeout-sec", "0")
        self.assertEqual(delivered["state"], "ABSORBED")
        partial = self.cli("status", batch.run_id)["run"]
        self.assertIsNone(partial["pending_landing"])
        self.assertEqual(partial["partial_landed"]["first_failure"], evidence)
        self.publish("--target-sha", current)
        occ = self.runtime.occ
        with (patch("boxes.worktree_occ._verify.verify_many", side_effect=AssertionError("duplicate verify")),
              patch.object(_git, "advance", side_effect=AssertionError("duplicate CAS"))):
            receipt = occ.wait_any(self.repo, branch=branch, timeout_sec=0)
            self.assertEqual((receipt["lease_id"], receipt["state"]), (ids[-1], "ESCALATED"))
            self.assertEqual(receipt["failure_attribution"], evidence["failure_attribution"])
            self.assertEqual(receipt["join_verify"], evidence["join_verify"])
            self.assertEqual(occ.wait_any(self.repo, branch=branch, lease_ids=[ids[-1]], timeout_sec=0), receipt)
            self.assertEqual(occ.wait_any(self.repo, branch=branch, lease_ids=[ids[0]], timeout_sec=0)["state"],
                             "ABSORBED")
        settled = occ.status(self.repo, batch.run_id)["run"]
        self.assertNotIn("first_failure", settled["partial_landed"])
        self.assertFalse(occ.open_leases(self.repo, branch))
        self.assertEqual(git(child, "rev-parse", "HEAD").stdout.strip(), pending["landed_oid"])
        self.assertEqual(git(child, "rev-list", "--count", f"{base}..HEAD").stdout.strip(), "1")

    def check_group_reservations(self, run, ids):
        anchor = run["pending_f3_landing"]["anchor_lease"]
        self.assertEqual((anchor["lease_id"], anchor["state"]), (ids[0], "SUBMITTED"))
        self.assertEqual(run["slices"][anchor["slice_id"]]["lease"],
                         {**anchor, "state": "UNKNOWN", "detail": "",
                          "pool_instance_id": f"publishing-{run['run_id']}"})
        self.assertEqual([row["lease_id"] for row in run["publication_leases"]], ids[1:])
        for row in run["publication_leases"]:
            self.assertEqual(row["state"], "SUBMITTED")
            self.assertNotIn("lease", run["slices"][row["slice_id"]])

    def check_group_denied(self, args):
        denied = self.cli(*args, error=True)
        if args[0] == "wait":
            self.assertEqual(denied["state"], "UNKNOWN", denied)
        else:
            self.assertEqual(denied["code"], "LEASE_NOT_FOUND" if args[0] == "abort" else "LEASE_REQUIRED")

    def check_group_locked(self, branch, ids, before):
        status = self.cli("status")
        row = next(entry for entry in status["branches"] if entry["branch"] == branch)
        self.assertCountEqual([(lease["lease_id"], lease["state"]) for lease in row["open_leases"]],
                              [(ids[0], "UNKNOWN"), *((lid, "SUBMITTED") for lid in ids[1:])])
        self.assertEqual(self.cli("status", before["run_id"])["run"], before)

    def test_stable_handoff_cannot_replace_group_with_staged_recovery(self):
        stable, = STABLE_RELEASES
        current, branch, child, base, batch, ids, before = self.interrupt_group_publication(
            ("one", "two", "three"), published=True, recovery="three")
        rid = batch.run_id
        pending = before["pending_f3_landing"]
        tip = pending["landed_oid"]
        self.assertEqual(pending["lease_ids"], ids[:2])
        self.check_group_reservations(before, ids[:2])
        third = before["slices"]["three"]
        self.assertEqual(third["recovery"]["state"], "ESCALATED")
        self.assertTrue(third["staged_oid"])
        self.assertNotIn("lease", third)
        self.assertEqual(_git.head(child), tip)
        self.assertFalse((child / "three").exists())

        self.publish("--rollback", stable)
        self.check_group_locked(branch, ids[:2], before)
        for extra in ((), ("--handoff",)):
            self.check_group_denied(("land-batch", rid, *extra))
            self.check_group_locked(branch, ids[:2], before)
        self.check_group_denied(("abort", "--branch", branch, "--lease-id", ids[1]))
        self.check_group_locked(branch, ids[:2], before)
        denied = self.cli("abort", "--branch", branch, "--lease-id", ids[0], error=True)
        self.assertFalse(denied["ok"])
        self.assertEqual(denied["state"], "UNKNOWN")
        after = self.cli("status", rid)["run"]
        for key in ("pending_f3_landing", "publication_leases", "prepared_oid"):
            self.assertEqual(after[key], before[key])
        self.assertEqual(after["slices"]["three"], third)
        self.check_group_locked(branch, ids[:2], after)
        self.assertEqual(_git.ref_oid(self.repo, _landing.prepared_ref(before)), tip)
        self.assertEqual(_git.head(child), tip)

        self.publish("--target-sha", current)
        occ = self.runtime.occ
        self.assertCountEqual([(row.lease_id, row.state) for row in occ.open_leases(self.repo, branch)],
                              [(lid, "SUBMITTED") for lid in ids[:2]])
        with (patch.object(_verify, "verify_many", side_effect=AssertionError("duplicate verify")),
              patch.object(_git, "advance", side_effect=AssertionError("duplicate CAS"))):
            receipt = occ.wait_any(self.repo, branch=branch, lease_ids=[ids[0]], timeout_sec=0)
        self.assertEqual((receipt["state"], receipt["group_landed_oid"]), ("ABSORBED", tip))
        self.assertEqual(receipt["group_lease_ids"], ids[:2])
        settled = occ.status(self.repo, rid)["run"]
        self.assertIsNone(settled["pending_f3_landing"])
        self.assertNotIn("publication_leases", settled)
        self.assertNotIn("prepared_oid", settled)
        self.assertNotIn("anchor_lease", settled["partial_landed"])
        for name in ("one", "two"):
            self.assertEqual(settled["slices"][name]["lease"]["state"], "ABSORBED")
        self.assertFalse(occ.open_leases(self.repo, branch))
        self.cli("land-batch", rid, "--handoff")
        self.assertEqual((child / "three").read_text(), "three\n")
        self.assertEqual(git(child, "rev-list", "--reverse", f"{base}..HEAD").stdout.splitlines(),
                         [pending["slice_heads"]["one"], tip, _git.head(child)])
        self.assertFalse(git(child, "status", "--porcelain").stdout)

    def interrupted_batch(self, **fields):
        current, branch, child = self.recovery_branch()
        self.runtime.occ.batch_init(self.repo, branch=branch, run_id="batch", slices=[dict(
            slice_id="one", intent="Edit", scope=dict(allowed=["one"]), verify_cmd="true", **fields)])
        return current, child

    def test_stable_rejections_after_interrupted_recovery_rebase_allow_only_withdrawal(self):
        self.check_recovery_withdrawal(host_failed=False)

    def test_stable_reverify_after_unstarted_ticket_and_scope_change_allows_withdrawal(self):
        self.check_recovery_withdrawal(host_failed=True)

    def check_recovery_withdrawal(self, *, host_failed):
        current, branch, child = self.recovery_branch()
        stable, = STABLE_RELEASES
        occ = self.runtime.occ
        allowed = ["one", "two"] if host_failed else ["one"]
        spec = dict(slice_id="one", intent="Edit", scope=dict(allowed=allowed), verify_cmd="false")
        receipt = occ.submit(self.repo, branch=branch, request_id="recover", slices=[spec])
        ticket, = receipt.tickets
        rid = ticket.run_id
        with patch.object(self.runtime.runner, "run_turn", side_effect=lambda request, **kw: complete(request, "one")):
            if host_failed:
                occ.handoff_camp(self.repo, receipt, failure="JOB_HOST_START_FAILED")
                occ.recast_slice(self.repo, rid, "one")
                occ.update_spec(self.repo, rid, "one", patch={"scope": {"allowed": ["one"]}})
                first = occ.run_slice(self.repo, rid, "one")
            else:
                first = occ.run_job(self.repo, lease_id=ticket.lease_id, generation=ticket.generation)
        self.assertFalse(first["local_verify"]["ok"])
        lease = occ.status(self.repo, rid)["run"]["slices"]["one"]["recovery" if host_failed else "lease"]
        self.assertEqual(lease["state"], "ESCALATED")
        self.assertEqual(lease["write_scope"], allowed)
        change(child, "README.md", "advance")
        with patch.object(_verify, "verify", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            occ.run_slice(self.repo, rid, "one", rebase_target=True)
        before = occ.status(self.repo, rid)["run"]["slices"]["one"]
        ref = _git.imported_ref(rid, "one")
        imported = _git.ref_oid(self.repo, ref)
        self.assertEqual(imported, before["rounds"][-1]["pinned_oid"])
        self.assertNotEqual(imported, first["pinned_oid"])
        self.publish("--rollback", stable)
        for step in (1, 2):
            denied = self.cli("reverify", rid, "one", error=True)
            self.assertEqual(denied["reason"], "GIT_FENCE_DENY")
            self.assertEqual(denied["generation"], before["generation"] + step)
            self.assertEqual(denied["pinned_oid"], first["pinned_oid"])
        patch_scope = dict(scope=dict(allowed=["one"], protected=["one"]))
        updated = self.cli("update-spec", rid, "one", "--patch", json.dumps(patch_scope))
        protected = self.cli("reverify", rid, "one", error=True)
        self.assertEqual(protected["reason"], "PROTECTED_PATH")
        self.assertEqual(protected["spec_version"], updated["spec_version"])
        self.assertEqual(protected["pinned_oid"], first["pinned_oid"])
        self.assertEqual(protected["generation"], denied["generation"] + 1)
        rejected = self.cli("run", rid, "one", error=True)
        self.assertEqual(rejected["reason"], "WORKER_GIT_DENY")
        self.assertEqual(rejected["generation"], protected["generation"] + 1)
        self.assertEqual(rejected["attempt_states"], {})
        self.assertFalse(rejected["turn"]["started_attempt_ids"])
        self.assertFalse(Path(before["wt_real"]).exists())
        self.publish("--target-sha", current)
        failed = self.cli("status", rid)["run"]["slices"]["one"]
        self.assertEqual(failed["attempts_used"], before["attempts_used"])
        self.assertEqual(_git.ref_oid(self.repo, ref), imported)
        self.assertEqual(self.cli("run", rid, "one", "--continue", error=True)["code"], "REBASE_INTERRUPTED")
        reset = self.cli("recast", rid, "one")
        self.assertEqual(reset["abandoned_imported_oid"], imported)
        self.assertEqual(reset["abandoned_rebase"], before["pending_f3_rebase"])
        after = self.cli("status", rid)["run"]["slices"]["one"]
        self.assertIsNone(after["pending_f3_rebase"])
        self.assertEqual(after["head_sha"], before["base_sha"])
        self.assertEqual(after["rounds"], failed["rounds"])
        self.assertEqual(after["recovery"], before["recovery"])
        self.assertEqual(after["attempts_used"], before["attempts_used"])
        self.assertEqual(self.cli("reverify", rid, "one", error=True)["code"], "NO_COMPLETED_CANDIDATE")
        tip = self.submit_and_wait(branch, "done", "true")["landed_oid"]
        review_for_merge(self, self.repo, branch, tip)
        self.local("merge-main", str(self.repo), branch, tip)
        self.assertEqual(_git.ref_oid(self.repo, ref), imported)
        collected = self.local("gc", str(self.repo), "--apply")
        self.assertIn(ref, collected["removed_refs"], collected)
        self.assertIsNone(_git.ref_oid(self.repo, ref))

    def test_stable_reverify_charges_interrupted_context_export_once(self):
        current, _ = self.interrupted_batch()
        stable, = STABLE_RELEASES
        occ = self.runtime.occ
        args = self.repo, "batch", "one"

        def worker(request, *, request_id):
            key = request.budget.attempt_id
            binding = PoolBinding("pool", "thread", key, request.lease_id, request.generation)
            request.on_pool_binding(binding)
            request.confirm_start(key)
            record_stop(self.cfg_dir, request_id, key, binding)
            if request.session_id:
                return complete(request, "one", session_id="thread")
            return TurnResult(True, 0, worker_state="need_context", session_id="thread",
                              reads=(ContextRead("README.md", 1, 1),))

        with (patch.object(self.runtime.runner, "run_turn", worker),
              patch.object(_verify, "verify", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt)):
            occ.run_slice(*args)
        before = occ.status(self.repo, "batch")["run"]["slices"]["one"]
        attempt, = before["rounds"]
        parent = attempt["budget"]["attempt_id"]
        self.assertEqual((attempt["state"], before["attempts_used"]), ("started", 1))
        self.assertEqual(attempt["attempt_states"], {parent: "started"})
        self.assertEqual(attempt["context_attempt_states"], {parent + ":ctx1": "started"})
        self.assertNotIn("lease", before)
        self.assertFalse(list((self.cfg_dir / "context-leases").glob("*.json")))
        self.publish("--rollback", stable)
        denied = self.cli("reverify", "batch", "one", error=True)
        self.assertEqual(denied["code"], "NO_COMPLETED_CANDIDATE")
        recovered = self.cli("status", "batch")["run"]["slices"]["one"]
        row, = recovered["rounds"]
        self.assertEqual(row["recovery_error"]["code"], "GIT_FENCE_DENY")
        self.assertEqual(recovered["attempts_used"], 1)
        for field in ("attempt_states", "context_attempt_states", "prior_turn_ids", "pinned_oid"):
            self.assertEqual(row[field], attempt[field])
        self.publish("--target-sha", current)
        with patch.object(self.runtime.runner, "run_turn", side_effect=lambda request, **kw: complete(request, "one")):
            result = occ.run_slice(*args, auto_stage=True)
        self.assertTrue(result["staged"], result)
        self.assertEqual(result["attempt_no"], 2)
        self.assertEqual(occ.status(self.repo, "batch")["run"]["slices"]["one"]["attempts_used"], 2)

    def test_stable_verify_patch_allows_withdrawing_interrupted_rebase_export(self):
        edits = [dict(op="create", path="one", new="initial")]
        current, child = self.interrupted_batch(edits=edits)
        stable, = STABLE_RELEASES
        occ = self.runtime.occ
        args = self.repo, "batch", "one"
        first = occ.run_slice(*args)
        change(child, "README.md", "advance")
        with patch.object(_verify, "verify", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            occ.run_slice(*args, rebase_target=True)
        before = occ.status(self.repo, "batch")["run"]["slices"]["one"]
        pending = before["pending_f3_rebase"]
        exported = before["rounds"][-1]
        self.assertIsNone(before["staged_oid"])
        self.assertEqual(before["head_sha"], first["pinned_oid"])
        self.assertEqual(_git.ref_oid(self.repo, _git.imported_ref("batch", "one")), exported["pinned_oid"])
        self.assertNotEqual(exported["pinned_oid"], first["pinned_oid"])
        for key in ("generation", "spec_version"):
            self.assertEqual(pending[key], exported[key])
        self.publish("--rollback", stable)
        updated = self.cli("update-spec", "batch", "one", "--patch", json.dumps({"verify_cmd": "test -f one"}))
        self.assertNotIn("edits", updated["spec"])
        self.assertGreater(updated["spec_version"], pending["spec_version"])
        self.publish("--target-sha", current)
        self.assertEqual(self.cli("run", "batch", "one", "--continue", error=True)["code"], "SPEC_INCOMPLETE")
        reset = self.cli("recast", "batch", "one")
        self.assertEqual(reset["abandoned_imported_oid"], exported["pinned_oid"])
        self.assertEqual(reset["abandoned_rebase"], pending)
        after = self.cli("status", "batch")["run"]["slices"]["one"]
        self.assertIsNone(after["pending_f3_rebase"])
        self.assertEqual(after["head_sha"], before["base_sha"])
        self.assertEqual(after["attempts_used"], before["attempts_used"])
        self.assertEqual(after["rounds"], [before["rounds"][0], dict(
            exported, state="finished", ok=False, reason="SLICE_RECAST")])
        occ.update_spec(*args, patch={"edits": [dict(op="create", path="one", new="replacement")]})
        self.assertEqual(self.cli("reverify", "batch", "one", error=True)["code"], "NO_COMPLETED_CANDIDATE")
        rebuilt = occ.run_slice(*args, auto_stage=True)
        self.assertNotEqual(rebuilt["staged_oid"], exported["pinned_oid"])
        self.assertEqual(git(self.repo, "show", rebuilt["staged_oid"] + ":one").stdout, "replacement")


class DirtyRollbackRoundTripTests(_DirtyRollbackBase):
    def test_stable_verify_patch_requires_restoring_inline_edits_before_dispatch(self):
        if not (REPO_ROOT / ".git").exists():
            self.skipTest("Source export has no Git history")
        self.paths(self.home)
        current = "a" * 40
        stable, = STABLE_RELEASES
        build_release_snapshot(REPO_ROOT, self.releases, current)
        self.publish("--target-sha", current)
        self.repo = self.tmp / "project"
        self.init_repo(self.repo)
        branch = "feat/inline"
        self.cli("branch", "--branch", branch, "--goal", "Recover", "--gate", "true")
        occ = self.runtime.occ
        escalated = self.submit_and_wait(branch, "worker", "false")
        self.assertEqual(escalated["state"], "ESCALATED")
        rid = escalated["run_id"]
        original = occ.status(self.repo, rid)["run"]
        source = original["slices"]["s1"]
        self.assertEqual(source["head_sha"], source["rounds"][-1]["pinned_oid"])
        self.assertTrue(source["rounds"][-1]["fence_ok"])
        replacement = dict(scope=source["spec"]["scope"], edits=[dict(op="create", path="worker", new="replacement")])
        self.cli("update-spec", rid, "s1", "--patch", json.dumps(replacement))
        edits = [dict(op="create", path="one", new="inline")]
        ticket, = occ.submit(self.repo, branch=branch, request_id="inline", slices=[dict(
            slice_id="one", intent="Edit", scope=dict(allowed=["one"]), verify_cmd="false", edits=edits)]).tickets
        args = ticket.run_id, ticket.slice_id
        with patch.object(self.runtime.runner, "run_turn") as worker:
            self.assertFalse(occ.run_job(self.repo, lease_id=ticket.lease_id, generation=ticket.generation)["ok"])
            failed = occ.status(self.repo, ticket.run_id)["run"]["slices"]["one"]
            self.assertEqual(failed["lease"]["state"], "ESCALATED")
            self.assertIs(failed["inline_edits"], True)
            self.publish("--rollback", stable)
            for target in (args, (rid, "s1")):
                updated = self.cli("update-spec", *target, "--patch", json.dumps({"verify_cmd": "true"}))
                self.assertNotIn("edits", updated["spec"])
            self.publish("--target-sha", current)
            recovered = occ.status(self.repo, rid)["run"]
            self.assertEqual(recovered["manifest"], original["manifest"])
            self.assertEqual(recovered["request"], original["request"])
            item = recovered["slices"]["s1"]
            self.assertEqual(item["rounds"], source["rounds"])
            self.assertIs(item["inline_edits"], True)
            self.assertIsNone(item["staged_oid"])
            for method in (occ.reverify_slice, occ.run_slice):
                with self.assertRaises(BbxError) as denied:
                    method(self.repo, rid, "s1", auto_stage=True)
                self.assertEqual(denied.exception.code, "SPEC_INCOMPLETE")
                self.assertIn("edits", str(denied.exception))
                self.assertEqual(occ.status(self.repo, rid)["run"], recovered)
            occ.update_spec(self.repo, rid, "s1", patch=replacement)
            rebuilt = occ.run_slice(self.repo, rid, "s1", auto_stage=True)
            self.assertNotEqual(rebuilt["staged_oid"], item["head_sha"])
            self.assertEqual(git(self.repo, "show", rebuilt["staged_oid"] + ":worker").stdout, "replacement")
            before = occ.status(self.repo, ticket.run_id)["run"]["slices"]["one"]
            with self.assertRaises(BbxError) as denied:
                occ.run_slice(self.repo, *args)
            self.assertEqual(denied.exception.code, "SPEC_INCOMPLETE")
            self.assertIn("edits", str(denied.exception))
            self.assertEqual(occ.status(self.repo, ticket.run_id)["run"]["slices"]["one"], before)
            occ.update_spec(self.repo, *args, patch={"edits": edits})
            self.assertTrue(occ.run_slice(self.repo, *args)["ok"])
            worker.assert_not_called()

    def test_stable_reverify_and_dispatch_reject_inline_export(self):
        if not (REPO_ROOT / ".git").exists():
            self.skipTest("Source export has no Git history")
        self.paths(self.home)
        current = "a" * 40
        stable, = STABLE_RELEASES
        build_release_snapshot(REPO_ROOT, self.releases, current)
        self.publish("--target-sha", current)
        self.repo = self.tmp / "project"
        self.init_repo(self.repo)
        branch = "feat/mixed"
        child = Path(self.cli("branch", "--branch", branch, "--goal", "Recover", "--gate", "true")["child_wt"])
        args = ("mixed", "one")
        self.runtime.occ.batch_init(self.repo, branch=branch, run_id="mixed", slices=[dict(
            slice_id="one", intent="Edit", scope=dict(allowed=["one"]), verify_cmd="true",
            edits=[dict(op="create", path="one", new="inline")])])
        first = self.cli("run", *args)
        self.assertEqual(first["dynamic_read_pins"], [])
        self.publish("--rollback", stable)
        checked = self.cli("reverify", *args, "--auto-stage", error=True)
        self.assertEqual(checked["reason"], "GIT_FENCE_DENY")
        denied = self.cli("run", *args, error=True)
        self.assertEqual(denied["reason"], "WORKER_GIT_DENY")
        self.assertFalse(denied["attempt_states"])
        item = self.cli("status", "mixed")["run"]["slices"]["one"]
        self.assertIsNone(item["staged_oid"])
        self.assertEqual(item["attempts_used"], 0)
        self.assertFalse(Path(item["wt_real"]).exists())
        self.assertFalse((child / "one").exists())
        self.publish("--target-sha", current)
        self.cli("run", *args, "--auto-stage")
        self.cli("land-batch", "mixed")
        self.assertEqual((child / "one").read_text(), "inline")

    def test_second_rollback_cannot_dispatch_on_interrupted_physical_workspace(self):
        self._physical_round_trip(interrupted=True)

    def test_second_rollback_cannot_dispatch_on_recast_physical_workspace(self):
        self._physical_round_trip(interrupted=False)

    def _physical_round_trip(self, *, interrupted):
        if not (REPO_ROOT / ".git").exists() or not shutil.which("jj"):
            self.skipTest("Creating a stable physical workspace requires Git history and jj")
        self.paths(self.home)
        current = "a" * 40
        stable, = STABLE_RELEASES
        build_release_snapshot(REPO_ROOT, self.releases, current)
        self.publish("--target-sha", current)
        self.repo = self.tmp / "project"
        self.init_repo(self.repo)
        branch = "feat/physical"
        self.cli("branch", "--branch", branch, "--goal", "Recover", "--gate", "true")
        self.publish("--rollback", stable)
        script = """
from pathlib import Path
import sys
from unittest.mock import patch
from boxes.worktree_occ import WorktreeOccEngine, _verify
from contracts.ports.runner_contract import DeliverableItem, TurnResult

def deliver(request):
    (Path(request.cwd) / "one").write_text("original")
    return TurnResult(True, 0, worker_state="completed", deliverables=(DeliverableItem("one", "add"),))

repo, branch, interrupted = sys.argv[1:]
engine = WorktreeOccEngine(deliver)
engine.batch_init(repo, branch=branch, run_id="physical", slices=[
    dict(slice_id="one", scope={"allowed": ["one"]}, intent="Edit", verify_cmd="true")])
result = engine.run_slice(repo, "physical", "one")
assert result["ok"], result
if interrupted == "True":
    with patch.object(_verify, "verify", side_effect=KeyboardInterrupt):
        try:
            engine.run_slice(repo, "physical", "one")
        except KeyboardInterrupt:
            assert engine.status(repo, "physical")["run"]["slices"]["one"]["rounds"][-1]["pinned_oid"]
        else:
            raise AssertionError("Expected local verification to be interrupted")
"""
        proc = subprocess.run([sys.executable, "-B", "-c", script, self.repo, branch, str(interrupted)],
                              cwd=self.runtime_dir, capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        args = ("physical", "one")
        before = self.cli("status", "physical")["run"]["slices"]["one"]
        draft = Path(before["wt_real"]) / "one"
        self.assertEqual(draft.read_text(), "original")
        self.publish("--target-sha", current)
        if interrupted:
            self.assertEqual(before["rounds"][-1]["state"], "started")
            with patch.object(self.runtime.runner, "run_turn", side_effect=lambda req, **kw: complete(req, "one")):
                resumed = self.local("run", str(self.repo), *args, "--continue", "--fresh-session")
            self.assertTrue(resumed["ok"])
            self.assertEqual(resumed["dynamic_read_pins"], [])
        else:
            self.cli("recast", *args)
            update = dict(scope=dict(allowed=["one"], protected=[]), verify_cmd="false",
                          edits=[dict(op="create", path="one", new="replacement")])
            self.cli("update-spec", *args, "--patch", json.dumps(update))
            failed = self.cli("run", *args, error=True)
            self.assertTrue(failed["fence_ok"])
            self.assertFalse(failed["verify"]["ok"])
            self.assertEqual(failed["dynamic_read_pins"], [])
        retired = self.cli("status", "physical")["run"]["slices"]["one"]
        self.assertIsNone(retired["workspace_generation"])
        self.assertEqual(retired["retired_workspace"], {key: before[key] for key in ("generation", "base_sha", "head_sha")})
        self.assertFalse(retired["staged_oid"])
        self.publish("--rollback", stable)
        denied = self.cli("run", *args, error=True)
        self.assertIn(denied["reason"], ("JJ_FAILED", "WORKER_GIT_DENY"))
        self.assertFalse(denied["turn"]["started_attempt_ids"])
        self.assertFalse(denied["attempt_states"])
        after = self.cli("status", "physical")["run"]["slices"]["one"]
        self.assertEqual(after["attempts_used"], retired["attempts_used"])
        self.assertEqual(draft.read_text(), "original")
        self.publish("--target-sha", current)
        tip = self.submit_and_wait(branch, "done", "true")["landed_oid"]
        review_for_merge(self, self.repo, branch, tip)
        self.local("merge-main", str(self.repo), branch, tip)
        collected = self.local("gc", str(self.repo), "--apply")
        self.assertIn(before["wt_real"], collected["removed_clones"], collected)
        self.assertFalse(draft.parent.exists())

    def test_interrupted_context_and_legacy_submission_across_cutover(self):
        if not (REPO_ROOT / ".git").exists():
            self.skipTest("Source export has no Git history")
        self.paths(self.home)
        current = "a" * 40
        stable, = STABLE_RELEASES
        build_release_snapshot(REPO_ROOT, self.releases, current)
        self.publish("--target-sha", current)
        self.repo = self.tmp / "project"
        self.init_repo(self.repo)
        branch = "feat/context"
        self.cli("branch", "--branch", branch, "--goal", "Recover", "--gate", "true")
        ticket, = self.runtime.occ.submit(
            self.repo, branch=branch, request_id="context",
            slices=[dict(slice_id="one", spec=SliceSpec("Edit", "true", SliceScope(("one",))))],
        ).tickets
        bindings = {}

        def interrupt(request, *, request_id):
            key = request.budget.attempt_id
            binding = PoolBinding("pool", "thread", key, request.lease_id, request.generation)
            bindings[key] = binding
            request.on_pool_binding(binding)
            request.confirm_start(key)
            if request.session_id:
                raise KeyboardInterrupt
            record_stop(self.cfg_dir, request_id, key, binding)
            return TurnResult(True, 0, worker_state="need_context", session_id="thread",
                              reads=(ContextRead("README.md", 1, 1),))

        with patch.object(self.runtime.runner, "run_turn", interrupt), self.assertRaises(KeyboardInterrupt):
            self.runtime.occ.run_job(self.repo, lease_id=ticket.lease_id, generation=ticket.generation)
        self.publish("--rollback", stable, pending=True)
        self.assertEqual(self.runtime_dir.resolve(), self.releases / current / "bbx-runtime")
        self.assertEqual(self.runtime.occ.open_leases(self.repo, branch)[0].state, "UNKNOWN")
        child = ticket.attempt_id + ":ctx1"
        record_stop(self.cfg_dir, ticket.request_id, child, bindings[child])
        self.publish("--rollback", stable)
        self.assertEqual(self.cli("abort", "--branch", branch, "--lease-id", ticket.lease_id)["state"], "ABORTED")
        self.assertFalse(list((self.cfg_dir / "context-leases").glob("*.json")))

        # Use the stable submit, export, audit and settlement code with an isolated draft fixture.
        script = """
from pathlib import Path
import sys
from unittest.mock import patch
from assembly.container import build_runtime
from boxes.worktree_occ import _jj_backend
from contracts.ports.runner_contract import DeliverableItem, TurnResult
from contracts.ports.worktree_contract import SliceScope, SliceSpec

repo, branch, draft, lease_id = sys.argv[1:]
draft = Path(draft)
draft.mkdir()
runtime = build_runtime()
patch.object(_jj_backend, "require_version").start()
patch.object(_jj_backend, "_create_workspace", return_value={}).start()
patch.object(_jj_backend, "inspect_worker_binding", return_value=(draft, draft.parent)).start()
patch.object(_jj_backend, "inspect_worker", return_value=draft).start()

replay = runtime.occ.submit(repo, branch=branch, request_id="context",
    slices=[dict(slice_id="one", spec=SliceSpec("Edit", "true", SliceScope(("one",))))])
assert replay.replayed and replay.tickets[0].lease_id == lease_id, replay
name = "legacy"
def deliver(request, *, request_id):
    (draft / name).write_text("legacy")
    return TurnResult(True, 0, worker_state="completed", deliverables=(DeliverableItem(name, "add"),))

runtime.runner.run_turn = deliver
ticket, = runtime.occ.submit(
    repo, branch=branch, request_id="legacy",
    slices=[dict(slice_id="old", spec=SliceSpec("Edit", "true", SliceScope(("legacy",))))],
).tickets
result = runtime.occ.run_job(repo, lease_id=ticket.lease_id, generation=ticket.generation)
assert result["ok"], result
from boxes.worktree_occ import _git
for name in ("staged", "pending", "recasting", "rebasing", "reverified"):
    run = runtime.occ.batch_init(repo, branch=branch, run_id=name, slices=[
        dict(slice_id="old", scope={"allowed": [name]}, intent="Edit", verify_cmd="true")])["run"]
    if name == "recasting":
        path = Path(run["slices"]["old"]["wt_real"])
        path.mkdir(parents=True)
        (path / "draft").write_text("preserve")
        with patch.object(_jj_backend, "rebuild", side_effect=KeyboardInterrupt):
            try:
                runtime.occ.recast_slice(repo, name, "old", reason="damaged")
            except KeyboardInterrupt:
                assert runtime.occ.status(repo, name)["run"]["slices"]["old"]["pending_recast"]
    else:
        publish = _git.publish_ref
        def interrupt(repo, ref, oid):
            publish(repo, ref, oid)
            if name == "pending" and ref == _git.staged_ref(name, "old"):
                raise KeyboardInterrupt
        with patch.object(_git, "publish_ref", interrupt):
            try:
                result = runtime.occ.run_slice(repo, name, "old", auto_stage=name != "reverified")
                if name == "reverified":
                    checked = runtime.occ.reverify_slice(repo, name, "old")
                    assert checked["ok"] and "runner_authority" not in checked, checked
                else:
                    assert result["staged"], result
            except KeyboardInterrupt:
                assert runtime.occ.status(repo, name)["run"]["slices"]["old"]["pending_stage"]
        if name == "rebasing":
            path = Path(run["slices"]["old"]["wt_real"])
            path.mkdir(parents=True)
            (path / "draft").write_text("preserve")
            _git.git(run["child_wt"], "commit", "--allow-empty", "-m", "Advance")
            with patch.object(_jj_backend, "rebuild", side_effect=KeyboardInterrupt):
                try:
                    runtime.occ.run_slice(repo, name, "old", rebase_target=True)
                except KeyboardInterrupt:
                    assert runtime.occ.status(repo, name)["run"]["slices"]["old"]["pending_rebase"]
                    assert not _git.ref_oid(repo, _git.staged_ref(name, "old"))
failed = runtime.occ.submit(repo, branch=branch, request_id="unready", run_id="unready", slices=[
    dict(slice_id="old", scope={"allowed": ["unready"]}, intent="Retry", verify_cmd="true")])
runtime.occ.handoff_camp(repo, failed, failure="JOB_HOST_START_FAILED")
print(ticket.lease_id)
"""
        proc = subprocess.run([sys.executable, "-B", "-c", script, self.repo, branch, self.tmp / "draft", ticket.lease_id],
                              cwd=self.runtime_dir, capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.publish("--target-sha", current)
        replay = self.runtime.occ.submit(self.repo, branch=branch, request_id="legacy", slices=[
            dict(slice_id="old", spec=SliceSpec("Edit", "true", SliceScope(("legacy",))))])
        self.assertTrue(replay.replayed)
        self.assertEqual(replay.tickets[0].lease_id, proc.stdout.strip())
        legacy = self.cli("wait", "--branch", branch, "--lease-ids", proc.stdout.strip(), "--timeout-sec", "0",
                          error=True)
        self.assertEqual((legacy["state"], legacy["reason"]), ("ESCALATED", "CANDIDATE_REBUILD_REQUIRED"))
        run = self.cli("status", legacy["run_id"])["run"]
        self.assertNotIn("dynamic_read_pins", run["slices"]["old"]["rounds"][0])
        target = Path(run["child_wt"]) / "legacy"
        self.assertFalse(target.exists())
        update = dict(scope=dict(allowed=["legacy"], protected=[]),
                      edits=[dict(op="create", path="legacy", new="rebuilt")])
        self.cli("update-spec", legacy["run_id"], "old", "--patch", json.dumps(update))
        self.cli("run", legacy["run_id"], "old", "--auto-stage")
        self.cli("land-batch", legacy["run_id"], "--handoff")
        self.assertEqual(target.read_text(), "rebuilt")
        patch_spec = dict(scope=dict(allowed=["reverified"], protected=[]),
                          edits=[dict(op="create", path="reverified", new="fresh")])
        self.cli("update-spec", "reverified", "old", "--patch", json.dumps(patch_spec))
        self.publish("--rollback", stable)
        denied = self.cli("reverify", "reverified", "old", "--auto-stage", error=True)
        self.assertEqual(denied["code"], "NO_COMPLETED_CANDIDATE")
        self.publish("--target-sha", current)
        self.cli("run", "reverified", "old", "--auto-stage")
        self.cli("land-batch", "reverified")
        self.assertEqual((target.parent / "reverified").read_text(), "fresh")
        for name in ("staged", "pending", "recasting", "rebasing", "unready"):
            with self.subTest(name=name):
                before = self.cli("status", name)["run"]["slices"]["old"]
                self.cli("recast", name, "old")
                after = self.cli("status", name)["run"]["slices"]["old"]
                self.assertTrue(after["ready"])
                self.assertEqual(after["rounds"], before["rounds"])
                self.assertIsNone(after["pending_recast"])
                self.assertIsNone(after["pending_rebase"])
                self.assertIsNone(after["pending_stage"])
                self.assertIsNone(after["staged_oid"])
                if name == "rebasing":
                    self.assertEqual(after["recasts"][-1]["abandoned_rebase"], before["pending_rebase"])
                    self.assertEqual((Path(before["wt_real"]) / "draft").read_text(), "preserve")
                elif name == "recasting":
                    self.assertEqual(after["recasts"][-1], before["pending_recast"])
                    self.assertEqual((Path(before["wt_real"]) / "draft").read_text(), "preserve")
                elif name == "unready":
                    self.assertFalse(before["ready"])
                    self.assertEqual(after["recovery"], before["lease"])
                else:
                    self.assertEqual(after["recasts"][-1]["old_staged_oid"], before["head_sha"])
                patch_spec = dict(scope=dict(allowed=[name], protected=[]),
                                  edits=[dict(op="create", path=name, new="fresh")])
                self.cli("update-spec", name, "old", "--patch", json.dumps(patch_spec))
                self.cli("run", name, "old", "--auto-stage")
                self.cli("land-batch", name)
                self.assertEqual((target.parent / name).read_text(), "fresh")

    def test_stable_round_trip(self):
        self.assertEqual(STABLE_RELEASES, ("3a2f9d53a8a7c4eef1735763785249425c3a2826",))
        if not (REPO_ROOT / ".git").exists():
            self.skipTest("Source export has no Git history")
        head = git(REPO_ROOT, "rev-parse", "HEAD").stdout.strip()
        for stable in STABLE_RELEASES:
            with self.subTest(stable=stable):
                root = self.tmp / stable
                root.mkdir()
                with patch.dict(os.environ, sandbox_env(root), clear=True):
                    self.paths(root / "home")
                    self.cfg, self.logs = root / "cfg", root / "logs"
                    self.runtime = build_runtime(config_dir=self.cfg, log_dir=self.logs)
                    self.repo = root / "repo"
                    self.init_repo(self.repo)
                    try:
                        self.round_trip(head, stable)
                    finally:
                        reap_sandbox(root)

    def round_trip(self, head, stable):
        self.publish("--target-sha", head)
        self.seed()
        self.transcript = self.repo.parent / "transcript.jsonl"
        self.response(0)
        self.hooks()
        self.check_keys(1)
        sha = self.merge_args["verified_sha"]
        self.merge_hook("lower-first", sha)
        self.check_keys(1, sessions=2)
        events = self.logs / "events"
        self.check_index(events)
        self.assertEqual((self.releases / stable).exists(), head == stable)
        self.publish("--rollback", stable)
        self.check_lock_cleanup(self.ticket, sharded=True)
        self.recover()
        replay = self.cli("merge-main", self.merge_args["branch"], sha)
        self.assertEqual(replay["preflight_event_id"], self.merge_id)
        self.response(1)
        rows = ledger_rows(self.logs)
        self.hooks()
        self.merge_hook("lower-first", sha)
        self.assertEqual(len(ledger_rows(self.logs)), len(rows) + 1)
        self.check_keys(2, sessions=2)
        self.check_index(events)
        self.merge_hook("stable-first", sha.upper())
        self.check_merge_sessions(sha)
        self.check_index(events)
        self.check_keys(2, sessions=3)

        legacy = crash_before_connect(self.runtime_dir, self.repo, self.branch, self.cfg, self.logs, legacy=True)
        stale = self.releases / ("b" * 40)
        stale.mkdir()
        self.publish("--target-sha", head)
        snapshots = {p.name for p in self.releases.iterdir() if p.is_dir() and not p.is_symlink()}
        self.assertEqual(snapshots, {head, stable})
        rows = ledger_rows(self.logs)
        self.hooks()
        for session in ("stable-first", "lower-first"):
            self.merge_hook(session, sha.upper())
            self.merge_hook(session, sha)
        self.assertEqual(ledger_rows(self.logs), rows)
        self.check_merge_sessions(sha)
        self.check_keys(2, sessions=3)
        self.check_index(events)
        self.check_lock_cleanup(legacy, sharded=True)
        self.check_legacy_authorization(legacy)
        self.collect()

    def check_lock_cleanup(self, ticket, *, sharded):
        state = self.repo / ".git/bbx"
        rid, sid = ticket["run_id"], ticket["slice_id"]
        for kind, stem, key, width in (("runs", rid, rid, 2), ("slices", f"{rid}__{sid}", f"{rid}\0{sid}", 16)):
            directory = state / kind
            if sharded:
                directory = state / "locks" / kind / sha256(key.encode()).hexdigest()[:width]
            self.assertTrue((directory / (stem + ".lock")).is_file())
            orphan = directory / ("gone.lock" if kind == "runs" else "gone__s1.lock")
            with file_lock(orphan):
                self.assertNotIn(str(orphan), [r["path"] for r in self.cli("gc")["locks"] if r["reclaimable"]])
            self.assertIn(str(orphan), [r["path"] for r in self.cli("gc")["locks"] if r["reclaimable"]])
            self.assertIn(str(orphan), self.cli("gc", "--apply")["removed_locks"])
            self.assertFalse(orphan.exists())

    def test_missing_authority_keeps_charge(self):
        self.repo = self.tmp / "project"
        self.init_repo(self.repo)
        branch = "feat/history"
        self.local("branch", str(self.repo), "--branch", branch, "--goal", "Recover", "--gate", "true")
        ticket = crash_before_connect(REPO_ROOT, self.repo, branch, self.cfg_dir, self.log_dir)
        path = self.repo / ".git/bbx/runs" / (ticket["run_id"] + ".json")
        run = json.loads(path.read_bytes())
        run["slices"]["worker"]["rounds"][0].pop("runner_authority")
        path.write_text(json.dumps(run))
        stopped = self._local_bbx(self.runtime, "abort", str(self.repo), "--branch", branch,
                                  "--lease-id", ticket["lease_id"], expected_code=1)
        self.assertEqual(stopped["state"], "UNKNOWN")
        self.check_charge(path, ticket, 1, "authorized")

    def check_charge(self, path, ticket, used, state):
        item = json.loads(path.read_bytes())["slices"][ticket["slice_id"]]
        self.assertEqual(item["attempts_used"], used)
        self.assertEqual(item["rounds"][-1]["attempt_states"], {ticket["attempt_id"]: state})

    def check_legacy_authorization(self, ticket):
        path = self.repo / ".git/bbx/runs" / (ticket["run_id"] + ".json")
        item = json.loads(path.read_bytes())["slices"][ticket["slice_id"]]
        self.assertEqual(item["rounds"][0]["runner_authority"]["protocol"], 2)
        self.assertIsNone(item["lease"]["pool_instance_id"])
        self.check_charge(path, ticket, 1, "authorized")
        stopped = self.cli("abort", "--branch", self.branch, "--lease-id", ticket["lease_id"])
        self.assertEqual(stopped["state"], "ABORTED")
        self.check_charge(path, ticket, 0, "unused")

    def check_index(self, events):
        for daily in events.glob("*.jsonl"):
            sidecar = events / f".{daily.name}.keys-v2"
            checksum, payload = sidecar.read_bytes().split(b"\n", 1)
            self.assertEqual(checksum.decode(), sha256(payload).hexdigest())
            index = json.loads(payload)
            self.assertEqual(index["version"], 2)
            self.assertEqual(index["offset"], daily.stat().st_size)
            keys, refs = {}, {}
            for row in map(json.loads, daily.read_bytes().splitlines()):
                event = row["event_id"]
                refs.setdefault(event, event)
                if "idempotency_key" in row:
                    keys.setdefault(row["idempotency_key"], event)
                if ref := row.get("preflight_event_id"):
                    if ref.startswith("merge_sess_"):
                        ref = ref[:-12] + ref[-12:].lower()
                    refs.setdefault(ref, event)
            self.assertEqual(index["keys"], keys)
            self.assertEqual(index["refs"], refs)

    def recover(self):
        status = self.cli("status")
        self.assertEqual(status["total_runs"], 4)
        self.assertEqual(status["merges"][0]["verified_sha"], self.merge_args["verified_sha"])
        leases = {row["lease_id"]: row["state"] for branch in status["branches"] for row in branch["open_leases"]}
        lease_id = self.ticket["lease_id"]
        self.assertEqual(leases[lease_id], "UNKNOWN")
        failed = self.cli("status", self.failed_run)["run"]
        self.assertEqual(failed["slices"]["s1"]["lease"]["state"], "ESCALATED")
        turn = failed["slices"]["s1"]["rounds"][0]["turn"]
        self.assertEqual(turn["deliverables"], [{"op": "add", "path": "failed", "from_path": None}])
        for rid, code in ((self.ticket["run_id"], "LEASE_REQUIRED"), (self.failed_run, "WORKER_GIT_DENY"),
                          ("virtual", "WORKER_GIT_DENY")):
            with self.subTest(run_id=rid):
                before = self.cli("status", rid)["run"]["slices"]["s1"]
                self.assertTrue(before["ready"])
                worker = Path(before["wt_real"])
                self.assertFalse(worker.exists())
                denied = self.cli("run", rid, "s1", error=True)
                if code == "LEASE_REQUIRED":
                    self.assertEqual(denied["code"], code, denied)
                else:
                    self.assertEqual(denied["reason"], code, denied)
                    self.assertFalse(denied["turn"]["started_attempt_ids"])
                    self.assertFalse(denied["attempt_states"])
                after = self.cli("status", rid)["run"]["slices"]["s1"]
                self.assertEqual(after["attempts_used"], before["attempts_used"])
                self.assertEqual(len(after["rounds"]), len(before["rounds"]) + int(code == "WORKER_GIT_DENY"))
                self.assertFalse(worker.exists())
        aborted = self.cli("abort", "--branch", self.branch, "--lease-id", lease_id)
        self.assertEqual(aborted["state"], "ABORTED")
        replay = self.cli("submit", *self.args)
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["tickets"], [self.ticket])
        conflict = self.cli("submit", *self.args[:-1], "Different intent", error=True)
        self.assertEqual(conflict["code"], "REQUEST_CONFLICT")

    def response(self, step):
        with self.transcript.open("a", encoding="utf-8") as stream:
            print(json.dumps(dict(type="PLANNER_RESPONSE", step_index=step, created_at="2026-12-15T01:15:07Z")),
                  file=stream)

    def hook(self, event, conversation="rollback-test", **fields):
        payload = dict(conversationId=conversation, cwd=str(self.repo), workspace=str(self.repo),
                       transcriptPath=str(self.transcript), artifactDirectoryPath=str(self.repo.parent), **fields)
        proc = subprocess.run(
            [sys.executable, "-B", str(self.runtime_dir / "runtime/runtime_hook.py"), "--event", event],
            input=json.dumps(payload), text=True, capture_output=True, timeout=15, cwd=self.runtime_dir,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def merge_hook(self, conversation, sha):
        args = dict(self.merge_args, verified_sha=sha)
        self.hook("PostToolUse", conversation, toolCall=dict(name="bbx-runtime_bbx_bbx_merge_main", args=args))

    def hooks(self):
        self.hook("Stop", lastUserInput="/plan")
        self.merge_hook("rollback-test", self.merge_args["verified_sha"].upper())
        error = dict(ok=False, truncated=True, exit_code=19, preflight_event_id=self.merge_id)
        self.hook("PostToolUse", toolCall=dict(name="bbx-runtime_bbx_bbx_exec", args=dict(repo=str(self.repo))),
                  toolResult=dict(isError=True, content=[dict(type="text", text=json.dumps(error))]))

    def check_merge_sessions(self, sha):
        keys = [row["idempotency_key"] for row in ledger_rows(self.logs)
                if row.get("idempotency_key", "").startswith("merge_sess_")]
        self.assertCountEqual(keys, [f"merge_sess_{session}_{sha[:12]}"
                                     for session in ("rollback-test", "lower-first", "stable-first")])

    def check_keys(self, count, sessions=1):
        rows = ledger_rows(self.logs)
        self.assertFalse(any(r.get("preflight_event_id", "").startswith(SYNTHETIC_PREFIXES) for r in rows))
        keys = [r["idempotency_key"] for r in rows if "idempotency_key" in r]
        for prefix in SYNTHETIC_PREFIXES:
            expected = sessions if prefix in ("merge_sess_", "sess_ptr_") else 1
            self.assertEqual(sum(ref.startswith(prefix) for ref in keys), expected, prefix)
        for phase in ("reserve", "finish"):
            self.assertEqual(keys.count(f"{self.ticket['attempt_id']}:{phase}"), 1)
        responses = [r["idempotency_key"] for r in rows if r["action"] == "agy_response"]
        self.assertEqual(len(responses), count)
        self.assertEqual(len(set(responses)), count)

    def collect(self):
        ref = "refs/bbx/rollback/orphan"
        git(self.repo, "update-ref", ref, "HEAD")
        dry = self.cli("gc")
        self.assertIn(ref, [r["ref"] for r in dry["refs"] if r["reclaimable"]])
        git(self.repo, "show-ref", "--verify", ref)
        self.assertIn(ref, self.cli("gc", "--apply")["removed_refs"])
        self.assertEqual(git(self.repo, "show-ref", "--verify", "--quiet", ref, check=False).returncode, 1)
        for path, data in (self.proofs | self.tombstones).items():
            self.assertEqual(path.read_bytes(), data)
