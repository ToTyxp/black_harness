"""ReviewPort exam using immutable OCC facts and isolated port doubles."""

from contextlib import nullcontext
from dataclasses import FrozenInstanceError, asdict, replace
from hashlib import sha256
import json
import os
from unittest.mock import ANY, patch

from boxes.review_engine.envelope import build_envelope
from boxes.review_engine.modes import choose_route
from boxes.review_engine.preflight import preflight
from contracts.policies.review_policy import (
    REVIEW_POLICY_PATH, GateExecutionPolicy, RepairBudget, get_review_policy, is_full_suite_gate, load_review_policy,
)
from contracts.ports.review_contract import ReviewEnvelope, ReviewOutcome, ReviewPreflightResult
from contracts.ports.runner_contract import TurnResult
from contracts.ports.worktree_contract import ReviewDiffCheck, VerifyResult
from tests.contracts._review_engine_base import BASE, BLOCKED, HEAD, PROMPTS, ReviewEngineBase
from vocab import BbxError


class ReviewEngineExam(ReviewEngineBase):
    def test_published_summary_comes_from_validated_report(self):
        self.runner.run_turn.return_value = TurnResult(True, 0, raw_text=json.dumps(BLOCKED), summary="draft")
        receipt, _ = self.run_review()
        self.assertEqual(receipt["summary"], BLOCKED["problem_summary"])

    @patch("boxes.review_engine.preflight.time")
    @patch("boxes.review_engine.engine.time")
    def test_turn_event_excludes_preflight_and_sandbox_lifetime(self, clock, gate_clock):
        gate_clock.monotonic.side_effect = (2, 3.25)
        self.occ.verify_checkout.return_value = replace(self.occ.verify_checkout.return_value, queue_wait_ms=350)
        clock.monotonic.return_value = 0

        def sandbox(_):
            self.occ.verify_checkout.assert_called_once()
            clock.monotonic.return_value = 125
            return self.occ.create_cow_sandbox.return_value

        def run(_):
            clock.monotonic.return_value = 132
            return self.runner.run_turn.return_value

        def record(ledger, repo, turn, started):
            self.stopped.assert_not_called()
            self.assertEqual(clock.monotonic() - started, 7)
            clock.monotonic.return_value = 150
            return "turn-event"

        self.occ.create_cow_sandbox.side_effect = sandbox
        self.runner.run_turn.side_effect = run
        self.event.side_effect = record
        receipt, _ = self.run_review()
        self.assertEqual(receipt["preflight_event_id"], "turn-event")
        self.assertEqual((receipt["preflight_gate_ms"], receipt["review_llm_ms"]), (1250, 7000))
        gate = receipt["preflight_checks"]["gate_verified"]
        self.assertEqual((gate["duration_ms"], gate["queue_wait_ms"]), (1250, 350))
        archived = self.occ.commit_branch_review.call_args.kwargs
        self.assertEqual((archived["preflight_gate_ms"], archived["review_llm_ms"]), (1250, 7000))
        self.stopped.assert_called_once_with()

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

    def test_gate_execution_policy_requires_exact_positive_integer_limits(self):
        path = self.root / "policy.json"
        policy = json.loads(REVIEW_POLICY_PATH.read_bytes())
        rules = policy["preflight"]
        gate = rules.pop("gate_execution")
        self.assertEqual(get_review_policy().preflight.gate_execution, GateExecutionPolicy(**gate))
        path.write_text(json.dumps(policy))
        with self.assertRaisesRegex(ValueError, "gate_execution"):
            load_review_policy(path)
        invalid = [None, {}, {**gate, "extra": 1},
                   {**gate, "idle_timeout_sec": gate["wall_timeout_sec"] + 1}]
        for field in gate:
            invalid.append({key: value for key, value in gate.items() if key != field})
            invalid.extend({**gate, field: value} for value in (True, 0, -1, 1.5, "1"))
        for limits in invalid:
            with self.subTest(limits=limits):
                rules["gate_execution"] = limits
                path.write_text(json.dumps(policy))
                with self.assertRaisesRegex(ValueError, r"preflight\.gate_execution"):
                    load_review_policy(path)

    def test_preflight_forwards_supplied_gate_execution_policy(self):
        path = self.root / "policy.json"
        data = json.loads(REVIEW_POLICY_PATH.read_bytes())
        limits = GateExecutionPolicy(5, 5, 17, 2)
        data["preflight"]["gate_execution"] = asdict(limits)
        path.write_text(json.dumps(data))
        policy = load_review_policy(path)
        result = preflight(self.occ, self.review, self.contract.gate, (), policy)
        self.assertTrue(result.ok)
        self.occ.verify_checkout.assert_called_once_with(
            self.review.sandbox_cwd, self.contract.gate, gate_policy=limits,
        )
        self.assertEqual(result.details["gate_verified"]["queue_wait_ms"], 0)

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

    def test_preflight_details_cannot_override_status_in_result_or_envelope(self):
        nested = {"ok": False, "exit_code": 9, "reason": "nested"}
        for ok, code, reason in ((True, 0, None), (False, 7, "REVIEW_GATE_FAILED")):
            with self.subTest(ok=ok):
                details = {"ok": not ok, "exit_code": 99, "reason": "other", "gate_result": nested}
                checks = ReviewPreflightResult(ok, details, exit_code=code, reason=reason)
                envelope = ReviewEnvelope("trunk_final", self.review.branch, HEAD, self.review.base_ref,
                                          BASE, self.review.diff_stat, False, checks, {}, {})
                expected = {"ok": ok, "gate_result": nested}
                if not ok:
                    expected.update(exit_code=code, reason=reason)
                self.assertEqual(checks.to_dict(), expected)
                self.assertEqual(envelope.to_dict()["preflight_checks"], expected)

    def test_review_values_are_frozen_through_nested_receipt_and_envelope_fields(self):
        policy = get_review_policy()
        checks = preflight(self.occ, self.review, self.contract.gate, (), policy)
        route = choose_route(self.review, policy, digest=None, frozen=True, prior=None, focus="",
                             extra_protect=(), full_suite_verified=checks.details["gate_verified"]["full_suite_verified"])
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

        review = replace(review, base_sources={"boxes/a.py": "# old\n" * 4,
                                               "boxes/b.py": "def check(x):\n    if x: return\n"})
        result = preflight(self.occ, review, self.contract.gate, (), policy)
        self.assertEqual(result.details["hotspot_advisories"], ("boxes/a.py (5 lines [+1, was 4])",))

    def test_full_suite_gate_only_normalizes_spaces_and_tabs(self):
        self.assertTrue(is_full_suite_gate("\t make \t  check\t"))
        for separator in ("\n", "\r", "\0", "\v", "\f", "\x1c", "\x7f", "\x85", "\xa0", "\u2028", "\u2029"):
            for command in (f"make{separator}check", f"{separator}make check", f"make check{separator}"):
                with self.subTest(command=command):
                    self.assertFalse(is_full_suite_gate(command))

    def test_full_suite_policy_commands_use_the_same_single_line_rule(self):
        path = self.root / "policy.json"
        policy = json.loads(REVIEW_POLICY_PATH.read_bytes())
        policy["preflight"]["full_suite_gate_commands"] = ["run\t  suite"]
        path.write_text(json.dumps(policy))
        self.assertTrue(is_full_suite_gate("run suite", load_review_policy(path)))
        policy["preflight"]["full_suite_gate_commands"] = ["run\nsuite"]
        path.write_text(json.dumps(policy))
        with self.assertRaisesRegex(ValueError, "full_suite_gate_commands"):
            load_review_policy(path)

    def test_warning_and_exact_gate_coverage_in_envelope(self):
        for command, full in (("make check", True), (" make   check ", True), ("make check-fast", False),
                              ("make check && true", False), ("make\ncheck", False)):
            with self.subTest(command=command):
                review = replace(self.review, contract=replace(self.contract, gate=command),
                                 diff_check=ReviewDiffCheck(whitespace_warnings=("a.py:1",)))
                receipt, code = self.run_review(review, gate="ignored", protect=("locked/**", "src/*.py"))
                self.assertEqual(code, 0)
                self.occ.verify_checkout.assert_called_with(
                    review.sandbox_cwd, command, gate_policy=get_review_policy().preflight.gate_execution,
                )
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

    def test_protect_block_has_no_gate_or_turn_timing(self):
        receipt, _ = self.run_review(protect=("a.py",))
        self.assertEqual(receipt["reason"], "REVIEW_PROTECT_VIOLATION")
        self.assertNotIn("preflight_gate_ms", receipt)
        self.assertNotIn("review_llm_ms", receipt)
        self.occ.verify_checkout.assert_not_called()

    def test_red_gate_uses_only_complete_log_matches_and_never_retries(self):
        tree = self.tree(self.child("a"), self.child("b", changed_files=("b.py", "c.py")))
        for matches, expected, counts in (
            (("b.py",), "exact", [1]), (("c.py", "a.py", "b.py", "b.py"), "multiple", [2, 1]),
            (("unrelated",), "none", []),
        ):
            with self.subTest(matches=matches):
                self.occ.verify_checkout.reset_mock()
                gate = VerifyResult(False, 7, self.contract.gate, "a.py", "VERIFY_NONZERO_EXIT", False,
                                    matches, queue_wait_ms=125)
                self.occ.verify_checkout.return_value = gate
                with patch("boxes.review_engine.preflight.time") as clock:
                    clock.monotonic.side_effect = (3, 3.375)
                    receipt, code = self.run_review(tree)
                self.assertEqual(receipt["preflight_gate_ms"], 375)
                self.assertNotIn("review_llm_ms", receipt)
                self.occ.verify_checkout.assert_called_once_with(
                    tree.sandbox_cwd, self.contract.gate, gate_policy=get_review_policy().preflight.gate_execution,
                )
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

    def test_non_main_snapshot_or_contract_rejected_before_preflight(self):
        parent = "refs/heads/feat/parent"
        contract = replace(self.contract, base_ref=parent)
        for review in (replace(self.review, base_ref=parent), replace(self.review, contract=contract),
                       replace(self.review, base_ref=parent, contract=contract)):
            with self.subTest(review=review):
                with self.assertRaises(BbxError) as raised:
                    self.run_review(review)
                self.assertEqual((raised.exception.code, raised.exception.exit_code),
                                 ("SUBBRANCH_REVIEW_DISALLOWED", 2))
        self.occ.verify_checkout.assert_not_called()
        self.runner.run_turn.assert_not_called()
        self.occ.commit_branch_review.assert_not_called()

    def test_session_under_symlink_home_requires_a_direct_real_directory(self):
        alias = self.root / "alias"
        alias.symlink_to(self.root, target_is_directory=True)
        self.enterContext(patch.dict(os.environ, HOME=str(alias)))
        session = alias / ".gemini/antigravity/brain/example"
        session.mkdir(parents=True)
        link = session.with_name("link")
        link.symlink_to(session, target_is_directory=True)
        for path in (session, session.resolve(), session.name):
            with self.subTest(path=path):
                self.run_review(agy_session=str(path))
                self.assertEqual(self.occ.commit_branch_review.call_args.kwargs["agy_session_dir"],
                                 str(session.resolve()))
        for path in (link, link.parent.resolve() / link.name, session / ".." / session.name):
            with self.subTest(path=path), self.assertRaises(BbxError) as caught:
                self.run_review(agy_session=str(path))
            self.assertEqual(caught.exception.code, "AGY_SESSION_NOT_FOUND")

    def test_trunk_keeps_goal_plan_and_primary_sources(self):
        self.enterContext(patch.dict(os.environ, HOME=str(self.root)))
        session = self.root / ".gemini/antigravity/brain/example"
        session.mkdir(parents=True)
        plan = session / "plan.md"
        plan.write_bytes(b"Delivery plan")
        contract = replace(self.contract, plan=str(plan))
        review = replace(self.review, contract=contract)
        out = self.root / "export.json"
        receipt, code = self.run_review(review, focus=" Watch wiring ", out=out, model="custom", effort="max")
        self.assertEqual((code, receipt["review_mode"], receipt["out"]), (0, "trunk_final", str(out)))
        prompt = self.prompt()
        self.assertEqual(prompt["objective"], {
            "branch_goal": contract.goal, "plan": str(plan), "plan_role": "primary", "focus": "Watch wiring",
            "objective_binding": get_review_policy().modes["trunk_final"].objective_binding,
        })
        self.assertEqual(prompt["scope"]["diff_range"], f"{BASE}...{HEAD}")
        turn = self.turn()
        self.assertEqual((turn.role, turn.sandbox, turn.model, turn.effort), ("review", "cow", "custom", "max"))
        self.assertEqual((turn.cwd, turn.repo), (str(self.root / "runner"), str(review.child_wt)))
        self.assertEqual(turn.prompt.count(str(plan)), 1)
        self.assertIn(str(session), turn.instructions)
        self.assertIn("read only explicitly referenced files", turn.instructions)
        self.assertIn("Do not scan .system_generated/logs/", turn.instructions)
        self.assertNotIn("Delivery plan", turn.prompt)
        self.assertEqual(turn.output_schema, json.loads((PROMPTS / "CODE_REVIEW_SCHEMA.json").read_bytes()))
        self.assertEqual(receipt["plan_sha256"], sha256(plan.read_bytes()).hexdigest())
        self.assertEqual(self.occ.commit_branch_review.call_args.kwargs["agy_session_dir"], str(session))
        self.event.assert_called_once_with(self.ledger, self.root, self.runner.run_turn.return_value, ANY)
        self.assertEqual(receipt["preflight_event_id"], "event")
        self.guard.validate_bbx_paths.assert_called_with("review", {"out": str(out)}, ANY,
                                                         child_wt=review.child_wt, review_archive=False)
