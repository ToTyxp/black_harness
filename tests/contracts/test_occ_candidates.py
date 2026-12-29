"""Frozen Git batches, candidate provenance and conflict classification."""

from pathlib import Path
from unittest.mock import Mock, patch

from boxes.worktree_occ import WorktreeOccEngine, _candidate_tree, _git
from contracts.policies.model_policy import get_worker_context_policy
from contracts.ports.runner_contract import TurnResult
from contracts.ports.worktree_contract import BranchContract, WorkerEvents
from contracts.primitives.batch_edits import BatchEdit
from tests._support.lease import spec
from tests.contracts._occ_test_base import OccTestBase, command, commit_paths
from vocab import BbxError


class OccCandidateExam(OccTestBase):
    def test_blank_slice_goal_is_absent_before_an_empty_spec_update(self):
        engine = WorktreeOccEngine(self.unexpected_worker)
        value = dict(slice_id="one", intent="Create one", goal=" \t\n", verify_cmd="true",
                     scope=dict(allowed=["src/one"]))
        run = engine.batch_init(self.repo, branch="delivery", run_id="batch", slices=[value])["run"]
        item = run["slices"]["one"]
        self.assertNotIn("goal", run["manifest"]["one"])
        self.assertNotIn("goal", item["spec"])
        updated = engine.update_spec(self.repo, "batch", "one", patch={})
        self.assertEqual(updated["spec_version"], item["spec_version"])
        self.assertEqual(updated["spec"], item["spec"])

    def test_candidate_title_and_intent_use_first_nonblank_source(self):
        edits = (BatchEdit("create", "src/one", new="one\n"),)
        manifest = [dict(path="src/one", op="add", from_path=None)]
        for intent, goal, batch_goal, expected in (
                ("  Create\tone ", "Slice goal", "Batch goal", "Create one"),
                (" \t", " Slice\n goal ", "Batch goal", "Slice goal"),
                ("", "Slice goal", " \t", "Slice goal"),
                ("", " \n", " Batch\tgoal ", "Batch goal"),
                (" \t", " \n", " \t", "one")):
            with self.subTest(intent=intent, goal=goal, batch_goal=batch_goal):
                run = dict(run_id="batch", goal=batch_goal)
                scope = dict(allowed=["src/one"], protected=[])
                attempt = dict(base_sha=self.base, round_id="r1", turn=dict(deliverables=manifest),
                               spec=dict(scope=scope, intent=intent, goal=goal))
                oid = _candidate_tree.export(self.repo, run, dict(slice_id="one"), attempt, edits)
                message = _git.output(self.repo, "show", "-s", "--format=%B", oid).decode().splitlines()
                self.assertEqual(message[:3], [f"feat(one): {expected}", "", f"Intent: {expected}"])

    def test_inline_submit_never_dispatches_and_preserves_binary_and_modes(self):
        for path in ("move", "remove"):
            (self.repo / "src" / path).write_bytes(b"\xff\x00")
        (self.repo / "src/move").chmod(0o755)
        commit_paths(self.repo, "Binary inputs", "src")
        events = WorkerEvents(Mock(), Mock())
        worker = Mock(side_effect=self.unexpected_worker)
        engine = WorktreeOccEngine(worker, worker_events=events)
        edits = [{"op": "create", "path": "src/new", "new": "created\n"},
                 {"op": "edit", "path": "src/protected.txt", "old": "contract", "new": "changed"},
                 {"op": "rename", "path": "src/moved", "from_path": "src/move"},
                 {"op": "delete", "path": "src/remove"}]
        args = dict(branch="delivery", request_id="inline", slices=[dict(spec("one", "src/**"), edits=edits)])
        ticket, = engine.submit(self.repo, **args).tickets
        with patch.object(_git, "output", wraps=_git.output) as output:
            result = engine.run_job(self.repo, lease_id=ticket.lease_id, generation=ticket.generation)
        lookup, = [call.args for call in output.call_args_list if "ls-tree" in call.args and "-lz" in call.args]
        self.assertIn("--literal-pathspecs", lookup)
        self.assertEqual(set(lookup[lookup.index("--") + 1:]),
                         {"src/new", "src/protected.txt", "src/move", "src/moved", "src/remove"})
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["local_verify"]["ok"])
        self.assertEqual([e["op"] for e in result["turn"]["deliverables"]], ["add", "modify", "rename", "delete"])
        self.assertTrue(all(set(e) == {"path", "op", "from_path"} for e in result["turn"]["deliverables"]))
        row = engine.wait_any(self.repo, branch="delivery", timeout_sec=0)
        self.assertEqual(row["state"], "ABSORBED")
        self.assertTrue(row["join_verify"]["ok"])
        self.assertEqual(engine.submit(self.repo, **args).tickets, (ticket,))
        run = self.repo_state.run(ticket.run_id)
        item = run["slices"]["one"]
        self.assertEqual(item["attempts_used"], 0)
        self.assertFalse(Path(item["wt_real"]).exists())
        child = Path(run["child_wt"])
        self.assertEqual((child / "src/moved").read_bytes(), b"\xff\x00")
        self.assertTrue((child / "src/moved").stat().st_mode & 0o100)
        self.assertFalse((child / "src/remove").exists())
        self.assertEqual((child / "src/protected.txt").read_text(), "changed\n")
        self.assertFalse((self.repo_state.workspace_root / ".worker-cwd").exists())
        for callback in (worker, events.preflight, events.finish):
            callback.assert_not_called()

    def test_replacements_and_line_ranges_are_audited_as_modifications(self):
        (self.repo / "src/__init__.py").write_bytes(b"")
        script = self.repo / "src/tool"
        script.write_text("before\n")
        script.chmod(0o755)
        (self.repo / "src/lines").write_bytes(b"same\r\nsame\r\ntail\r\n")
        commit_paths(self.repo, "Text inputs", "src")
        edits = (BatchEdit("replace", "src/__init__.py", new="ready = True\n"),
                 BatchEdit("replace", "src/tool", new="after\n"),
                 BatchEdit("edit", "src/lines", new="changed", start_line=2, end_line=2))
        worker = Mock(return_value=TurnResult(True, 0, worker_state="completed", edits=edits))
        engine = WorktreeOccEngine(worker)
        self.init(engine, "one")
        self.run_and_stage(engine, "one")
        run = self.repo_state.run("batch")
        item = run["slices"]["one"]
        attempt, = item["rounds"]
        self.assertEqual(attempt["turn"]["deliverables"],
                         [dict(path=edit.path, op="modify", from_path=None) for edit in edits])
        _candidate_tree.audit(self.repo, run, item, attempt)
        engine.land_batch(self.repo, "batch")
        child = Path(run["child_wt"])
        self.assertEqual((child / "src/__init__.py").read_bytes(), b"ready = True\n")
        self.assertFalse((child / "src/__init__.py").stat().st_mode & 0o100)
        self.assertEqual((child / "src/tool").read_bytes(), b"after\n")
        self.assertTrue((child / "src/tool").stat().st_mode & 0o100)
        self.assertEqual((child / "src/lines").read_bytes(), b"same\r\nchanged\r\ntail\r\n")

    def test_python_edit_checks_the_result_before_writing_objects(self):
        path = "src/module.py"
        (self.repo / path).write_text("value = 1\n")
        commit_paths(self.repo, "Python input", path)
        engine = WorktreeOccEngine(self.unexpected_worker)
        self.init(engine, "one")
        args = self.repo, "batch", "one"
        for value in ("(", "2"):
            engine.update_spec(*args, patch={"edits": [dict(op="edit", path=path, old="1", new=value)]})
            with patch.object(_git, "git", wraps=_git.git) as git:
                result = engine.run_slice(*args)
            if value == "(":
                self.assertEqual(result["reason"], "INVALID_EDITS")
                self.assertNotIn("pinned_oid", result)
                self.assertFalse(any("hash-object" in call.args for call in git.call_args_list))
            else:
                self.assertTrue(result["ok"], result)
                self.assertEqual(_git.output(self.repo, "show", result["pinned_oid"] + ":" + path), b"value = 2\n")

    def test_invalid_python_replacement_is_rejected_before_export(self):
        path = "src/__init__.py"
        (self.repo / path).write_bytes(b"")
        commit_paths(self.repo, "Empty package initializer", path)
        engine = WorktreeOccEngine(self.unexpected_worker)
        self.init(engine, "one")
        engine.update_spec(self.repo, "batch", "one", patch={
            "edits": [dict(op="replace", path=path, new="def broken\n")]})
        result = engine.run_slice(self.repo, "batch", "one")
        self.assertFalse(result["ok"], result)
        self.assertEqual(result["reason"], "INVALID_EDITS")
        self.assertNotIn("pinned_oid", result)

    def test_batch_and_update_reject_invalid_or_protected_endpoints(self):
        engine = WorktreeOccEngine(self.unexpected_worker)
        self.init(engine, "one")
        rename = dict(op="rename", path="src/b", from_path="src/a")
        for batch in (None, [], [dict(op="edit", path="src/a", old="", new="x")],
                      [rename, dict(rename, path="src/a", from_path="src/b")],
                      [rename, dict(rename, path="src/c", from_path="src/b")],
                      [dict(rename, from_path="src/protected.txt")], [dict(rename, path="other")]):
            with self.subTest(batch=batch), self.assertRaises(BbxError):
                engine.update_spec(self.repo, "batch", "one", patch={"edits": batch})

    def test_oversize_rejected_before_any_blob_write(self):
        engine = WorktreeOccEngine(self.unexpected_worker)
        self.init(engine, "one")
        with patch.object(_candidate_tree, "MAX_BLOB_BYTES", 3), patch.object(_git, "git", wraps=_git.git) as git:
            engine.update_spec(self.repo, "batch", "one", patch={"edits": [
                dict(op="create", path="src/ok", new="ok"), dict(op="create", path="src/big", new="中文")]})
            result = engine.run_slice(self.repo, "batch", "one")
        self.assertEqual(result["reason"], "GIT_FENCE_DENY")
        self.assertFalse(any("hash-object" in call.args for call in git.call_args_list))

    def test_reject_links_gitlinks_wrong_anchors_and_collisions(self):
        (self.repo / "src/link").symlink_to("protected.txt")
        (self.repo / "src/a").write_text("aa")
        command(self.repo, "update-index", "--add", "--cacheinfo", f"160000,{self.base},src/sub")
        command(self.repo, "add", "src/link", "src/a")
        command(self.repo, "commit", "-m", "Inputs")
        engine = WorktreeOccEngine(self.unexpected_worker)
        self.init(engine, "one")
        for edit in (dict(op="delete", path="src/link"), dict(op="delete", path="src/sub"),
                     dict(op="create", path="src/a", new="x"), dict(op="edit", path="src/b", old="a", new="b"),
                     dict(op="edit", path="src/a", old="a", new="b"),
                     dict(op="replace", path="src/b", new="x"), dict(op="replace", path="src/a", new="aa"),
                     dict(op="create", path="src/b.py", new="def broken")):
            engine.update_spec(self.repo, "batch", "one", patch={"edits": [edit]})
            result = engine.run_slice(self.repo, "batch", "one")
            self.assertFalse(result["ok"], edit)
            self.assertNotIn("pinned_oid", result)

    def test_audit_recomputes_modes_operations_and_object_ids(self):
        engine = WorktreeOccEngine(self.edit_worker)
        self.init(engine, "one")
        self.run_and_stage(engine, "one")
        run = self.repo_state.run("batch")
        item = run["slices"]["one"]
        attempt, = item["rounds"]
        delta = attempt["candidate_delta"]["src/one.txt"]
        for field in ("old_mode", "new_mode", "op", "source_oid", "oid"):
            with self.subTest(field=field), patch.dict(delta, {field: "bad"}), self.assertRaises(BbxError):
                _candidate_tree.audit(self.repo, run, item, attempt)
        with patch.dict(attempt["turn"]["deliverables"][0], op="modify"), self.assertRaises(BbxError):
            _candidate_tree.audit(self.repo, run, item, attempt)

    def test_recast_preserves_evidence_for_terminal_replay_failures_before_dispatch(self):
        path = "src/shared"
        (self.repo / path).write_text("base\n")
        (self.repo / "AGENTS.md").write_text("Rules")
        commit_paths(self.repo, "Input", path, "AGENTS.md")
        for case, code in (("delete", "REBASE_NON_TEXT_CONFLICT"), ("binary", "REBASE_NON_TEXT_CONFLICT"),
                           ("unanchored", "REBASE_NON_TEXT_CONFLICT"),
                           ("mode", "REBASE_NON_TEXT_CONFLICT"), ("empty", "EMPTY_DELTA"),
                           ("oversize", "CONTEXT_ROUNDS_EXCEEDED"), ("attempts", "BUDGET_ATTEMPTS_EXHAUSTED")):
            with self.subTest(case=case):
                worker = Mock(return_value=TurnResult(True, 0, worker_state="completed",
                                                      edits=(BatchEdit("edit", path, "base", "candidate"),)))
                engine = WorktreeOccEngine(worker)
                engine.branch_configure(self.repo, case, BranchContract(max_attempts=1 if case == "attempts" else 2))
                run = engine.batch_init(self.repo, branch=case, run_id=case,
                                        slices=[{k: v for k, v in spec("one", path).items() if k != "read_pins"}])["run"]
                first = self.run_and_stage(engine, "one", run_id=case)
                self.assertEqual(first["dynamic_read_pins"][0]["path"], "AGENTS.md")
                before = self.repo_state.run(case)["slices"]["one"]
                child = Path(run["child_wt"])
                file = child / path
                if case == "delete":
                    file.unlink()
                elif case == "binary":
                    file.write_bytes(b"\xff\n")
                elif case == "unanchored":
                    file.write_bytes(b"")
                elif case == "mode":
                    file.write_text("target\n")
                    file.chmod(0o755)
                elif case == "empty":
                    file.write_text("candidate\n")
                elif case == "oversize":
                    file.write_text("x" * get_worker_context_policy().max_initial_bytes)
                else:
                    file.write_text("target\n")
                commit_paths(child, "Change target", path)
                target = _git.head(child)
                with self.assertRaises(BbxError) as error:
                    engine.run_slice(self.repo, case, "one", rebase_target=True)
                self.assertEqual(error.exception.code, code)
                self.assertEqual(self.repo_state.run(case)["slices"]["one"], before)
                engine.settle_context_leases(self.unexpected_worker)
                reset = engine.recast_slice(self.repo, case, "one", reason="Withdraw")
                self.assertEqual(reset["old_staged_oid"], first["pinned_oid"])
                after = self.repo_state.run(case)["slices"]["one"]
                self.assertEqual(after["rounds"], before["rounds"])
                self.assertEqual(after["attempts_used"], before["attempts_used"])
                self.assertIsNone(_git.ref_oid(self.repo, first["staged_ref"]))
                self.assertEqual(_git.head(child), target)
                engine.settle_context_leases(self.unexpected_worker)
                worker.assert_called_once()

    def test_rebase_tracks_upstream_rename_and_rechecks_scope(self):
        (self.repo / "src/a").write_text("before")
        commit_paths(self.repo, "Input", "src/a")
        for dest in ("src/b", "src/guarded", "outside", "src/new"):
            with self.subTest(dest=dest):
                worker = Mock(return_value=TurnResult(True, 0, worker_state="completed",
                                                     edits=(BatchEdit("edit", "src/a", "before", "after"),)))
                engine = WorktreeOccEngine(worker)
                name = Path(dest).stem
                run = engine.batch_init(self.repo, branch=name, run_id=name, slices=[dict(
                    slice_id="one", intent="Modify", verify_cmd="true",
                    scope=dict(allowed=["src/**"], protected=["src/guarded"]))])["run"]
                self.run_and_stage(engine, "one", run_id=name)
                child = Path(run["child_wt"])
                (child / "src/a").rename(child / dest)
                commit_paths(child, "Rename input", ".")
                engine.branch_configure(self.repo, name, BranchContract(protect=("SRC/NEW",)))
                if dest == "src/b":
                    row = engine.run_slice(self.repo, name, "one", rebase_target=True, auto_stage=True)
                    self.assertTrue(row["staged"], row)
                    self.assertEqual(row["turn"]["deliverables"], [dict(path=dest, op="modify", from_path=None)])
                    engine.land_batch(self.repo, name)
                    self.assertEqual((child / dest).read_text(), "after")
                elif dest == "src/new":
                    with self.assertRaises(BbxError) as rejected:
                        engine.land_batch(self.repo, name)
                    self.assertEqual(rejected.exception.code, "GIT_FENCE_DENY")
                    engine.recast_slice(self.repo, name, "one")
                    self.assertEqual((child / dest).read_text(), "before")
                else:
                    with self.assertRaises(BbxError) as rejected:
                        engine.run_slice(self.repo, name, "one", rebase_target=True)
                    self.assertEqual(rejected.exception.code, "GIT_FENCE_DENY")
                    engine.recast_slice(self.repo, name, "one")
                    self.assertEqual((child / dest).read_text(), "before")
                worker.assert_called_once()

    def test_five_field_inline_candidate_survives_verifier_update_and_batch_replay(self):
        engine = WorktreeOccEngine(self.unexpected_worker)
        edit = dict(op="create", path="src/one", new="one\n")
        five_fields = dict(edit, old=None, from_path=None)
        args = dict(branch="delivery", run_id="batch", slices=[dict(
            slice_id="one", intent="Create one", verify_cmd="test -f base.txt",
            scope=dict(allowed=["src/**"]), edits=[edit])])
        engine.batch_init(self.repo, **args)
        first = engine.run_slice(self.repo, "batch", "one")
        self.assertTrue(first["ok"], first)
        run = self.repo_state.run("batch")
        item = run["slices"]["one"]
        for value in (run["manifest"]["one"], item["spec"], item["rounds"][0]["spec"]):
            self.assertEqual(value["edits"], [five_fields])

        updated = engine.update_spec(self.repo, "batch", "one", patch={"verify_cmd": "test -f src/one"})
        self.assertEqual(updated["spec"]["edits"], [five_fields])
        verified = engine.reverify_slice(self.repo, "batch", "one")
        self.assertTrue(verified["ok"], verified)
        self.assertEqual(verified["pinned_oid"], first["pinned_oid"])
        self.assertEqual(verified["candidate_round_id"], first["round_id"])
        replay = engine.batch_init(self.repo, **args)["run"]
        self.assertEqual(replay["slices"]["one"]["head_sha"], first["pinned_oid"])
        self.assertEqual(replay["slices"]["one"]["spec"], updated["spec"])

    def test_inline_replay_and_reuse_ignore_null_lines_but_bind_real_ranges(self):
        path = "src/lines"
        (self.repo / path).write_text("same\nsame\n")
        commit_paths(self.repo, "Repeated lines", path)
        engine = WorktreeOccEngine(self.unexpected_worker)
        create = dict(op="create", path="src/one", new="one")
        line = dict(op="edit", path=path, start_line=1, end_line=1, new="changed")
        value = dict(slice_id="one", intent="Edit one line", verify_cmd="true",
                     scope=dict(allowed=["src/**"]), edits=[create, line])
        args = dict(branch="delivery", run_id="batch", slices=[value])
        engine.batch_init(self.repo, **args)
        first = engine.run_slice(self.repo, "batch", "one")
        self.assertTrue(first["ok"], first)
        state = self.repo_state
        run = state.run("batch")
        original = run["slices"]["one"]["rounds"][0]
        for frozen in (run["manifest"]["one"], original["spec"]):
            frozen["edits"][0].update(start_line=None, end_line=None)
        state.save_run(run)

        engine.batch_init(self.repo, **args)
        verified = engine.reverify_slice(self.repo, "batch", "one")
        self.assertTrue(verified["ok"], verified)
        self.assertEqual(verified["pinned_oid"], first["pinned_oid"])
        changed = [create, dict(line, start_line=2, end_line=2)]
        with self.assertRaises(BbxError) as conflict:
            engine.batch_init(self.repo, **dict(args, slices=[dict(value, edits=changed)]))
        self.assertEqual(conflict.exception.code, "RUN_MANIFEST_CONFLICT")
        engine.update_spec(self.repo, "batch", "one", patch={"edits": changed})
        with self.assertRaises(BbxError) as rebuild:
            engine.reverify_slice(self.repo, "batch", "one")
        self.assertEqual(rebuild.exception.code, "CANDIDATE_REBUILD_REQUIRED")

    def test_updated_inline_edits_require_a_new_candidate(self):
        engine = WorktreeOccEngine(self.unexpected_worker)
        run = self.init(engine, "one")

        def update(name):
            engine.update_spec(self.repo, "batch", "one", patch={
                "edits": [dict(op="create", path=f"src/{name}", new=name)]})

        update("A")
        first = engine.run_slice(self.repo, "batch", "one")
        engine.update_spec(self.repo, "batch", "one", patch={"verify_cmd": "true"})
        verified = engine.reverify_slice(self.repo, "batch", "one")
        self.assertEqual(first["pinned_oid"], verified["pinned_oid"])
        engine.settle_context_leases(self.unexpected_worker)
        update("B")
        engine.settle_context_leases(self.unexpected_worker)
        child = Path(run["child_wt"])
        (child / "extra").write_text("target")
        commit_paths(child, "Advance", "extra")
        for method, options in ((engine.reverify_slice, {}), (engine.run_slice, dict(rebase_target=True))):
            with self.assertRaises(BbxError) as error:
                method(self.repo, "batch", "one", auto_stage=True, **options)
            self.assertEqual(error.exception.code, "CANDIDATE_REBUILD_REQUIRED")
        self.assertIsNone(self.repo_state.run("batch")["slices"]["one"]["staged_oid"])
        self.run_and_stage(engine, "one")
        engine.land_batch(self.repo, "batch")
        self.assertFalse((child / "src/A").exists())
        self.assertEqual((child / "src/B").read_text(), "B")

    def test_text_resolution_keeps_clean_changes_from_the_merged_tree(self):
        calls = []

        def worker(request):
            calls.append(request)
            if len(calls) == 1:
                edits = (BatchEdit("create", "src/clean", new="keep"), BatchEdit("edit", "base.txt", "base", "mine"))
            else:
                edits = (BatchEdit("edit", "base.txt", "theirs", "resolved"),)
            return TurnResult(True, 0, worker_state="completed", session_id="same", edits=edits)

        engine = WorktreeOccEngine(worker)
        run = self.init(engine, "one")
        engine.update_spec(self.repo, "batch", "one", patch={"scope": {"allowed": ["base.txt", "src/clean"]}})
        staged = self.run_and_stage(engine, "one")
        child = Path(run["child_wt"])
        (child / "base.txt").write_text("theirs\n")
        commit_paths(child, "Concurrent change", "base.txt")
        with patch.object(_git, "output", wraps=_git.output) as output:
            row = engine.run_slice(self.repo, "batch", "one", rebase_target=True, auto_stage=True)
        queries = [call.args for call in output.call_args_list if "ls-tree" in call.args]
        self.assertFalse(any("-rlz" in query for query in queries))
        revisions = {query[4] for query in queries if query[1:4] == ("--literal-pathspecs", "ls-tree", "-lz")
                     and query[5:] == ("--", "base.txt")}
        self.assertEqual(revisions, {run["base_sha"], _git.head(child), staged["staged_oid"]})
        self.assertTrue(row["staged"], row)
        self.assertEqual(calls[1].session_id, "same")
        engine.land_batch(self.repo, "batch")
        self.assertEqual((child / "src/clean").read_text(), "keep")
        self.assertEqual((child / "base.txt").read_text(), "resolved\n")
