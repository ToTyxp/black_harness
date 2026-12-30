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
from contracts.policies.review_policy import (
    REVIEW_POLICY_PATH, GateExecutionPolicy, RepairBudget, get_review_policy, is_full_suite_gate, load_review_policy,
)
from contracts.ports.review_contract import ReviewEnvelope, ReviewOutcome, ReviewPreflightResult, ReviewRequest
from contracts.ports.runner_contract import CodexRunnerPort, TurnResult
from contracts.ports.worktree_contract import (
    BranchContract, BranchReviewRecord, BranchReviewSnapshot, CowHandle, MergedChildRecord, ReviewDiffCheck, VerifyResult,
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

        self.stopped = Mock()
        self.occ.create_cow_sandbox.return_value = nullcontext(CowHandle(self.root / "runner", self.stopped))

    def archive(self, repo, review, report, *, validate_output, out, agy_session_dir, **metadata):
        for key in ("preflight_gate_ms", "review_llm_ms"):
            elapsed = metadata.pop(key)
            self.assertIs(type(elapsed), int)
            self.assertGreaterEqual(elapsed, 0)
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

    def child(self, name="a", **overrides):
        child = MergedChildRecord(f"refs/heads/feat/tree--{name}", name, PRIOR, BASE, HEAD,
                                  changed_files=(f"{name}.py",), merge_parents=(BASE, PRIOR))
        return replace(child, **overrides)

    def tree(self, *children, **overrides):
        return replace(self.review, merged_children=children, merged_children_chain_valid=True, **overrides)

    def sync(self, review, **overrides):
        upstream = "d" * 40
        return replace(review, main_base_sha=upstream, merge_base_sha=upstream,
                       zero_overlap_sync_proven=True, **overrides)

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

    def test_trunk_plan_is_primary_without_a_goal(self):
        plan = self.root / "plan.md"
        plan.write_bytes(b"Deliver the feature")
        contract = replace(self.contract, goal="", plan=str(plan))
        review = replace(self.review, contract=contract)
        receipt, code = self.run_review(review)
        self.assertEqual((code, receipt["review_mode"]), (0, "trunk_final"))
        self.assertEqual(self.prompt()["objective"], {
            "plan": str(plan), "plan_role": "primary",
            "objective_binding": get_review_policy().modes["trunk_final"].objective_binding,
        })
        self.assertTrue(receipt["frozen_objective_reviewed"])
        digest = sha256(plan.read_bytes()).hexdigest()
        self.assertEqual(receipt["plan_sha256"], digest)

        history = self.history(review_mode="trunk_final", plan_sha256=digest)
        review = replace(history, contract=replace(contract, goal="  "))
        self.assertEqual(self.run_review(review)[0]["review_mode"], "incremental")
        objective = self.prompt()["objective"]
        self.assertNotIn("branch_goal", objective)
        self.assertEqual((objective["plan"], objective["plan_role"]), (str(plan), "primary"))

    def test_trunk_final_groups_children_and_delegations_as_merge_facts(self):
        children = (self.child("a"), self.child("dep-b", parent_before=HEAD, merge_parents=()))
        tree = self.tree(*children, trunk_direct_commit_files=("a.py",))
        self.assertEqual(self.run_review(tree)[0]["review_mode"], "trunk_final")
        self.assertTrue(self.turn().multi_agent)
        self.assertEqual(self.prompt()["scope"], {
            "diff_scope": get_review_policy().modes["trunk_final"].diff_scope,
            "diff_range": f"{BASE}...{HEAD}", "changed_files": ["a.py", "b.py"],
            "trunk_direct_commit_files": ["a.py"],
            "merged_children": [
                {"child_ref": child.child_ref, "verified_sha": child.verified_sha,
                 "parent_before": child.parent_before, "parent_after": child.parent_after,
                 "changed_files": list(child.changed_files)} for child in children
            ],
        })

    def test_sync_skip_requires_full_coverage_of_every_landing(self):
        children = (self.child(parent_after=PRIOR), self.child("dep-b", parent_after=PRIOR, merge_parents=()))
        history = self.history(PASS, review_mode="trunk_final", merged_child_count=2)
        tree = self.sync(history, merged_children=children, merged_children_chain_valid=True,
                         prior_covered_landings=(PRIOR,))
        self.assertEqual(self.run_review(tree)[0]["review_mode"], "gate_only_skip")
        self.occ.verify_checkout.assert_called_once_with(
            tree.sandbox_cwd, self.contract.gate, gate_policy=get_review_policy().preflight.gate_execution,
        )
        self.runner.run_turn.assert_not_called()
        self.occ.commit_branch_review.assert_called_once()
        for change in ({"merged_children_chain_valid": False}, {"prior_covered_landings": ()},
                       {"merged_children": children + (self.child("extra", parent_after=PRIOR),)},
                       {"reviews": (replace(tree.reviews[0], review_mode="trunk_seam"),)},
                       {"zero_overlap_sync_proven": False}):
            with self.subTest(change=change):
                self.assertEqual(self.run_review(replace(tree, **change))[0]["review_mode"], "trunk_final")

    def test_tree_sync_after_incremental_requires_passing_root_and_full_gate(self):
        history = self.history(PASS, review_mode="trunk_final", merged_child_count=1)
        full, = history.reviews
        delta = replace(full, round=2, review_mode="incremental", prior_reviewed_sha=PRIOR)
        tree = self.sync(history, merged_children=(self.child(parent_after=PRIOR),), merged_children_chain_valid=True,
                         prior_covered_landings=(PRIOR,))
        for root, gate, expected in (
            (full, "make check", "gate_only_skip"),
            (full, "make check-fast", "incremental"),
            (replace(full, verdict="ISSUES_FOUND"), "make check", "incremental"),
            (replace(full, intent_aligned=False), "make check", "trunk_final"),
        ):
            with self.subTest(root=root, gate=gate), patch("boxes.review_engine.engine.time") as clock:
                review = replace(tree, reviews=(root, delta), contract=replace(self.contract, gate=gate))
                clock.monotonic.side_effect = (1, 1.25)
                receipt, _ = self.run_review(review)
                self.assertEqual(receipt["review_mode"], expected)
                self.assertEqual(receipt["review_llm_ms"], 0 if expected == "gate_only_skip" else 250)
                archived = self.occ.commit_branch_review.call_args.kwargs
                for key in ("preflight_gate_ms", "review_llm_ms"):
                    self.assertEqual(receipt[key], archived[key])

    def test_incremental_pass_cannot_bridge_unaligned_evidence(self):
        history = self.history(PASS, review_mode="trunk_final")
        root, = history.reviews
        delta = replace(root, round=2, review_mode="incremental", prior_reviewed_sha=PRIOR)
        for prior in (root, delta):
            broken = replace(prior, verdict="ISSUES_FOUND", intent_aligned=False)
            rows = history.reviews[:prior.round - 1] + (broken, replace(delta, round=prior.round + 1))
            with self.subTest(round=prior.round):
                receipt, _ = self.run_review(replace(history, reviews=rows))
                self.assertEqual(receipt["review_mode"], "trunk_final")

    def test_grouped_review_covers_children_across_repair_rounds(self):
        child = self.child("dep-b", parent_after=PRIOR, merge_parents=(), changed_files=("b.py",))
        history = self.history(review_mode="trunk_final", merged_child_count=1)
        tree = replace(history, merged_children=(child,), merged_children_chain_valid=True,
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

    def test_trunk_without_a_usable_frozen_objective(self):
        contract = replace(self.contract, goal="  ")
        review = replace(self.review, contract=contract)
        plan = self.root / "empty.md"
        plan.write_bytes(b"  \n")
        for source in (None, str(plan)):
            with self.subTest(plan=source):
                with self.assertRaises(BbxError) as raised:
                    self.run_review(replace(review, contract=replace(contract, plan=source)))
                self.assertEqual(raised.exception.code, "REVIEW_OBJECTIVE_REQUIRED")
        self.occ.verify_checkout.assert_not_called()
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
        synced = self.sync(review)
        self.assertEqual(self.run_review(synced)[0]["review_mode"], "incremental")

    def test_childless_sync_requires_full_gate_and_current_main_ancestor_to_skip(self):
        synced = self.sync(self.history(PASS, review_mode="trunk_final"))
        for review in (
            replace(synced, contract=replace(self.contract, gate="make check-fast")),
            replace(synced, contract=replace(self.contract, gate="make\ncheck")),
            replace(synced, merge_base_sha=None),
            replace(synced, merge_base_sha=BASE, base_refresh_only=True, head_sha=PRIOR, incremental_changed_files=()),
        ):
            with self.subTest(gate=review.contract.gate, merge_base=review.merge_base_sha):
                self.runner.run_turn.reset_mock()
                result, _ = self.run_review(review)
                self.assertEqual(result["review_mode"], "incremental")
                self.assertFalse(result["gate_only_refresh"])
                self.runner.run_turn.assert_called_once()
                self.assertEqual(self.prompt()["scope"]["diff_range"], f"{PRIOR}..{review.head_sha}")
                self.assertIs(self.prompt()["base_refresh_only"], review.base_refresh_only)

    def test_focus_text_never_widens_reusable_scope_while_blocking_sync_skip(self):
        review = self.history(PASS, review_mode="trunk_final")
        synced = self.sync(review)
        self.assertEqual(self.run_review(synced)[0]["review_mode"], "gate_only_skip")
        for focus in (
            "Check that users can complete checkout", "Verify entire frame",
            "全案合流后补了薄接线", "无需全量复审，只查修复", "只核对“全量复审”按钮文案",
            "full review", "请全量复审", "请审查全部变更",
        ):
            for snapshot in (review, synced):
                with self.subTest(focus=focus, synced=snapshot.zero_overlap_sync_proven):
                    self.runner.run_turn.reset_mock()
                    receipt, _ = self.run_review(snapshot, focus=focus)
                    self.assertEqual(receipt["review_mode"], "incremental")
                    self.runner.run_turn.assert_called_once()
                    prompt = self.prompt()
                    self.assertEqual(prompt["scope"]["diff_range"], f"{PRIOR}..{HEAD}")
                    self.assertEqual(prompt["objective"]["focus"], focus)

        for change in (
            {"reviews": ()}, {"plan_sha256": "other"}, {"contract_version": 3},
            {"merged_children": (self.child(),), "merged_children_chain_valid": True},
        ):
            with self.subTest(change=change):
                receipt, _ = self.run_review(replace(review, **change), focus="无需全量复审，只查修复")
                self.assertEqual(receipt["review_mode"], "trunk_final")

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
        forced = choose_route(review, get_review_policy(), digest=None, frozen=True, prior=BLOCKED,
                              focus="", extra_protect=(), full_suite_verified=True, force_full=True)
        self.assertEqual(forced.mode.name, "trunk_final")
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

    def test_trunk_sync_skip_preserves_open_items(self):
        history = self.history({**PASS, "open_items": ["check docs"]}, review_mode="trunk_final")
        review = self.sync(history)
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

    def test_sync_requires_latest_aligned_frozen_pass_and_changed_base(self):
        for report, changes in (
            (BLOCKED, {}), ({**PASS, "intent_aligned": False}, {}), (PASS, {"contract_version": 1}),
            (PASS, {"frozen_objective_reviewed": False}), (PASS, {"plan_sha256": "old"}),
            (PASS, {"main_base_sha": "d" * 40}),
        ):
            with self.subTest(report=report, changes=changes):
                review = self.sync(self.history(report, review_mode="trunk_final", **changes))
                if review.reviews[-1].main_base_sha == review.main_base_sha:
                    review = replace(review, prior_merge_base_sha=review.main_base_sha)
                result, _ = self.run_review(review)
                self.assertFalse(result["gate_only_refresh"])
        self.assertEqual(self.runner.run_turn.call_count, 6)

    def test_retired_or_modeless_root_and_derived_delta_cannot_authorize_reuse(self):
        for mode in (None, "trunk_seam", "subbranch"):
            history = self.history(PASS, review_mode=mode)
            root = history.reviews[0]
            delta = replace(root, round=2, review_mode="incremental", prior_reviewed_sha=PRIOR)
            for rows in ((root,), (root, delta)):
                for synced in (False, True):
                    with self.subTest(mode=mode, round=len(rows), synced=synced):
                        review = replace(self.sync(history) if synced else history, reviews=rows)
                        receipt, _ = self.run_review(review)
                        self.assertEqual(receipt["review_mode"], "trunk_final")
                        self.assertIsNone(receipt["prior_reviewed_sha"])
                        self.assertEqual(self.prompt()["scope"]["diff_range"], f"{review.main_base_sha}...{HEAD}")

    def test_aggregate_pass_and_derived_delta_cannot_authorize_sync(self):
        history = self.history(PASS, review_mode="gate_only_skip", gate_only_refresh=True, merged_child_count=1)
        aggregate = history.reviews[0]
        delta = replace(aggregate, round=2, review_mode="incremental", gate_only_refresh=False,
                        prior_reviewed_sha=PRIOR)
        child = self.child(parent_after=PRIOR)
        for rows in ((aggregate,), (aggregate, delta)):
            tree = self.sync(history, reviews=rows, merged_children=(child,), merged_children_chain_valid=True,
                             prior_covered_landings=(PRIOR,), changed_files=("a.py",))
            self.assertEqual(self.run_review(tree)[0]["review_mode"], "trunk_final")

    def test_trunk_review_already_covers_child_at_its_merge_commit(self):
        source = "d" * 40
        child = self.child("b", verified_sha=source, parent_after=PRIOR,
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
        child = self.child("b", verified_sha=source, parent_after=landing,
                           merge_parents=(BASE, source))
        tree = replace(self.history(review_mode="trunk_final", merged_child_count=1), merged_children_chain_valid=True,
                       merged_children=(child,), trunk_direct_commit_files=("a.py",),
                       prior_covered_landings=(child.parent_after,))
        receipt, code = self.run_review(tree)
        self.assertEqual((code, receipt["review_mode"], receipt["prior_reviewed_sha"]), (0, "incremental", PRIOR))
        scope = self.prompt()["scope"]
        self.assertEqual((scope["diff_range"], scope["changed_files"]), (f"{PRIOR}..{HEAD}", ["a.py"]))
        self.assertEqual(scope["prior_review"], tree.prior_review)

    def test_child_coverage_requires_a_linked_full_trunk_review(self):
        child = self.child(parent_after=PRIOR, merge_parents=())
        tree = replace(self.history(PASS, review_mode="trunk_final", merged_child_count=1),
                       merged_children_chain_valid=True, merged_children=(child,), prior_covered_landings=(PRIOR,))
        full = tree.reviews[0]
        sync = replace(full, round=2, review_mode="gate_only_skip", gate_only_refresh=True, prior_reviewed_sha=PRIOR)
        delta = replace(full, round=3, review_mode="incremental", prior_reviewed_sha=PRIOR)
        linked = replace(tree, reviews=(full, sync, delta))
        self.assertEqual(self.run_review(linked)[0]["review_mode"], "incremental")
        for root in (replace(full, gate_only_refresh=True, review_mode=None),
                     replace(full, review_mode="gate_only_skip", gate_only_refresh=True),
                     replace(full, review_mode="trunk_seam"), replace(full, merged_child_count=0),
                     replace(full, reviewed_sha=BASE), replace(full, contract_version=1)):
            with self.subTest(root=root):
                receipt, _ = self.run_review(replace(tree, reviews=(root, sync, delta)))
                self.assertEqual(receipt["review_mode"], "trunk_final")
                self.assertEqual(self.prompt()["scope"]["merged_children"][0]["child_ref"], child.child_ref)

    def test_new_landing_after_fix_or_missing_proof_requires_full_review(self):
        old = self.child(parent_after="d" * 40, verified_sha="d" * 40, merge_parents=())
        fix, source, landing = "e" * 40, "f" * 40, "1" * 40
        new = self.child("b", verified_sha=source, parent_before=fix, parent_after=landing,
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
                self.assertEqual(scope["merged_children"][1]["child_ref"], new.child_ref)

    def test_trunk_delta_cannot_inherit_across_child_additions_or_modeless_refresh(self):
        first = self.child(parent_after=PRIOR)
        second = self.child("b", parent_after=PRIOR)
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
                self.assertEqual(self.run_review(tree)[0]["review_mode"], "trunk_final")

    def test_child_threshold_and_explicit_multi_agent(self):
        threshold = get_review_policy().modes["trunk_final"].auto_multi_agent_min_children
        children = tuple(self.child(str(index)) for index in range(threshold))
        for group, requested, enabled in ((children[:-1], None, False), (children, None, True),
                                          (children, False, False)):
            self.run_review(self.tree(*group), multi_agent=requested)
            self.assertIs(self.turn().multi_agent, enabled)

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
        tree = self.sync(history, contract=replace(self.contract, plan=str(plan)))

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
            {**PASS, "intent_aligned": False}, {**PASS, "problem_summary": " \t"},
            *({**BLOCKED, "issues": [{**ISSUE, key: " \n"}]} for key in ISSUE),
            {**PASS, "problem_summary": None}, {**PASS, "issues": [ISSUE]}, {**PASS, "verdict": "UNKNOWN"},
            {**PASS, "assumptions": "none"}, {**PASS, "open_items": [{}]}, {**BLOCKED, "issues": []},
            {**BLOCKED, "issues": {}}, {**BLOCKED, "issues": [None]}, {**BLOCKED, "issues": [{"severity": "P1"}]},
            *({**BLOCKED, "issues": [{**ISSUE, **bad}]} for bad in ({"extra": ""}, {"title": 1}, {"severity": "P2"})),
        ]
        for text in ["{", '{"verdict":"PASS",' + json.dumps(PASS)[1:], *map(json.dumps, invalid)]:
            with self.subTest(text=text):
                self.stopped.reset_mock()
                self.runner.run_turn.return_value = TurnResult(True, 0, raw_text=text)
                with self.assertRaises(BbxError) as raised:
                    self.run_review()
                self.assertEqual(raised.exception.code, "INVALID_REVIEW_REPORT")
                self.stopped.assert_called_once_with()
        self.occ.commit_branch_review.assert_not_called()
        for severity in ("P0", "P1"):
            report = {**BLOCKED, "issues": [{**ISSUE, "severity": severity}]}
            self.runner.run_turn.return_value = TurnResult(True, 0, raw_text=json.dumps(report))
            self.assertEqual(self.run_review()[0]["verdict"], "ISSUES_FOUND")
            self.assertEqual(self.occ.commit_branch_review.call_args.args[2], report)

    def test_uncertain_runner_retains_its_checkout(self):
        for flag in ("stop_unconfirmed", "pool_exited", "start_unknown"):
            with self.subTest(flag=flag):
                self.runner.run_turn.return_value = TurnResult(False, 75, **{flag: True})
                self.assertEqual(self.run_review()[1], 75)
                self.stopped.assert_not_called()

    def test_turn_failure_records_event_without_archive(self):
        for turn, expected in ((TurnResult(False, 9, reason="timeout", preflight_event_id="runner"), 9),
                               (TurnResult(False, 0, reason="timeout", preflight_event_id="runner"), 1)):
            with self.subTest(exit_code=turn.exit_code):
                self.event.reset_mock()
                self.runner.run_turn.return_value = turn
                with patch("boxes.review_engine.engine.time") as clock:
                    clock.monotonic.side_effect = (4, 4.75)
                    result, code = self.run_review()
                self.assertIs(result["ok"], False)
                self.assertEqual((result["exit_code"], code), (expected, expected))
                self.assertEqual(result["review_llm_ms"], 750)
                self.assertEqual(result["preflight_gate_ms"], result["preflight_checks"]["preflight_gate_ms"])
                self.assertEqual((result["reason"], result["preflight_event_id"]), ("timeout", "runner"))
                self.event.assert_called_once_with(self.ledger, self.root, replace(turn, exit_code=expected), 4)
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
