"""OCC garbage collection for legacy workspaces, locks and host caches."""

import os
from pathlib import Path
import shutil
from time import time
from unittest.mock import patch

from boxes.worktree_occ import WorktreeOccEngine, _gc, _git, _legacy_jj_gc
from boxes.worktree_occ._state import write_json
from contracts.ports.worktree_contract import BranchContract, STATUS_RUNS_LIMIT
from contracts.primitives.atomic_io import try_lock_existing
from contracts.primitives.runtime_env import resolve_canonical_path
from tests.contracts._occ_gc_base import OccGcBase
from tests.contracts._occ_test_base import command
from vocab import BbxError, COLD_ARCHIVE_RETENTION_SEC, WORKTREE_ROOT_PREFIX


class OccLegacyGcExam(OccGcBase):
    def test_cow_lock_precedes_visibility_and_pool_snapshot(self):
        active = None
        engine = WorktreeOccEngine(self.edit_worker, active_cow_paths=lambda: active)
        with engine.create_cow_sandbox(self.repo) as handle:
            path = handle.checkout.parent
            module = handle.checkout / "go-mod"
            module.mkdir()
            (module / "source.go").touch()
            module.chmod(0o555)
            with try_lock_existing(path / ".cow.lock") as status:
                self.assertEqual(status, "busy")
            active = ()
            engine.gc(self.repo, apply=True)
            self.assertTrue(path.exists())
        for active in (None, (str(handle.checkout),)):
            engine.gc(self.repo, apply=True)
            self.assertTrue(path.exists())
        other = WorktreeOccEngine(self.edit_worker, config_dir=self.home / "other", active_cow_paths=lambda: ())
        other.gc(self.repo, apply=True)
        self.assertTrue(path.exists())
        prefix = path.name.replace("bbx-cow-", ".staging-cow-")
        staging = path.parent / (prefix + "-old")
        staging.mkdir()
        os.utime(staging, (1, 1))
        fresh = path.parent / (prefix + "-new")
        fresh.mkdir()

        def snapshot():
            with try_lock_existing(path / ".cow.lock") as status:
                self.assertEqual(status, "busy")
            return ()

        engine = WorktreeOccEngine(self.edit_worker, active_cow_paths=snapshot)
        engine.gc(self.repo, apply=True)
        self.assertFalse(path.exists())
        handle.mark_stopped()
        self.assertFalse(staging.exists())
        self.assertTrue(fresh.exists())

    def test_stopped_attempt_and_cancelled_unbuilt_workspace_are_stable(self):
        item = {"ready": False, "rounds": [], "lease": {"state": "ABORTED"}}
        self.assertTrue(_gc._stable(item))
        attempt = {"state": "started", "owner_pid": 123, "ended_at": "stopped"}
        item.update(ready=True, rounds=[attempt])
        self.assertFalse(_gc._stable(item))
        del attempt["owner_pid"]
        self.assertTrue(_gc._stable(item))
        item["lease"]["state"] = "UNKNOWN"
        self.assertFalse(_gc._stable(item))

    def test_sharded_and_graph_locks_and_cold_probes(self):
        root = self.repo_state.root
        paths = [root / name for name in ("locks/runs/aa/gone.lock", "locks/slices/bb/gone__x.lock",
                                          "jj-locks/inst_gone.lock")]
        for path in paths:
            path.parent.mkdir(parents=True)
            path.touch()
        probes = self.cache / "bbx-guard"
        cold = probes / "bbx-merge-probe-stale"
        cold.mkdir(parents=True)
        os.utime(cold, (1, 1))
        fresh = probes / "bbx-merge-probe-fresh"
        fresh.mkdir()
        before = set(root.rglob("*"))
        self.engine.gc(self.repo)
        self.assertEqual(before, set(root.rglob("*")))
        self.assertTrue(cold.exists())
        result = self.engine.gc(self.repo, apply=True)
        self.assertEqual(set(result["removed_locks"]), set(map(str, paths)))
        self.assertEqual(result["removed_probes"], [str(cold)])
        self.assertTrue(fresh.exists())

    def test_legacy_draft_reclamation_preserves_untrusted_ignores_and_dirty_files(self):
        item = {"base_sha": self.base, "head_sha": self.base}
        worker = self.root / "draft"
        command(self.repo, "clone", "--quiet", "--no-local", str(self.repo), str(worker))
        self.assertTrue(_legacy_jj_gc.reclaimable(self.repo, worker, item))
        hidden = worker / "src/build"
        hidden.mkdir()
        (hidden / ".gitignore").write_text("*\n")
        (hidden / "payload").touch()
        self.assertFalse(_legacy_jj_gc.reclaimable(self.repo, worker, item))
        shutil.rmtree(hidden)
        (worker / "base.txt").write_text("draft\n")
        self.assertFalse(_legacy_jj_gc.reclaimable(self.repo, worker, item))

    def test_recast_keeps_the_original_draft_identity_and_content_for_gc(self):
        self.init(self.engine, "one")
        result = self.engine.run_slice(self.repo, "batch", "one")
        state = self.repo_state
        run = state.run("batch")
        item = run["slices"]["one"]
        item.update(workspace_generation=1, generation=2, workspace_timing={})
        state.save_run(run)
        name = _legacy_jj_gc.workspace_name(run, item)
        worker = Path(item["wt_real"])
        command(self.repo, "clone", "--quiet", "--no-local", str(self.repo), str(worker))
        draft = worker / "src/one.txt"
        draft.write_bytes(_git.output(self.repo, "show", result["head_sha"] + ":src/one.txt"))
        for _ in range(2):
            self.engine.recast_slice(self.repo, "batch", "one")
            item = state.run("batch")["slices"]["one"]
            self.assertIsNone(item["workspace_generation"])
            self.assertEqual(_legacy_jj_gc.workspace_name(run, item), name)
            self.assertTrue(_legacy_jj_gc.reclaimable(self.repo, worker, item))
        draft.unlink()
        self.assertFalse(_legacy_jj_gc.reclaimable(self.repo, worker, item))
        item["retired_workspace"]["generation"] = item["generation"] + 1
        with self.assertRaises(BbxError) as invalid:
            _legacy_jj_gc.workspace_name(run, item)
        self.assertEqual(invalid.exception.code, "WORKER_GIT_DENY")

    def test_legacy_graph_removal_counts_only_deleted_directories(self):
        state = self.repo_state
        for has_graph, has_journal in ((False, True), (True, True), (False, False)):
            with self.subTest(graph=has_graph, journal=has_journal):
                owner = {"instance_id": "inst_" + "a" * 32}
                graph = _legacy_jj_gc._graph(state, owner)
                journal = _legacy_jj_gc._journal(state, owner, create=True)
                graph.parent.mkdir(parents=True)
                if has_graph:
                    command(graph.parent, "init", "--quiet", "--template=", str(graph))
                if has_journal:
                    write_json(journal, {"expected_op_id": "owned"})
                with (patch.object(_legacy_jj_gc, "_check_store"),
                      patch.object(_legacy_jj_gc, "_operation", return_value="owned"),
                      patch.object(_legacy_jj_gc, "_workspace_names", return_value={"default"})):
                    preview = self.engine.gc(self.repo)
                    self.assertFalse(preview["warnings"])
                    self.assertEqual(preview["removed_graphs"], [])
                    self.assertEqual(graph.is_dir(), has_graph)
                    self.assertEqual(journal.is_file(), has_journal)
                    self.assertTrue(graph.parent.is_dir())
                    if has_graph:
                        with patch.object(_legacy_jj_gc, "rmtree_owned", side_effect=OSError("delete failed")):
                            failed = self.engine.gc(self.repo, apply=True)
                        self.assertTrue(failed["warnings"])
                        self.assertEqual(failed["removed_graphs"], [])
                        self.assertTrue(graph.is_dir())
                        self.assertTrue(journal.is_file())
                    result = self.engine.gc(self.repo, apply=True)
                self.assertFalse(result["warnings"])
                self.assertEqual(result["removed_graphs"], [str(graph)] if has_graph else [])
                self.assertIn(str(graph.parent), result["removed_directories"])
                self.assertFalse(graph.parent.exists())
                self.assertFalse(journal.exists())
                replay = self.engine.gc(self.repo, apply=True)
                self.assertFalse(replay["warnings"])
                self.assertEqual(replay["removed_graphs"], [])
                self.assertNotIn(str(graph.parent), replay["removed_directories"])
                self.assertFalse(graph.parent.exists())
                self.assertFalse(journal.exists())

    def test_legacy_gc_checks_binding_operation_and_entire_batch_before_removal(self):
        legacy = self.repo_state.workspace_root
        state_root = self.repo_state.root
        state_root.mkdir()
        (state_root / "workspace_id").write_text("Moved_repo-123456")
        run = self.init(self.engine, "first", "second")
        state = self.repo_state
        graph = legacy / ".branches" / run["instance_id"] / "branch_jj"
        graph.mkdir(parents=True)
        journal = state.subdir("jj", create=True) / f"{run['instance_id']}.json"
        write_json(journal, {"expected_op_id": "owned"})
        workers = {}
        for sid, item in run["slices"].items():
            worker = legacy / "batch" / f"wt-{sid}"
            worker.mkdir(parents=True)
            workers[sid] = worker
            item["wt_real"] = str(worker)
        state.save_run(run)
        self.approve_delivery(self.engine)
        self.engine.merge_main(self.repo, "delivery", self.base)
        binding = legacy / ".bbx-workspace.json"
        write_json(binding, {"common_git": str(self.home)})
        self.assertFalse(self.engine.gc(self.repo, apply=True)["removed_clones"])
        binding.unlink()

        def remove(repo, local, batch, item, fence, primary_graph):
            self.assertEqual(local.workspace_root, legacy)
            workers[item["slice_id"]].rmdir()

        with (patch.object(_legacy_jj_gc, "inspect_worker", side_effect=lambda *args: Path(args[2]["wt_real"])),
              patch.object(_legacy_jj_gc, "_operation", return_value="unexpected") as operation,
              patch.object(_legacy_jj_gc, "reclaimable", side_effect=[True, False, True, True]),
              patch.object(_legacy_jj_gc, "remove_worker", side_effect=remove),
              patch.object(_legacy_jj_gc, "_check_store"),
              patch.object(_legacy_jj_gc, "_workspace_names", return_value={"default"})):
            self.assertFalse(self.engine.gc(self.repo, apply=True)["removed_clones"])
            operation.return_value = "owned"
            self.assertFalse(self.engine.gc(self.repo, apply=True)["removed_clones"])
            self.assertTrue(journal.exists())
            graph.rmdir()
            command(graph.parent, "init", "--quiet", "--template=", str(graph))
            result = self.engine.gc(self.repo, apply=True)
        self.assertCountEqual(result["removed_clones"], [str(path) for path in workers.values()])
        self.assertEqual(result["removed_graphs"], [str(graph)])
        self.assertFalse(journal.exists())
        self.assertFalse(legacy.exists())

    def _legacy_graphs(self, *, alias=False, dirty=False):
        raw = self.root.with_name(self.root.name.swapcase()) if alias else self.root
        if alias and (not raw.exists() or resolve_canonical_path(raw) != self.root):
            self.skipTest("requires case-insensitive storage with canonical spelling")
        runs = [self.init(self.engine, "one")]
        if dirty:
            runs.append(self.init(self.engine, "two", run_id="draft"))
        self.approve_delivery(self.engine)
        self.engine.merge_main(self.repo, "delivery", self.base, cleanup=True)
        state = self.repo_state
        self.assertFalse(Path(runs[0]["child_wt"]).exists())
        (state.workspace_root / ".bbx-workspace.json").unlink()
        key = _git._path_workspace_id(raw / state.common.relative_to(self.root))
        legacy = self.root / f"{WORKTREE_ROOT_PREFIX}{key}"
        (legacy / "children/delegations").mkdir(parents=True)
        names = {"default"}
        for batch in runs:
            run = state.run(batch["run_id"])
            item, = run["slices"].values()
            path = legacy / run["run_id"] / Path(item["wt_real"]).name
            path.mkdir(parents=True)
            item["wt_real"] = str(raw / path.relative_to(self.root))
            state.save_run(run)
            names.add(_legacy_jj_gc.workspace_name(run, item))
        if not alias:
            (state.root / "workspace_id").write_text("Moved_repo-123456")
        current = self.repo_state
        _git.ensure_workspace_identity(self.repo, current)
        primary = _legacy_jj_gc._graph(current, run)
        old = legacy / primary.relative_to(current.workspace_root)
        for graph in (old,) if alias else (old, primary):
            graph.mkdir(parents=True)
            command(graph, "init", "--quiet", "--template=")
        journal = _legacy_jj_gc._journal(state, run, create=True)
        write_json(journal, {"expected_op_id": "old" if alias else "primary"})

        for name, effect in (
            ("inspect_worker", lambda local, batch, item, fence: resolve_canonical_path(item["wt_real"])),
            ("_operation", lambda graph: "old" if graph == old else "primary"),
            ("_workspace_names", lambda graph: names if graph == old else {"default"}),
            ("_jj", AssertionError("No workspace mutation during GC")),
        ):
            self.enterContext(patch.object(_legacy_jj_gc, name, side_effect=effect))
        self.enterContext(patch.object(_legacy_jj_gc, "_check_store"))
        self.enterContext(patch.object(_legacy_jj_gc, "reclaimable",
                                       side_effect=lambda repo, worker, item: worker.parent.name != "draft"))
        return legacy, old, primary, journal

    def test_unbound_case_alias_without_child_rejects_copy(self):
        legacy, old, _, journal = self._legacy_graphs(alias=True)
        copy = shutil.copytree(self.repo, self.root / "copy")
        (copy / ".git/bbx/workspace_id").unlink()
        state = self.repo_state
        with patch.object(Path, "samefile", return_value=False), self.assertRaises(BbxError) as conflict:
            _gc._batch_state(state, state.run("batch"), {})
        self.assertEqual(conflict.exception.code, "WORKSPACE_ROOT_CONFLICT")
        denied = self.engine.gc(copy, apply=True)
        self.assertTrue(denied["warnings"])
        self.assertFalse(denied["removed_clones"])
        self.assertTrue(old.exists() and journal.exists())
        result = self.engine.gc(self.repo, apply=True)
        self.assertFalse(result["warnings"])
        self.assertEqual(result["removed_graphs"], [str(old)])
        self.assertFalse(legacy.exists())

    def test_split_graphs_remove_journal_after_primary(self):
        legacy, old, primary, journal = self._legacy_graphs()
        write_json(journal, {"expected_op_id": "unknown"})
        denied = self.engine.gc(self.repo, apply=True)
        self.assertTrue(denied["warnings"])
        self.assertFalse(denied["removed_clones"])
        write_json(journal, {"expected_op_id": "primary"})
        result = self.engine.gc(self.repo, apply=True)
        self.assertFalse(result["warnings"])
        self.assertEqual(result["removed_graphs"], [str(old), str(primary)])
        self.assertFalse(journal.exists() or legacy.exists() or primary.exists())

    def test_split_graphs_keep_primary_for_dirty_legacy_batch(self):
        legacy, old, primary, journal = self._legacy_graphs(dirty=True)
        original = journal.read_bytes()
        for expected in ([str(legacy / "batch/wt-one")], []):
            result = self.engine.gc(self.repo, apply=True)
            self.assertFalse(result["warnings"])
            self.assertEqual(result["removed_clones"], expected)
            self.assertFalse(result["removed_graphs"])
            self.assertTrue(old.exists() and primary.exists() and (legacy / "draft/wt-two").exists())
            self.assertEqual(journal.read_bytes(), original)

    def test_cleaned_unbound_run_archives_after_repository_rename(self):
        run = self.init(self.engine, "one")
        self.run_and_stage(self.engine, "one")
        landed = self.engine.land_batch(self.repo, "batch")
        self.approve_delivery(self.engine)
        receipt = self.engine.merge_main(self.repo, "delivery", landed["landed_oid"], cleanup=True)
        cleaned = self.engine.gc(self.repo, apply=True, instance_ids=[receipt.instance_id])
        self.assertEqual(cleaned["removed_clones"], [])
        self.assertEqual(cleaned["removed_graphs"], [])
        state = self.repo_state
        self.assertFalse(Path(run["child_wt"]).exists())
        (state.root / "workspace_id").unlink()
        (state.workspace_root / ".bbx-workspace.json").unlink()
        hot = state.subdir("runs") / "batch.json"
        original = hot.read_bytes()
        os.utime(hot, ns=(1, 1))
        for number in range(STATUS_RUNS_LIMIT):
            state.save_run(dict(state.run("batch"), run_id=f"recent{number}", slices={}, planned_slices=[]))
        copy = shutil.copytree(self.repo, self.root / "copy")
        residue = state.workspace_root / "batch/.recast-old"
        residue.mkdir(parents=True)
        denied = self.engine.gc(copy, apply=True)
        self.assertTrue(denied["warnings"])
        self.assertTrue(residue.exists())
        self.assertTrue((copy / ".git/bbx/runs/batch.json").exists())
        residue.rmdir()
        self.repo = self.repo.rename(self.root / "renamed")
        cold = self.repo_state.archive("runs") / hot.name
        for apply in (False, True):
            result = self.engine.gc(self.repo, apply=apply)
            self.assertFalse(result["warnings"])
            self.assertEqual(cold.exists(), apply)
            self.assertFalse(any(state.workspace_root in Path(path).parents or Path(path) == state.workspace_root
                                 for path in result["removed_directories"]))
        self.assertEqual(cold.read_bytes(), original)

    def test_unbound_legacy_gc_distinguishes_copy_from_rename(self):
        run = self.init(self.engine, "one")
        state = self.repo_state
        worker = Path(run["slices"]["one"]["wt_real"])
        worker.mkdir(parents=True)
        graph = state.workspace_root / ".branches" / run["instance_id"] / "branch_jj"
        graph.mkdir(parents=True)
        command(graph, "init", "--quiet", "--template=")
        journal = state.subdir("jj", create=True) / f"{run['instance_id']}.json"
        write_json(journal, {"expected_op_id": "owned"})
        self.approve_delivery(self.engine)
        self.engine.merge_main(self.repo, "delivery", self.base)
        (state.root / "workspace_id").unlink()
        (state.workspace_root / ".bbx-workspace.json").unlink()
        copy = shutil.copytree(self.repo, self.root / "copy")
        with (patch.object(_legacy_jj_gc, "inspect_worker", return_value=worker),
              patch.object(_legacy_jj_gc, "_operation", return_value="owned"),
              patch.object(_legacy_jj_gc, "reclaimable", return_value=True),
              patch.object(_legacy_jj_gc, "remove_worker", side_effect=lambda *_: worker.rmdir()),
              patch.object(_legacy_jj_gc, "_check_store"),
              patch.object(_legacy_jj_gc, "_workspace_names", return_value={"default"})):
            for apply in (False, True):
                denied = self.engine.gc(copy, apply=apply)
                self.assertTrue(denied["warnings"])
                self.assertTrue(worker.exists() and graph.exists() and journal.exists())
                self.assertTrue((copy / ".git/bbx/jj" / journal.name).exists())
            self.repo = self.repo.rename(self.root / "renamed")
            backlink, = (self.repo / ".git/worktrees").glob("*/gitdir")
            original = backlink.read_bytes()
            backlink.write_text(str(self.home / ".git"))
            self.assertFalse(self.engine.gc(self.repo, apply=True)["removed_clones"])
            self.assertTrue(worker.exists() and graph.exists())
            backlink.write_bytes(original)
            result = self.engine.gc(self.repo, apply=True)
        self.assertEqual(result["removed_clones"], [str(worker)])
        self.assertEqual(result["removed_graphs"], [str(graph)])
        self.assertFalse((self.repo / ".git/bbx/jj" / journal.name).exists())

    def test_worker_path_error_vetoes_whole_batch(self):
        run = self.init(self.engine, "first", "second")
        state = self.repo_state
        archive = state.workspace_root / "batch/.recast-first"
        archive.mkdir(parents=True)
        item = run["slices"]["first"]
        item["staged_oid"] = self.base
        Path(item["wt_real"]).mkdir()
        run["slices"]["second"]["wt_real"] = str(self.root)
        state.save_run(run)
        owners = {}
        out = dict(clones=[], warnings=[], archives=[], removed_archives=[], removed_clones=[])
        merge = {"run_ids": ["batch"], "slice_dispositions": {"batch": {
            "first": "engine_landed", "second": "engine_landed"}}}
        with (patch.object(_legacy_jj_gc, "inspect_worker"), patch.object(_legacy_jj_gc, "reclaimable",
                                                                      return_value=True),
              patch.object(_legacy_jj_gc, "remove_worker") as remove):
            self.assertFalse(_gc._batch(self.repo, state, run, None, out, True, merge, True, owners))
            remove.assert_not_called()
        self.assertIn("WORKER_PATH_DENY", out["warnings"][0]["detail"])
        self.assertTrue(archive.exists())
        self.assertTrue(all(not disposed for _, _, disposed in owners.values()))

    def test_review_age_and_active_instance(self):
        branch = self.engine.branch_configure(self.repo, "plan", BranchContract())
        root = self.cache / "bbx-reviews"
        old = time() - COLD_ARCHIVE_RETENTION_SEC - 10
        sealed = self.engine.branch_configure(self.repo, "sealed", BranchContract())
        self.approve_delivery(self.engine, "sealed")
        self.engine.merge_main(self.repo, "sealed", self.base)
        for name in (branch.instance_id, sealed.instance_id, "inst_cold", "inst_recent"):
            path = root / name
            path.mkdir(parents=True)
            (path / "review").touch()
            if name != "inst_recent":
                os.utime(path / "review", (old, old))
            os.utime(path, (old, old))
        self.engine.gc(self.repo, apply=True, instance_ids=[branch.instance_id])
        self.assertTrue((root / "inst_cold").exists())
        self.engine.gc(self.repo, apply=True)
        self.assertEqual({p.name for p in root.iterdir()}, {branch.instance_id, "inst_recent", "inst_cold"})

    def test_clean_and_missing_child_worktrees(self):
        children = self.repo_state.workspace_root / "children"
        for name in ("clean", "dirty", "missing", "locked"):
            command(self.repo, "worktree", "add", "--detach", str(children / name), self.base)
        (children / "dirty/untracked").touch()
        command(self.repo, "worktree", "lock", str(children / "locked"))
        shutil.rmtree(children / "missing")
        self.engine.gc(self.repo, apply=True)
        self.assertEqual({w.path for w in _git.worktrees(self.repo)},
                         {self.repo, children / "dirty", children / "locked"})
