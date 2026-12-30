"""ReviewPort mode selection, evidence reuse and report archival contracts."""

from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path
from unittest.mock import patch

from boxes.review_engine.modes import choose_route
from contracts.policies.review_policy import get_review_policy
from contracts.ports.runner_contract import TurnResult
from contracts.ports.worktree_contract import BranchContract
from tests.contracts._review_engine_base import BASE, BLOCKED, HEAD, ISSUE, PASS, PRIOR, ReviewEngineBase
from vocab import BbxError


class ReviewEngineModesExam(ReviewEngineBase):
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
