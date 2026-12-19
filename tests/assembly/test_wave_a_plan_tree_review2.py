"""Plan tree acceptance scenarios through the CLI, review fence and release builder."""

from contextlib import redirect_stdout
from dataclasses import make_dataclass, replace
from hashlib import sha256
from io import StringIO
import json
import os
from pathlib import Path
import shutil
from threading import Event
from unittest.mock import patch

from assembly import bbx_mcp
from assembly.build_release import build_release_snapshot, validate_release_snapshot
from boxes.worktree_occ import _delivery, _git, _merge, _verify
from contracts.cli.cli_contract import CLI_CONTRACT_VERSION
from contracts.policies.review_policy import get_review_policy
from contracts.ports.worktree_contract import BranchContract, BranchInstanceSnapshot
from scripts.checks import check_review_ssot
from tests.assembly._assembly_test_base import REPO_ROOT, RuntimeTestBase
from tests.assembly.fixtures import commit, git
from tests.assembly.test_assembly_branch_review import ISSUES, PASS
from tests.contracts import _occ_test_base
from vocab import BbxError


TRUNK = "feat/tree"
LEFT = "feat/tree--left"
RIGHT = "feat/tree--right"


def change(checkout, name, content="delivered\n"):
    (checkout / name).write_text(content, encoding="utf-8")
    git(checkout, "add", "--", name)
    return commit(checkout, "-m", f"Update {name}")


class PlanTreeReviewTests(RuntimeTestBase):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.dict(os.environ, HOME=str(self.home)))
        self.repo = self.tmp / "project"
        self.base = self.init_repo(self.repo, {
            "README.md": "# Project\n",
            "Makefile": "check-core check:\n\t@test -s README.md\n",
        })
        self.enterContext(patch("tempfile.tempdir", str(self.tmp)))
        self.model = self.enterContext(patch.object(self.runtime.runner, "run_turn", return_value=PASS))

    def cli(self, command, *args, expected_code=0):
        return self._local_bbx(self.runtime, command, str(self.repo), *args, expected_code=expected_code)

    def branch(self, name=TRUNK, gate="true", *, plan=None):
        options = [] if name == TRUNK else ["--base", TRUNK]
        if plan:
            options.extend(("--plan", str(plan)))
        receipt = self.cli("branch", "--branch", name, "--goal", f"Deliver {name}", "--gate", gate, *options)
        return Path(receipt["child_wt"])

    def semantic_review(self, name, mode, *options, report=PASS):
        self.model.return_value = report
        before = self.model.call_count
        receipt = self.cli("review", "--branch", name, *options)
        self.assertEqual(self.model.call_count, before + 1)
        turn = self.model.call_args.args[0]
        prompt = json.loads(turn.prompt)
        self.assertIs(prompt["multi_agent"], turn.multi_agent)
        self.assertEqual((receipt["review_mode"], prompt["review_mode"]), (mode, mode))
        self.assertFalse(receipt["gate_only_refresh"])
        return receipt, prompt

    def test_wa_s1_parallel_merges_recover_one_landing_and_attribute_long_gate_log(self):
        trunk = self.branch(gate="python3 integration.py")
        frozen = change(trunk, "integration.py", (
            "from pathlib import Path\n"
            "if Path('left.txt').read_bytes() != Path('right.txt').read_bytes():\n"
            "    print('right.txt:1: incompatible output')\n"
            "    print('x' * 9000)\n"
            "    raise SystemExit(7)\n"
        ))
        other = "feat/tree--other"
        left = self.branch(LEFT, "test -s left.txt")
        right = self.branch(RIGHT, "test -s right.txt")
        competing = self.branch(other, "test -s left.txt")
        first = change(left, "left.txt")
        second = change(right, "right.txt", "different\n")
        third = change(competing, "left.txt", "competing\n")
        execute = self.enterContext(patch.object(_verify, "_execute", wraps=_verify._execute))
        ff = self.cli("merge-branch", LEFT, first)
        self.assertEqual((ff["main_before"], ff["main_after"]), (frozen, first))
        self.assertEqual(ff["merged_child"]["merge_parents"], [])

        # Stop after the old gate is cached, before any pending publication exists.
        merge = ("merge-branch", RIGHT, second)
        with patch.object(_git, "advance", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.cli(*merge)
        cached = self.runtime.occ.active_branch(self.repo, RIGHT)
        self.assertEqual((cached.gate_verified_sha, cached.gate_verified_contract_version),
                         (second, cached.contract_version))
        new_gate = "grep -qx different right.txt"
        self.branch(RIGHT, new_gate)
        revised = self.runtime.occ.active_branch(self.repo, RIGHT)
        self.assertEqual(revised.contract_version, cached.contract_version + 1)
        self.assertIsNone(revised.gate_verified_sha)
        self.assertIsNone(revised.gate_verified_contract_version)

        faults = _occ_test_base.OccTestBase()
        with faults.interrupt_after_checkout(trunk), self.assertRaises(KeyboardInterrupt):
            self.cli(*merge)
        [pending] = (self.repo / ".git/bbx/merges").glob(".*.pending")
        journal = json.loads(pending.read_bytes())
        landing = journal["main_after"]
        self.assertNotEqual(landing, second)
        self.assertEqual((journal["main_before"], journal["verified_sha"]), (first, second))
        self.assertEqual(git(trunk, "rev-parse", "HEAD").stdout.strip(), first)
        self.assertEqual((trunk / "right.txt").read_text(), "different\n")
        self.assertEqual(git(trunk, "show", "-s", "--format=%P", landing).stdout.split(), [first, second])

        with patch.object(_merge, "_merge_commit", wraps=_merge._merge_commit) as construct:
            with faults.interrupt_after_advance(), self.assertRaises(KeyboardInterrupt):
                self.cli(*merge)
            self.assertEqual(git(trunk, "rev-parse", "HEAD").stdout.strip(), landing)
            self.assertEqual(json.loads(pending.read_bytes())["main_after"], landing)
            merged = self.cli(*merge)
            replay = self.cli(*merge)
            construct.assert_not_called()
        self.assertFalse(pending.exists())
        self.assertEqual((merged["main_after"], merged["verified_sha"]), (landing, second))
        self.assertEqual(merged["merged_child"], replay["merged_child"])
        self.assertEqual(merged["merged_child"]["merge_parents"], [first, second])
        for receipt in (ff, merged):
            self.assertFalse(receipt["merged_child"]["review_passed"])
            self.assertEqual(set(receipt["timing"]), {"child_gate_ms", "merge_construct_ms", "cas_checkout_ms"})
            for duration in receipt["timing"].values():
                self.assertGreaterEqual(duration, 0)
        denied = self.cli("merge-branch", other, third, expected_code=1)
        self.assertEqual((denied["code"], denied["overlap_files"]), ("MERGE_OVERLAP_REQUIRES_SYNC", ["left.txt"]))
        self.assertEqual(git(trunk, "status", "--porcelain").stdout, "")
        rows = self.runtime.occ.active_branch(self.repo, TRUNK).merged_children
        self.assertEqual([row.parent_after for row in rows], [first, landing])

        failed = self.cli("review", "--branch", TRUNK, expected_code=7)
        self.assertEqual(failed["reason"], "REVIEW_GATE_FAILED")
        result = failed["gate_result"]
        self.assertEqual(len(result["output_tail"]), 8192)
        self.assertNotIn("right.txt", result["output_tail"])
        self.assertEqual(result["matched_repo_paths"], ["right.txt"])
        self.assertEqual(failed["child_attribution"], {
            "status": "exact", "candidates": [{"child_ref": f"refs/heads/{RIGHT}", "verified_sha": second,
                                               "matched_paths": ["right.txt"], "match_count": 1}],
        })
        self.assertEqual([call.args[2] for call in execute.call_args_list],
                         ["test -s left.txt", "test -s right.txt", new_gate, "python3 integration.py"])
        self.model.assert_not_called()
        self.assertEqual(self.runtime.occ.active_branch(self.repo, TRUNK).reviews, ())

        denied = self.cli("merge-main", TRUNK, landing, expected_code=1)
        self.assertEqual(denied["code"], "DELIVERY_REVIEW_REQUIRED")
        repaired = change(trunk, "right.txt")
        reviewed, prompt = self.semantic_review(TRUNK, "trunk_final")
        self.assertTrue(prompt["multi_agent"])
        self.assertEqual(reviewed["reviewed_sha"], repaired)
        self.assertCountEqual(prompt["scope"]["unreviewed_children"], [f"refs/heads/{LEFT}", f"refs/heads/{RIGHT}"])
        self.assertEqual(self.cli("merge-main", TRUNK, repaired)["main_after"], repaired)
        self.model.assert_called_once()

    def test_wa_s2_rename_endpoints_and_conflict_markers_stop_before_gate(self):
        trunk = self.branch()
        git(trunk, "mv", "README.md", "moved.md")
        commit(trunk, "-m", "Rename documentation")
        with patch.object(self.runtime.occ, "verify_checkout", wraps=self.runtime.occ.verify_checkout) as gate:
            for path in ("README.md", "moved.md"):
                with self.subTest(path=path):
                    denied = self.cli("review", "--branch", TRUNK, "--protect", path, expected_code=1)
                    self.assertEqual((denied["reason"], denied["violations"]), ("REVIEW_PROTECT_VIOLATION", [path]))
            change(trunk, "moved.md", "<<<<<<< HEAD\n")
            conflict = self.cli("review", "--branch", TRUNK, expected_code=1)
            self.assertEqual(conflict["reason"], "REVIEW_CONFLICT_MARKERS")
            self.assertIn("moved.md:1:", conflict["conflict_markers"][0])
            gate.assert_not_called()
        self.model.assert_not_called()
        self.assertEqual(self.runtime.occ.active_branch(self.repo, TRUNK).reviews, ())

    def test_wa_s2_markdown_whitespace_warns_and_only_full_gate_forbids_retests(self):
        head = change(self.branch(gate="make check-core"), "README.md", "# Project  \n")
        for number, (command, full) in enumerate((("make check-core", False), ("make check", True)), 1):
            with self.subTest(command=command):
                self.branch(gate=command)
                receipt, prompt = self.semantic_review(TRUNK, "trunk_final")
                self.assertEqual((receipt["round"], receipt["reviewed_sha"]), (number, head))
                checks = prompt["preflight_checks"]
                self.assertEqual(checks, receipt["preflight_checks"])
                self.assertTrue(checks["head_verified"] and checks["base_verified"])
                self.assertIn("README.md:1:", checks["diff_check"]["whitespace_warnings"][0])
                gate = checks["gate_verified"]
                self.assertEqual((gate["command"], gate["exit_code"]), (command, 0))
                self.assertIs(gate["full_suite_verified"], full)
                self.assertIs(gate["forbid_redundant_tests"], full)

    def test_wa_s3_child_goal_and_delta_require_stable_base_and_plan_bytes(self):
        plan = self.tmp / "plan.md"
        plan.write_text("Integrate feature and fix.\n")
        trunk = self.branch(plan=plan)
        child = self.branch(LEFT, plan=plan)
        first = change(child, "feature.txt")
        blocked, prompt = self.semantic_review(LEFT, "subbranch", report=ISSUES)
        objective = prompt["objective"]
        self.assertEqual((objective["branch_goal"], objective["plan"], objective["plan_role"]),
                         (f"Deliver {LEFT}", str(plan), "background_only"))
        fixed = change(child, "fix.txt")
        reviewed, delta = self.semantic_review(LEFT, "incremental")
        self.assertEqual(reviewed["prior_reviewed_sha"], first)
        self.assertEqual(delta["scope"]["prior_review"], blocked["out_path"])
        self.assertEqual(delta["scope"]["diff_range"], f"{first}..{fixed}")
        self.assertEqual(delta["scope"]["changed_files"], ["fix.txt"])

        drift = change(trunk, "feature.txt", "different upstream change\n")
        widened, prompt = self.semantic_review(LEFT, "subbranch")
        self.assertEqual(prompt["scope"]["diff_range"], f"{drift}...{fixed}")
        self.assertCountEqual(prompt["scope"]["changed_files"], ["feature.txt", "fix.txt"])
        self.assertIsNone(widened["prior_reviewed_sha"])
        plan.write_text("Integrate feature, fix and documentation.\n")
        revised, prompt = self.semantic_review(LEFT, "subbranch")
        self.assertEqual(revised["contract_version"], widened["contract_version"])
        self.assertEqual(revised["plan_sha256"], sha256(plan.read_bytes()).hexdigest())
        self.assertNotEqual(revised["plan_sha256"], widened["plan_sha256"])
        self.assertEqual(prompt["scope"]["diff_range"], f"{drift}...{fixed}")

    def test_same_main_tip_with_moved_merge_base_rechecks_discarded_upstream_change(self):
        trunk = self.branch()
        first = change(trunk, "feature.txt")
        upstream = change(self.repo, "upstream.txt")
        _, initial = self.semantic_review(TRUNK, "trunk_final")
        self.assertEqual(initial["scope"]["changed_files"], ["feature.txt"])
        git(trunk, "merge", "--no-edit", "-s", "ours", "main")
        with self.runtime.occ.open_branch_review(self.repo, TRUNK) as facts:
            self.assertEqual(facts.prior_reviewed_sha, first)
            self.assertEqual(facts.incremental_changed_files, ())
            self.assertEqual(facts.reviews[-1].main_base_sha, facts.main_base_sha)
            self.assertEqual((facts.prior_merge_base_sha, facts.merge_base_sha), (self.base, upstream))
        receipt, prompt = self.semantic_review(TRUNK, "trunk_final")
        self.assertIsNone(receipt["prior_reviewed_sha"])
        self.assertEqual(prompt["scope"]["changed_files"], ["feature.txt", "upstream.txt"])

    def test_legacy_dual_objective_child_requires_goal_review_before_reuse(self):
        plan = self.tmp / "plan.md"
        plan.write_text("Integrate the plan.\n")
        trunk = self.branch(plan=plan)
        child = self.branch(LEFT, plan=plan)
        change(child, "child.txt")
        self.semantic_review(LEFT, "subbranch")
        active = self.runtime.occ.active_branch(self.repo, LEFT)
        path = _delivery._instance_path(_git.repository(self.repo)[1], active.target_ref)
        rewrite_as_legacy(path)
        change(trunk, "parent.txt")
        git(child, "merge", "--no-edit", TRUNK)
        with self.runtime.occ.open_branch_review(self.repo, LEFT) as facts:
            self.assertTrue(facts.zero_overlap_sync_proven)
            self.assertTrue(facts.reviews[-1].frozen_objective_reviewed)
            self.assertIsNone(facts.reviews[-1].review_mode)
        _, prompt = self.semantic_review(LEFT, "subbranch")
        self.assertEqual(prompt["objective"]["branch_goal"], f"Deliver {LEFT}")
        self.assertEqual(prompt["objective"]["plan_role"], "background_only")
        tip = change(child, "fix.txt")
        self.semantic_review(LEFT, "incremental")
        self.assertTrue(self.cli("merge-branch", LEFT, tip)["merged_child"]["review_passed"])

    def test_new_child_open_items_reach_seam_once_then_allow_incremental_review(self):
        trunk = self.branch()
        change(trunk, "contract.txt")
        self.semantic_review(TRUNK, "trunk_final")
        tip = change(self.branch(LEFT), "child.txt")
        note = "Check integration."
        report = replace(PASS, raw_text=json.dumps({**json.loads(PASS.raw_text), "open_items": [note]}))
        self.semantic_review(LEFT, "subbranch", report=report)
        self.cli("merge-branch", LEFT, tip)
        _, prompt = self.semantic_review(TRUNK, "trunk_seam")
        self.assertEqual(prompt["scope"]["reviewed_children_open_items"], [note])
        change(trunk, "fix.txt")
        _, delta = self.semantic_review(TRUNK, "incremental")
        self.assertEqual(delta["scope"]["changed_files"], ["fix.txt"])

    def test_shared_landing_sha_does_not_hide_a_second_child_report(self):
        self.branch()
        tip = change(self.branch(LEFT), "feature.txt")
        right = self.branch(RIGHT)
        git(right, "merge", "--ff-only", tip)
        self.semantic_review(LEFT, "subbranch")
        self.cli("merge-branch", LEFT, tip)
        before = self.runtime.occ.active_branch(self.repo, TRUNK)
        first, _ = self.semantic_review(TRUNK, "trunk_seam")

        note = "Verify the second child's integration."
        report = replace(PASS, raw_text=json.dumps({**json.loads(PASS.raw_text), "open_items": [note]}))
        self.semantic_review(RIGHT, "subbranch", report=report)
        self.cli("merge-branch", RIGHT, tip)
        [trunk] = [row for row in self.cli("status")["branches"] if row["branch"] == TRUNK]
        self.assertEqual(trunk["review_status"], "UNREVIEWED")
        denied = self.cli("merge-main", TRUNK, tip, expected_code=1)
        self.assertEqual(denied["code"], "DELIVERY_REVIEW_REQUIRED")
        self.assertEqual(_git.head(self.repo), self.base)
        with self.assertRaises(BbxError) as delivery:
            self.runtime.occ.verified_delivery(self.repo, before, tip)
        self.assertEqual(delivery.exception.code, "DELIVERY_REVIEW_REQUIRED")
        second, prompt = self.semantic_review(TRUNK, "trunk_seam")
        self.assertEqual(second["reviewed_sha"], first["reviewed_sha"])
        self.assertEqual((first["merged_child_count"], second["merged_child_count"]), (1, 2))
        self.assertEqual(prompt["scope"]["reviewed_children_open_items"], [note])
        self.assertEqual(self.runtime.occ.verified_delivery(self.repo, before, tip).round, second["round"])
        self.semantic_review(TRUNK, "incremental")
        self.assertEqual(self.cli("merge-main", TRUNK, tip)["main_after"], tip)

    def test_legacy_aggregate_without_child_evidence_requires_full_trunk_review(self):
        self.branch()
        tip = change(self.branch(LEFT), "feature.txt")
        self.semantic_review(LEFT, "subbranch")
        self.cli("merge-branch", LEFT, tip)
        self.semantic_review(TRUNK, "trunk_seam")

        active = self.runtime.occ.active_branch(self.repo, TRUNK)
        path = _delivery._instance_path(_git.repository(self.repo)[1], active.target_ref)
        rewrite_as_legacy(path, gate_only_refresh=True)
        denied = self.cli("merge-main", TRUNK, tip, expected_code=1)
        self.assertEqual(denied["code"], "DELIVERY_REVIEW_REQUIRED")
        with self.runtime.occ.open_branch_review(self.repo, TRUNK) as facts:
            self.assertTrue(facts.reviews[-1].gate_only_refresh)
            self.assertIsNone(facts.reviews[-1].review_mode)
            self.assertIsNone(facts.merged_children[0].review_out_path)
            self.assertEqual(facts.prior_covered_landings, (tip,))
            self.assertEqual(facts.incremental_changed_files, ())
        reviewed, prompt = self.semantic_review(TRUNK, "trunk_final")
        self.assertIsNone(reviewed["prior_reviewed_sha"])
        self.assertEqual(prompt["scope"]["unreviewed_children"], [f"refs/heads/{LEFT}"])
        self.assertEqual(prompt["scope"]["changed_files"], ["feature.txt"])
        followup, delta = self.semantic_review(TRUNK, "incremental")
        self.assertEqual(followup["prior_reviewed_sha"], tip)
        self.assertEqual(delta["scope"]["diff_range"], f"{tip}..{tip}")
        self.assertEqual(delta["scope"]["changed_files"], [])

    def test_mcp_multi_agent_choice_reaches_review_turn_at_auto_threshold(self):
        trunk = self.branch()
        threshold = get_review_policy().modes["trunk_final"].auto_multi_agent_min_files
        bridge = bbx_mcp._Bridge()

        def local_cli(target, argv, payload, cancelled, deadline):
            return 0, json.dumps(self._local_bbx(self.runtime, *argv)), ""

        self.enterContext(patch.object(bridge, "_runtime_version", return_value=CLI_CONTRACT_VERSION))
        self.enterContext(patch.object(bbx_mcp, "_capture", side_effect=local_cli))
        for count in (1, threshold):
            for index in range(count):
                (trunk / f"feature-{index}.txt").write_text("feature\n")
            git(trunk, "add", ".")
            commit(trunk, "-m", "Add feature files")
            for requested in (None, False, True):
                with self.subTest(count=count, requested=requested):
                    args = {"repo": str(self.repo), "branch": TRUNK, "focus": "full review"}
                    if requested is not None:
                        args["multi_agent"] = requested
                    self.model.reset_mock()
                    result = bridge._call({"name": "bbx_review", "arguments": args}, Event())
                    self.assertFalse(result["isError"], result)
                    self.model.assert_called_once()
                    turn = self.model.call_args.args[0]
                    self.assertIs(turn.multi_agent, count >= threshold if requested is None else requested)
                    self.assertIs(json.loads(turn.prompt)["multi_agent"], turn.multi_agent)

    def test_wa_s3_mixed_tree_includes_unreviewed_child_in_full_review(self):
        trunk = self.branch()
        change(trunk, "contract.txt")
        left = change(self.branch(LEFT), "left.txt")
        right = change(self.branch(RIGHT), "right.txt")
        self.semantic_review(LEFT, "subbranch")
        self.cli("merge-branch", LEFT, left)
        self.cli("merge-branch", RIGHT, right)
        _, prompt = self.semantic_review(TRUNK, "trunk_final")
        self.assertFalse(prompt["multi_agent"])
        scope = prompt["scope"]
        self.assertEqual(scope["trunk_direct_commit_files"], ["contract.txt"])
        self.assertEqual(scope["unreviewed_children"], [f"refs/heads/{RIGHT}"])
        self.assertCountEqual(scope["changed_files"], ["contract.txt", "left.txt", "right.txt"])
        a, b = scope["merged_children"]
        self.assertTrue(a["review_passed"])
        self.assertFalse(b["review_passed"])
        self.assertEqual((b["verified_sha"], b["changed_files"]), (right, ["right.txt"]))

    def test_wa_s3_reviewed_children_limit_seams_to_trunk_and_open_items(self):
        trunk = self.branch()
        change(trunk, "contract.txt")
        note = "Check the shared contract at integration."
        report = replace(PASS, raw_text=json.dumps({**json.loads(PASS.raw_text), "open_items": [note]}))
        for name, path, result in ((LEFT, "left.txt", report), (RIGHT, "right.txt", PASS)):
            head = change(self.branch(name), path)
            self.semantic_review(name, "subbranch", report=result)
            merged = self.cli("merge-branch", name, head)
            self.assertTrue(merged["merged_child"]["review_passed"])
        change(trunk, "left.txt", "integrated\n")
        _, prompt = self.semantic_review(TRUNK, "trunk_seam")
        scope = prompt["scope"]
        self.assertEqual(scope["reviewed_children_open_items"], [note])
        self.assertEqual(scope["trunk_direct_commit_files"], ["contract.txt", "left.txt"])
        self.assertEqual(scope["changed_files"], scope["trunk_direct_commit_files"])

    def test_wa_s3_aggregate_requires_seam_and_preserves_blocking_trunk_report(self):
        self.branch()
        tip = change(self.branch(LEFT), "feature.txt")
        assumption = "Documentation is handled separately."
        report = replace(PASS, raw_text=json.dumps({**json.loads(PASS.raw_text), "assumptions": [assumption]}))
        self.semantic_review(LEFT, "subbranch", report=report)
        self.cli("merge-branch", LEFT, tip)
        _, seam = self.semantic_review(TRUNK, "trunk_seam")
        self.assertEqual(seam["scope"]["reviewed_children_assumptions"], [assumption])
        self.assertEqual(seam["scope"]["changed_files"], [])
        blocked, _ = self.semantic_review(TRUNK, "trunk_final", "--focus", "full review", report=ISSUES)
        retried, prompt = self.semantic_review(TRUNK, "incremental", report=ISSUES)
        self.assertEqual(prompt["scope"]["prior_review"], blocked["out_path"])
        self.assertEqual((retried["reviewed_sha"], retried["verdict"]), (tip, "ISSUES_FOUND"))

    def test_wa_s4_legacy_status_and_rewritten_snapshot_discard_stale_evidence(self):
        # A branch with its own child can carry all three kinds of evidence at once.
        self.branch()
        parent = self.branch(LEFT)
        first = change(parent, "first.txt")
        self.semantic_review(LEFT, "subbranch")
        second = change(parent, "second.txt")
        self.semantic_review(LEFT, "incremental")
        leaf = f"{LEFT}--leaf"
        registered = self.cli("branch", "--branch", leaf, "--base", LEFT, "--goal", "Add leaf", "--gate", "true")
        tip = change(Path(registered["child_wt"]), "leaf.txt")
        self.cli("merge-branch", leaf, tip)
        with patch.object(_git, "advance", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.cli("merge-branch", LEFT, tip)

        active = self.runtime.occ.active_branch(self.repo, LEFT)
        path = _delivery._instance_path(_git.repository(self.repo)[1], active.target_ref)
        original = path.read_bytes()
        data = json.loads(original)
        self.assertEqual(data["review_evidence"]["2"]["prior_reviewed_sha"], first)
        self.assertEqual(data["review_evidence"]["2"]["review_mode"], "incremental")
        self.assertEqual(data["child_evidence"][f"{tip}:{tip}"]["changed_files"], ["leaf.txt"])
        self.assertEqual(data["gate_evidence"]["verified_sha"], tip)
        self.assertNotIn("gate_verified_sha", data)
        self.assertNotIn("gate_verified_contract_version", data)
        with patch.object(_delivery, "_read_branch_snapshot", legacy_snapshot):
            branches = self.cli("status")["branches"]
        [status] = [row for row in branches if row["branch"] == LEFT]
        self.assertEqual(status["review_status"], "HEAD_ADVANCED")
        self.assertEqual(status["latest_review"]["reviewed_sha"], second)
        self.assertNotIn("review_mode", status["latest_review"])
        self.assertEqual(path.read_bytes(), original)

        rewrite_as_legacy(path)
        restored = self.runtime.occ.active_branch(self.repo, LEFT)
        self.assertIsNone(restored.gate_verified_sha)
        self.assertIsNone(restored.reviews[-1].review_mode)
        self.assertEqual(restored.reviews[-1].base_ref, f"refs/heads/{TRUNK}")
        with self.runtime.occ.open_branch_review(self.repo, LEFT) as facts:
            self.assertEqual(facts.merged_children[0].changed_files, ("leaf.txt",))

        # A writer that only understands the base rows leaves mismatched extensions.
        data["contract_version"] += 1
        data["reviews"][-1]["reviewed_sha"] = tip
        data["merged_children"][0]["parent_before"] = first
        path.write_text(json.dumps(data), encoding="utf-8")
        restored = self.runtime.occ.active_branch(self.repo, LEFT)
        self.assertIsNone(restored.gate_verified_sha)
        self.assertIsNone(restored.gate_verified_contract_version)
        self.assertIsNone(restored.reviews[-1].prior_reviewed_sha)
        self.assertIsNone(restored.reviews[-1].review_mode)
        self.assertEqual(restored.reviews[0].review_mode, "subbranch")
        self.assertEqual(restored.merged_children[0].changed_files, ())
        with self.runtime.occ.open_branch_review(self.repo, LEFT) as facts:
            self.assertTrue(facts.merged_children_chain_valid)
            self.assertCountEqual(facts.merged_children[0].changed_files, ["second.txt", "leaf.txt"])

    def test_wa_s4_review_fence_rejects_foreign_envelopes_and_templates(self):
        root = self.tmp / "sources"
        for name in ("review-policy.json", "contracts/ports/review_contract.py",
                     "boxes/review_engine/modes.py", "boxes/review_engine/envelope.py",
                     "boxes/conductor/rules/GEMINI.md", "boxes/conductor/rules/WORKFLOWS.md",
                     "boxes/conductor/agents/bbx-squad-lead.md", "boxes/conductor/prompts/CODEX.md",
                     "boxes/conductor/prompts/CODE_REVIEW_PROMPT.md",
                     "boxes/conductor/prompts/CODE_REVIEW_SCHEMA.json"):
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(REPO_ROOT / name, root / name)
        self.assertEqual(check_review_ssot.main(["--root", str(root)]), 0)
        locations = ("assembly/bbx_cli.py", "boxes/worktree_occ/_review.py")
        for name in locations:
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                'envelope = {"review_mode": mode, "preflight_checks": checks}\n'
                'template = (prompts / "CODE_REVIEW_PROMPT.md").read_text()\n',
                encoding="utf-8",
            )
        with redirect_stdout(StringIO()) as output:
            self.assertEqual(check_review_ssot.main(["--root", str(root)]), 1)
        for name in locations:
            self.assertIn(f"{name}:1: [review-ssot] review envelope construction", output.getvalue())
            self.assertIn(f"{name}:2: [review-ssot] review template reference", output.getvalue())

    def test_wa_s4_readonly_release_and_historical_rollback(self):
        snapshot = build_release_snapshot(REPO_ROOT, self.tmp / "releases", self.base)
        runtime = snapshot / "bbx-runtime"
        for name in ("review-policy.json", "contracts/ports/review_contract.py", "boxes/review_engine/engine.py"):
            self.assertEqual((runtime / name).read_bytes(), (REPO_ROOT / name).read_bytes())
        for entry in (snapshot, *snapshot.rglob("*")):
            self.assertFalse(entry.stat().st_mode & 0o222, entry)
        validate_release_snapshot(snapshot)
        validate_release_snapshot(snapshot, rollback=True)

        partial = shutil.copytree(snapshot, self.tmp / "partial", ignore=shutil.ignore_patterns("review-policy.json"))
        with self.assertRaisesRegex(ValueError, "review-policy.json"):
            validate_release_snapshot(partial, rollback=True)
        historical = shutil.copytree(partial, self.tmp / "historical",
                                     ignore=shutil.ignore_patterns("review_contract.py", "review_engine"))
        with self.assertRaisesRegex(ValueError, "review_contract.py"):
            validate_release_snapshot(historical, rollback=True)
        with self.assertRaisesRegex(ValueError, "review_contract.py"):
            validate_release_snapshot(historical)


# Freeze the old row constructors independently of the installed runtime and Git history.
_LEGACY_EVIDENCE = (
    "gate_only_refresh", "frozen_objective_reviewed", "plan_sha256", "base_ref",
    "parent_instance_id", "parent_contract_version", "parent_plan_sha256",
)
LegacyReview = make_dataclass("LegacyReview", (
    "round", "contract_version", "reviewed_sha", "main_base_sha", "diff_stat", "out_path", "verdict",
    "intent_aligned", "base_refresh_only", *_LEGACY_EVIDENCE,
), frozen=True)
LegacyChild = make_dataclass("LegacyChild", (
    "child_ref", "instance_id", "verified_sha", "parent_before", "parent_after", "review_passed",
    "parent_contract_version", "parent_plan_sha256", "parent_instance_id",
), frozen=True)


def rewrite_as_legacy(path, *, gate_only_refresh=False):
    record = json.loads(path.read_bytes())
    if gate_only_refresh:
        record["review_evidence"]["1"]["gate_only_refresh"] = True
    del record["child_evidence"], record["gate_evidence"]
    for number, evidence in record["review_evidence"].items():
        record["review_evidence"][number] = {key: evidence[key] for key in _LEGACY_EVIDENCE}
    path.write_text(json.dumps(record), encoding="utf-8")


def legacy_snapshot(state, path):
    record = json.loads(path.read_bytes())
    reviews = []
    for row in record["reviews"]:
        evidence = record["review_evidence"][str(row["round"])]
        reviews.append(LegacyReview(**row, **{key: evidence[key] for key in _LEGACY_EVIDENCE}))
    return BranchInstanceSnapshot(
        record["target_ref"], record["instance_id"], record["contract_version"], BranchContract(**record["contract"]),
        tuple(reviews), record["merged_verified_sha"], tuple(LegacyChild(**row) for row in record["merged_children"]),
        coordinator=record["coordinator"],
    )
