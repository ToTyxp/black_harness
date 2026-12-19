"""Colocated workspace isolation and manifest-only publication."""

from pathlib import Path
from unittest.mock import patch

from boxes.worktree_occ import WorktreeOccEngine, _git, _jj_backend
from contracts.ports.runner_contract import DeliverableItem, TurnResult
from tests.contracts._occ_test_base import OccTestBase, command, commit_paths
from vocab import BbxError


class OccCandidateExam(OccTestBase):
    def test_workspace_separators_cannot_alias_another_run_and_slice(self):
        engine = WorktreeOccEngine(self.edit_worker)
        first = self.init(engine, "c", run_id="a__b")
        second = self.init(engine, "b__c", run_id="a")
        one, two = first["slices"]["c"], second["slices"]["b__c"]
        self.assertNotEqual(_jj_backend.workspace_name(first, one), _jj_backend.workspace_name(second, two))
        engine.recast_slice(self.repo, "a__b", "c")
        self.run_and_stage(engine, "b__c", run_id="a")
        self.run_and_stage(engine, "c", run_id="a__b")

    def test_version_preflight_rejects_unavailable_and_old_jj(self):
        for version in ("jj 0.47.9", "unrecognized"):
            with patch.object(_jj_backend, "_jj", return_value=version), self.assertRaises(BbxError) as caught:
                self.init(WorktreeOccEngine(self.unexpected_worker), "one")
            self.assertEqual((caught.exception.phase, caught.exception.code), ("worktree", "JJ_VERSION_UNSUPPORTED"))
        with patch.dict("os.environ", PATH=str(self.home)), self.assertRaises(BbxError) as missing:
            _jj_backend.require_version()
        self.assertEqual(missing.exception.code, "JJ_VERSION_UNSUPPORTED")
        self.assertFalse((self.repo / ".jj").exists())

    def test_two_waves_share_graph_and_only_declared_changes_land(self):
        for name in ("modify", "delete", "old"):
            (self.repo / "src" / name).write_text("base\n")
        commit_paths(self.repo, "Seed paths", "src")
        entries = (DeliverableItem("src/new", "add"), DeliverableItem("src/modify", "modify"),
                   DeliverableItem("src/delete", "delete"), DeliverableItem("src/moved", "rename", "src/old"))

        def worker(request):
            wt = Path(request.cwd)
            for name in ("new", "modify", "debug_junk.py", "protected.txt"):
                (wt / "src" / name).write_text("changed\n")
            (wt / "src/delete").unlink()
            (wt / "src/old").rename(wt / "src/moved")
            return TurnResult(True, 0, worker_state="completed", deliverables=entries)

        engine = WorktreeOccEngine(worker)
        first = self.init(engine, "s1", run_id="wave1")
        one = first["slices"]["s1"]
        draft = Path(one["wt_real"])
        result = self.run_and_stage(engine, "s1", run_id="wave1")
        oid = result["staged_oid"]
        self.assertEqual(result["full_commits"], [oid])
        self.assertEqual(_git.line(self.repo, "rev-parse", oid + "^"), first["base_sha"])
        self.assertEqual(result["touched_paths"], ["src/delete", "src/modify", "src/moved", "src/new", "src/old"])
        self.assertEqual(result["turn"]["deliverables"][-1]["from_path"], "src/old")
        self.assertIn("BBX-Run: wave1\nBBX-Slice: s1\nBBX-Round: r1", _git.line(self.repo, "show", "-s", "--format=%B", oid))
        self.assertEqual(engine.land_batch(self.repo, "wave1")["landed_oid"], oid)
        child = Path(first["child_wt"])
        self.assertFalse((child / "src/debug_junk.py").exists())
        self.assertEqual((child / "src/protected.txt").read_text(), "contract\n")
        self.assertEqual((draft / "src/protected.txt").read_text(), "changed\n")
        self.assertTrue((draft / "src/debug_junk.py").is_file())

        second = self.init(engine, "s1", run_id="wave2")
        two = second["slices"]["s1"]
        fresh = Path(two["wt_real"])
        self.assertEqual(_git.head(fresh), oid)
        self.assertTrue((fresh / "src/moved").is_file())
        self.assertFalse((fresh / "src/debug_junk.py").exists())
        self.assertNotEqual(draft, fresh)
        self.assertEqual((draft / ".jj/repo").read_text(), (fresh / ".jj/repo").read_text())
        self.assertTrue((draft / ".git").is_file())
        self.assertFalse((self.repo / ".jj").exists())
        self.assertFalse((child / ".jj").exists())
        for item in (one, two):
            timing = item["workspace_timing"]
            self.assertGreaterEqual(timing["lock_wait_ms"], 0)
            self.assertGreater(timing["workspace_add_ms"], 0)
            self.assertGreaterEqual(timing["worker_ready_ms"], timing["workspace_add_ms"])
        self.assertGreater(one["workspace_timing"]["cold_init_ms"], 0)
        self.assertEqual(two["workspace_timing"]["cold_init_ms"], 0)
        graph = _jj_backend._graph(self.repo_state, second)
        _jj_backend._jj(graph, "new", "-m", "External graph drift")
        with self.assertRaises(BbxError) as drift:
            self.init(engine, "s1", run_id="wave3")
        self.assertEqual(drift.exception.code, "JJ_OP_CONFLICT")

    def test_no_manifest_never_imports_a_draft_commit_or_mints_a_blocked_candidate(self):
        def worker(request):
            self.edit(request)
            command(request.cwd, "add", "src")
            command(request.cwd, "-c", "user.name=Draft", "-c", "user.email=draft@example.org",
                    "commit", "-m", "Not a candidate")
            return TurnResult(True, 0, worker_state="blocked" if request.cwd.endswith("blocked") else "completed")

        engine = WorktreeOccEngine(worker)
        self.init(engine, "missing", "blocked")
        for sid, reason in (("missing", "DELIVERABLES_MISSING"), ("blocked", "WORKER_NOT_COMPLETED")):
            result = engine.run_slice(self.repo, "batch", sid, auto_stage=True)
            self.assertEqual(result["reason"], reason)
            self.assertNotIn("pinned_oid", result)
            self.assertIsNone(_git.ref_oid(self.repo, _git.imported_ref("batch", sid)))
            engine.update_spec(self.repo, "batch", sid, patch={"verify_cmd": "exit 0"})
            with self.assertRaises(BbxError) as denied:
                engine.reverify_slice(self.repo, "batch", sid, auto_stage=True)
            self.assertEqual(denied.exception.code, "NO_COMPLETED_CANDIDATE")

    def test_rename_source_and_actual_operations_are_checked(self):
        cases = [
            (DeliverableItem("src/new", "rename", "src/protected.txt"), "PROTECTED_PATH"),
            (DeliverableItem("src/new", "modify"), "DELIVERABLE_MISMATCH"),
            (DeliverableItem("src/missing", "add"), "DELIVERABLE_MISMATCH"),
            (DeliverableItem("src/new", "rename", "src/old"), "DELIVERABLE_MISMATCH"),
            (DeliverableItem("src/new", "rename"), "DELIVERABLES_INVALID"),
            (DeliverableItem("src/link/base.txt", "add"), "GIT_FENCE_DENY"),
        ]

        def worker(request):
            wt = Path(request.cwd)
            self.edit(request, destination="src/new")
            (wt / "src/link").symlink_to(self.repo)
            return TurnResult(True, 0, worker_state="completed", deliverables=(entry,))

        engine = WorktreeOccEngine(worker)
        self.init(engine, "invalid")
        for entry, reason in cases:
            with self.subTest(entry=entry):
                result = engine.run_slice(self.repo, "batch", "invalid")
                self.assertEqual(result["reason"], reason)
                (Path(self.repo_state.run("batch")["slices"]["invalid"]["wt_real"]) / "src/link").unlink()

    def test_reverify_after_interrupted_export_never_reads_changed_draft(self):
        engine = WorktreeOccEngine(self.edit_worker)
        item = self.init(engine, "pinned")["slices"]["pinned"]
        with patch.object(engine._rounds, "_audit", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            engine.run_slice(self.repo, "batch", "pinned")
        oid = self.repo_state.run("batch")["slices"]["pinned"]["rounds"][0]["pinned_oid"]
        draft = Path(item["wt_real"])
        (draft / "src/pinned.txt").write_text("unreviewed\n")
        (draft / ".git").unlink()
        receipt = engine.reverify_slice(self.repo, "batch", "pinned", auto_stage=True)
        self.assertEqual(receipt["staged_oid"], oid)
        self.assertEqual(_git.line(self.repo, "show", oid + ":src/pinned.txt"), "pinned")
