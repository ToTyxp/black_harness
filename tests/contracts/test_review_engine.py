"""ReviewPort exam using immutable OCC facts and isolated port doubles."""

from contextlib import nullcontext
from dataclasses import FrozenInstanceError, asdict, replace
from hashlib import sha256
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import ANY, Mock, patch

from boxes.review_engine import ReviewEngine
from boxes.review_engine.envelope import build_envelope
from boxes.review_engine.modes import choose_route
from boxes.review_engine.preflight import preflight
from contracts.ports.guard_contract import SecurityGuardPort
from contracts.ports.ledger_contract import FactLedgerPort
from contracts.policies.review_policy import REVIEW_POLICY_PATH, RepairBudget, get_review_policy, load_review_policy
from contracts.ports.review_contract import ReviewEnvelope, ReviewOutcome, ReviewPreflightResult, ReviewRequest
from contracts.ports.runner_contract import CodexRunnerPort, TurnResult
from contracts.ports.worktree_contract import (
    BranchContract, BranchReviewRecord, BranchReviewSnapshot, MergedChildRecord, ReviewDiffCheck, VerifyResult,
    WorktreeOccPort,
)
from vocab import BbxError


PROMPTS = Path(__file__).resolve().parents[2] / "boxes/conductor/prompts"
PASS = {"verdict": "PASS", "intent_aligned": True, "problem_summary": "Gate passed.",
        "issues": [], "assumptions": [], "open_items": []}
ISSUE = {"severity": "P1", "title": "Wrong result", "location": "a.py:3", "fix": "Return the value."}
BLOCKED = {**PASS, "verdict": "ISSUES_FOUND", "issues": [ISSUE]}
BASE, PRIOR, HEAD = "a" * 40, "b" * 40, "c" * 40


class ReviewEngineExam(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.occ = Mock(spec=WorktreeOccPort)
        self.occ.verify_checkout.return_value = VerifyResult(True, 0, "make check", "", "", False)
        self.occ.commit_branch_review.side_effect = self.archive
        self.runner = Mock(spec=CodexRunnerPort)
        self.runner.run_turn.return_value = TurnResult(True, 0, raw_text=json.dumps(PASS))
        self.guard = Mock(spec=SecurityGuardPort)
        self.guard.validate_bbx_paths.return_value = None
        self.guard.validate_verify_command.return_value = None
        self.ledger = Mock(spec=FactLedgerPort)
        self.event = Mock(return_value="event")
        self.engine = ReviewEngine(self.occ, self.runner, self.guard, self.ledger, PROMPTS, self.event)
        self.request = ReviewRequest(self.root, "feat/tree")
        self.contract = BranchContract(goal="Deliver feature", gate="make check", protect=("locked/**",))
        self.review = BranchReviewSnapshot(
            "feat/tree", "refs/heads/feat/tree", self.root / "child", self.root / "cow", "instance", 2,
            self.contract, HEAD, BASE, "2 files changed", None, False, changed_files=("a.py", "b.py"),
        )

    def archive(self, repo, review, report, *, validate_output, out, agy_session_dir, **metadata):
        path = self.root / "archive.json"
        validate_output(path, True)
        if out:
            validate_output(out, False)
        return BranchReviewRecord(len(review.reviews) + 1, review.contract_version, review.head_sha,
                                  review.main_base_sha, review.diff_stat, str(path), report["verdict"],
                                  report["intent_aligned"], base_ref=review.base_ref, **metadata)

    def run_review(self, review=None, **kwargs):
        self.occ.open_branch_review.return_value = nullcontext(review or self.review)
        outcome = self.engine.run_review(replace(self.request, **kwargs))
        self.assertIsInstance(outcome, ReviewOutcome)
        return outcome.to_dict(), outcome.exit_code

    def turn(self):
        return self.runner.run_turn.call_args.args[0]

    def prompt(self):
        return json.loads(self.turn().prompt)

    def history(self, report=BLOCKED, **overrides):
        path = self.root / "prior.json"
        path.write_text(json.dumps(report), encoding="utf-8")
        row = BranchReviewRecord(1, 2, PRIOR, BASE, "", str(path), report["verdict"], report["intent_aligned"],
                                 frozen_objective_reviewed=True)
        return replace(self.review, reviews=(replace(row, **overrides),), prior_review=str(path),
                       prior_reviewed_sha=PRIOR, incremental_ancestor_valid=True, incremental_changed_files=("a.py",),
                       merge_base_sha=BASE, prior_merge_base_sha=BASE)

    def child(self, name="a", report=PASS, **overrides):
        path = self.root / f"child-{name}.json"
        path.write_text(json.dumps(report), encoding="utf-8")
        child = MergedChildRecord(f"refs/heads/feat/tree--{name}", name, PRIOR, BASE, HEAD, review_passed=True,
                                  parent_instance_id="instance", parent_contract_version=2,
                                  changed_files=(f"{name}.py",), review_out_path=str(path),
                                  merge_parents=(BASE, PRIOR))
        return replace(child, **overrides)

    def tree(self, *children, **overrides):
        return replace(self.review, merged_children=children, merged_children_chain_valid=True, **overrides)

    def test_repair_budget(self):
        path = self.root / "policy.json"
        policy = json.loads(REVIEW_POLICY_PATH.read_bytes())
        self.assertEqual(get_review_policy().repair_budget, RepairBudget(**policy["repair_budget"]))
        for window, maximum in ((True, 8), (0, 8), (2, 1), (2, 8.0), (2, "8")):
            with self.subTest(window=window, maximum=maximum):
                policy["repair_budget"] = {"window_rounds": window, "branch_max_rounds": maximum}
                path.write_text(json.dumps(policy))
                with self.assertRaisesRegex(ValueError, "repair_budget"):
                    load_review_policy(path)

    def test_preflight_actions_reject_non_strings_as_value_errors(self):
        path = self.root / "policy.json"
        for field in ("protect_violation", "conflict_markers", "whitespace_issues"):
            for value in ([], {}, None, True, 1):
                with self.subTest(field=field, value=value):
                    policy = json.loads(REVIEW_POLICY_PATH.read_bytes())
                    policy["preflight"][field] = value
                    path.write_text(json.dumps(policy))
                    with self.assertRaisesRegex(ValueError, f"preflight.{field}"):
                        load_review_policy(path)

    def test_review_values_are_frozen_through_nested_receipt_and_envelope_fields(self):
        policy = get_review_policy()
        checks = preflight(self.occ, self.review, self.contract.gate, (), policy)
        route = choose_route(self.review, policy, digest=None, frozen=True, prior=None, focus="", extra_protect=())
        envelope = build_envelope(self.review, route, checks, plan=None, prior=None, focus="", multi_agent=False)
        self.occ.open_branch_review.return_value = nullcontext(self.review)
        outcome = self.engine.run_review(self.request)
        self.assertIsInstance(checks, ReviewPreflightResult)
        self.assertIsInstance(envelope, ReviewEnvelope)
        self.assertIsInstance(outcome, ReviewOutcome)
        self.assertEqual(envelope.to_dict(), self.prompt())
        with self.assertRaises(FrozenInstanceError):
            checks.ok = False
        with self.assertRaises(FrozenInstanceError):
            envelope.branch = "other"
        with self.assertRaises(FrozenInstanceError):
            outcome.exit_code = 1
        with self.assertRaises(TypeError):
            checks.details["gate_verified"]["ok"] = False
        with self.assertRaises(TypeError):
            envelope.scope["changed_files"][0] = "other"
        with self.assertRaises(TypeError):
            outcome.receipt["preflight_checks"]["gate_verified"]["ok"] = False
        exported = outcome.to_dict()
        exported["preflight_checks"]["protect_check"]["protect"].clear()
        self.assertEqual(outcome.receipt["preflight_checks"]["protect_check"]["protect"], self.contract.protect)

    def test_preflight_protects_literal_and_class_directory(self):
        paths = ("app/[ID]/page.tsx", "app/i/page.tsx", "app/id/page.tsx")
        receipt, code = self.run_review(replace(self.review, changed_files=paths), protect=("app/[id]/**",))
        self.assertEqual(code, 1)
        self.assertEqual(receipt["violations"], list(paths[:2]))

    def test_preflight_protects_folded_question_marks(self):
        paths = tuple(f"tests/test_{name}.py" for name in ("é", "e\u0301", "ß"))
        receipt, code = self.run_review(replace(self.review, changed_files=paths), protect=("tests/test_??.py",))
        self.assertEqual(code, 1)
        self.assertEqual(receipt["violations"], list(paths))

    def test_preflight_protects_folded_classes_and_metadata(self):
        review = replace(self.review, changed_files=("e.py", "É.py", "s.py", "ß.py", ".jj/repo"))
        receipt, code = self.run_review(review, protect=("[éß].py",))
        self.assertEqual(code, 1)
        self.assertEqual(receipt["violations"], ["É.py", "ß.py", ".jj/repo"])
        policy = get_review_policy()
        warning = replace(policy, preflight=replace(policy.preflight, protect_violation="warn"))
        result = preflight(self.occ, review, self.contract.gate, (), warning)
        self.assertEqual(result.reason, "REVIEW_PROTECT_VIOLATION")
        self.occ.verify_checkout.assert_not_called()

    def test_rename_endpoints_protection_precedes_conflicts_and_gate(self):
        review = replace(self.review, changed_files=("LOCKED/old", "cafe\u0301/x/y.py", "docs/readme", "free"),
                         diff_check=ReviewDiffCheck(("free:5",)))
        receipt, code = self.run_review(review, protect=("Café/**/*.py", "docs/"))
        self.assertEqual((code, receipt["reason"]), (1, "REVIEW_PROTECT_VIOLATION"))
        self.assertEqual(receipt["violations"], list(review.changed_files[:3]))
        receipt, code = self.run_review(replace(review, changed_files=("free",)))
        self.assertEqual((code, receipt["reason"], receipt["conflict_markers"]),
                         (1, "REVIEW_CONFLICT_MARKERS", ["free:5"]))
        self.occ.verify_checkout.assert_not_called()
        self.runner.run_turn.assert_not_called()
        self.event.assert_not_called()
        self.occ.commit_branch_review.assert_not_called()

    def test_hotspot_advisories_reach_prompt_and_receipt_without_blocking(self):
        limits = get_review_policy().preflight.hotspot_advisory
        source = self.review.sandbox_cwd / "boxes"
        source.mkdir(parents=True)
        lines = limits.max_file_lines + 1
        branches = limits.max_function_cc
        (source / "large.py").write_text("# comment\n" * lines)
        (source / "complex.py").write_text("def check(x):\n" + "    if x: return\n" * branches)
        for name, detail in (("large.py", f"{lines} lines"),
                             ("complex.py", f"{branches + 1} lines, max CC={branches + 1} in check")):
            with self.subTest(name=name):
                path = f"boxes/{name}"
                receipt, code = self.run_review(replace(self.review, changed_files=(path,)))
                self.assertEqual(code, 0)
                checks = receipt["preflight_checks"]
                self.assertTrue(checks["ok"])
                self.assertEqual(checks["hotspot_advisories"], [f"{path} ({detail})"])
                self.assertEqual(checks, self.prompt()["preflight_checks"])

    def test_preflight_uses_supplied_hotspot_limits(self):
        policy = get_review_policy()
        limits = replace(policy.preflight.hotspot_advisory, max_file_lines=4, max_function_cc=1, max_items=1)
        policy = replace(policy, preflight=replace(policy.preflight, hotspot_advisory=limits))
        review = replace(self.review, changed_files=("boxes/a.py", "boxes/b.py"))
        source = review.sandbox_cwd / "boxes"
        source.mkdir(parents=True)
        (source / "a.py").write_text("# comment\n" * 5)
        (source / "b.py").write_text("def check(x):\n    if x: return\n")
        result = preflight(self.occ, review, self.contract.gate, (), policy)
        self.assertTrue(result.ok)
        self.assertEqual(result.details["hotspot_advisories"], ("boxes/b.py (2 lines, max CC=2 in check)",))

    def test_warning_and_exact_gate_coverage_in_envelope(self):
        for command, full in (("make check", True), (" make   check ", True), ("make check-core", False),
                              ("make check && true", False)):
            with self.subTest(command=command):
                review = replace(self.review, contract=replace(self.contract, gate=command),
                                 diff_check=ReviewDiffCheck(whitespace_warnings=("a.py:1",)))
                receipt, code = self.run_review(review, gate="ignored", protect=("locked/**", "src/*.py"))
                self.assertEqual(code, 0)
                self.occ.verify_checkout.assert_called_with(review.sandbox_cwd, command)
                checks = self.prompt()["preflight_checks"]
                self.assertEqual(checks, receipt["preflight_checks"])
                self.assertTrue(checks["head_verified"] and checks["base_verified"])
                self.assertEqual(checks["hotspot_advisories"], [])
                self.assertEqual(checks["protect_check"]["protect"], ["locked/**", "src/*.py"])
                self.assertEqual(checks["diff_check"]["whitespace_warnings"], ["a.py:1"])
                self.assertIs(checks["gate_verified"]["full_suite_verified"], full)
                self.assertIs(checks["gate_verified"]["forbid_redundant_tests"], full)

    def test_whitespace_warning_limit_on_warn_and_block(self):
        policy = get_review_policy()
        blocking = replace(policy, preflight=replace(policy.preflight, whitespace_issues="block"))
        for count in (0, 50, 51, 26000):
            warnings = tuple(f"a.py:{i}" for i in range(count))
            review = replace(self.review, diff_check=ReviewDiffCheck(whitespace_warnings=warnings))
            receipt, _ = self.run_review(review)
            details = receipt["preflight_checks"]["diff_check"]
            self.assertEqual(details, self.prompt()["preflight_checks"]["diff_check"])
            self.assertEqual(details["whitespace_warnings"], list(warnings[:50]))
            self.assertEqual(details["whitespace_warning_count"], count)
            self.assertIs(details["whitespace_warnings_truncated"], count > 50)
            if count:
                result = preflight(self.occ, review, self.contract.gate, (), blocking)
                self.assertEqual(result.reason, "REVIEW_WHITESPACE_ISSUES")
                for key in result.details:
                    self.assertEqual(result.to_dict()[key], details[key])

    def test_red_gate_uses_only_complete_log_matches_and_never_retries(self):
        tree = self.tree(self.child("a"), self.child("b", changed_files=("b.py", "c.py")))
        for matches, expected, counts in (
            (("b.py",), "exact", [1]), (("c.py", "a.py", "b.py", "b.py"), "multiple", [2, 1]),
            (("unrelated",), "none", []),
        ):
            with self.subTest(matches=matches):
                self.occ.verify_checkout.reset_mock()
                gate = VerifyResult(False, 7, self.contract.gate, "a.py", "VERIFY_NONZERO_EXIT", False, matches)
                self.occ.verify_checkout.return_value = gate
                receipt, code = self.run_review(tree)
                self.occ.verify_checkout.assert_called_once_with(tree.sandbox_cwd, self.contract.gate)
                self.assertEqual((receipt["reason"], code, receipt["gate_result"]),
                                 ("REVIEW_GATE_FAILED", 7, {**asdict(gate), "matched_repo_paths": list(matches)}))
                attribution = receipt["child_attribution"]
                self.assertEqual(attribution["status"], expected)
                self.assertEqual([row["match_count"] for row in attribution["candidates"]], counts)
                if counts:
                    self.assertEqual(attribution["candidates"][0]["child_ref"], tree.merged_children[1].child_ref)
        self.occ.verify_checkout.return_value = VerifyResult(False, 0, self.contract.gate, "", "VERIFY_VACUOUS", True)
        self.assertEqual(self.run_review()[1], 1)
        self.runner.run_turn.assert_not_called()
        self.occ.commit_branch_review.assert_not_called()

    def test_subbranch_keeps_goal_plan_and_primary_sources(self):
        self.enterContext(patch.dict(os.environ, HOME=str(self.root)))
        session = self.root / ".gemini/antigravity/brain/example"
        session.mkdir(parents=True)
        plan = session / "plan.md"
        plan.write_bytes(b"Background plan")
        base = "refs/heads/feat/parent"
        contract = replace(self.contract, base_ref=base, plan=str(plan))
        review = replace(self.review, base_ref=base, contract=contract)
        out = self.root / "export.json"
        receipt, code = self.run_review(review, focus=" Watch wiring ", out=out, model="custom", effort="max")
        self.assertEqual((code, receipt["review_mode"], receipt["out"]), (0, "subbranch", str(out)))
        prompt = self.prompt()
        self.assertEqual(prompt["objective"], {
            "branch_goal": contract.goal, "plan": str(plan), "plan_role": "background_only", "focus": "Watch wiring",
            "objective_binding": get_review_policy().modes["subbranch"].objective_binding,
        })
        self.assertEqual(prompt["scope"]["diff_range"], f"{BASE}...{HEAD}")
        turn = self.turn()
        self.assertEqual((turn.role, turn.sandbox, turn.model, turn.effort), ("review", "cow", "custom", "max"))
        self.assertEqual((turn.cwd, turn.repo), (str(review.sandbox_cwd), str(review.child_wt)))
        self.assertEqual(turn.prompt.count(str(plan)), 1)
        self.assertIn(str(session), turn.instructions)
        self.assertNotIn("Background plan", turn.prompt)
        self.assertEqual(turn.output_schema, json.loads((PROMPTS / "CODE_REVIEW_SCHEMA.json").read_bytes()))
        self.assertEqual(receipt["plan_sha256"], sha256(plan.read_bytes()).hexdigest())
        self.assertEqual(self.occ.commit_branch_review.call_args.kwargs["agy_session_dir"], str(session))
        self.event.assert_called_once_with(self.ledger, self.root, self.runner.run_turn.return_value, ANY)
        self.assertEqual(receipt["preflight_event_id"], "event")
        self.guard.validate_bbx_paths.assert_called_with("review", {"out": str(out)}, ANY,
                                                         child_wt=review.child_wt, review_archive=False)

    def test_subbranch_plan_is_primary_without_a_goal(self):
        plan = self.root / "plan.md"
        plan.write_bytes(b"Deliver the feature")
        base = "refs/heads/feat/parent"
        contract = replace(self.contract, base_ref=base, goal="", plan=str(plan))
        review = replace(self.review, base_ref=base, contract=contract)
        receipt, code = self.run_review(review)
        self.assertEqual((code, receipt["review_mode"]), (0, "subbranch"))
        self.assertEqual(self.prompt()["objective"], {
            "plan": str(plan), "plan_role": "primary",
            "objective_binding": get_review_policy().modes["trunk_final"].objective_binding,
        })
        self.assertTrue(receipt["frozen_objective_reviewed"])
        digest = sha256(plan.read_bytes()).hexdigest()
        self.assertEqual(receipt["plan_sha256"], digest)

        history = self.history(base_ref=base, plan_sha256=digest)
        review = replace(history, base_ref=base, contract=replace(contract, goal="  "))
        self.assertEqual(self.run_review(review)[0]["review_mode"], "incremental")
        objective = self.prompt()["objective"]
        self.assertNotIn("branch_goal", objective)
        self.assertEqual((objective["plan"], objective["plan_role"]), (str(plan), "primary"))

    def test_plan_subbranch_with_unreviewed_delegation_requires_full_grouped_review(self):
        plan = self.root / "plan.md"
        plan.write_bytes(b"Deliver the feature")
        base = "refs/heads/feat/plan"
        digest = sha256(plan.read_bytes()).hexdigest()
        history = self.history(PASS, base_ref=base, review_mode="subbranch", plan_sha256=digest)
        contract = replace(self.contract, base_ref=base, plan=str(plan))
        child = self.child("b", child_ref="refs/heads/feat/plan--sub--dep-b", parent_plan_sha256=digest)
        review = replace(history, branch="feat/plan--sub", target_ref="refs/heads/feat/plan--sub",
                         base_ref=base, contract=contract, merged_children_chain_valid=True,
                         trunk_direct_commit_files=("a.py",))
        for change in ({"review_passed": False, "review_out_path": None}, {"parent_plan_sha256": "stale"}):
            with self.subTest(change=change):
                tree = replace(review, merged_children=(replace(child, **change),))
                receipt, code = self.run_review(tree)
                self.assertEqual((code, receipt["review_mode"]), (0, "trunk_final"))
                self.assertIsNone(receipt["prior_reviewed_sha"])
                scope = self.prompt()["scope"]
                self.assertEqual(scope["diff_range"], f"{BASE}...{HEAD}")
                self.assertEqual(scope["changed_files"], ["a.py", "b.py"])
                self.assertEqual(scope["unreviewed_children"], [child.child_ref])
                self.assertEqual(scope["merged_children"][0]["changed_files"], ["b.py"])
                objective = self.prompt()["objective"]
                self.assertEqual(objective["plan_role"], "background_only")
                self.assertEqual(objective["objective_binding"],
                                 get_review_policy().modes["subbranch"].objective_binding)

    def test_grouped_review_covers_unreviewed_children_across_repair_rounds(self):
        plan = self.root / "plan.md"
        plan.write_bytes(b"Integration background")
        parent = "refs/heads/feat/parent"
        for base, background in ((self.review.base_ref, None), (parent, None), (parent, str(plan))):
            with self.subTest(base=base, plan=background):
                child = self.child("dep-b", review_passed=False, review_out_path=None,
                                   parent_after=PRIOR, merge_parents=(), changed_files=("b.py",))
                digest = sha256(plan.read_bytes()).hexdigest() if background else None
                history = self.history(base_ref=base, review_mode="trunk_final", merged_child_count=1,
                                       plan_sha256=digest)
                contract = replace(self.contract, base_ref=base, plan=background)
                tree = replace(history, base_ref=base, contract=contract, plan_sha256=digest,
                               merged_children=(child,), merged_children_chain_valid=True,
                               prior_covered_landings=(PRIOR,), trunk_direct_commit_files=("a.py",))
                full = tree.reviews[0]
                delta = replace(full, round=2, reviewed_sha="e" * 40, review_mode="incremental",
                                prior_reviewed_sha=PRIOR)
                for rows in ((full,), (full, delta)):
                    prior = rows[-1].reviewed_sha
                    review = replace(tree, reviews=rows, prior_reviewed_sha=prior)
                    receipt, code = self.run_review(review)
                    self.assertEqual((code, receipt["review_mode"], receipt["prior_reviewed_sha"]),
                                     (0, "incremental", prior))
                    self.assertEqual(self.prompt()["scope"]["diff_range"], f"{prior}..{HEAD}")
                broken = replace(review, reviews=(full, replace(delta, prior_reviewed_sha=BASE)))
                self.assertEqual(self.run_review(broken)[0]["review_mode"], "trunk_final")
                added = replace(review, merged_children=(child, self.child("a", parent_after=PRIOR)))
                self.assertEqual(self.run_review(added)[0]["review_mode"], "trunk_final")

    def test_dual_objective_grouped_review_requires_delegation_evidence(self):
        plan = self.root / "plan.md"
        plan.write_bytes(b"Integration background")
        base = "refs/heads/feat/parent"
        contract = replace(self.contract, base_ref=base, plan=str(plan))
        history = self.history(base_ref=base, review_mode="trunk_final", merged_child_count=1,
                               plan_sha256=sha256(plan.read_bytes()).hexdigest())
        child = self.child("dep-b", review_passed=False, review_out_path=None, parent_after=PRIOR, merge_parents=())
        tree = replace(history, base_ref=base, contract=contract, merged_children=(child,),
                       merged_children_chain_valid=True, prior_covered_landings=(PRIOR,))
        full = tree.reviews[0]
        delta = replace(full, round=2, review_mode="incremental", prior_reviewed_sha=PRIOR)
        for root in (replace(full, review_mode=None), replace(full, review_mode="trunk_seam"),
                     replace(full, frozen_objective_reviewed=False), replace(full, gate_only_refresh=True),
                     replace(full, plan_sha256="stale"), replace(full, merged_child_count=2)):
            with self.subTest(root=root):
                review = replace(tree, reviews=(root, delta))
                self.assertEqual(self.run_review(review)[0]["review_mode"], "trunk_final")
        # A delta cannot extend the grouped review to another child at the same landing.
        sibling = self.child("a", parent_after=PRIOR, merge_parents=(), parent_plan_sha256=full.plan_sha256)
        extended = replace(tree, merged_children=(child, sibling),
                           reviews=(full, replace(delta, merged_child_count=2)))
        self.assertEqual(self.run_review(extended)[0]["review_mode"], "trunk_final")
        self.assertEqual(self.run_review(replace(tree, prior_covered_landings=()))[0]["review_mode"], "trunk_final")
        for count in (0, 1):
            with self.subTest(count=count):
                empty = replace(history, base_ref=base, contract=contract,
                                reviews=(replace(full, merged_child_count=count),))
                self.assertEqual(self.run_review(empty)[0]["review_mode"], "subbranch")

    def test_unreviewed_delegation_prevents_trunk_sync_skip(self):
        child = self.child("dep-b", review_passed=False, review_out_path=None, changed_files=("b.py",),
                           parent_after=PRIOR, merge_parents=())
        history = self.history(PASS, review_mode="trunk_final", merged_child_count=1)
        tree = replace(history, merged_children=(child,), merged_children_chain_valid=True,
                       prior_covered_landings=(PRIOR,), main_base_sha="d" * 40, zero_overlap_sync_proven=True)
        receipt, code = self.run_review(tree)
        self.assertEqual((code, receipt["review_mode"]), (0, "trunk_final"))
        self.assertEqual(self.prompt()["scope"]["unreviewed_children"], [child.child_ref])

    def test_subbranch_new_reviewed_child_at_same_landing_invalidates_delta(self):
        base = "refs/heads/feat/parent"
        history = self.history(PASS, base_ref=base, review_mode="subbranch", merged_child_count=1)
        review = replace(history, base_ref=base, contract=replace(self.contract, base_ref=base),
                         merged_children_chain_valid=True, prior_covered_landings=(PRIOR,),
                         merged_children=(self.child(parent_after=PRIOR), self.child("b", parent_after=PRIOR)))
        self.assertEqual(self.run_review(review)[0]["review_mode"], "subbranch")

    def test_subbranch_without_a_usable_frozen_objective(self):
        base = "refs/heads/feat/parent"
        contract = replace(self.contract, base_ref=base, goal="  ")
        review = replace(self.review, base_ref=base, contract=contract)
        plan = self.root / "empty.md"
        plan.write_bytes(b"  \n")
        for source in (None, str(plan)):
            with self.subTest(plan=source):
                with self.assertRaises(BbxError) as raised:
                    self.run_review(replace(review, contract=replace(contract, plan=source)))
                self.assertEqual(raised.exception.code, "REVIEW_OBJECTIVE_REQUIRED")
        self.occ.commit_branch_review.assert_not_called()
        self.runner.run_turn.assert_not_called()
        receipt, _ = self.run_review(review, focus="Check wiring")
        self.assertFalse(receipt["frozen_objective_reviewed"])

    def test_incremental_binds_delta_prior_and_targeted_focus(self):
        review = self.history(review_mode="trunk_final")
        receipt, code = self.run_review(review, focus="Verify the fix")
        self.assertEqual((code, receipt["review_mode"], receipt["prior_reviewed_sha"]), (0, "incremental", PRIOR))
        scope = self.prompt()["scope"]
        self.assertEqual(scope["prior_review"], review.prior_review)
        self.assertEqual((scope["diff_range"], scope["changed_files"]), (f"{PRIOR}..{HEAD}", ["a.py"]))
        self.assertEqual(scope["prior_reviewed_sha"], PRIOR)
        self.assertEqual(self.prompt()["objective"]["focus"], "Verify the fix")
        synced = replace(review, main_base_sha="d" * 40, zero_overlap_sync_proven=True)
        self.assertEqual(self.run_review(synced)[0]["review_mode"], "incremental")

    def test_incremental_requires_every_piece_of_prior_evidence(self):
        review = self.history(review_mode="trunk_final")
        last = review.reviews[-1]
        for change in (
            {"reviews": ()}, {"contract_version": 3}, {"incremental_ancestor_valid": False},
            {"prior_reviewed_sha": None}, {"prior_reviewed_sha": BASE}, {"main_base_sha": "d" * 40},
            {"merge_base_sha": None}, {"prior_merge_base_sha": None}, {"prior_merge_base_sha": "e" * 40},
            {"reviews": (replace(last, frozen_objective_reviewed=False),)},
            {"reviews": (replace(last, base_ref="refs/heads/feat/other"),)},
            {"reviews": (replace(last, plan_sha256="other"),)},
        ):
            with self.subTest(change=change):
                changed = replace(review, **change)
                receipt, _ = self.run_review(changed)
                self.assertEqual(receipt["review_mode"], "trunk_final")
                self.assertIsNone(receipt["prior_reviewed_sha"])
                self.assertEqual(self.prompt()["scope"]["diff_range"], f"{changed.main_base_sha}...{HEAD}")
        for focus in ("full review", "请全量复审"):
            self.assertEqual(self.run_review(review, focus=focus)[0]["review_mode"], "trunk_final")
        Path(review.prior_review).write_text("{}", encoding="utf-8")
        self.assertEqual(self.run_review(review)[0]["review_mode"], "trunk_final")

    def test_plan_bytes_invalidate_reuse_even_at_same_path_and_version(self):
        plan = self.root / "plan.md"
        plan.write_bytes(b"v1")
        review = self.history(review_mode="trunk_final", plan_sha256=sha256(plan.read_bytes()).hexdigest())
        review = replace(review, contract=replace(self.contract, plan=str(plan)))
        self.assertEqual(self.run_review(review)[0]["review_mode"], "incremental")
        plan.write_bytes(b"v2")
        result, _ = self.run_review(review)
        self.assertEqual(result["review_mode"], "trunk_final")
        self.assertEqual(result["plan_sha256"], sha256(b"v2").hexdigest())

    def test_subbranch_sync_requires_review_and_parent_binding(self):
        base = "refs/heads/feat/parent"
        parent = ("parent", 3, "digest")
        history = self.history({**PASS, "open_items": ["check docs"]}, base_ref=base,
                               parent_instance_id="parent", parent_contract_version=3, parent_plan_sha256="digest")
        review = replace(history, contract=replace(self.contract, base_ref=base), base_ref=base,
                         parent_objective=parent, main_base_sha="d" * 40, zero_overlap_sync_proven=True)
        self.assertEqual(self.run_review(review)[0]["review_mode"], "incremental")
        self.assertEqual(self.run_review(replace(review, parent_objective=("parent", 4, "other")))[0]["review_mode"],
                         "subbranch")

    def test_trunk_sync_skip_preserves_open_items(self):
        history = self.history({**PASS, "open_items": ["check docs"]}, review_mode="trunk_seam")
        review = replace(history, main_base_sha="d" * 40, zero_overlap_sync_proven=True)
        result, code = self.run_review(review, protect=self.contract.protect)
        self.assertEqual((result["review_mode"], result["skipped_llm"], code), ("gate_only_skip", True, 0))
        self.assertTrue(result["gate_only_refresh"])
        self.assertEqual(result["prior_reviewed_sha"], PRIOR)
        self.runner.run_turn.assert_not_called()
        self.event.assert_not_called()
        report = self.occ.commit_branch_review.call_args.args[2]
        self.assertEqual(report["open_items"], ["check docs"])
        self.assertIn("round 1", report["problem_summary"])
        for kwargs in ({"focus": "verify"}, {"protect": ("more",)}):
            self.assertFalse(self.run_review(review, **kwargs)[0]["gate_only_refresh"])

    def test_legacy_child_with_plan_and_goal_needs_full_review_even_after_proven_sync(self):
        plan = self.root / "plan.md"
        plan.write_bytes(b"Background")
        base = "refs/heads/feat/parent"
        contract = replace(self.contract, base_ref=base, plan=str(plan))
        for synced in (False, True):
            with self.subTest(synced=synced):
                history = self.history(PASS, base_ref=base, plan_sha256=sha256(plan.read_bytes()).hexdigest())
                review = replace(history, contract=contract, base_ref=base, zero_overlap_sync_proven=synced,
                                 main_base_sha="d" * 40 if synced else BASE)
                result, _ = self.run_review(review)
                self.assertEqual(result["review_mode"], "subbranch")
                self.assertIsNone(result["prior_reviewed_sha"])
                self.assertEqual(self.prompt()["objective"]["branch_goal"], contract.goal)

                legacy = history.reviews[0]
                inherited = replace(legacy, round=2, prior_reviewed_sha=legacy.reviewed_sha,
                                    review_mode="gate_only_skip" if synced else "incremental")
                tainted = replace(review, reviews=(legacy, inherited))
                self.assertEqual(self.run_review(tainted)[0]["review_mode"], "subbranch")

    def test_sync_requires_latest_aligned_frozen_pass_and_changed_base(self):
        for report, changes in (
            (BLOCKED, {}), ({**PASS, "intent_aligned": False}, {}), (PASS, {"contract_version": 1}),
            (PASS, {"frozen_objective_reviewed": False}), (PASS, {"plan_sha256": "old"}),
            (PASS, {"main_base_sha": "d" * 40}),
        ):
            with self.subTest(report=report, changes=changes):
                review = replace(self.history(report, review_mode="trunk_final", **changes), main_base_sha="d" * 40,
                                 zero_overlap_sync_proven=True)
                result, _ = self.run_review(review)
                self.assertFalse(result["gate_only_refresh"])
        self.assertEqual(self.runner.run_turn.call_count, 6)

    def test_aggregate_requires_seam_with_complete_chain_and_no_blocker(self):
        tree = self.tree(self.child("a"), self.child("b"))
        receipt, code = self.run_review(tree)
        self.assertEqual((code, receipt["review_mode"]), (0, "trunk_seam"))
        self.runner.run_turn.assert_called_once()
        self.assertEqual(self.prompt()["scope"]["changed_files"], [])
        history = self.history(reviewed_sha=HEAD)
        blocker = history.reviews[0]
        unrelated = replace(blocker, round=2, verdict="PASS", frozen_objective_reviewed=False)
        for change in ({"merged_children_chain_valid": False},
                       {"reviews": (replace(blocker, reviewed_sha=PRIOR),)},
                       {"reviews": (blocker,)}, {"reviews": (blocker, unrelated)},
                       {"merged_children": ()},
                       {"changed_files": ("a.py", "b.py", "unaccounted.py")}):
            with self.subTest(change=change):
                result, _ = self.run_review(replace(tree, **change), gate="true")
                self.assertEqual(result["review_mode"], "trunk_final")
        for kwargs in ({"focus": "check this"}, {"protect": ("extra",)}):
            self.assertEqual(self.run_review(tree, **kwargs)[0]["review_mode"], "trunk_seam")

    def test_modeless_trunk_pass_and_derived_delta_cannot_authorize_reuse(self):
        history = self.history(PASS, review_mode=None)
        root = history.reviews[0]
        delta = replace(root, round=2, review_mode="incremental", prior_reviewed_sha=PRIOR)
        for rows in ((root,), (root, delta)):
            for synced in (False, True):
                with self.subTest(round=len(rows), synced=synced):
                    review = replace(history, reviews=rows, zero_overlap_sync_proven=synced,
                                     main_base_sha="d" * 40 if synced else BASE)
                    receipt, _ = self.run_review(review)
                    self.assertEqual(receipt["review_mode"], "trunk_final")
                    self.assertIsNone(receipt["prior_reviewed_sha"])
                    self.assertEqual(self.prompt()["scope"]["diff_range"], f"{review.main_base_sha}...{HEAD}")

    def test_aggregate_pass_and_derived_delta_cannot_authorize_sync(self):
        history = self.history(PASS, review_mode="gate_only_skip", gate_only_refresh=True, merged_child_count=1)
        aggregate = history.reviews[0]
        delta = replace(aggregate, round=2, review_mode="incremental", gate_only_refresh=False,
                        prior_reviewed_sha=PRIOR)
        child = self.child(parent_after=PRIOR, report={**PASS, "assumptions": ["docs handled elsewhere"]})
        for rows in ((aggregate,), (aggregate, delta)):
            tree = replace(history, reviews=rows, merged_children=(child,), merged_children_chain_valid=True,
                           prior_covered_landings=(PRIOR,), changed_files=("a.py",),
                           main_base_sha="d" * 40, zero_overlap_sync_proven=True)
            self.assertEqual(self.run_review(tree)[0]["review_mode"], "trunk_seam")
            self.assertEqual(self.prompt()["scope"]["reviewed_children_assumptions"], ["docs handled elsewhere"])

    def test_seam_uses_direct_intervals_and_open_items_including_same_file(self):
        for files, items in ((("a.py",), []), ((), ["check wiring"]), (("a.py",), ["check wiring"])):
            with self.subTest(files=files, items=items):
                tree = self.tree(self.child(report={**PASS, "open_items": items}), self.child("b"),
                                 trunk_direct_commit_files=files)
                self.assertEqual(self.run_review(tree)[0]["review_mode"], "trunk_seam")
                scope = self.prompt()["scope"]
                self.assertEqual(scope["trunk_direct_commit_files"], list(files))
                self.assertEqual(scope["reviewed_children_open_items"], items)
                self.assertFalse(self.turn().multi_agent)

    def test_mixed_or_stale_child_evidence_requires_full_grouped_review(self):
        first = self.child()
        second = self.child("b")
        for change in ({"review_passed": False}, {"parent_contract_version": 1}, {"parent_instance_id": "old"},
                       {"parent_plan_sha256": "stale"}, {"review_out_path": None},
                       {"review_out_path": str(self.root / "missing")}):
            with self.subTest(change=change):
                tree = self.tree(first, replace(second, **change), trunk_direct_commit_files=("a.py",))
                self.assertEqual(self.run_review(tree)[0]["review_mode"], "trunk_final")
                scope = self.prompt()["scope"]
                self.assertEqual(scope["unreviewed_children"], [second.child_ref])
                self.assertEqual(scope["merged_children"][1]["changed_files"], ["b.py"])
                self.assertEqual(scope["changed_files"], ["a.py", "b.py"])
                self.assertFalse(self.turn().multi_agent)
        tree = self.tree(replace(first, review_out_path=None), replace(second, review_out_path=None))
        self.run_review(tree)
        self.assertTrue(self.turn().multi_agent)
        self.assertTrue(self.prompt()["multi_agent"])
        self.run_review(tree, multi_agent=False)
        self.assertFalse(self.turn().multi_agent)

    def test_new_unreviewed_merge_widens_an_otherwise_incremental_review(self):
        first = self.child(parent_after=PRIOR, merge_parents=())
        source = "d" * 40
        second = self.child("b", verified_sha=source, parent_before=PRIOR, merge_parents=(PRIOR, source))
        for report in (PASS, BLOCKED):
            for change in ({"review_passed": False}, {"parent_contract_version": 1}):
                with self.subTest(verdict=report["verdict"], change=change):
                    tree = replace(self.history(report, review_mode="trunk_final"), merged_children_chain_valid=True,
                                   merged_children=(first, replace(second, **change)),
                                   incremental_changed_files=("b.py",))
                    receipt, _ = self.run_review(tree)
                    self.assertEqual(receipt["review_mode"], "trunk_final")
                    self.assertIsNone(receipt["prior_reviewed_sha"])
                    scope = self.prompt()["scope"]
                    self.assertEqual(scope["prior_review"], tree.prior_review)
                    self.assertEqual(scope["diff_range"], f"{BASE}...{HEAD}")
                    self.assertEqual(scope["changed_files"], ["a.py", "b.py"])
                    self.assertEqual(scope["unreviewed_children"], [second.child_ref])
                    self.assertEqual(scope["merged_children"][1]["changed_files"], ["b.py"])
                    self.assertFalse(self.turn().multi_agent)

    def test_new_child_without_notes_requires_full_review_with_stale_sibling(self):
        first = self.child(parent_after=PRIOR, review_passed=False)
        tree = replace(self.history(PASS, review_mode="trunk_final", merged_child_count=1),
                       merged_children_chain_valid=True, prior_covered_landings=(PRIOR,),
                       merged_children=(first, self.child("b")))
        self.assertEqual(self.run_review(tree)[0]["review_mode"], "trunk_final")

    def test_trunk_review_already_covers_child_at_its_merge_commit(self):
        source = "d" * 40
        child = self.child("b", review_passed=False, verified_sha=source, parent_after=PRIOR,
                           merge_parents=(BASE, source))
        tree = replace(self.history(review_mode="trunk_final", merged_child_count=1), merged_children_chain_valid=True,
                       merged_children=(child,), trunk_direct_commit_files=("a.py",),
                       prior_covered_landings=(child.parent_after,))
        self.assertEqual(self.run_review(tree)[0]["review_mode"], "incremental")
        self.assertEqual(self.prompt()["scope"]["diff_range"], f"{PRIOR}..{HEAD}")
        unproven = replace(tree, merged_children_chain_valid=False)
        self.assertEqual(self.run_review(unproven)[0]["review_mode"], "trunk_final")

    def test_trunk_review_after_merge_covers_landing_before_fix(self):
        # M (child landing) -> T (reviewed integration) -> F (fix).
        source, landing = "d" * 40, "e" * 40
        child = self.child("b", review_passed=False, verified_sha=source, parent_after=landing,
                           merge_parents=(BASE, source))
        tree = replace(self.history(review_mode="trunk_final", merged_child_count=1), merged_children_chain_valid=True,
                       merged_children=(child,), trunk_direct_commit_files=("a.py",),
                       prior_covered_landings=(child.parent_after,))
        receipt, code = self.run_review(tree)
        self.assertEqual((code, receipt["review_mode"], receipt["prior_reviewed_sha"]), (0, "incremental", PRIOR))
        scope = self.prompt()["scope"]
        self.assertEqual((scope["diff_range"], scope["changed_files"]), (f"{PRIOR}..{HEAD}", ["a.py"]))
        self.assertEqual(scope["prior_review"], tree.prior_review)

    def test_missing_child_evidence_requires_a_linked_full_trunk_review(self):
        child = self.child(parent_after=PRIOR, merge_parents=(), review_passed=False)
        tree = replace(self.history(PASS, review_mode="trunk_final", merged_child_count=1),
                       merged_children_chain_valid=True, merged_children=(child,), prior_covered_landings=(PRIOR,))
        full = tree.reviews[0]
        sync = replace(full, round=2, review_mode="gate_only_skip", gate_only_refresh=True, prior_reviewed_sha=PRIOR)
        delta = replace(full, round=3, review_mode="incremental", prior_reviewed_sha=PRIOR)
        linked = replace(tree, reviews=(full, sync, delta))
        self.assertEqual(self.run_review(linked)[0]["review_mode"], "incremental")
        exempt = replace(linked, merged_children=(replace(child, review_out_path=None),))
        self.assertEqual(self.run_review(exempt)[0]["review_mode"], "incremental")
        for root in (replace(full, gate_only_refresh=True, review_mode=None),
                     replace(full, review_mode="gate_only_skip", gate_only_refresh=True),
                     replace(full, review_mode="trunk_seam"), replace(full, merged_child_count=0),
                     replace(full, reviewed_sha=BASE), replace(full, contract_version=1)):
            with self.subTest(root=root):
                receipt, _ = self.run_review(replace(tree, reviews=(root, sync, delta)))
                self.assertEqual(receipt["review_mode"], "trunk_final")
                self.assertEqual(self.prompt()["scope"]["unreviewed_children"], [child.child_ref])

    def test_new_unreviewed_landing_after_fix_or_missing_proof_requires_full_review(self):
        old = self.child(review_passed=False, parent_after="d" * 40, verified_sha="d" * 40, merge_parents=())
        fix, source, landing = "e" * 40, "f" * 40, "1" * 40
        new = self.child("b", review_passed=False, verified_sha=source, parent_before=fix, parent_after=landing,
                         merge_parents=(fix, source))
        tree = replace(self.history(review_mode="trunk_final"), merged_children_chain_valid=True,
                       merged_children=(old, new), trunk_direct_commit_files=("a.py",),
                       incremental_changed_files=("a.py", "b.py"))
        for covered in ((), (old.parent_after,)):
            with self.subTest(covered=covered):
                receipt, _ = self.run_review(replace(tree, prior_covered_landings=covered))
                self.assertEqual(receipt["review_mode"], "trunk_final")
                self.assertIsNone(receipt["prior_reviewed_sha"])
                scope = self.prompt()["scope"]
                self.assertEqual(scope["diff_range"], f"{BASE}...{HEAD}")
                self.assertIn(new.child_ref, scope["unreviewed_children"])

    def test_new_child_notes_require_seam_by_landing_and_count(self):
        first = self.child(parent_after=PRIOR)
        history = self.history(PASS, review_mode="trunk_final", merged_child_count=1)
        clean = replace(history, merged_children_chain_valid=True, prior_covered_landings=(PRIOR,),
                        merged_children=(first, self.child("b")))
        self.assertEqual(self.run_review(clean)[0]["review_mode"], "trunk_seam")
        for field in ("assumptions", "open_items"):
            second = self.child("b", report={**PASS, field: ["docs handled elsewhere"]}, parent_after=PRIOR)
            for count, covered, mode in ((1, (PRIOR,), "trunk_seam"), (2, (), "trunk_seam"),
                                         (2, (PRIOR,), "incremental")):
                history = self.history(PASS, review_mode="trunk_final", merged_child_count=count)
                tree = replace(history, merged_children_chain_valid=True, merged_children=(first, second),
                               prior_covered_landings=covered)
                self.assertEqual(self.run_review(tree)[0]["review_mode"], mode)
                if mode == "trunk_seam":
                    scope = self.prompt()["scope"]
                    self.assertEqual(scope["reviewed_children_" + field], ["docs handled elsewhere"])
                    self.assertEqual(scope["merged_children"][1][field], ["docs handled elsewhere"])

    def test_trunk_delta_cannot_inherit_across_child_additions_or_modeless_refresh(self):
        first = self.child(parent_after=PRIOR)
        notes = ["docs handled elsewhere"]
        second = self.child("b", report={**PASS, "assumptions": notes}, parent_after=PRIOR)
        for count, children, mode in ((0, (second,), "incremental"),
                                      (1, (first, second), "incremental"),
                                      (1, (second,), None)):
            with self.subTest(count=count, mode=mode):
                history = self.history(PASS, review_mode="trunk_final", merged_child_count=count)
                root = replace(history.reviews[0], reviewed_sha=PRIOR if count else BASE)
                middle = replace(root, round=2, reviewed_sha=PRIOR, prior_reviewed_sha=root.reviewed_sha,
                                 merged_child_count=len(children), review_mode=mode, gate_only_refresh=mode is None)
                delta = replace(middle, round=3, prior_reviewed_sha=PRIOR, review_mode="incremental",
                                gate_only_refresh=False)
                tree = replace(history, reviews=(root, middle, delta), merged_children=children,
                               merged_children_chain_valid=True, prior_covered_landings=(PRIOR,),
                               trunk_direct_commit_files=("a.py",))
                self.assertEqual(self.run_review(tree)[0]["review_mode"], "trunk_seam")
                self.assertEqual(self.prompt()["scope"]["reviewed_children_assumptions"], notes)

    def test_pending_child_items_require_review_even_with_a_prior_blocker(self):
        child = self.child(report={**PASS, "open_items": ["verify integration"]})
        for report, mode in ((BLOCKED, "trunk_final"), (PASS, "trunk_seam")):
            tree = replace(self.history(report, review_mode="trunk_final"),
                           merged_children_chain_valid=True, merged_children=(child,),
                           trunk_direct_commit_files=("b.py",))
            self.assertEqual(self.run_review(tree)[0]["review_mode"], mode)
            scope = self.prompt()["scope"]
            self.assertEqual(scope["reviewed_children_open_items"], ["verify integration"])
            self.assertEqual(scope["prior_review"], tree.prior_review)

    def test_file_threshold_and_explicit_multi_agent(self):
        threshold = get_review_policy().modes["trunk_final"].auto_multi_agent_min_files
        for count, requested, enabled in ((threshold - 1, None, False), (threshold, None, True),
                                          (threshold, False, False), (1, True, True)):
            review = replace(self.review, changed_files=tuple(map(str, range(count))))
            self.run_review(review, multi_agent=requested)
            self.assertIs(self.turn().multi_agent, enabled)
            self.assertIs(self.prompt()["multi_agent"], enabled)

    def test_gate_only_plan_race_widens_review_without_rerunning_gate(self):
        plan = self.root / "plan.md"
        plan.write_bytes(b"v1")
        history = self.history(PASS, review_mode="trunk_final", plan_sha256=sha256(b"v1").hexdigest())
        tree = replace(history, contract=replace(self.contract, plan=str(plan)),
                       main_base_sha="d" * 40, zero_overlap_sync_proven=True)

        def race(*args, **kwargs):
            if kwargs["gate_only_refresh"]:
                plan.write_bytes(b"v2")
                raise BbxError("review", "BRANCH_REVIEW_PLAN_CHANGED")
            return self.archive(*args, **kwargs)

        self.occ.commit_branch_review.side_effect = race
        receipt, _ = self.run_review(tree)
        self.assertEqual(receipt["review_mode"], "trunk_final")
        self.assertEqual(receipt["plan_sha256"], sha256(b"v2").hexdigest())
        self.occ.verify_checkout.assert_called_once()
        self.runner.run_turn.assert_called_once()

    def test_plan_mutation_during_turn_cannot_publish_stale_pass(self):
        plan = self.root / "plan.md"
        plan.write_bytes(b"v1")

        def turn(request):
            plan.write_bytes(b"v2")
            return TurnResult(True, 0, raw_text=json.dumps(PASS))

        self.runner.run_turn.side_effect = turn
        with self.assertRaises(BbxError) as raised:
            self.run_review(replace(self.review, contract=replace(self.contract, plan=str(plan))))
        self.assertEqual(raised.exception.code, "BRANCH_REVIEW_PLAN_CHANGED")
        self.event.assert_called_once()
        self.occ.commit_branch_review.assert_not_called()

    def test_unusable_child_report_cannot_hide_unreviewed_code(self):
        for report in (BLOCKED, {**PASS, "intent_aligned": False}, {**PASS, "open_items": "invalid"}):
            with self.subTest(report=report):
                result, _ = self.run_review(self.tree(self.child(report=report)))
                self.assertEqual(result["review_mode"], "trunk_final")
                self.assertTrue(self.prompt()["scope"]["unreviewed_children"])

    def test_poisoned_review_schema_fails_before_turn(self):
        self.engine = replace(self.engine, prompts_dir=self.root)
        (self.root / "CODE_REVIEW_PROMPT.md").write_text("Review", encoding="utf-8")
        schema = self.root / "CODE_REVIEW_SCHEMA.json"
        for raw, code in (('{"x":1,"x":2}', "DUPLICATE_KEY"), ('{"x":NaN}', "INVALID_JSON"),
                          ('{"x":1e999}', "INVALID_JSON")):
            with self.subTest(raw=raw):
                schema.write_text(raw, encoding="utf-8")
                with self.assertRaises(BbxError) as raised:
                    self.run_review()
                self.assertEqual((raised.exception.phase, raised.exception.code), ("review", code))
        self.runner.run_turn.assert_not_called()
        self.occ.commit_branch_review.assert_not_called()

    def test_report_shape_and_verdict_consistency_fail_before_archive(self):
        invalid = [
            [], {"verdict": "PASS", "intent_aligned": True}, {**PASS, "extra": 1}, {**PASS, "intent_aligned": 1},
            {**PASS, "problem_summary": None}, {**PASS, "issues": [ISSUE]}, {**PASS, "verdict": "UNKNOWN"},
            {**PASS, "assumptions": "none"}, {**PASS, "open_items": [{}]}, {**BLOCKED, "issues": []},
            {**BLOCKED, "issues": {}}, {**BLOCKED, "issues": [None]}, {**BLOCKED, "issues": [{"severity": "P1"}]},
            *({**BLOCKED, "issues": [{**ISSUE, **bad}]} for bad in ({"extra": ""}, {"title": 1}, {"severity": "P2"})),
        ]
        for text in ["{", '{"verdict":"PASS",' + json.dumps(PASS)[1:], *map(json.dumps, invalid)]:
            with self.subTest(text=text):
                self.runner.run_turn.return_value = TurnResult(True, 0, raw_text=text)
                with self.assertRaises(BbxError) as raised:
                    self.run_review()
                self.assertEqual(raised.exception.code, "INVALID_REVIEW_REPORT")
        self.occ.commit_branch_review.assert_not_called()
        for severity in ("P0", "P1"):
            report = {**BLOCKED, "issues": [{**ISSUE, "severity": severity}]}
            self.runner.run_turn.return_value = TurnResult(True, 0, raw_text=json.dumps(report))
            self.assertEqual(self.run_review()[0]["verdict"], "ISSUES_FOUND")
            self.assertEqual(self.occ.commit_branch_review.call_args.args[2], report)

    def test_turn_failure_records_event_without_archive(self):
        self.runner.run_turn.return_value = TurnResult(False, 9, reason="timeout", preflight_event_id="runner")
        result, code = self.run_review()
        self.assertEqual((code, result["reason"], result["preflight_event_id"]), (9, "timeout", "runner"))
        self.event.assert_called_once()
        self.occ.commit_branch_review.assert_not_called()

    def test_standalone_inputs_and_guard_rejections(self):
        standalone = replace(self.review, contract=BranchContract())
        for kwargs, expected in (({}, "REVIEW_OBJECTIVE_REQUIRED"), ({"focus": "review"}, "REVIEW_GATE_REQUIRED"),
                                 ({"model": " "}, "INVALID_ARGUMENTS")):
            with self.assertRaises(BbxError) as raised:
                self.run_review(standalone, **kwargs)
            self.assertEqual(raised.exception.code, expected)
        self.guard.validate_verify_command.return_value = "no"
        with self.assertRaises(BbxError) as raised:
            self.run_review()
        self.assertEqual(raised.exception.code, "VERIFY_CMD_DISALLOWED")
        self.guard.validate_bbx_paths.return_value = "no"
        with self.assertRaises(BbxError) as raised:
            self.run_review(out=self.root / "denied")
        self.assertEqual(raised.exception.code, "HOST_PATH_DISALLOWED")
        self.occ.verify_checkout.assert_not_called()
        self.runner.run_turn.assert_not_called()
