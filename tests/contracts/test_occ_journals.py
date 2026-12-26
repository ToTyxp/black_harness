"""Crash recovery and compatibility at OCC publication boundaries."""

from dataclasses import replace
from hashlib import sha256
import json
import os
import shutil
from pathlib import Path
from unittest.mock import patch

from boxes.worktree_occ import WorktreeOccEngine, _gc, _git, _jj_backend as jj, _landing, _lease_state, _records
from boxes.worktree_occ._state import read_json, write_json
from contracts.ports.worktree_contract import STATUS_RUNS_LIMIT, BranchContract
from contracts.primitives.atomic_io import try_lock_existing
from tests._support.lease import LeaseKernelBase, spec
from tests.contracts._occ_test_base import OccTestBase, DEFAULT_VERIFY_CMD
from vocab import BbxError


class StateExam(OccTestBase):
    def test_workspace_identity_and_empty_read_have_no_side_effects(self):
        state = self.repo_state
        with self.assertRaises(BbxError):
            WorktreeOccEngine(self.unexpected_worker).active_branch(self.repo, "missing")
        self.assertFalse(state.root.exists())
        path = state.root / "workspace_id"
        path.parent.mkdir()
        key = "Moved_repo-123456"
        path.write_text(key)
        self.assertTrue(self.repo_state.workspace_root.name.endswith(key))
        path.write_text("../" + key)
        with self.assertRaises(BbxError) as invalid:
            _git.repository(self.repo)
        self.assertEqual(invalid.exception.code, "BAD_STATE_RECORD")
        path.unlink()
        path.symlink_to("missing")
        with self.assertRaises(BbxError) as unsafe:
            _git.repository(self.repo)
        self.assertEqual(unsafe.exception.code, "BAD_STATE_RECORD")

    def test_move_repairs_children_and_copy_cannot_claim_workspace(self):
        engine = WorktreeOccEngine(self.unexpected_worker)
        contract = BranchContract(goal="Delivery")
        engine.branch_configure(self.repo, "delivery", contract)
        state = self.repo_state
        child = engine.resolve_child_worktree(self.repo, "delivery").child_wt
        binding = state.workspace_root / ".bbx-workspace.json"
        key = sha256(os.fsencode(state.common)).hexdigest()[:16]
        self.assertEqual((state.root / "workspace_id").read_text().strip(), key)
        self.assertEqual(read_json(binding)["workspace_id"], key)
        copy = shutil.copytree(self.repo, self.root / "copy")
        paths = set(copy.rglob("*"))
        self.assertIsNone(engine.resolve_child_worktree(copy, "delivery"))
        for read in (engine.status, engine.gc, lambda repo: engine.active_branch(repo, "delivery")):
            with self.assertRaises(BbxError) as conflict:
                read(copy)
            self.assertEqual(conflict.exception.code, "WORKSPACE_ROOT_CONFLICT")
        self.assertEqual(set(copy.rglob("*")), paths)
        with self.assertRaises(BbxError) as conflict:
            engine.branch_configure(copy, "delivery", contract)
        self.assertEqual(conflict.exception.code, "WORKSPACE_ROOT_CONFLICT")
        owner = read_json(binding)
        binding.unlink()
        self.assertIsNone(engine.resolve_child_worktree(copy, "delivery"))
        with self.assertRaises(BbxError) as incomplete:
            engine.gc(copy, apply=True)
        self.assertEqual(incomplete.exception.code, "WORKSPACE_ROOT_CONFLICT")
        self.assertFalse(binding.exists())
        write_json(binding, owner)
        self.repo = self.repo.rename(self.root / "renamed")
        engine.branch_configure(self.repo, "delivery", contract)
        self.assertEqual(self.repo_state.workspace_root, state.workspace_root)
        self.assertEqual(read_json(binding)["common_git"], str(self.repo / ".git"))
        self.assertEqual(_git.repository(child)[0], self.repo)
        self.assertEqual(_git.line(self.repo, "config", "core.repositoryformatversion"), "0")

    def test_lock_shards_disambiguate_identical_slice_stems(self):
        state = self.repo_state
        with state.slice_lock("a__b", "c"), state.slice_lock("a", "b__c"):
            paths = list((state.root / "locks/slices").glob("*/a__b__c.lock"))
            self.assertEqual({p.parent.name for p in paths},
                             {sha256(key).hexdigest()[:16] for key in (b"a__b\0c", b"a\0b__c")})

        runs = [{"run_id": rid, "instance_id": rid, "slices": {sid: {}}}
                for rid, sid in (("a__b", "c"), ("a", "b__c"))]
        with state.slice_lock("a", "b__c"):
            self.assertEqual(_gc._locks(state, runs)[0], {"a"})

    def test_enumeration_errors_and_reverse_lock_order_fail_closed(self):
        state = self.repo_state
        with patch.object(os, "scandir", side_effect=PermissionError), self.assertRaises(BbxError) as denied:
            state.records("runs")
        self.assertEqual(denied.exception.code, "BAD_STATE_RECORD")
        with state.slice_lock("batch", "one"), state.instance_jj_lock("inst_x"):
            with state.instance_jj_lock("inst_x"):
                with self.assertRaises(BbxError) as reverse, state.run_lock("batch"):
                    self.fail("acquired run lock while holding graph lock")
                self.assertEqual(reverse.exception.code, "LOCK_ORDER_VIOLATION")

    def test_graph_journal_accepts_only_the_immediate_successor(self):
        path = self.root / "graph.json"
        write_json(path, {"expected_op_id": "before"})
        with patch.object(jj, "_jj", side_effect=["before", KeyboardInterrupt]), self.assertRaises(KeyboardInterrupt):
            jj._mutate(self.root, path, "git", "import")
        self.assertEqual(read_json(path)["pending_op"], {"parent_op_id": "before", "args": ["git", "import"]})
        with patch.object(jj, "_jj", side_effect=["after", "after\nother"]), self.assertRaises(BbxError) as err:
            jj._require_operation(self.root, path)
        self.assertEqual(err.exception.code, "JJ_OP_CONFLICT")
        with patch.object(jj, "_jj", side_effect=["after", "after\nbefore"]):
            jj._require_operation(self.root, path)
        self.assertEqual(read_json(path), {"expected_op_id": "after"})

    def test_review_open_repairs_only_published_twin(self):
        engine = WorktreeOccEngine(self.unexpected_worker)
        engine.branch_configure(self.repo, "delivery", BranchContract(goal="Delivery"))
        archive = Path(self.approve_delivery(engine).out_path)
        pending = archive.with_name("." + archive.name + ".pending")
        os.link(archive, pending)
        with engine.open_branch_review(self.repo, "delivery"):
            self.assertEqual(archive.stat().st_nlink, 1)
            self.assertFalse(pending.exists())
        pending.write_text("different inode")
        with engine.open_branch_review(self.repo, "delivery"):
            self.assertTrue(pending.exists())


class ArchivedLeaseExam(LeaseKernelBase):
    @patch.object(jj, "require_version")
    def test_committed_request_survives_unwritable_indexes_and_replays_once(self, _version):
        state = self.repo_state
        index = state.request_path("retry")
        with (patch.object(type(state), "index_request", side_effect=PermissionError),
              patch.object(_lease_state, "_write_lease_index", side_effect=OSError)):
            first = self.submit("retry", spec("one"))
            self.assertFalse(first.replayed)
            self.assertEqual(first.lease_index_warning, "OSError REQUEST_INDEX_WRITE_FAILED:PermissionError")
            self.assertFalse(index.exists())
            self.assertEqual(self.submit("retry", spec("one")), replace(first, replayed=True))
            self.check_error("REQUEST_CONFLICT", self.submit, "retry", spec("other"))
        self.assertEqual(self.submit("retry", spec("one")), replace(first, replayed=True, lease_index_warning=None))
        request = state.run(first.run_id)["request"]
        self.assertEqual(read_json(index), request)
        self.check_error("REQUEST_CONFLICT", state.index_request, {**request, "sha256": "0" * 64})
        self.assertEqual(read_json(index), request)

    @patch.object(jj, "require_version")
    def test_archived_request_replays_without_resurrecting_run(self, _version):
        receipt = self.submit("Repeat", spec("one"))
        state = self.repo_state
        hot = state.subdir("runs") / f"{receipt.run_id}.json"
        cold = state.archive("runs") / hot.name
        cold.parent.mkdir(parents=True)
        hot.rename(cold)
        original = cold.read_bytes()
        projection = state.subdir("leases") / f"{receipt.run_id}+one.json"
        projection.unlink()

        indexed = state.subdir("requests") / f"{sha256(b'Repeat').hexdigest()}.json"
        self.assertEqual(read_json(indexed), read_json(cold)["request"])
        indexed.unlink()
        with self.subTest("no request index"):
            self.assertEqual(self.submit("Repeat", spec("one")), replace(receipt, replayed=True))
        with self.subTest("disjoint scope without request index"):
            self.check_error("REQUEST_CONFLICT", self.submit, "Repeat", spec("other"))
        self.assertFalse(state.records("runs"))
        self.assertEqual(cold.read_bytes(), original)
        self.assertFalse(projection.exists())
        self.assertFalse(indexed.exists())
        self.assertEqual(self.engine.status(self.repo, receipt.run_id)["run"]["run_id"], receipt.run_id)

        # A run-backed replay checks the full batch. An independent index takes precedence.
        run = state.run(receipt.run_id)
        write_json(cold, {**run, "planned_slices": ["one", "missing"]})
        self.check_error("INVALID_JOB_RECEIPT", self.submit, "Repeat", spec("one"))
        key = sha256(b"Repeat").hexdigest()
        write_json(state.subdir("requests", create=True) / f"{key}.json", run["request"])
        self.assertEqual(self.submit("Repeat", spec("one")), replace(receipt, replayed=True))
        self.check_error("REQUEST_CONFLICT", self.submit, "Repeat", spec("other"))
        self.assertFalse(hot.exists())
        self.assertFalse(projection.exists())
        self.assertTrue(state.run_name_taken(receipt.run_id.upper()))
        names = state.archive("run-names")
        names.mkdir()
        write_json(names / "reserved.json", {"run_id": "Reserved"})
        self.check_error("RUN_ID_CASE_CONFLICT", self.init, self.engine, "other", run_id="RESERVED")

    @patch.object(jj, "require_version")
    def test_hot_scopes_wait_and_status_skip_old_archives(self, _version):
        receipt = self.submit("live", spec("one"))
        state = self.repo_state
        cold = state.archive("runs", create=True)
        old = cold / "old.json"
        old.touch()
        os.utime(old, ns=(1, 1))
        for number in range(2000):
            os.link(old, cold / f"old{number}.json")
        ticket, = receipt.tickets
        self.assertEqual(self.wait(ticket.lease_id)["pending"], [ticket.lease_id])
        binding = self.engine.resolve_child_worktree(self.repo, "delivery")
        self.assertEqual(binding.active_worker_scopes, (("src/one.txt",),))
        run = state.run(receipt.run_id)
        for number in range(STATUS_RUNS_LIMIT):
            rid = f"recent{number}"
            write_json(cold / f"{rid}.json", {**run, "run_id": rid, "merged_verified_sha": self.base,
                                               "slices": {}, "planned_slices": []})
        status = self.engine.status(self.repo)
        self.assertEqual(status["total_runs"], 2002 + STATUS_RUNS_LIMIT)
        self.assertEqual(len(status["runs"]), STATUS_RUNS_LIMIT)
        self.assertEqual(status["runs"][0]["run_id"], receipt.run_id)

    def test_gc_moves_delegation_only_after_both_merges(self):
        opened = self.engine.open_delegation(self.repo, branch="delivery", deputy_id="api", goal="API",
                                             gate=DEFAULT_VERIFY_CMD, allow=["app/[locale]/**"])
        self.engine.merge_branch(self.repo, opened["child_branch"], self.base)
        state = self.repo_state
        path = _records.delegation_path(state, opened["delegation_id"])
        self.engine.gc(self.repo, apply=True)
        self.assertTrue(path.exists())
        self.approve_delivery(self.engine)
        self.engine.merge_main(self.repo, "delivery", self.base)
        self.engine.gc(self.repo, apply=True)
        self.assertFalse(path.exists())
        self.assertEqual(read_json(state.archive("delegations") / path.name)["state"], "ABSORBED")
        self.assertEqual(self.engine.list_delegations(self.repo, "delivery")[0].state, "ABSORBED")
        binding = self.engine.resolve_child_worktree(self.repo, opened["child_branch"])
        self.assertTrue(binding.registered)
        self.assertEqual(binding.delegation_state, "ABSORBED")

    def test_active_scopes_skip_retained_sealed_deputies(self):
        opened = self.engine.open_delegation(self.repo, branch="delivery", deputy_id="old", goal="Old",
                                             gate=DEFAULT_VERIFY_CMD, allow=["src/**"])
        self.engine.merge_branch(self.repo, opened["child_branch"], self.base)
        self.approve_delivery(self.engine)
        self.engine.merge_main(self.repo, "delivery", self.base)
        self.engine.gc(self.repo, apply=True)
        state = self.repo_state
        cold = state.archive("delegations")
        lease = read_json(cold / (opened["delegation_id"] + ".json"))
        child = _records.child_ref(opened["child_branch"])
        snapshot = read_json(_records.instance_path(state, child))
        self.assertTrue(Path(opened["child_wt"]).is_dir())
        for number in range(2000):
            ref = f"{child}{number}"
            identity = f"inst_dep_{number:032x}"
            key = _records._delegation_id(identity)
            _records.instance_path(state, ref).write_text(json.dumps(dict(
                snapshot, target_ref=ref, instance_id=identity)))
            (cold / f"{key}.json").write_text(json.dumps(dict(
                lease, child_branch=ref.removeprefix("refs/heads/"), child_instance_id=identity, delegation_id=key)))
        self.engine.branch_configure(self.repo, "live", BranchContract(goal="Live"))
        self.engine.open_delegation(self.repo, branch="live", deputy_id="new", goal="New",
                                    gate=DEFAULT_VERIFY_CMD, allow=["live/**"])
        with patch.object(json, "loads", wraps=json.loads) as decode:
            live = self.engine.resolve_child_worktree(self.repo, "live")
            self.assertEqual(live.active_delegation_scopes, (("live/**",),))
            sealed = self.engine.resolve_child_worktree(self.repo, "delivery")
            self.assertEqual(sealed.active_delegation_scopes, ())
            self.assertLess(decode.call_count, STATUS_RUNS_LIMIT)
        self.assertEqual(_records.lookup(state, child + "1999").state, "ABSORBED")

    def test_reopened_parent_skips_retained_deputy_snapshots(self):
        retained = []
        for number in range(6):
            opened = self.engine.open_delegation(self.repo, branch="delivery", deputy_id=f"old{number}",
                                                 goal="Old", gate=DEFAULT_VERIFY_CMD, allow=["src/**"])
            self.engine.merge_branch(self.repo, opened["child_branch"], self.base)
            retained.append(opened)
        self.approve_delivery(self.engine)
        self.engine.merge_main(self.repo, "delivery", self.base)
        self.engine.gc(self.repo, apply=True)
        state = self.repo_state
        self.engine.branch_configure(self.repo, "delivery", BranchContract(goal="Next"), reset=True)
        self.engine.open_delegation(self.repo, branch="delivery", deputy_id="new", goal="New",
                                    gate=DEFAULT_VERIFY_CMD, allow=["live/**"])
        for old in retained:
            child = _records.child_ref(old["child_branch"])
            self.assertEqual(_git.ref_oid(self.repo, child), self.base)
            self.assertTrue(Path(old["child_wt"]).is_dir())
            self.assertEqual(_records.lookup(state, child).state, "ABSORBED")
        with patch.object(json, "loads", wraps=json.loads) as decode:
            reopened = self.engine.resolve_child_worktree(self.repo, "delivery")
            self.assertEqual(reopened.active_delegation_scopes, (("live/**",),))
            self.assertLessEqual(decode.call_count, 6)
        # An atomic replacement cannot inherit the previous snapshot's seal.
        path = _records.instance_path(state, child)
        archived = state.archive("delegation_branches") / path.name
        self.assertTrue(path.samefile(archived))
        write_json(path, read_json(path))
        self.assertFalse(_records.archived_binding(path, archived))
        self.engine.gc(self.repo, apply=True)
        self.assertTrue(path.samefile(archived))

    def test_move_with_submitted_workers_and_interrupted_landing(self):
        retired, = self.submit("retired", spec("retired")).tickets
        self.abort(retired.lease_id)
        state = self.repo_state
        hot = state.subdir("runs") / f"{retired.run_id}.json"
        cold = hot.rename(state.archive("runs", create=True) / hot.name)
        archived_at = cold.stat().st_mtime_ns
        first, second = self.submit("move", spec("one"), spec("two")).tickets
        for ticket in (first, second):
            self.job(ticket.lease_id)
        with self.interrupt_after_advance(), self.assertRaises(KeyboardInterrupt):
            self.wait(first.lease_id)
        old = self.root
        moved = old.rename(old.with_name(old.name + "-moved"))
        self.addCleanup(moved.rename, old)
        self.repo = moved / self.repo.name
        state = self.repo_state
        path = state.subdir("runs") / f"{first.run_id}.json"
        before = path.read_bytes()
        self.engine.status(self.repo)
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(self.wait(first.lease_id)["state"], "ABSORBED")
        self.assertEqual(self.wait(second.lease_id)["state"], "ABSORBED")
        run = state.run(first.run_id)
        child = moved / self.child.relative_to(old)
        self.assertEqual(run["child_wt"], str(child))
        archived = state.archive("runs") / cold.name
        self.assertEqual(archived.stat().st_mtime_ns, archived_at)
        self.assertEqual(read_json(archived)["child_wt"], str(child))
        self.assertFalse((path.parent / cold.name).exists())
        for sid, item in run["slices"].items():
            self.assertEqual((child / f"src/{sid}.txt").read_text(), f"{sid}\n")
            worker = jj.inspect_worker(state, run, item, None)
            self.assertEqual(str(worker), item["wt_real"])
        self.assertFalse(self.engine.gc(self.repo)["warnings"])

    @patch.object(jj, "require_version")
    def test_gc_archives_sealed_requests_outside_the_hot_window(self, _version):
        receipt = self.submit("first", spec("one"))
        self.abort(receipt.tickets[0].lease_id)
        state = self.repo_state
        run = state.run(receipt.run_id)
        self.approve_delivery(self.engine)
        self.engine.merge_main(self.repo, "delivery", self.base)
        index = state.subdir("requests") / f"{sha256(b'first').hexdigest()}.json"
        index.unlink()
        hot = state.subdir("runs") / f"{receipt.run_id}.json"
        os.utime(hot, ns=(1, 1))
        for number in range(STATUS_RUNS_LIMIT):
            state.save_run({**run, "run_id": f"recent{number}", "slices": {}, "planned_slices": []})
        self.engine.gc(self.repo)
        self.assertTrue(hot.exists())
        self.engine.gc(self.repo, apply=True)
        self.assertFalse(hot.exists())
        self.assertEqual(read_json(index), run["request"])
        self.assertEqual(read_json(state.archive("runs") / hot.name), run)
        self.assertEqual(read_json(state.archive("run-names") / hot.name), {"run_id": receipt.run_id})
        self.assertEqual(self.engine.status(self.repo)["total_runs"], STATUS_RUNS_LIMIT + 1)
        with patch.object(type(state), "iter_archived_runs", side_effect=AssertionError):
            self.assertEqual(self.submit("first", spec("one")), replace(receipt, replayed=True))
            self.check_error("REQUEST_CONFLICT", self.submit, "first", spec("different"))

    @patch.object(jj, "require_version")
    def test_hot_worker_supersedes_archived_copy_until_abort(self, _version):
        ticket, = self.submit("first", spec("one")).tickets
        state = self.repo_state
        hot = state.subdir("runs") / f"{ticket.run_id}.json"
        cold = state.archive("runs") / hot.name
        cold.parent.mkdir(parents=True)
        shutil.copyfile(hot, cold)
        original = cold.read_bytes()
        index = state.subdir("leases") / f"{ticket.run_id}+one.json"

        self.check_error("SCOPE_CONFLICT", self.submit, "second", spec("one"))
        self.check_error("OPEN_LEASES", self.engine.merge_main, self.repo, "delivery", self.base)
        self.assertEqual(self.wait(ticket.lease_id)["pending"], [ticket.lease_id])
        binding = self.engine.resolve_child_worktree(self.repo, "delivery")
        self.assertEqual(binding.active_worker_scopes, (("src/one.txt",),))
        status = self.engine.status(self.repo)
        self.assertEqual(status["total_runs"], 1)
        lease, = status["branches"][0]["open_leases"]
        self.assertEqual(lease["lease_id"], ticket.lease_id)
        self.engine.gc(self.repo, apply=True)
        self.assertTrue(index.exists())
        self.assertTrue(state.lock_path(ticket.run_id).exists())
        self.assertTrue(hot.exists())

        self.assertEqual(self.abort(ticket.lease_id)["state"], "ABORTED")
        self.assertEqual(cold.read_bytes(), original)
        os.utime(hot, ns=(1, 1))
        self.assertEqual(state.run(ticket.run_id)["slices"]["one"]["lease"]["state"], "ABORTED")
        status = self.engine.status(self.repo)
        self.assertEqual(status["total_runs"], 1)
        self.assertEqual(status["branches"][0]["open_leases"], [])
        self.assertEqual(self.engine.resolve_child_worktree(self.repo, "delivery").active_worker_scopes, ())
        cold.write_bytes(b"superseded")
        self.assertFalse(self.submit("second", spec("one")).replayed)

    def test_bracket_scope_on_worker_and_delegation(self):
        options = dict(branch="delivery", deputy_id="api", goal="API", gate=DEFAULT_VERIFY_CMD)
        scope = ["app/[locale]/**"]
        with patch.object(jj, "require_version"):
            ticket, = self.submit("locale", spec("one", scope[0])).tickets
        self.abort(ticket.lease_id)
        opened = self.engine.open_delegation(self.repo, allow=scope, **options)
        state = self.repo_state
        hot = _records.delegation_path(state, opened["delegation_id"])
        cold = state.archive("delegations") / hot.name
        cold.parent.mkdir(parents=True)
        write_json(cold, {**read_json(hot), "write_scope": ["app/**"]})
        target = _records.child_ref("delivery--dep-api")
        self.assertEqual(_records.lookup(state, target).write_scope, tuple(scope))
        self.assertEqual(self.engine.list_delegations(self.repo, "delivery"), (_records.lookup(state, target),))
        hot.unlink()
        scope = ["app/**"]
        self.assertEqual(_records.lookup(state, target).write_scope, tuple(scope))
        self.assertEqual(self.engine.list_delegations(self.repo, "delivery"), (_records.lookup(state, target),))
        parent = next(row for row in self.engine.status(self.repo)["branches"] if row["branch"] == "feat/delivery")
        summary, = parent["delegations"]
        self.assertEqual((summary["state"], summary["write_scope"]), ("ACTIVE", tuple(scope)))
        with patch.object(jj, "require_version"):
            self.check_error("SCOPE_CONFLICT", self.submit, "overlap", spec("other", "app/**"))
        self.check_error("SCOPE_CONFLICT", self.engine.open_delegation, self.repo, branch="delivery",
                         deputy_id="other", allow=["app/**"], goal="Other", gate=DEFAULT_VERIFY_CMD)
        self.check_error("OPEN_LEASES", self.engine.merge_main, self.repo, "delivery", self.base)
        self.engine.abort_delegation(self.repo, branch=opened["child_branch"])
        revoked, = self.engine.list_delegations(self.repo, "delivery")
        self.assertEqual(revoked.state, "ABORTED")
        self.assertEqual(read_json(cold)["state"], "ACTIVE")
        self.assertEqual(self.engine.resolve_child_worktree(self.repo, "delivery").active_delegation_scopes, ())

    @patch.object(jj, "require_version")
    def test_creation_reloads_siblings_and_retires_cancelled_workspace(self, _version):
        receipt = self.submit("claim", spec("one"), spec("two"))
        state = self.repo_state
        run = state.run(receipt.run_id)
        item = run["slices"]["one"]
        with patch.object(jj, "_create_workspace") as create:
            self.assertIsNone(jj.create_worker(self.repo, state, run, item, None))
            create.assert_not_called()
        item["claimed"] = True
        item["lease"]["job_pid"] = os.getpid()
        state.save_run(run)

        def create_workspace(*args):
            for path, expected in ((".policy.lock", "acquired"), (state.lock_path(receipt.run_id), "acquired"),
                                   (state.lock_path(receipt.run_id, "one"), "busy"),
                                   (f"jj-locks/{item['lease']['instance_id']}.lock", "busy")):
                with try_lock_existing(state.root / path) as status:
                    self.assertEqual(status, expected)
            latest = state.run(receipt.run_id)
            latest["slices"]["two"]["reported"] = True
            state.save_run(latest)
            return {"worker_ready_ms": 42}

        with patch.object(jj, "_create_workspace", side_effect=create_workspace):
            jj.create_worker(self.repo, state, run, item, None)
        latest = state.run(receipt.run_id)
        self.assertTrue(latest["slices"]["two"]["reported"])
        self.assertTrue(latest["slices"]["one"]["ready"])

        def cancel(*args):
            latest = state.run(receipt.run_id)
            latest["slices"]["two"]["lease"]["state"] = "UNKNOWN"
            state.save_run(latest)
            return {}

        other = latest["slices"]["two"]
        other["claimed"] = True
        state.save_run(latest)
        with patch.object(jj, "_create_workspace", side_effect=cancel), patch.object(jj, "remove_worker") as remove:
            self.assertIsNone(jj.create_worker(self.repo, state, latest, other, None))
            remove.assert_called_once()
        self.assertFalse(state.run(receipt.run_id)["slices"]["two"]["ready"])

    @patch.object(jj, "require_version")
    def test_unpublished_landing_retires_only_the_previous_partial_anchor(self, _version):
        receipt = self.submit("prepared", spec("one"))
        state = self.repo_state
        run = state.run(receipt.run_id)
        after = _git.line(self.repo, "commit-tree", "HEAD^{tree}", "-p", self.base, "-m", "prepared")
        pending = {"target_ref": run["target_ref"], "landed_oid": after, "current_tip": self.base}
        run.update(partial_landed={"landed_oid": self.base}, pending_landing=pending, prepared_oid=after)
        anchor = _landing.prepared_ref(run)
        _git.publish_ref(self.repo, anchor, self.base)
        with state.policy_lock(), state.run_lock(receipt.run_id):
            self.assertFalse(_landing.reconcile_landing(self.repo, state, run))
        self.assertIsNone(_git.ref_oid(self.repo, anchor))
        self.assertNotIn("prepared_oid", state.run(receipt.run_id))

    def test_recovered_publication_reserves_each_staged_scope(self):
        staged = {"staged_oid": "a", "staged_round_id": "r1", "generation": 1, "recovery": {},
                  "rounds": [{"round_id": "r1", "lease_id": "lease", "generation": 1,
                              "spec": {"scope": {"allowed": ["src/**"]}}}]}
        run = {"request": {}, "target_ref": "refs/heads/feat/delivery", "instance_id": "inst_x",
               "run_id": "batch", "slices": {"one": staged, "two": staged}, "pending_landing": None}
        self.check_error("SCOPE_CONFLICT", _lease_state.check_publication, self.repo_state, run)
