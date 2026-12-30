"""Core worker dispatch, candidate export, scope, and continuation contracts."""

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import shlex
import shutil
import subprocess
from threading import Barrier
import unittest
from unittest.mock import patch

from boxes.worktree_occ import WorktreeOccEngine
from boxes.worktree_occ import _git, _snapshots, _status
from boxes.worktree_occ.hooks.rules import BLOB_LIMIT, check_path
from contracts.policies.guard_policy import get_guard_policy
from contracts.policies.model_policy import resolve_role_turn_policy
from contracts.ports.runner_contract import WORKER_RECEIPT_SCHEMA, StopConfirmation, TurnRequest, TurnResult
from contracts.ports.worktree_contract import RUN_LOCKS_SUBDIR, BranchContract, WorktreeOccPort
from tests.contracts._occ_test_base import OccTestBase, command, commit_paths, complete, parsed_prompt
from vocab import BbxError


POISON_FIELDS = ('"x":0,"x":1', '"x":NaN', '"x":1e999')


class WorktreeOccExam(OccTestBase):
    def test_review_without_session_uses_managed_cache(self):
        cache = self.root / "custom/cache"
        self.enterContext(patch.dict("os.environ", BBX_CACHE_DIR=str(cache)))
        engine = WorktreeOccEngine(self.unexpected_worker)
        instance = engine.branch_configure(self.repo, "delivery", BranchContract(goal="Review"))
        report = {"verdict": "PASS", "intent_aligned": True}
        with engine.open_branch_review(self.repo, "delivery") as review:
            self.assertEqual(review.sandbox_cwd.parent.parent, cache / "bbx-cow")
            recorded = engine.commit_branch_review(self.repo, review, report)
        self.assertFalse(review.sandbox_cwd.exists())
        archive = cache / "bbx-reviews" / instance.instance_id / "r1.json"
        self.assertEqual(recorded.out_path, str(archive))
        self.assertEqual(json.loads(archive.read_bytes()), report)

    def test_run_rejects_invalid_json_as_bad_state_record(self):
        state = self.repo_state
        path = state.subdir(RUN_LOCKS_SUBDIR, create=True) / "batch.json"
        for fields in POISON_FIELDS:
            with self.subTest(fields=fields):
                path.write_text('{"run_id":"batch",' + fields + '}', encoding="utf-8")
                with self.assertRaises(BbxError) as error:
                    state.run("batch")
                self.assertEqual(error.exception.code, "BAD_STATE_RECORD")

    def test_pre_commit_standalone_checks_scope_in_both_layouts(self):
        source = Path(__file__).resolve().parents[2]
        hooks = source / "boxes/worktree_occ/hooks"
        runtime = self.root / "bbx-runtime"
        shutil.copytree(hooks, runtime / "hooks")
        for package in ("contracts", "vocab"):
            shutil.copytree(source / package, runtime / package, ignore=shutil.ignore_patterns("__pycache__"))
        for policy in source.glob("*-policy.json"):
            shutil.copyfile(policy, runtime / policy.name)
        scope = self.repo / ".task-tmp/scope.json"
        scope.parent.mkdir()
        (self.repo / "src/new.txt").write_text("content", encoding="utf-8")
        command(self.repo, "add", "src/new.txt")
        env = _git.git_env()
        env.pop("PYTHONPATH", None)
        for key, value in (("runId", "batch"), ("sliceId", "sample"), ("roundId", "r1")):
            command(self.repo, "config", "--local", f"bbx.{key}", value)
        for location in (hooks, runtime / "hooks"):
            message = self.root / "message"
            message.write_text("test(sample): hook\n\nIntent: A\nApproach: B\nVerify: C\nFormat: f3-pure-git\n", encoding="utf-8")
            result = subprocess.run([location / "commit-msg", message], cwd=self.repo / "src", env=env,
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("BBX-Round: r1", message.read_text(encoding="utf-8"))
            for fields in ("", *POISON_FIELDS):
                with self.subTest(location=location, fields=fields):
                    extra = "," + fields if fields else ""
                    scope.write_text('{"allowed":["src/**"],"protected":[]' + extra + '}', encoding="utf-8")
                    result = subprocess.run([location / "pre-commit"], cwd=self.repo / "src", env=env,
                                            capture_output=True, text=True)
                    self.assertEqual(result.returncode, 1 if fields else 0, result.stderr)
                    if fields:
                        self.assertIn("BBX_PRECOMMIT_REJECT", result.stderr)

        policy_path = runtime / "guard-policy.json"
        policy = json.loads(policy_path.read_bytes())
        policy["limits"]["max_blob_bytes"] = 6
        policy_path.write_text(json.dumps(policy), encoding="utf-8")
        scope.write_text('{"allowed":["src/**"],"protected":[]}', encoding="utf-8")
        result = subprocess.run([runtime / "hooks/pre-commit"], cwd=self.repo, env=env,
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 1)
        self.assertIn("Git blob exceeds 6 bytes: src/new.txt", result.stderr)

    def test_pre_commit_resolves_existing_index_links(self):
        hook = Path(__file__).resolve().parents[2] / "boxes/worktree_occ/hooks/pre-commit"
        scope = self.repo / ".task-tmp/scope.json"
        scope.parent.mkdir()
        scope.write_text('{"allowed":["src/**"],"protected":["src/[id]/**"]}', encoding="utf-8")
        src = self.repo / "src"
        aliases = {"current": "../private", "route": "[ID]", "other": "i", "meta": "../.jj",
                   "loop": "link", "safe": "protected.txt", "next": "current", "up": ".."}
        for name, target in aliases.items():
            (src / name).symlink_to(target)
        commit_paths(self.repo, "Aliases", "src")
        for name in aliases:
            (src / name).unlink()
        for target, error in (("CURRENT/data", "outside allowed"), ("next/data", "outside allowed"),
                              ("route/page", "Protected path"), ("other/page", "Protected path"),
                              ("meta/repo", "Managed metadata"), ("loop", "cycle"), ("safe", ""),
                              ("up/../data", "Symlink escapes"), ("missing/data", "Unresolved")):
            with self.subTest(target=target):
                (src / "link").symlink_to(target)
                command(self.repo, "add", "src/link")
                (src / "link").unlink()
                result = subprocess.run([hook], cwd=src, env=_git.git_env(), capture_output=True, text=True)
                self.assertEqual(result.returncode, int(bool(error)), result.stderr)
                self.assertIn(error, result.stderr)

    def test_pre_commit_checks_staged_symlink_target(self):
        hook = Path(__file__).resolve().parents[2] / "boxes/worktree_occ/hooks/pre-commit"
        scope = self.repo / ".task-tmp/scope.json"
        scope.parent.mkdir()
        scope.write_text('{"allowed":["src/**"],"protected":["src/[é].py"]}', encoding="utf-8")
        link = self.repo / "src/link"
        for target, error in (("../outside", "outside allowed"), ("./É.py", "Protected path"),
                              ("../src/.git/config", "Managed metadata"), ("e.py", "")):
            with self.subTest(target=target):
                link.symlink_to(target)
                command(self.repo, "add", "src/link")
                link.unlink()
                result = subprocess.run([hook], cwd=self.repo, env=_git.git_env(), capture_output=True, text=True)
                self.assertEqual(result.returncode, int(bool(error)), result.stderr)
                self.assertIn(error, result.stderr)

    def test_batch_init_fences_primary_and_registers_virtual_slices(self):
        calls = []
        engine = WorktreeOccEngine(self.unexpected_worker, calls.append)
        run = self.init(engine, "first", "second")
        self.assertEqual(calls, [self.repo / ".git"])
        for item in run["slices"].values():
            self.assertTrue(item["ready"])
            self.assertFalse(Path(item["wt_real"]).exists())

    def test_host_audit_rejects_out_of_scope_protected_large_and_escaping_files(self):
        (self.repo / "src/current").symlink_to("../private")
        commit_paths(self.repo, "Existing link", "src/current")

        def worker(request):
            sid = parsed_prompt(request)["slice_id"]
            name = {"outside": "base.txt", "protected": "src/protected.txt",
                    "large": "src/big.bin", "link": "src/current"}[sid]
            size = get_guard_policy().limits.max_blob_bytes + 1 if sid == "large" else 42
            return complete(request, name, contents={name: "x" * size})

        engine = WorktreeOccEngine(worker)
        cases = {"outside": "outside allowed", "protected": "Protected path",
                 "large": f"exceeds {BLOB_LIMIT}", "link": "src/current"}
        self.init(engine, *cases)
        with self.verifier(side_effect=self.verify_output) as execute:
            for sid, message in cases.items():
                result = engine.run_slice(self.repo, "batch", sid, auto_stage=True)
                self.assertEqual(result["reason"], "PROTECTED_PATH" if sid == "protected" else "GIT_FENCE_DENY")
                self.assertIn(message, result["failure"]["error"])
                self.assertFalse(result["staged"])
            execute.assert_not_called()

    def test_protection_covers_identical_question_mark_scope(self):
        patterns = ["tests/test_??.py"]
        for name in ("é", "e\u0301", "ß"):
            path = f"tests/test_{name}.py"
            check_path(path, {"allowed": patterns, "protected": []})
            with self.assertRaisesRegex(ValueError, "Protected path"):
                check_path(path, {"allowed": patterns, "protected": patterns})

    def test_scope_allows_root_files_with_double_star_and_preserves_protection(self):
        check_path("src/cafe\u0301.py", {"allowed": ["SRC/CAFÉ.PY"], "protected": []})
        check_path("readme.md", {"allowed": ["README.md"], "protected": []})
        scope = {"allowed": ["**"], "protected": ["README.md", "SRC/CAFÉ.PY"]}
        for path in ("Makefile", "src/module.py"):
            check_path(path, scope)
        for path in ("readme.md", "src/cafe\u0301.py"):
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, "Protected path"):
                check_path(path, scope)
        for path in (".GIT/config", ".jj/repo", "src/.git/config", ".task-tmp/receipt"):
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, "Managed metadata"):
                check_path(path, scope)
        with self.assertRaisesRegex(ValueError, "outside allowed"):
            check_path("readme.md", {"allowed": ["*.md"], "protected": []})

    def test_sync_batch_dispatch_is_absent(self):
        for port in (WorktreeOccPort, WorktreeOccEngine):
            self.assertFalse(hasattr(port, "work"))
        self.assertFalse(hasattr(WorktreeOccEngine, "_run_batch"))

    def test_wait_lands_single_slice_and_preserves_assumptions(self):
        session = self.root / "coordinator session"
        session.mkdir()
        (session / "implementation_plan.md").write_text("# Write README\n", encoding="utf-8")

        def worker(request):
            payload = parsed_prompt(request)
            self.assertEqual(payload["agy_session_dir"], str(session))
            self.assertIsInstance(request, TurnRequest)
            self.assertNotIn("agy_session_dir_instructions", payload)
            self.assertEqual((request.role, request.sandbox), ("worker", "readonly"))
            self.assertFalse(any(Path(request.cwd).iterdir()))
            self.assertEqual(payload["documents"], {})
            self.assertNotIn("agy_session_dir", request.instructions)
            self.assertNotIn("goal", payload)
            self.assertEqual(request.output_schema, WORKER_RECEIPT_SCHEMA)
            self.assertTrue(all(field["description"] for field in request.output_schema["properties"].values()))
            self.assertEqual((request.model, request.effort), ("exam-model", "high"))
            return complete(request, "README.md", assumptions=("README is new",))

        engine = WorktreeOccEngine(worker)
        receipt = engine.submit(
            self.repo, branch="delivery", request_id="readme", model="exam-model", effort="high",
            agy_session_dir=str(session), slices=[{"slice_id": "readme", "intent": "Write README",
                                                  "verify_cmd": "test -f README.md", "scope": {"allowed": ["**"]}}],
        )
        [ticket] = receipt.tickets
        key = ticket.lease_id
        job = engine.run_job(self.repo, lease_id=key, generation=ticket.generation)
        self.assertEqual(list(job["turn"]["assumptions"]), ["README is new"])
        run = engine.status(self.repo, receipt.run_id)["run"]
        self.assertTrue(engine.resolve_child_worktree(self.repo, "delivery").registered)
        self.assertEqual(run["target_ref"], "refs/heads/feat/delivery")
        self.assertEqual(run["base_sha"], self.base)
        child = Path(run["child_wt"])
        self.assertEqual(_git.head(child), self.base)
        result = engine.wait_any(self.repo, branch="delivery", lease_ids=[key], timeout_sec=0)
        self.assertEqual(result["state"], "ABSORBED", result)
        self.assertEqual(result["landed_oid"], _git.head(child))
        diff = _snapshots.diff_summary(self.repo, self.base, result["landed_oid"])
        self.assertEqual(diff["changed_files"], ["README.md"])
        self.assertIn("README.md", diff["diff_stat"])
        self.assertEqual(_git.head(self.repo), self.base)
        self.assertEqual(_snapshots.diff_summary(self.repo, self.base, self.base),
                         {"changed_files": [], "diff_stat": ""})


class WorktreeOccExecutionExam(OccTestBase):
    def test_failed_verification_returns_evidence_before_explicit_continuation(self):
        calls = []

        def worker(request):
            calls.append(request)
            contents = {"src/check.txt": "draft" if len(calls) == 1 else "fixed"}
            return complete(request, session_id="verify-session", contents=contents)

        engine = WorktreeOccEngine(worker)
        self.init(engine, "check", command_line="grep -q fixed src/check.txt || { echo incorrect; exit 1; }")
        first = engine.run_slice(self.repo, "batch", "check", max_attempts=2, auto_stage=True)
        self.assertEqual(len(calls), 1)
        self.assertFalse(first["ok"])
        self.assertFalse(first["staged"])
        self.assertEqual(first["reason"], "VERIFY_NONZERO_EXIT")
        self.assertIn("incorrect", first["verify"]["output_tail"])
        second = engine.run_slice(self.repo, "batch", "check", continue_turn=True, expect_round=1, auto_stage=True)
        self.assertTrue(second["staged"], second)
        self.assertEqual(calls[1].session_id, "verify-session")
        findings = json.loads(parsed_prompt(calls[1])["findings"])
        self.assertEqual(findings["round_id"], first["round_id"])
        self.assertEqual(findings["verify"]["output_tail"], first["verify"]["output_tail"])

    def test_explicit_continuation_preserves_verify_output_and_failed_stage_diagnostics(self):
        tail = "日志" * 512 + "last line\n"

        def worker(request):
            if parsed_prompt(request)["round_id"] == "r1":
                return TurnResult(True, 0, session_id="session", worker_state="completed")
            return complete(request)

        engine = WorktreeOccEngine(worker)
        publish = _git.publish_ref

        def fail_stage(repo, ref, oid):
            if ref == _git.staged_ref("stage-failure", "heal"):
                raise BbxError("stage", "STAGE_FAILED", "Could not publish staged ref")
            return publish(repo, ref, oid)

        for run_id, ok in (("stage-failure", False), ("recovered", True)):
            with self.subTest(run_id=run_id), patch.object(_git, "publish_ref", side_effect=fail_stage):
                self.init(engine, "heal", run_id=run_id, command_line=f"printf '%s' {shlex.quote(tail)}")
                row = engine.run_slice(self.repo, run_id, "heal", auto_stage=True, max_attempts=2)
                self.assertFalse(row["ok"])
                self.assertEqual((row["round_id"], row["reason"]), ("r1", "DELIVERABLES_MISSING"))
                self.assertFalse(row["staged"])
                row = engine.run_slice(self.repo, run_id, "heal", auto_stage=True, continue_turn=True,
                                       expect_round=1, findings=json.dumps(row["failure"]))
                self.assertIs(row["ok"], ok)
                self.assertTrue(row["verify"]["ok"], row)
                self.assertEqual((row["spec_version"], row["round_id"]), (1, "r2"))
                output = row["verify"]["output_tail"]
                item = engine.status(self.repo, run_id, "heal")["run"]["slices"]["heal"]
                attempt = item["rounds"][-1]
                self.assertEqual(attempt["spec"], item["spec"])
                self.assertEqual(attempt["verify"]["output_tail"], tail)
                self.assertEqual(json.loads(attempt["findings"])["code"], "DELIVERABLES_MISSING")
                self.assertEqual(output, tail)
                self.assertEqual(row["findings"], attempt["findings"])
                if ok:
                    self.assertTrue(row["staged"])
                else:
                    self.assertEqual(row["reason"], "STAGE_FAILED")

    def test_submit_dispatches_flat_and_nested_specs_with_defaults_and_verify_override(self):
        barrier = Barrier(3, timeout=8)
        default = "test -f base.txt"
        explicit = "test -f src/override.txt"
        session = str(self.root / "session")
        common = {"intent": "Write a file", "scope": {"allowed": ["src/**"]}}

        def worker(request):
            payload = parsed_prompt(request)
            sid = payload["slice_id"]
            expected = (explicit if sid == "override" else default, session)
            self.assertEqual((payload["verify_cmd"], payload["agy_session_dir"]), expected)
            self.assertEqual(payload["intent"], common["intent"])
            barrier.wait()
            return complete(request, assumptions=(sid,))

        engine = WorktreeOccEngine(worker)
        slices = [
            {"slice_id": "flat", **common},
            {"slice_id": "nested", "spec": {**common, "verify_cmd": "  ", "agy_session_dir": ""}},
            {"slice_id": "override", "spec": {**common, "verify_cmd": explicit, "agy_session_dir": session}},
        ]
        for entry in slices:
            entry.get("spec", entry)["scope"] = {"allowed": [f"src/{entry['slice_id']}.txt"]}
        receipt = engine.submit(self.repo, branch="delivery", request_id="parallel", slices=slices,
                                default_verify_cmd=default, agy_session_dir=session)
        tickets = receipt.tickets
        self.assertEqual([t.slice_id for t in tickets], ["flat", "nested", "override"])
        with ThreadPoolExecutor(3) as pool:
            jobs = [pool.submit(engine.run_job, self.repo, lease_id=t.lease_id, generation=t.generation)
                    for t in tickets]
            for ticket, job in zip(tickets, jobs):
                self.assertEqual(list(job.result()["turn"]["assumptions"]), [ticket.slice_id])
        for ticket in tickets:
            result = engine.wait_any(self.repo, branch="delivery", lease_ids=[ticket.lease_id], timeout_sec=0)
            self.assertEqual(result["state"], "ABSORBED", result)
        diff = _snapshots.diff_summary(self.repo, self.base, result["landed_oid"])
        self.assertEqual(diff["changed_files"], ["src/flat.txt", "src/nested.txt", "src/override.txt"])
        self.assertEqual(slices[1]["spec"]["verify_cmd"], "  ")

    def test_submit_rejects_slice_overrides_of_the_batch_session(self):
        engine = WorktreeOccEngine(self.unexpected_worker)
        spec = {"intent": "Write a file", "agy_session_dir": str(self.root / "override")}
        for item in ({"slice_id": "flat", **spec}, {"slice_id": "nested", "spec": spec}):
            with self.subTest(slice_id=item["slice_id"]), self.assertRaises(BbxError) as caught:
                engine.submit(self.repo, branch="delivery", request_id="override", slices=[item],
                              agy_session_dir=str(self.root / "coordinator"))
            self.assertEqual((caught.exception.phase, caught.exception.code), ("spec", "BAD_SLICE_SPEC"))
        self.assertFalse(engine.resolve_child_worktree(self.repo, "delivery").registered)
        self.assertEqual(engine.status(self.repo)["runs"], [])

    def test_single_round_failure_and_explicit_continuation_keep_session_and_commits(self):
        calls = []

        def worker(request):
            calls.append(request)
            if len(calls) == 1:
                return TurnResult(True, 0, session_id="session-1", worker_state="completed", metrics={"effort": "medium"})
            return complete(request, session_id=request.session_id, metrics={"effort": "medium"})

        engine = WorktreeOccEngine(worker)
        run = self.init(engine, "heal")
        self.assertNotIn("effort", run["manifest"]["heal"])
        self.assertNotIn("effort", engine.update_spec(self.repo, "batch", "heal", patch={"effort": None})["spec"])
        for bad in ("", "invalid", "xhigh", "max"):
            with self.subTest(bad=bad), self.assertRaises(BbxError):
                engine.update_spec(self.repo, "batch", "heal", patch={"effort": bad})
        engine.update_spec(self.repo, "batch", "heal", patch={"effort": "low"})
        result = engine.run_slice(self.repo, "batch", "heal", max_attempts=2)
        self.assertFalse(result["ok"])
        self.assertEqual((result["round_id"], result["reason"]), ("r1", "DELIVERABLES_MISSING"))
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(self.repo_state.run("batch")["slices"]["heal"]["rounds"]), 1)
        evidence = {key: result[key] for key in ("round_id", "reason", "failure")}
        result = engine.run_slice(self.repo, "batch", "heal", continue_turn=True, expect_round=1,
                                  findings=json.dumps(evidence))
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["round_id"], "r2")
        self.assertEqual([call.effort for call in calls], ["low", "low"])
        self.assertEqual(calls[1].session_id, "session-1")
        findings = json.loads(parsed_prompt(calls[1])["findings"])
        self.assertEqual((findings["reason"], findings["round_id"]), ("DELIVERABLES_MISSING", "r1"))
        self.assertEqual(result["delta_commits"], [result["pinned_oid"]])
        self.assertEqual(len(result["full_commits"]), 1)
        self.assertTrue(engine.run_slice(self.repo, "batch", "heal", findings="Recheck the commit")["ok"])
        self.assertEqual(calls[2].session_id, "session-1")
        self.assertTrue(engine.run_slice(self.repo, "batch", "heal", findings="Fresh review",
                                         fresh_session=True)["ok"])
        self.assertIsNone(calls[3].session_id)

    def test_worker_effort_defaults_to_contract_and_accepts_explicit_effort(self):
        defaults = resolve_role_turn_policy("worker")
        cap = defaults.allowed_efforts[-1]
        calls = []

        def worker(request):
            calls.append(request)
            if len(calls) == 1:
                return TurnResult(True, 0, session_id="s-cap", worker_state="completed", metrics={"effort": cap})
            return complete(request, session_id=request.session_id, metrics={"effort": request.effort})

        engine = WorktreeOccEngine(worker)
        self.init(engine, "cap")
        result = engine.run_slice(self.repo, "batch", "cap", max_attempts=2)
        self.assertFalse(result["ok"])
        self.assertEqual(len(calls), 1)
        result = engine.run_slice(self.repo, "batch", "cap", continue_turn=True, expect_round=1, effort=cap)
        self.assertTrue(result["ok"], result)
        self.assertEqual([call.effort for call in calls], [defaults.effort, cap])
        for call in calls:
            self.assertEqual(call.model, defaults.model)
            self.assertEqual(call.budget.frozen_model, defaults.model)
            self.assertIsNone(call.timeout_sec)
        for bad in ("xhigh", "max"):
            with self.subTest(bad=bad), self.assertRaises(BbxError) as caught:
                engine.run_slice(self.repo, "batch", "cap", effort=bad)
            self.assertEqual((caught.exception.phase, caught.exception.code), ("run", "INVALID_EFFORT"))

    def test_invalid_worker_policy_never_dispatches_a_fallback(self):
        calls = []

        def worker(request):
            calls.append(request)
            return TurnResult(False, 75, reason="NO_COMMITS", metrics={"effort": "invalid"})

        engine = WorktreeOccEngine(worker)
        self.init(engine, "invalid")
        with self.assertRaises(BbxError) as caught:
            engine.run_slice(self.repo, "batch", "invalid", model="")
        self.assertEqual(caught.exception.code, "INVALID_MODEL")
        self.assertFalse(calls)
        result = engine.run_slice(self.repo, "batch", "invalid", max_attempts=2)
        self.assertEqual(result["reason"], "NO_COMMITS")
        self.assertEqual(len(calls), 1)

    def test_legacy_persisted_xhigh_spec_fails_cleanly_before_start_and_allows_reverify(self):
        def worker(request):
            return complete(request)

        engine = WorktreeOccEngine(worker)
        self.init(engine, "legacy")
        first = engine.run_slice(self.repo, "batch", "legacy")
        self.assertTrue(first["ok"], first)
        # Simulate a legacy persisted run spec containing retired worker effort "xhigh".
        _, state = _git.repository(self.repo)
        persisted = state.run("batch")
        persisted["slices"]["legacy"]["spec"]["effort"] = "xhigh"
        state.save_run(persisted)

        # Running a new worker turn fails before creating a started round (no ROUND_INTERRUPTED).
        with self.assertRaises(BbxError) as caught:
            engine.run_slice(self.repo, "batch", "legacy")
        self.assertEqual((caught.exception.phase, caught.exception.code), ("run", "INVALID_EFFORT"))
        self.assertEqual(len(state.run("batch")["slices"]["legacy"]["rounds"]), 1)

        # Reverify skips worker effort resolution and succeeds on the legacy slice.
        reverified = engine.reverify_slice(self.repo, "batch", "legacy", auto_stage=False)
        self.assertTrue(reverified["ok"], reverified)

        # After clearing/updating effort, normal slice execution continues cleanly.
        engine.update_spec(self.repo, "batch", "legacy", patch={"effort": None})
        resumed = engine.run_slice(self.repo, "batch", "legacy", findings="Recheck", auto_stage=True)
        self.assertTrue(resumed["ok"], resumed)
        self.assertTrue(resumed["staged"])

    def test_interrupted_round_can_continue_draft(self):
        head = None

        def worker(request):
            nonlocal head
            payload = parsed_prompt(request)
            if payload["round_id"] == "r1":
                head = payload["base_sha"]
                raise KeyboardInterrupt
            self.assertEqual(payload["expected_head_sha"], head)
            return complete(request)

        engine = WorktreeOccEngine(worker)
        self.init(engine, "resume")
        with self.assertRaises(KeyboardInterrupt):
            engine.run_slice(self.repo, "batch", "resume")
        with self.assertRaises(BbxError) as err:
            engine.run_slice(self.repo, "batch", "resume")
        self.assertEqual(err.exception.code, "LEASE_REQUIRED")
        lease, = engine.open_leases(self.repo, "delivery")
        self.assertEqual(lease.state, "UNKNOWN")
        stopped = engine.abort_lease(self.repo, branch="delivery", lease_id=lease.lease_id,
                                     confirm_stopped=lambda binding: StopConfirmation(True))
        self.assertEqual(stopped["state"], "ABORTED")
        with self.verifier(side_effect=self.verify_output):
            result = engine.run_slice(self.repo, "batch", "resume", continue_turn=True, expect_round=1, auto_stage=True)
        self.assertTrue(result["staged"], result)
        self.assertNotEqual(result["staged_oid"], head)

    def test_status_marks_sealed_missing_and_non_active_delegation_runs_stale(self):
        engine = WorktreeOccEngine(self.unexpected_worker)
        self.init(engine, "one", run_id="sealed-run")
        self.approve_delivery(engine)
        engine.merge_main(self.repo, "delivery", self.base, cleanup=False)
        status = {row["run_id"]: row["state"] for row in engine.status(self.repo)["runs"]}
        self.assertEqual(status["sealed-run"], "stale")

        engine.branch_configure(self.repo, "delivery", BranchContract(goal="Active"), reset=True)
        for idx, action in enumerate(("merge", "abort", "escalate")):
            deputy = engine.open_delegation(
                self.repo, branch="delivery", deputy_id=f"dep-{idx}", allow=[f"src/d{idx}.txt"],
                goal="Deputy", gate="test -f base.txt",
            )["child_branch"]
            rid = f"dep-run-{action}"
            engine.batch_init(self.repo, branch=deputy, run_id=rid, slices=[{
                "slice_id": "s1", "intent": "Work", "verify_cmd": "test -f base.txt",
                "scope": {"allowed": [f"src/d{idx}.txt"]},
            }])
            live_map = {row["run_id"]: row["state"] for row in engine.status(self.repo)["runs"]}
            self.assertEqual(live_map[rid], "active")
            if action == "merge":
                engine.merge_branch(self.repo, deputy, self.base, cleanup=False)
            elif action == "abort":
                engine.abort_delegation(self.repo, branch=deputy, reason="stop")
            else:
                engine.escalate_delegation(self.repo, branch=deputy, reason="blocked")
            stale_map = {row["run_id"]: row["state"] for row in engine.status(self.repo)["runs"]}
            self.assertEqual(stale_map[rid], "stale")

        live = self.init(engine, "two", run_id="live-ref")
        self.assertEqual({r["run_id"]: r["state"] for r in engine.status(self.repo)["runs"]}["live-ref"], "active")
        _git.git(self.repo, "update-ref", "-d", live["target_ref"])
        self.assertEqual({r["run_id"]: r["state"] for r in engine.status(self.repo)["runs"]}["live-ref"], "stale")

    def test_wait_receipt_projects_group_fields_and_local_failure_attribution(self):
        from contracts.ports.worktree_contract import ScopeLease
        run = {
            "landed": {
                "mode": "absorb_group",
                "lease_ids": ["l1", "l2"],
                "landed_oid": "oid-2",
                "slice_heads": {"s1": "oid-1", "s2": "oid-2"},
            },
            "partial_landed": None,
            "slices": {
                "s1": {"rounds": [{"lease_id": "l1", "turn": {"worker_state": "completed", "summary": "ok"},
                                   "join_verify": {"ok": True}}]},
                "s2": {"rounds": [{"lease_id": "l2", "pinned_oid": "src-2",
                                   "local_verify": {"ok": False, "command": "pytest"},
                                   "turn": {"worker_state": "completed", "summary": "bad"}}]},
            },
        }
        absorbed = _status.wait_receipt(
            run, ScopeLease("l1", "req", "feat/x", "inst", "run", "s1", 1, "ABSORBED", ("a",)),
        )
        self.assertEqual(absorbed["group_lease_ids"], ["l1", "l2"])
        self.assertEqual(absorbed["group_landed_oid"], "oid-2")
        escalated = _status.wait_receipt(
            run, ScopeLease("l2", "req", "feat/x", "inst", "run", "s2", 1, "ESCALATED", ("b",), detail="VERIFY_NONZERO_EXIT"),
        )
        self.assertEqual(escalated["failure_attribution"], {
            "failure_class": "local_candidate_failure",
            "tree_oid": "src-2",
            "failed_cmd": "pytest",
            "contributing_slices": ["s2"],
        })


if __name__ == "__main__":
    unittest.main()
