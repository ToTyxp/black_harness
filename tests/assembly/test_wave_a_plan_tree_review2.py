"""Plan tree acceptance scenarios through the CLI, review fence and release builder."""

from contextlib import redirect_stdout
from dataclasses import asdict, replace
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
from boxes.worktree_occ import _git, _merge, _records, _verify
from contracts.cli.cli_contract import CLI_CONTRACT_VERSION
from contracts.policies.review_policy import get_review_policy
from scripts.checks import check_review_ssot
from tests.assembly._assembly_test_base import ISSUES, PASS, REPO_ROOT, RuntimeTestBase
from tests.assembly.fixtures import LEFT, RIGHT, TRUNK, change, commit, git
from tests.contracts import _occ_test_base
from vocab import BbxError


class PlanTreeReviewTests(RuntimeTestBase):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.dict(os.environ, HOME=str(self.home)))
        self.repo = self.tmp / "project"
        self.base = self.init_repo(self.repo, {
            "README.md": "# Project\n",
            "Makefile": "check-fast check:\n\t@test -s README.md\n",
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
            "    print('head' + 'x' * 4000)\n"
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

        # A composite gate cannot certify the child alone.
        merge = ("merge-branch", RIGHT, second)
        with patch.object(_git, "advance", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.cli(*merge)
        original = self.runtime.occ.active_branch(self.repo, RIGHT)
        self.assertIsNone(original.gate_verified_sha)
        self.assertIsNone(original.gate_verified_contract_version)
        new_gate = "grep -qx different right.txt"
        self.branch(RIGHT, new_gate)
        revised = self.runtime.occ.active_branch(self.repo, RIGHT)
        self.assertEqual(revised.contract_version, original.contract_version + 1)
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
            self.assertEqual(set(receipt["merged_child"]), {
                "child_ref", "instance_id", "verified_sha", "parent_before", "parent_after",
                "changed_files", "merge_parents",
            })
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
        self.assertLessEqual(len(result["output_tail"].encode()), 8192)
        self.assertTrue(result["output_tail"].startswith("head"))
        self.assertIn("elided", result["output_tail"])
        self.assertNotIn("right.txt", result["output_tail"])
        self.assertEqual(result["matched_repo_paths"], ["right.txt"])
        self.assertEqual(failed["child_attribution"], {
            "status": "exact", "candidates": [{"child_ref": f"refs/heads/{RIGHT}", "verified_sha": second,
                                               "matched_paths": ["right.txt"], "match_count": 1}],
        })
        self.assertEqual([call.args[2] for call in execute.call_args_list],
                         ["test -s left.txt", "test -s right.txt", new_gate, new_gate, "python3 integration.py"])
        self.model.assert_not_called()
        self.assertEqual(self.runtime.occ.active_branch(self.repo, TRUNK).reviews, ())

        denied = self.cli("merge-main", TRUNK, landing, expected_code=1)
        self.assertEqual(denied["code"], "DELIVERY_REVIEW_REQUIRED")
        repaired = change(trunk, "right.txt")
        reviewed, prompt = self.semantic_review(TRUNK, "trunk_final")
        self.assertTrue(prompt["multi_agent"])
        self.assertEqual(reviewed["reviewed_sha"], repaired)
        self.assertEqual([row["child_ref"] for row in prompt["scope"]["merged_children"]],
                         [f"refs/heads/{LEFT}", f"refs/heads/{RIGHT}"])
        self.assertEqual(self.cli("merge-main", TRUNK, repaired)["main_after"], repaired)
        self.model.assert_called_once()

    def test_diverged_child_rechecks_cached_gate_on_both_parents_before_publication(self):
        trunk = self.branch()
        change(trunk, "compat.py", (
            "from pathlib import Path\n"
            "api, client = Path('api.txt'), Path('client.txt')\n"
            "if api.exists() and client.exists() and api.read_bytes() != client.read_bytes():\n"
            "    raise SystemExit('incompatible client and API')\n"
        ))
        child = self.branch(LEFT, "python3 compat.py")
        tip = change(child, "client.txt", "v1\n")
        merge = ("merge-branch", LEFT, tip)
        with patch.object(_git, "advance", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.cli(*merge)
        cached = self.runtime.occ.active_branch(self.repo, LEFT)
        self.assertEqual((cached.gate_verified_sha, cached.gate_verified_contract_version),
                         (tip, cached.contract_version))

        parent = change(trunk, "api.txt", "v2\n")
        with patch.object(_verify, "verify_at", wraps=_verify.verify_at) as gate:
            denied = self.cli(*merge, expected_code=1)
        self.assertEqual(denied["code"], "CHILD_GATE_FAILED")
        self.assertIn("incompatible client and API", denied["gate_result"]["output_tail"])
        gate.assert_called_once()
        landing = gate.call_args.args[2]
        self.assertEqual(git(trunk, "show", "-s", "--format=%P", landing).stdout.split(), [parent, tip])
        self.assertEqual((_git.head(trunk), _git.head(child)), (parent, tip))
        self.assertFalse((trunk / "client.txt").exists())
        self.assertEqual(self.runtime.occ.active_branch(self.repo, TRUNK).merged_children, ())
        self.assertFalse(list((self.repo / ".git/bbx/merges").glob(".*.pending")))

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
        head = change(self.branch(gate="make check-fast"), "README.md", "# Project  \n")
        for number, (command, full) in enumerate((("make check-fast", False), ("make check", True)), 1):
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

    def test_wa_s3_trunk_goal_and_delta_require_stable_base_and_plan_bytes(self):
        plan = self.tmp / "plan.md"
        plan.write_text("Integrate feature and fix.\n")
        trunk = self.branch(plan=plan)
        first = change(trunk, "feature.txt")
        aligned = replace(ISSUES, raw_text=json.dumps({**json.loads(ISSUES.raw_text), "intent_aligned": True}))
        blocked, prompt = self.semantic_review(TRUNK, "trunk_final", report=aligned)
        objective = prompt["objective"]
        self.assertEqual((objective["branch_goal"], objective["plan"], objective["plan_role"]),
                         (f"Deliver {TRUNK}", str(plan), "primary"))
        fixed = change(trunk, "fix.txt")
        reviewed, delta = self.semantic_review(TRUNK, "incremental")
        self.assertEqual(reviewed["prior_reviewed_sha"], first)
        self.assertEqual(delta["scope"]["prior_review"], blocked["out_path"])
        self.assertEqual(delta["scope"]["diff_range"], f"{first}..{fixed}")
        self.assertEqual(delta["scope"]["changed_files"], ["fix.txt"])

        drift = change(self.repo, "feature.txt", "different upstream change\n")
        widened, prompt = self.semantic_review(TRUNK, "trunk_final")
        self.assertEqual(prompt["scope"]["diff_range"], f"{drift}...{fixed}")
        self.assertCountEqual(prompt["scope"]["changed_files"], ["feature.txt", "fix.txt"])
        self.assertIsNone(widened["prior_reviewed_sha"])
        plan.write_text("Integrate feature, fix and documentation.\n")
        revised, prompt = self.semantic_review(TRUNK, "trunk_final")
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

    def test_child_review_denied_before_gate_and_new_landing_requires_full_review(self):
        trunk = self.branch()
        change(trunk, "contract.txt")
        self.semantic_review(TRUNK, "trunk_final")
        tip = change(self.branch(LEFT), "child.txt")
        self.model.reset_mock()
        with patch.object(_verify, "_execute", wraps=_verify._execute) as gate:
            denied = self.cli("review", "--branch", LEFT, expected_code=2)
            self.assertEqual(denied["code"], "SUBBRANCH_REVIEW_DISALLOWED")
            gate.assert_not_called()
            self.model.assert_not_called()
            self.assertEqual(self.runtime.occ.active_branch(self.repo, LEFT).reviews, ())
            self.cli("merge-branch", LEFT, tip)
            gate.assert_called_once()
        _, prompt = self.semantic_review(TRUNK, "trunk_final")
        self.assertEqual(prompt["scope"]["merged_children"][0]["verified_sha"], tip)
        change(trunk, "fix.txt")
        _, delta = self.semantic_review(TRUNK, "incremental")
        self.assertEqual(delta["scope"]["changed_files"], ["fix.txt"])

    def test_shared_landing_sha_does_not_hide_a_second_child(self):
        self.branch()
        tip = change(self.branch(LEFT), "feature.txt")
        right = self.branch(RIGHT)
        git(right, "merge", "--ff-only", tip)
        self.cli("merge-branch", LEFT, tip)
        before = self.runtime.occ.active_branch(self.repo, TRUNK)
        first, _ = self.semantic_review(TRUNK, "trunk_final")

        self.cli("merge-branch", RIGHT, tip)
        [trunk] = [row for row in self.cli("status")["branches"] if row["branch"] == TRUNK]
        self.assertEqual(trunk["review_status"], "UNREVIEWED")
        denied = self.cli("merge-main", TRUNK, tip, expected_code=1)
        self.assertEqual(denied["code"], "DELIVERY_REVIEW_REQUIRED")
        self.assertEqual(_git.head(self.repo), self.base)
        with self.assertRaises(BbxError) as delivery:
            self.runtime.occ.verified_delivery(self.repo, before, tip)
        self.assertEqual(delivery.exception.code, "DELIVERY_REVIEW_REQUIRED")
        second, prompt = self.semantic_review(TRUNK, "trunk_final")
        self.assertEqual(second["reviewed_sha"], first["reviewed_sha"])
        self.assertEqual((first["merged_child_count"], second["merged_child_count"]), (1, 2))
        self.assertEqual([row["child_ref"] for row in prompt["scope"]["merged_children"]],
                         [f"refs/heads/{LEFT}", f"refs/heads/{RIGHT}"])
        self.assertEqual(self.runtime.occ.verified_delivery(self.repo, before, tip).round, second["round"])
        self.semantic_review(TRUNK, "incremental")
        self.assertEqual(self.cli("merge-main", TRUNK, tip)["main_after"], tip)

    def test_legacy_seam_requires_full_trunk_review(self):
        self.branch()
        tip = change(self.branch(LEFT), "feature.txt")
        self.cli("merge-branch", LEFT, tip)
        self.semantic_review(TRUNK, "trunk_final")

        active = self.runtime.occ.active_branch(self.repo, TRUNK)
        path = _records.instance_path(_git.repository(self.repo)[1], active.target_ref)
        data = json.loads(path.read_bytes())
        data["reviews"][0].update(review_mode="trunk_seam", parent_instance_id=None,
                                            parent_contract_version=None, parent_plan_sha256=None)
        data["merged_children"][0].update(review_passed=True, parent_instance_id=active.instance_id,
                                          parent_contract_version=1, parent_plan_sha256=None)
        data["merged_children"][0]["review_out_path"] = "old.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        denied = self.cli("merge-main", TRUNK, tip, expected_code=1)
        self.assertEqual(denied["code"], "DELIVERY_REVIEW_REQUIRED")
        with self.runtime.occ.open_branch_review(self.repo, TRUNK) as facts:
            self.assertEqual(facts.reviews[-1].review_mode, "trunk_seam")
            self.assertEqual(facts.merged_children, active.merged_children)
            self.assertEqual(facts.prior_covered_landings, (tip,))
            self.assertEqual(facts.incremental_changed_files, ())
        reviewed, prompt = self.semantic_review(TRUNK, "trunk_final")
        self.assertIsNone(reviewed["prior_reviewed_sha"])
        self.assertEqual(prompt["scope"]["merged_children"][0]["child_ref"], f"refs/heads/{LEFT}")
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
                    self.cli("branch", "--branch", TRUNK, "--goal",
                             f"Deliver {count} feature files with multi_agent={requested}", "--gate", "true")
                    args = {"repo": str(self.repo), "branch": TRUNK}
                    if requested is not None:
                        args["multi_agent"] = requested
                    self.model.reset_mock()
                    result = bridge._call({"name": "bbx_review", "arguments": args}, Event())
                    self.assertFalse(result["isError"], result)
                    self.model.assert_called_once()
                    turn = self.model.call_args.args[0]
                    self.assertIs(turn.multi_agent, count >= threshold if requested is None else requested)
                    self.assertIs(json.loads(turn.prompt)["multi_agent"], turn.multi_agent)

    def test_wa_s3_whole_tree_zero_overlap_sync_only_reruns_full_gate(self):
        trunk = self.branch(gate="make check")
        direct = change(trunk, "contract.txt")
        left = change(self.branch(LEFT), "left.txt")
        right = change(self.branch(RIGHT), "right.txt")
        self.cli("merge-branch", LEFT, left)
        landing = self.cli("merge-branch", RIGHT, right)["main_after"]
        reviewed, prompt = self.semantic_review(TRUNK, "trunk_final")
        self.assertTrue(prompt["multi_agent"])
        scope = prompt["scope"]
        self.assertEqual(scope["trunk_direct_commit_files"], ["contract.txt"])
        self.assertCountEqual(scope["changed_files"], ["contract.txt", "left.txt", "right.txt"])
        self.assertEqual(scope["merged_children"], [
            {"child_ref": f"refs/heads/{LEFT}", "verified_sha": left, "parent_before": direct,
             "parent_after": left, "changed_files": ["left.txt"]},
            {"child_ref": f"refs/heads/{RIGHT}", "verified_sha": right, "parent_before": left,
             "parent_after": landing, "changed_files": ["right.txt"]},
        ])
        self.assertTrue(set(scope).isdisjoint({
            "reviewed_children_open_items", "reviewed_children_assumptions", "unreviewed_children",
        }))
        upstream = change(self.repo, "upstream.txt")
        git(trunk, "merge", "--no-edit", "main")
        with patch.object(_verify, "_execute", wraps=_verify._execute) as gate:
            refreshed = self.cli("review", "--branch", TRUNK)
            gate.assert_called_once()
            self.assertEqual(gate.call_args.args[2], "make check")
        self.model.assert_called_once()
        self.assertEqual(refreshed["review_mode"], "gate_only_skip")
        self.assertTrue(refreshed["gate_only_refresh"] and refreshed["skipped_llm"])
        self.assertEqual(refreshed["main_base_sha"], upstream)
        self.assertEqual(refreshed["prior_reviewed_sha"], reviewed["reviewed_sha"])
        self.assertEqual(refreshed["merged_child_count"], 2)
        change(trunk, "left.txt", "integrated\n")
        _, delta = self.semantic_review(TRUNK, "incremental")
        self.assertEqual(delta["scope"]["changed_files"], ["left.txt"])
        self.cli("branch", "--branch", TRUNK, "--goal", "Integrate both children with the updated contract",
                 "--gate", "make check")
        _, full = self.semantic_review(TRUNK, "trunk_final")
        self.assertEqual(full["scope"]["trunk_direct_commit_files"], ["contract.txt", "left.txt"])
        self.assertCountEqual(full["scope"]["changed_files"], ["contract.txt", "left.txt", "right.txt"])

    def test_wa_s3_aggregate_preserves_blocking_trunk_report(self):
        self.branch()
        tip = change(self.branch(LEFT), "feature.txt")
        self.cli("merge-branch", LEFT, tip)
        _, initial = self.semantic_review(TRUNK, "trunk_final")
        self.assertEqual(initial["scope"]["changed_files"], ["feature.txt"])
        self.cli("branch", "--branch", TRUNK, "--goal", "Deliver the merged feature", "--gate", "true")
        blocked, _ = self.semantic_review(TRUNK, "trunk_final", report=ISSUES)
        retried, prompt = self.semantic_review(TRUNK, "trunk_final", report=ISSUES)
        self.assertIsNone(retried["prior_reviewed_sha"])
        self.assertEqual(prompt["scope"]["prior_review"], blocked["out_path"])
        self.assertEqual((retried["reviewed_sha"], retried["verdict"]), (tip, "ISSUES_FOUND"))

    def test_legacy_merge_journal_receipt_and_snapshot_accept_only_known_fields(self):
        self.branch()
        tip = change(self.branch(LEFT), "feature.txt")
        merge = ("merge-branch", LEFT, tip)
        with _occ_test_base.OccTestBase().interrupt_after_advance(), self.assertRaises(KeyboardInterrupt):
            self.cli(*merge)
        [pending] = (self.repo / ".git/bbx/merges").glob(".*.pending")
        journal = json.loads(pending.read_bytes())
        child = journal["merged_child"]
        legacy = dict(child, review_passed=True, review_out_path="old.json",
                      parent_instance_id=journal["parent_instance_id"], parent_contract_version=1,
                      parent_plan_sha256=None)
        self.assertEqual(len(legacy), 12)

        def check_reader(path, record, field, command):
            def write_row(row):
                value = [row] if field == "merged_children" else row
                path.write_text(json.dumps({**record, field: value}), encoding="utf-8")

            for bad in ({"unknown": None}, {"parent_contract_version": True}):
                with self.subTest(path=path, bad=bad):
                    write_row({**legacy, **bad})
                    denied = self.cli(*command, expected_code=1)
                    self.assertEqual(denied["code"], "BAD_BRANCH_SNAPSHOT")
            write_row(legacy)

        check_reader(pending, journal, "merged_child", merge)
        recovered = self.cli(*merge)
        self.assertFalse(pending.exists())
        self.assertEqual(recovered["parent_instance_id"], journal["parent_instance_id"])
        self.assertEqual(recovered["merged_child"], child)
        receipt = Path(recovered["merge_record"])
        saved = json.loads(receipt.read_bytes())
        self.assertEqual(saved["merged_child"], child)
        check_reader(receipt, saved, "merged_child", merge)
        active = self.runtime.occ.active_branch(self.repo, TRUNK)
        path = _records.instance_path(_git.repository(self.repo)[1], active.target_ref)
        data = json.loads(path.read_bytes())
        self.assertNotIn("child_evidence", data)
        check_reader(path, data, "merged_children", ("status",))
        for _ in range(2):
            self.cli("status")
            self.assertEqual(self.cli(*merge)["merged_child"], child)
            restored = self.runtime.occ.active_branch(self.repo, TRUNK)
            self.assertEqual(restored.merged_children, active.merged_children)
            self.assertEqual(set(asdict(restored.merged_children[0])), set(child))

    def test_child_gate_cache_requires_matching_stored_contract_version(self):
        self.branch()
        tip = change(self.branch(LEFT), "child.txt")
        with patch.object(_git, "advance", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.cli("merge-branch", LEFT, tip)
        active = self.runtime.occ.active_branch(self.repo, LEFT)
        path = _records.instance_path(_git.repository(self.repo)[1], active.target_ref)
        data = json.loads(path.read_bytes())
        self.assertEqual(data["gate_evidence"]["verified_sha"], tip)
        self.assertNotIn("gate_verified_sha", data)
        self.assertNotIn("gate_verified_contract_version", data)
        data["contract_version"] += 1
        path.write_text(json.dumps(data), encoding="utf-8")
        restored = self.runtime.occ.active_branch(self.repo, LEFT)
        self.assertIsNone(restored.gate_verified_sha)
        self.assertIsNone(restored.gate_verified_contract_version)

    def test_wa_s4_rewritten_snapshot_discards_stale_evidence(self):
        parent = self.branch()
        first = change(parent, "first.txt")
        self.semantic_review(TRUNK, "trunk_final")
        second = change(parent, "second.txt")
        self.semantic_review(TRUNK, "incremental")
        tip = change(self.branch(LEFT), "leaf.txt")
        self.cli("merge-branch", LEFT, tip)
        active = self.runtime.occ.active_branch(self.repo, TRUNK)
        path = _records.instance_path(_git.repository(self.repo)[1], active.target_ref)
        original = path.read_bytes()
        data = json.loads(original)
        self.assertEqual(data["reviews"][1]["prior_reviewed_sha"], first)
        self.assertEqual(data["reviews"][1]["review_mode"], "incremental")
        self.assertEqual(data["merged_children"][0]["changed_files"], ["leaf.txt"])
        branches = self.cli("status")["branches"]
        [status] = [row for row in branches if row["branch"] == TRUNK]
        self.assertEqual(status["review_status"], "HEAD_ADVANCED")
        self.assertEqual(status["latest_review"]["reviewed_sha"], second)
        self.assertEqual(path.read_bytes(), original)

        # Reconstruct a split snapshot whose base rows advance independently.
        data["review_evidence"] = {}
        for row in data["reviews"]:
            entry = {key: row[key] for key in ("reviewed_sha", "main_base_sha", "contract_version")}
            entry.update({key: row.pop(key) for key in ("prior_reviewed_sha", "review_mode")})
            data["review_evidence"][str(row["round"])] = entry
        child = data["merged_children"][0]
        entry = {key: child[key] for key in ("instance_id", "parent_before")}
        entry.update({key: child.pop(key) for key in ("changed_files", "merge_parents")})
        data["child_evidence"] = {f"{tip}:{tip}": entry}
        data["contract_version"] += 1
        data["reviews"][-1]["reviewed_sha"] = tip
        data["merged_children"][0]["parent_before"] = first
        path.write_text(json.dumps(data), encoding="utf-8")
        restored = self.runtime.occ.active_branch(self.repo, TRUNK)
        self.assertIsNone(restored.reviews[-1].prior_reviewed_sha)
        self.assertIsNone(restored.reviews[-1].review_mode)
        self.assertEqual(restored.reviews[0].review_mode, "trunk_final")
        self.assertEqual(restored.merged_children[0].changed_files, ())
        with self.runtime.occ.open_branch_review(self.repo, TRUNK) as facts:
            self.assertTrue(facts.merged_children_chain_valid)
            self.assertCountEqual(facts.merged_children[0].changed_files, ["second.txt", "leaf.txt"])

    def test_wa_s4_review_fence_rejects_foreign_envelopes_and_templates(self):
        root = self.tmp / "sources"
        for name in ("review-policy.json", "contracts/ports/review_contract.py",
                     "boxes/review_engine/modes.py", "boxes/review_engine/envelope.py",
                     "boxes/conductor/rules/GEMINI.md",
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
