"""Branch goals, standalone submission, and review receipt validation."""

from __future__ import annotations

from hashlib import sha256
import json
import os
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

from assembly.container import find_agy_session
from contracts.ports.runner_contract import WORKER_RECEIPT_SCHEMA, TurnRequest, TurnResult
from contracts.primitives.runtime_env import resolve_cache_dir
from tests.assembly import _assembly_test_base
from tests.assembly._assembly_test_base import ISSUES, PASS
from tests.assembly.fixtures import commit, git, ledger_rows
from tests.contracts._occ_test_base import complete


class AssemblyBranchReviewTests(_assembly_test_base.RuntimeTestBase):
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.home)}))

    def _json_object(self, pairs):
        result = {}
        for key, value in pairs:
            self.assertNotIn(key, result, f"Duplicate JSON field: {key}")
            result[key] = value
        return result

    def test_find_session_under_symlink_home(self):
        alias = self.tmp / "alias"
        alias.symlink_to(self.home, target_is_directory=True)
        session = alias / ".gemini/antigravity/brain/example"
        session.mkdir(parents=True)
        link = session.with_name("link")
        link.symlink_to(session, target_is_directory=True)
        with patch.dict(os.environ, HOME=str(alias)):
            self.assertEqual(find_agy_session(str(session)), session)
            self.assertEqual(find_agy_session(str(session.resolve())), session.resolve())
            self.assertEqual(find_agy_session(session.name), session)
            self.assertIsNone(find_agy_session(str(link)))
            self.assertIsNone(find_agy_session(str(session / ".." / session.name)))

    def test_exec_policy_defaults_overrides_and_invalid_model(self):
        repo = self.tmp / "exec"
        self.init_repo(repo)
        args = ("exec", str(repo), "--prompt-text", "Inspect")
        rt = self.runtime
        with patch.object(rt.runner, "run_turn", return_value=TurnResult(True, 0)) as run:
            self._local_bbx(rt, *args)
            self._local_bbx(rt, *args, "--model", "custom", "--effort", "max")
            denied = self._local_bbx(rt, *args, "--model", " ", expected_code=2)
        self.assertEqual(denied["code"], "INVALID_ARGUMENTS")
        requests = [call.args[0] for call in run.call_args_list]
        self.assertEqual([req.role for req in requests], ["exec", "exec"])
        self.assertEqual([(r.model, r.effort) for r in requests], [(None, None), ("custom", "max")])

    def test_worker_and_review_envelopes_reference_each_primary_source_once(self):
        repo = self.tmp / "envelope"
        session = self.home / ".gemini/antigravity/brain/example"
        session.mkdir(parents=True)
        plan = session / "plan.md"
        objective = "Deliver feature.txt with proof of verification."
        plan.write_text(objective, encoding="utf-8")
        base = self.init_repo(repo, {"AGENTS.md": "Repository rules belong in this file.\n"})
        self.enterContext(patch("tempfile.tempdir", str(self.tmp)))
        runtime = self.runtime
        args = (str(repo), "--branch", "feat/example")
        gate = "test -s feature.txt"
        seen = []
        prompts = _assembly_test_base.REPO_ROOT / "boxes/conductor/prompts"

        def turn(request: TurnRequest, *, request_id: str | None = None) -> TurnResult:
            envelope = json.loads(request.prompt, object_pairs_hook=self._json_object)
            seen.append(envelope)
            self.assertEqual(request.prompt.count(str(plan)), 1)
            for source in (str(plan), objective, (repo / "AGENTS.md").read_text().strip()):
                self.assertNotIn(source, request.instructions)
            cwd = Path(request.cwd)
            if request.role == "worker":
                self.assertEqual(request.sandbox, "readonly")
                self.assertEqual(envelope["plan"], str(plan))
                self.assertEqual(envelope["plan_role"], "primary")
                self.assertNotIn("branch_goal", envelope)
                self.assertNotIn("goal", envelope)
                self.assertNotIn("prior_review", envelope)
                self.assertEqual(envelope["documents"], {"plan": objective})
                self.assertEqual(envelope["context"][0]["text"], "1: Repository rules belong in this file.\n")
                self.assertNotIn("gate", envelope)
                self.assertEqual(request.output_schema, WORKER_RECEIPT_SCHEMA)
                self.assertEqual(envelope["verify_cmd"], gate)
                self.assertEqual(envelope["scope"]["protected"], ["AGENTS.md"])
                self.assertEqual(envelope["agy_session_dir"], str(session))
                self.assertNotIn("agy_session_dir_instructions", envelope)
                return complete(request, "feature.txt", contents={"feature.txt": "verified\n"})

            self.assertNotIn(objective, request.prompt)
            self.assertEqual(request.role, "review")
            self.assertEqual(request.sandbox, "cow")
            self.assertEqual(request.effort, "high")
            self.assertNotEqual(cwd, Path(request.repo))
            self.assertEqual(envelope["review_mode"], "trunk_final")
            self.assertEqual(envelope["objective"]["plan"], str(plan))
            self.assertEqual(envelope["objective"]["plan_role"], "primary")
            self.assertNotIn("prior_review", envelope["scope"])
            self.assertEqual(envelope["scope"]["changed_files"], ["feature.txt"])
            checks = envelope["preflight_checks"]
            gate_verified = dict(checks["gate_verified"])
            duration_ms = gate_verified.pop("duration_ms")
            self.assertIs(type(duration_ms), int)
            self.assertGreaterEqual(duration_ms, 0)
            queue_wait_ms = gate_verified.pop("queue_wait_ms")
            self.assertIs(type(queue_wait_ms), int)
            self.assertGreaterEqual(queue_wait_ms, 0)
            self.assertEqual(gate_verified, {
                "ok": True, "command": gate, "exit_code": 0,
                "full_suite_verified": False, "forbid_redundant_tests": False,
            })
            self.assertEqual(checks["protect_check"]["protect"], ["AGENTS.md"])
            self.assertEqual(envelope["head_sha"], git(cwd, "rev-parse", "HEAD").stdout.strip())
            self.assertEqual(envelope["base_ref"], "refs/heads/main")
            self.assertEqual(envelope["base_sha"], git(cwd, "rev-parse", envelope["base_ref"]).stdout.strip())
            self.assertEqual(envelope["main_base_sha"], envelope["base_sha"])
            self.assertEqual(request.instructions.count(str(session)), 1)
            template = (prompts / "CODE_REVIEW_PROMPT.md").read_text(encoding="utf-8")
            self.assertTrue(request.instructions.endswith(template))
            schema = (prompts / "CODE_REVIEW_SCHEMA.json").read_text(encoding="utf-8")
            self.assertEqual(request.output_schema, json.loads(schema))
            return PASS

        self._local_bbx(runtime, "branch", *args, "--plan", str(plan), "--gate", gate, "--protect", '["AGENTS.md"]')
        with patch.object(runtime.runner, "run_turn", side_effect=turn):
            waited = self._submit_wait(*args, "--request-id", "initial", "--allow", "feature.txt", "--verify-cmd", gate)
            review = self._local_bbx(runtime, "review", *args)
        self.assertEqual((review["repo_head_sha"], review["main_base_sha"]), (waited["landed_oid"], base))
        self.assertIs(type(review["preflight_gate_ms"]), int)
        self.assertIs(type(review["review_llm_ms"]), int)
        self.assertGreaterEqual(review["preflight_gate_ms"], 0)
        self.assertGreaterEqual(review["review_llm_ms"], 0)
        self.assertEqual(len(seen), 2)

    def test_goal_only_batch_review_and_upsert_enforce_latest_protection(self) -> None:
        repo = self.tmp / "goal-only"
        self.init_repo(repo, {"README.md": "original\n", "frozen.txt": "reserved\n"})
        self.enterContext(patch("tempfile.tempdir", str(self.tmp)))
        rt = self.runtime
        branch = "feat/batch-goal"
        args = (str(repo), "--branch", branch)
        goal = "Deliver the two batch outputs"
        gate = "test -s one.txt && test -s two.txt"
        initial = self._local_bbx(rt, "branch", *args, "--goal", goal, "--gate", gate, "--protect", "README.md")
        slices = [{"slice_id": sid, "scope": {"allowed": [f"{sid}.txt"]}} for sid in ("one", "two")]
        envelopes = []
        workers_ready = Barrier(len(slices))

        def turn(request: TurnRequest, *, request_id: str | None = None) -> TurnResult:
            envelope = json.loads(request.prompt)
            envelopes.append(envelope)
            if request.role == "worker":
                self.assertEqual(request.sandbox, "readonly")
                self.assertEqual(envelope["branch_goal"], goal)
                self.assertNotIn("goal", envelope)
                self.assertNotIn("plan", envelope)
                workers_ready.wait(timeout=10)
                self.assertNotIn("intent", envelope)
                self.assertEqual(envelope["verify_cmd"], "true")
                self.assertEqual(envelope["scope"]["protected"], ["README.md"])
                filename = envelope["slice_id"] + ".txt"
                return complete(request, filename, contents={filename: filename + "\n"})
            self.assertEqual(envelope["objective"]["branch_goal"], goal)
            self.assertNotIn("plan", envelope["objective"])
            self.assertEqual(envelope["preflight_checks"]["gate_verified"]["command"], gate)
            return PASS

        with patch.object(rt.runner, "run_turn", side_effect=turn):
            waited = self._submit_wait(*args, "--request-id", "initial", "--slices", json.dumps(slices),
                                   "--verify-cmd", "true")
            first = self._local_bbx(rt, "review", *args)
            self.assertEqual(first["verdict"], "PASS")
            updated = self._local_bbx(rt, "branch", *args, "--goal", goal, "--gate", gate,
                                      "--protect", "README.md,frozen.txt")
            self.assertEqual(updated["instance_id"], initial["instance_id"])
            self.assertEqual(updated["contract_version"], initial["contract_version"] + 1)
            result = self._local_bbx(rt, "review", *args)
            self.assertEqual(result["round"], 2)
            self.assertEqual(envelopes[-1]["preflight_checks"]["protect_check"]["protect"], ["README.md", "frozen.txt"])
        self.assertEqual(sorted(envelope["slice_id"] for envelope in envelopes if "slice_id" in envelope), ["one", "two"])
        self.assertEqual(envelopes[-1]["scope"]["prior_review"], first["out"])

        leader = f"[SUBAGENT_LOCK role=squad_lead branch={branch} repo={repo} protect=README.md,hold.txt]"
        submit = {"request_id": "guard", "allow": ["one.txt"], "repo": str(repo), "branch": branch, "verify_cmd": "true"}
        for tool, operands, expected in (
            ("edit_file", {"path": "frozen.txt"}, "deny"),
            ("run_command", {"commandLine": "git add frozen.txt"}, "deny"),
            ("bbx_submit", submit, "deny"),
            ("bbx_submit", {**submit, "protect": ["hold.txt"]}, "allow"),
            ("bbx_update_spec", {"repo": str(repo), "run_id": waited["run_id"], "slice_id": "one", "patch": {
                "scope": {"allowed": ["one.txt"], "protected": ["README.md", "hold.txt"]},
            }}, "deny"),
        ):
            with self.subTest(tool=tool, operands=operands):
                decision = self._pre_tool_decision(rt, {
                    "cwd": updated["child_wt"], "lastUserInput": leader, "toolCall": {"name": tool, "args": operands},
                })
                self.assertEqual(decision["decision"], expected, decision)

    def test_standalone_submit_review_export_and_invalid_review_receipt(self) -> None:
        repo = self.tmp / "standalone"
        self.init_repo(repo)
        self.enterContext(patch("tempfile.tempdir", str(self.tmp)))
        plan = self.tmp / "plan.md"
        plan.write_text("Deliver standalone.txt.\n", encoding="utf-8")
        rt = self.runtime
        args = (str(repo), "--branch", "feat/standalone")
        gate = "test -s standalone.txt"

        def worker(request: TurnRequest, *, request_id: str | None = None) -> TurnResult:
            return complete(request, "standalone.txt", contents={"standalone.txt": "delivered\n"})

        with patch.object(rt.runner, "run_turn", side_effect=worker):
            waited = self._submit_wait(*args, "--request-id", "initial", "--allow", "standalone.txt",
                                       "--intent", "Deliver standalone.txt", "--plan", str(plan),
                                       "--protect", "README.md", "--verify-cmd", gate)
        child = Path(rt.occ.status(repo, waited["run_id"])["run"]["child_wt"])
        self.assertEqual(self._local_bbx(rt, "review", *args, "--gate", gate, "--focus", "Review standalone",
                                        "--out", str(child / "review.json"), expected_code=2)["code"],
                         "HOST_PATH_DISALLOWED")
        self.assertFalse((child / "review.json").exists())
        template = child / "README.md"
        self.assertEqual(self._local_bbx(rt, "exec", str(child), "--prompt-text", "Inspect",
                                        "--instructions", str(template), expected_code=2)["code"],
                         "HOST_PATH_DISALLOWED")
        self.assertEqual(self._local_bbx(rt, "update-spec", str(repo), waited["run_id"], "s1",
                                        "--patch", '{"verify_cmd":"cat ~/.netrc"}', expected_code=2)["code"],
                         "VERIFY_CMD_DISALLOWED")
        export = self.tmp / "out" / "review.json"
        review_args = ("review", *args, "--gate", gate, "--protect", "README.md", "--out", str(export))
        with patch.object(rt.runner, "run_turn", return_value=TurnResult(True, 0, raw_text='{"intent_aligned":true}')):
            denied = self._local_bbx(rt, *review_args, "--focus", "Review standalone", expected_code=1)
        self.assertEqual(denied["code"], "INVALID_REVIEW_REPORT")
        self.assertFalse(export.exists())
        [status] = self._local_bbx(rt, "status", str(repo))["branches"]
        self.assertFalse(status["configured"])
        self.assertEqual(status["review_status"], "UNREVIEWED")
        self.assertIsNone(status["latest_review"])

        def turn(request: TurnRequest) -> TurnResult:
            envelope = json.loads(request.prompt)
            self.assertEqual((request.model, request.effort), ("custom", "max"))
            self.assertEqual(envelope["objective"]["plan"], str(plan))
            checks = envelope["preflight_checks"]
            self.assertEqual(checks["gate_verified"]["command"], gate)
            self.assertEqual(checks["protect_check"]["protect"], ["README.md"])
            self.assertNotIn("branch_goal", envelope["objective"])
            self.assertNotIn("prior_review", envelope["scope"])
            return PASS

        with patch.object(rt.runner, "run_turn", side_effect=turn):
            accepted = self._local_bbx(rt, *review_args, "--plan", str(plan), "--model", "custom", "--effort", "max")
        self.assertEqual((accepted["round"], accepted["verdict"], accepted["out"]), (1, "PASS", str(export)))
        self.assertEqual(Path(accepted["out_path"]).read_bytes(), export.read_bytes())

    def test_protect_and_conflict_markers_stop_review_before_gate_and_archive(self) -> None:
        repo = self.tmp / "preflight"
        self.init_repo(repo)
        rt = self.runtime
        args = (str(repo), "--branch", "feat/preflight")
        branch = self._local_bbx(rt, "branch", *args, "--goal", "Rename README", "--gate", "true")
        child = Path(branch["child_wt"])
        git(child, "mv", "README.md", "renamed.md")
        (child / "renamed.md").write_text("<<<<<<< HEAD\n", encoding="utf-8")
        commit(child, "-am", "Rename with unresolved conflict")
        with patch.object(rt.occ, "verify_checkout") as gate, patch.object(rt.runner, "run_turn") as run:
            denied = self._local_bbx(rt, "review", *args, "--protect", "README.*", expected_code=1)
            self.assertEqual((denied["reason"], denied["violations"]), ("REVIEW_PROTECT_VIOLATION", ["README.md"]))
            conflict = self._local_bbx(rt, "review", *args, expected_code=1)
            self.assertEqual(conflict["reason"], "REVIEW_CONFLICT_MARKERS")
            self.assertIn("renamed.md:1:", conflict["conflict_markers"][0])
            gate.assert_not_called()
            run.assert_not_called()
        self.assertEqual(rt.occ.active_branch(repo, "feat/preflight").reviews, ())

    def test_gate_failure_leaves_review_unrecorded(self) -> None:
        repo = self.tmp / "red-gate"
        main = self.init_repo(repo)
        self.enterContext(patch("tempfile.tempdir", str(self.tmp)))
        rt = self.runtime
        args = (str(repo), "--branch", "feat/red-gate")
        export = self.tmp / "review.json"

        for gate, gate_code, gate_reason in (
            ("exit 7", 7, "VERIFY_NONZERO_EXIT"),
            ("printf 'Ran 0 tests\\n'", 0, "VERIFY_VACUOUS"),
        ):
            with self.subTest(gate=gate):
                branch = self._local_bbx(rt, "branch", *args, "--goal", "Deliver", "--gate", gate)
                exit_code = gate_code or 1
                before = len(ledger_rows(self.log_dir))
                with patch.object(rt.runner, "run_turn") as run:
                    receipt = self._local_bbx(rt, "review", *args, "--out", str(export), expected_code=exit_code)
                run.assert_not_called()
                self.assertFalse(receipt["ok"])
                self.assertEqual((receipt["reason"], receipt["exit_code"]), ("REVIEW_GATE_FAILED", exit_code))
                self.assertEqual((receipt["repo_head_sha"], receipt["main_base_sha"]), (main, main))
                self.assertEqual(receipt["instance_id"], branch["instance_id"])
                [event] = ledger_rows(self.log_dir)[before:]
                self.assertEqual(receipt["preflight_event_id"], event["event_id"])
                self.assertEqual((event["action"], event["anomaly_type"], event["exit_code"]),
                                 ("verify_failed", "VERIFY_CMD_FAILED", exit_code))
                self.assertEqual(event["local_only"]["repo"], str(repo))
                self.assertEqual(event["local_only"]["raw_diag"], "REVIEW_GATE_FAILED")
                self.assertEqual(event["metrics"]["instance_id"], branch["instance_id"])
                self.assertEqual(event["metrics"]["gate_reason"], gate_reason)
                gate_result = receipt["gate_result"]
                self.assertFalse(gate_result["ok"])
                self.assertEqual((gate_result["command"], gate_result["exit_code"], gate_result["reason"]),
                                 (gate, gate_code, gate_reason))
                self.assertFalse(export.exists())
                self.assertFalse(resolve_cache_dir("bbx-reviews").exists())
                [status] = self._local_bbx(rt, "status", str(repo))["branches"]
                self.assertEqual(status["review_status"], "UNREVIEWED")
                self.assertIsNone(status["latest_review"])

        with patch.object(rt.ledger, "append_event", side_effect=OSError("full")) as append:
            failed = self._local_bbx(rt, "review", *args, expected_code=1)
        append.assert_called_once()
        self.assertEqual(failed["reason"], "REVIEW_GATE_FAILED")
        self.assertEqual(failed["instance_id"], branch["instance_id"])

    def test_clean_sync_merge_skips_model_unless_review_inputs_change(self) -> None:
        repo = self.tmp / "sync-review"
        self.init_repo(repo, {
            "README.md": "# Target Repo\n",
            "Makefile": "check:\n\t@git rev-parse --verify refs/heads/main && test -s feature.txt && touch build-output\n",
        })
        self.enterContext(patch("tempfile.tempdir", str(self.tmp)))
        rt = self.runtime
        args = (str(repo), "--branch", "feat/sync-review")
        gate = "make check"
        branch = self._local_bbx(rt, "branch", *args, "--goal", "Deliver feature.txt", "--gate", gate,
                                 "--protect", "README.md")
        child = Path(branch["child_wt"])
        (child / "feature.txt").write_text("feature\n", encoding="utf-8")
        git(child, "add", "feature.txt")
        git(child, "commit", "-m", "Feature")

        def model_review(request: TurnRequest) -> TurnResult:
            cwd = Path(request.cwd)
            self.assertFalse((cwd / "build-output").exists())
            self.assertEqual(git(cwd, "status", "--porcelain").stdout, "")
            return PASS

        with patch.object(rt.runner, "run_turn", side_effect=model_review) as run:
            first = self._local_bbx(rt, "review", *args)
            run.assert_called_once()
            request = run.call_args.args[0]
            self.assertEqual(json.loads(request.prompt)["preflight_checks"]["gate_verified"]["command"], gate)
        self.assertEqual(first["round"], 1)
        self.assertTrue(first["frozen_objective_reviewed"])

        def advance_main(round_no):
            (repo / "upstream.txt").write_text(f"upstream {round_no}\n", encoding="utf-8")
            git(repo, "add", "upstream.txt")
            git(repo, "commit", "-m", "Advance main")
            git(child, "merge", "--no-edit", "main")

        plan = self.tmp / "sync-plan.md"
        plan.write_text("Inspect the synced branch against this plan.\n", encoding="utf-8")
        for round_no, (field, option, expected) in enumerate((
            ("focus", "Inspect the synced branch", "Inspect the synced branch"),
            ("protect", "README.md,other.txt", ["README.md", "other.txt"]),
            ("plan", str(plan), str(plan)),
        ), start=2):
            with self.subTest(field=field):
                advance_main(round_no)
                with patch.object(rt.runner, "run_turn", side_effect=model_review) as run:
                    reviewed = self._local_bbx(rt, "review", *args, f"--{field}", option)
                    run.assert_called_once()
                    envelope = json.loads(run.call_args.args[0].prompt)
                    if field == "protect":
                        self.assertEqual(envelope["preflight_checks"]["protect_check"]["protect"], expected)
                    else:
                        self.assertEqual(envelope["objective"][field], expected)
                    self.assertEqual(envelope["objective"]["branch_goal"], "Deliver feature.txt")
                self.assertEqual(reviewed["round"], round_no)
                self.assertFalse(reviewed["gate_only_refresh"])
                self.assertEqual(reviewed["frozen_objective_reviewed"], field != "plan")

        advance_main(5)
        with patch.object(rt.runner, "run_turn", side_effect=model_review) as run:
            reviewed = self._local_bbx(rt, "review", *args)
            run.assert_called_once()
            envelope = json.loads(run.call_args.args[0].prompt)
            self.assertEqual(envelope["objective"]["branch_goal"], "Deliver feature.txt")
            self.assertNotIn("plan", envelope["objective"])
        self.assertEqual(reviewed["round"], 5)
        self.assertFalse(reviewed["gate_only_refresh"])
        self.assertTrue(reviewed["frozen_objective_reviewed"])

        advance_main(6)
        head = git(child, "rev-parse", "HEAD").stdout.strip()
        main = git(repo, "rev-parse", "HEAD").stdout.strip()
        export = self.tmp / "refreshed.json"
        with patch.object(rt.runner, "run_turn") as run:
            refreshed = self._local_bbx(rt, "review", *args, "--out", str(export), "--protect", "README.md")
            run.assert_not_called()
        self.assertTrue(refreshed["ok"])
        self.assertEqual(refreshed["exit_code"], 0)
        self.assertTrue(refreshed["skipped_llm"])
        self.assertTrue(refreshed["gate_only_refresh"])
        self.assertEqual(refreshed["round"], 6)
        self.assertEqual((refreshed["repo_head_sha"], refreshed["reviewed_sha"], refreshed["main_base_sha"]),
                         (head, head, main))
        self.assertEqual(refreshed["out"], str(export))
        self.assertEqual(Path(refreshed["out_path"]).read_bytes(), export.read_bytes())
        report = json.loads(export.read_bytes())
        self.assertEqual(report, {
            "verdict": "PASS", "intent_aligned": True, "problem_summary": refreshed["summary"],
            "issues": [], "assumptions": [], "open_items": [],
        })
        for evidence in ("round 5", gate, "exited 0", head, main):
            self.assertIn(evidence, report["problem_summary"])
        [status] = self._local_bbx(rt, "status", str(repo))["branches"]
        self.assertEqual(status["review_status"], "FRESH")
        self.assertTrue(status["latest_review"]["gate_only_refresh"])

    def test_same_path_plan_edit_requires_model_review_after_clean_sync(self) -> None:
        repo = self.tmp / "plan-review"
        self.init_repo(repo, {"Makefile": "check:\n\t@test -s feature.txt\n"})
        self.enterContext(patch("tempfile.tempdir", str(self.tmp)))
        plan = self.tmp / "delivery.md"
        plan.write_text("Deliver feature.txt.\n", encoding="utf-8")
        rt = self.runtime
        args = (str(repo), "--branch", "feat/plan-review")
        registration = ("--plan", str(plan), "--gate", "make check")
        branch = self._local_bbx(rt, "branch", *args, *registration)
        child = Path(branch["child_wt"])
        (child / "feature.txt").write_text("feature\n", encoding="utf-8")
        git(child, "add", "feature.txt")
        git(child, "commit", "-m", "Feature")

        with patch.object(rt.runner, "run_turn", return_value=PASS) as run:
            first = self._local_bbx(rt, "review", *args)
            run.assert_called_once()
        self.assertEqual(first["plan_sha256"], sha256(plan.read_bytes()).hexdigest())

        def sync_main(contents: str) -> None:
            (repo / "upstream.txt").write_text(contents, encoding="utf-8")
            git(repo, "add", "upstream.txt")
            git(repo, "commit", "-m", "Advance main")
            git(child, "merge", "--no-edit", "main")

        sync_main("first update\n")
        with patch.object(rt.runner, "run_turn") as run:
            refresh = self._local_bbx(rt, "review", *args)
            run.assert_not_called()
        self.assertTrue(refresh["gate_only_refresh"])
        self.assertEqual(refresh["plan_sha256"], first["plan_sha256"])

        plan.write_text("Deliver feature.txt and extra.txt.\n", encoding="utf-8")
        updated = self._local_bbx(rt, "branch", *args, *registration)
        self.assertEqual(updated["contract_version"], branch["contract_version"])
        sync_main("second update\n")

        def review_updated_plan(request: TurnRequest) -> TurnResult:
            envelope = json.loads(request.prompt)
            self.assertEqual(envelope["review_mode"], "trunk_final")
            self.assertEqual(envelope["objective"]["plan"], str(plan))
            self.assertIn("extra.txt", Path(envelope["objective"]["plan"]).read_text(encoding="utf-8"))
            self.assertFalse((Path(request.cwd) / "extra.txt").exists())
            return ISSUES

        with patch.object(rt.runner, "run_turn", side_effect=review_updated_plan) as run:
            reviewed = self._local_bbx(rt, "review", *args)
            run.assert_called_once()
        self.assertFalse(reviewed["gate_only_refresh"])
        self.assertEqual(reviewed["verdict"], "ISSUES_FOUND")
        self.assertEqual(reviewed["plan_sha256"], sha256(plan.read_bytes()).hexdigest())

    def test_tree_review_falls_back_when_merged_plan_bytes_change(self) -> None:
        repo = self.tmp / "plan-tree"
        self.init_repo(repo, {"Makefile": "check:\n\t@test -s feature.txt\n"})
        self.enterContext(patch("tempfile.tempdir", str(self.tmp)))
        plan = self.tmp / "tree.md"
        original = b"Integrate feature.txt.\n"
        revised = b"Integrate feature.txt and extra.txt.\n"
        plan.write_bytes(original)
        rt = self.runtime
        trunk_args = (str(repo), "--branch", "feat/tree")
        child_args = (str(repo), "--branch", "feat/tree--child")
        registration = ("--plan", str(plan), "--gate", "make check")
        trunk = self._local_bbx(rt, "branch", *trunk_args, *registration)
        goal = "Deliver feature.txt"
        child = Path(self._local_bbx(rt, "branch", *child_args, *registration, "--base", "feat/tree",
                                     "--goal", goal)["child_wt"])
        (child / "feature.txt").write_text("feature\n", encoding="utf-8")
        git(child, "add", "feature.txt")
        head = commit(child, "-m", "Deliver feature")
        export = self.tmp / "child-review.json"
        with (patch.object(rt.occ, "verify_checkout") as gate,
              patch.object(rt.runner, "run_turn") as model,
              patch.object(rt.occ, "commit_branch_review") as archive):
            denied = self._local_bbx(rt, "review", *child_args, "--multi-agent", "--out", str(export), expected_code=2)
            self.assertEqual(denied["code"], "SUBBRANCH_REVIEW_DISALLOWED")
            gate.assert_not_called()
            model.assert_not_called()
            archive.assert_not_called()
        self.assertFalse(export.exists())
        self.assertFalse(resolve_cache_dir("bbx-reviews").exists())
        self.assertEqual(rt.occ.active_branch(repo, "feat/tree--child").reviews, ())
        merged = self._local_bbx(rt, "merge-branch", str(repo), "feat/tree--child", head)
        self.assertEqual(merged["merged_child"]["verified_sha"], head)

        with patch.object(rt.runner, "run_turn", return_value=PASS) as run:
            aggregate = self._local_bbx(rt, "review", *trunk_args, "--multi-agent")
            run.assert_called_once()
        envelope = json.loads(run.call_args.args[0].prompt)
        self.assertTrue(run.call_args.args[0].multi_agent)
        self.assertEqual(aggregate["review_mode"], "trunk_final")
        self.assertEqual(aggregate["merged_child_count"], 1)
        self.assertFalse(aggregate["gate_only_refresh"])
        self.assertEqual(envelope["objective"]["plan"], str(plan))
        self.assertEqual(envelope["objective"]["plan_role"], "primary")
        self.assertEqual(aggregate["plan_sha256"], sha256(original).hexdigest())

        plan.write_bytes(revised)
        updated = self._local_bbx(rt, "branch", *trunk_args, *registration)
        self.assertEqual(updated["contract_version"], trunk["contract_version"])
        with patch.object(rt.runner, "run_turn", return_value=PASS) as run:
            full = self._local_bbx(rt, "review", *trunk_args)
            run.assert_called_once()
        self.assertFalse(full["gate_only_refresh"])
        self.assertEqual(full["plan_sha256"], sha256(revised).hexdigest())
        self.assertEqual(full["review_mode"], "trunk_final")

        (repo / "upstream.txt").write_text("upstream\n", encoding="utf-8")
        git(repo, "add", "upstream.txt")
        git(repo, "commit", "-m", "Advance main")
        git(Path(trunk["child_wt"]), "merge", "--no-edit", "main")
        archive = rt.occ.commit_branch_review

        def edit_before_archive(*args, **kwargs):
            if kwargs.get("gate_only_refresh"):
                plan.write_bytes(original)
            return archive(*args, **kwargs)

        with (patch.object(rt.occ, "commit_branch_review", side_effect=edit_before_archive) as publish,
              patch.object(rt.occ, "verify_checkout", wraps=rt.occ.verify_checkout) as gate,
              patch.object(rt.runner, "run_turn", return_value=ISSUES) as run):
            reviewed = self._local_bbx(rt, "review", *trunk_args)
            gate.assert_called_once()
            run.assert_called_once()
            self.assertEqual([call.kwargs["review_mode"] for call in publish.call_args_list],
                             ["gate_only_skip", "trunk_final"])
        self.assertFalse(reviewed["gate_only_refresh"])
        self.assertEqual(reviewed["plan_sha256"], sha256(original).hexdigest())
        self.assertEqual(reviewed["round"], full["round"] + 1)
        self.assertEqual(json.loads(Path(reviewed["out_path"]).read_bytes())["verdict"], "ISSUES_FOUND")

    def test_parent_plan_change_includes_child_in_full_trunk_review(self) -> None:
        repo = self.tmp / "plan-tree"
        self.init_repo(repo)
        self.enterContext(patch("tempfile.tempdir", str(self.tmp)))
        plan = self.tmp / "tree.md"
        original = b"Integrate feature.txt.\n"
        plan.write_bytes(original)
        rt = self.runtime
        trunk_args = (str(repo), "--branch", "feat/tree")
        child_branch = "feat/tree--child"
        trunk = self._local_bbx(rt, "branch", *trunk_args, "--plan", str(plan), "--gate", "test -s feature.txt")
        child = Path(self._local_bbx(rt, "branch", str(repo), "--branch", child_branch, "--base", "feat/tree",
                                     "--goal", "Deliver feature.txt", "--gate", "test -s feature.txt")["child_wt"])
        incomplete = commit(child, "--allow-empty", "-m", "Missing feature")
        with patch.object(rt.runner, "run_turn") as model:
            denied = self._local_bbx(rt, "merge-branch", str(repo), child_branch, incomplete, expected_code=1)
            self.assertEqual(denied["code"], "CHILD_GATE_FAILED")
            self.assertEqual(denied["gate_result"]["command"], "test -s feature.txt")
            model.assert_not_called()
        self.assertEqual(git(repo, "rev-parse", "feat/tree").stdout, git(repo, "rev-parse", "main").stdout)
        (child / "feature.txt").write_text("feature\n", encoding="utf-8")
        git(child, "add", "feature.txt")
        head = commit(child, "-m", "Deliver feature")

        plan.write_bytes(b"Integrate feature.txt and extra.txt.\n")
        digest = sha256(plan.read_bytes()).hexdigest()
        merge_args = ("merge-branch", str(repo), child_branch, head)
        merged = self._local_bbx(rt, *merge_args)
        self.assertEqual(merged["parent_instance_id"], trunk["instance_id"])
        self.assertEqual(merged["merged_child"]["changed_files"], ["feature.txt"])
        self.assertEqual(git(repo, "rev-parse", "feat/tree").stdout.strip(), head)

        with patch.object(rt.runner, "run_turn", return_value=ISSUES) as run:
            reviewed = self._local_bbx(rt, "review", *trunk_args, "--focus", "Check for extra.txt")
            run.assert_called_once()
        self.assertEqual(reviewed["review_mode"], "trunk_final")
        self.assertEqual(reviewed["plan_sha256"], digest)
        scope = json.loads(run.call_args.args[0].prompt)["scope"]
        [fact] = scope["merged_children"]
        self.assertEqual((fact["child_ref"], fact["verified_sha"]), ("refs/heads/" + child_branch, head))
        self.assertEqual(scope["changed_files"], ["feature.txt"])
        self.assertEqual(reviewed["reviewed_sha"], head)
        self.assertEqual(reviewed["verdict"], "ISSUES_FOUND")
        self.assertFalse(reviewed["gate_only_refresh"])
