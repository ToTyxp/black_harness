"""Exercise workspace identity, archival and recovery across dirty rollbacks."""

from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch
from uuid import uuid4

from assembly._defaults import STABLE_RELEASES
from assembly.runtime_hook import handle_pre_tool_use
from boxes.worktree_occ import _candidate_tree, _legacy_jj_gc
from contracts.ports.runner_contract import StopConfirmation
from contracts.ports.worktree_contract import STATUS_RUNS_LIMIT
from contracts.primitives.runtime_env import lead_binding_key
from tests.assembly._assembly_test_base import REPO_ROOT, review_for_merge
from tests.assembly._dirty_rollback_base import _DirtyRollbackBase
from tests.assembly.fixtures import change, git
from tests.contracts._occ_test_base import OccTestBase, complete
from vocab import WORKTREE_ROOT_PREFIX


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
        current = self.publish_current()
        stable, = STABLE_RELEASES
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
        current = self.publish_current()
        stable, = STABLE_RELEASES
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
