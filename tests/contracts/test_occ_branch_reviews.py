"""Review pinning, freshness, and archival for delivery branch snapshots."""

from collections import namedtuple
from concurrent.futures import ThreadPoolExecutor
from dataclasses import fields, replace
from hashlib import sha256
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

from boxes.worktree_occ import WorktreeOccEngine
from boxes.worktree_occ import _clones, _snapshots, _git, _review
from boxes.worktree_occ._state import write_json
from contracts.ports.worktree_contract import (
    REVIEW_ARCHIVE_DIR, VERIFY_OUTPUT_TAIL_BYTES, BranchContract, BranchReviewSnapshot, MergedChildRecord,
)
from tests.contracts._occ_test_base import OccTestBase, command, commit_paths, complete, parsed_prompt
from vocab import BbxError


def split_reviews(data):
    index = {}
    for row in data["reviews"]:
        entry = {key: row[key] for key in _snapshots._REVIEW_BINDING}
        entry.update({key: row.pop(key) for key in _snapshots._REVIEW_EVIDENCE_FIELDS})
        index[str(row["round"])] = entry
    data["review_evidence"] = index


class OccBranchReviewArchiveExam(OccTestBase):
    def test_child_overlap_skips_merge_tree_but_directory_conflicts_still_probe_git(self):
        row = MergedChildRecord("refs/heads/child", "child", "source", "before", "after")
        with (patch.object(_git, "ancestor", return_value=True),
              patch.object(_git, "line", return_value="before source"),
              patch.object(_review, "_unique_merge_base", return_value="base"),
              patch.object(_git, "diff_paths", side_effect=[("a",), ("a",), ("a",), ("a/b",)]),
              patch.object(_git, "git") as merge):
            self.assertEqual(_review._child_facts(self.repo, row), (row, False))
            merge.assert_not_called()
            merge.return_value.returncode = 1
            self.assertEqual(_review._child_facts(self.repo, row), (row, False))
            merge.assert_called_once_with(self.repo, "-c", "diff.algorithm=histogram", "merge-tree", "--write-tree", "--no-messages",
                                          "before", "source", check=False)

    def test_review_reads_changed_regular_sources_from_base(self):
        sources = self.repo / "boxes"
        sources.mkdir()
        script = sources / "run.sh"
        script.write_bytes(b"echo base\r\n")
        script.chmod(0o755)
        (sources / "link.sh").symlink_to("run.sh")
        commit_paths(self.repo, "Base sources", "boxes")
        engine = WorktreeOccEngine(self.unexpected_worker)
        engine.branch_configure(self.repo, "delivery", BranchContract(goal="Delivery"))
        child = engine.resolve_child_worktree(self.repo, "delivery").child_wt
        (child / "boxes/run.sh").write_text("echo changed\n")
        (child / "boxes/link.sh").unlink()
        (child / "boxes/link.sh").write_text("echo new\n")
        commit_paths(child, "Update scripts", "boxes")
        with engine.open_branch_review(self.repo, "delivery") as facts:
            self.assertEqual(facts.base_sources, {"boxes/run.sh": "echo base\n"})
            with self.assertRaises(TypeError):
                facts.base_sources["boxes/run.sh"] = "changed"

    def test_git_facts_incremental_archive_and_rollback(self):
        engine = WorktreeOccEngine(self.unexpected_worker)
        plan = self.root / "plan.md"
        plan.write_bytes(b"Review delivery")
        contract = BranchContract(plan=str(plan), agy_session_dir=str(self.root))
        snapshot = engine.branch_configure(self.repo, "delivery", contract)
        child = engine.resolve_child_worktree(self.repo, "delivery").child_wt
        (child / "doc.md").write_text("line  \n", encoding="utf-8")
        commit_paths(child, "Write documentation", "doc.md")
        report = {"verdict": "ISSUES_FOUND", "intent_aligned": True}
        with engine.open_branch_review(self.repo, "delivery") as facts:
            self.assertEqual(facts.plan_sha256, sha256(plan.read_bytes()).hexdigest())
            self.assertFalse(facts.diff_check.conflict_markers)
            self.assertIn("doc.md:1:", facts.diff_check.whitespace_warnings[0])
            first = engine.commit_branch_review(self.repo, facts, report, review_mode="trunk_final",
                                                frozen_objective_reviewed=True, plan_sha256=facts.plan_sha256)
        command(child, "mv", "base.txt", "new\nname.txt")
        (child / "conflict").write_text("<<<<<<< HEAD\n", encoding="utf-8")
        commit_paths(child, "Rename and add marker", "conflict")
        with engine.open_branch_review(self.repo, "delivery") as facts:
            self.assertEqual(facts.reviews, (first,))
            self.assertEqual(facts.prior_reviewed_sha, first.reviewed_sha)
            self.assertTrue(facts.incremental_ancestor_valid)
            self.assertEqual((facts.prior_merge_base_sha, facts.merge_base_sha), (self.base, self.base))
            self.assertEqual(facts.incremental_changed_files, ("base.txt", "conflict", "new\nname.txt"))
            self.assertEqual(facts.changed_files, ("base.txt", "conflict", "doc.md", "new\nname.txt"))
            self.assertIn("conflict:1:", facts.diff_check.conflict_markers[0])
            self.assertEqual(len(facts.diff_check.whitespace_warnings), 1)
            second = engine.commit_branch_review(self.repo, facts, report, prior_reviewed_sha=first.reviewed_sha,
                                                 review_mode="incremental", frozen_objective_reviewed=True,
                                                 plan_sha256=facts.plan_sha256)
            with self.assertRaises(BbxError) as stale:
                engine.commit_branch_review(self.repo, facts, report, review_mode="incremental",
                                            plan_sha256=facts.plan_sha256)
            self.assertEqual(stale.exception.code, "BRANCH_REVIEW_CAS_FAILED")
        self.assertEqual(Path(second.out_path).stat().st_mode & 0o777, 0o400)
        self.assertEqual(engine.status(self.repo)["branches"][0]["review_status"], "FRESH")
        plan.write_bytes(b"Changed plan")
        self.assertEqual(engine.status(self.repo)["branches"][0]["review_status"], "UNREVIEWED")
        plan.write_bytes(b"Review delivery")
        self.assertEqual(engine.active_branch(self.repo, "delivery").reviews[-1], second)
        path = _snapshots._instance_path(self.repo_state, snapshot.target_ref)
        data = json.loads(path.read_bytes())
        self.assertNotIn("review_evidence", data)
        self.assertEqual(data["reviews"][-1]["review_mode"], "incremental")
        split_reviews(data)
        self.assertNotIn("review_mode", data["reviews"][-1])
        self.assertNotIn("prior_reviewed_sha", data["reviews"][-1])
        ext = data["review_evidence"]["2"]
        self.assertEqual((ext["review_mode"], ext["prior_reviewed_sha"]), ("incremental", first.reviewed_sha))
        retired = dict(parent_instance_id=None, parent_contract_version=1, parent_plan_sha256="old")
        self.assertTrue(retired.keys().isdisjoint(ext))
        data["reviews"][0].update(retired)
        ext.update(retired)
        write_json(path, data)
        self.assertEqual(engine.active_branch(self.repo, "delivery").reviews, (first, second))
        for bad in ({"parent_contract_version": True}, {"parent_instance_id": 1}, {"extra": False}):
            write_json(path, {**data, "review_evidence": {"1": data["review_evidence"]["1"], "2": {**ext, **bad}}})
            with self.assertRaises(BbxError) as invalid:
                engine.active_branch(self.repo, "delivery")
            self.assertEqual(invalid.exception.code, "BAD_BRANCH_SNAPSHOT")
        ext["reviewed_sha"] = first.reviewed_sha
        write_json(path, data)
        stale = engine.active_branch(self.repo, "delivery").reviews[-1]
        self.assertIsNone(stale.review_mode)
        self.assertIsNone(stale.prior_reviewed_sha)
        engine.branch_configure(self.repo, "delivery", replace(contract, gate="test -f doc.md"))
        with engine.open_branch_review(self.repo, "delivery") as facts:
            self.assertIsNone(facts.prior_reviewed_sha)
            self.assertFalse(facts.incremental_ancestor_valid)
            self.assertEqual(facts.incremental_changed_files, ())

    def test_diff_check_distinguishes_plus_paths_from_added_source(self):
        engine = WorktreeOccEngine(self.unexpected_worker)
        engine.branch_configure(self.repo, "delivery", BranchContract(goal="Review"))
        child = engine.resolve_child_worktree(self.repo, "delivery").child_wt
        # Neither a conflict marker nor a blank-at-EOF diagnostic echoes source.
        (child / "+first.py").write_text("<<<<<<< HEAD\n\n", encoding="utf-8")
        for name in ("normal.py", "+normal.py", "src/+normal.py"):
            (child / name).write_text("fake.py:42: trailing whitespace.  \n", encoding="utf-8")
        with (child / "+normal.py").open("a", encoding="utf-8") as source:
            source.write(" \tfake.py:99: leftover conflict marker\n")
        commit_paths(child, "Add whitespace and diagnostic-like source", ".")
        with engine.open_branch_review(self.repo, "delivery") as review:
            check = review.diff_check
            self.assertEqual(check.conflict_markers, ("+first.py:1: leftover conflict marker",))
            self.assertCountEqual(
                [line.split(": ", 1)[0] for line in check.whitespace_warnings],
                ["+first.py:2", "+normal.py:1", "+normal.py:2", "normal.py:1", "src/+normal.py:1"],
            )

    def test_diff_check_git_failure_is_not_a_whitespace_warning(self):
        with self.assertRaises(BbxError) as failure:
            _review._diff_check(self.repo, f"{self.base}...missing")
        self.assertEqual(failure.exception.code, "GIT_FAILED")

    def test_gate_paths_are_extracted_from_full_output_before_truncation(self):
        engine = WorktreeOccEngine(self.unexpected_worker)
        gate = (
            'printf "start%4000s\\n" x && '
            'printf \'File "%s/src/protected.txt", line 3\\n\' "$PWD" && '
            'printf "base.txt:2: warning ./base.txt missing.py ../outside /etc/hosts\\n" && '
            'printf "%10000s" x && exit 2'
        )
        result = engine.verify_checkout(self.repo, gate)
        self.assertFalse(result.ok)
        self.assertNotIn("protected.txt", result.output_tail)
        self.assertTrue(result.output_tail.startswith("start"))
        self.assertTrue(result.output_tail.endswith("x"))
        self.assertIn("elided", result.output_tail)
        self.assertLessEqual(len(result.output_tail.encode()), VERIFY_OUTPUT_TAIL_BYTES)
        self.assertEqual(result.matched_repo_paths, ("base.txt", "src/protected.txt"))

    def test_branch_work_inherits_only_latest_blocking_review_of_frozen_contract(self):
        prompts = []

        def worker(request):
            payload = parsed_prompt(request)
            self.assertEqual(payload["instance_id"], instance.instance_id)
            self.assertTrue(payload.keys().isdisjoint({
                "gate", "contract_version", "acceptance", "disambiguation", "intent",
            }), payload)
            prompts.append(payload)
            self.assertIn("resolve all P0/P1 blocking issues", request.instructions)
            return complete(request)

        engine = WorktreeOccEngine(worker)
        plan = self.root / "plan.md"
        plan.write_text("# Delivery\n", encoding="utf-8")
        contract = BranchContract(plan=str(plan), protect=("base.txt",), gate="test -f base.txt",
                                  agy_session_dir=str(self.root))
        instance = engine.branch_configure(self.repo, "delivery", contract)
        [status] = engine.status(self.repo)["branches"]
        self.assertEqual(status["branch"], "feat/delivery")
        self.assertEqual(status["plan"], str(plan))
        self.assertEqual(status["goal"], "")
        self.assertNotIn("agy_session_dir", status)

        def review(verdict):
            with engine.open_branch_review(self.repo, "delivery") as case:
                self.assertEqual(case.contract.gate, contract.gate)
                return engine.commit_branch_review(self.repo, case, {"verdict": verdict, "intent_aligned": True},
                                                   plan_sha256=case.plan_sha256)

        def deliver(sid):
            receipt = engine.submit(
                self.repo, branch="delivery", request_id=sid, run_id=sid, default_verify_cmd="test -f base.txt",
                slices=[{"slice_id": sid, "scope": {"allowed": ["src/**"], "protected": ["src/protected.txt"]}}],
            )
            [ticket] = receipt.tickets
            key = ticket.lease_id
            engine.run_job(self.repo, lease_id=key, generation=ticket.generation)
            result = engine.wait_any(self.repo, branch="delivery", lease_ids=[key], timeout_sec=0)
            self.assertEqual(result["state"], "ABSORBED", result)
            return prompts[-1]

        issues = review("ISSUES_FOUND")
        repair = deliver("repair")
        self.assertEqual(repair["prior_review"], issues.out_path)
        self.assertEqual(repair["plan"], str(plan))
        self.assertEqual(repair["plan_role"], "primary")
        self.assertNotIn("branch_goal", repair)
        self.assertEqual(repair["agy_session_dir"], str(self.root))
        frozen_spec = engine.status(self.repo, "repair")["run"]["slices"]["repair"]["spec"]
        self.assertEqual(frozen_spec["instance_id"], instance.instance_id)
        self.assertEqual(frozen_spec["contract_version"], instance.contract_version)
        self.assertEqual(frozen_spec["intent"], "")
        self.assertTrue(frozen_spec.keys().isdisjoint({"gate", "acceptance", "disambiguation"}))
        self.assertEqual(repair["scope"]["protected"], ["src/protected.txt", "base.txt"])
        self.assertNotIn("goal", repair)
        review("PASS")
        self.assertNotIn("prior_review", deliver("feature"))
        review("ISSUES_FOUND")
        plan.write_text("Updated plan")
        self.assertNotIn("prior_review", deliver("replanned"))
        plan.write_text("# Delivery\n")
        engine.branch_configure(self.repo, "delivery", replace(contract, gate="test -d src"))
        self.assertNotIn("prior_review", deliver("new-contract"))
        self.assertEqual(plan.read_text(encoding="utf-8"), "# Delivery\n")

    def test_worker_keeps_frozen_branch_goal_and_plan_role_with_slice_intent(self):
        plan = self.root / "plan.md"
        plan.write_text("Deliver all branches", encoding="utf-8")
        prompts = []

        def worker(request):
            self.assertIn("branch_goal", request.instructions)
            self.assertIn("background_only", request.instructions)
            prompts.append(parsed_prompt(request))
            return self.edit_worker(request)

        engine = WorktreeOccEngine(worker)
        engine.branch_configure(self.repo, "plan", BranchContract(goal="Parent"))
        for branch, base, source, intent, role in (
            ("plan--goal", "feat/plan", None, "", None),
            ("plan--both", "feat/plan", str(plan), "", "background_only"),
            ("plan--slice", "feat/plan", str(plan), "Write one file", "background_only"),
            ("plan", "main", str(plan), "Write another file", "primary"),
        ):
            with self.subTest(branch=branch):
                contract = BranchContract(goal=f"Deliver {branch}", plan=source, base_ref=base)
                engine.branch_configure(self.repo, branch, contract)
                receipt = engine.submit(
                    self.repo, branch=branch, request_id=branch, default_verify_cmd="test -f base.txt",
                    slices=[{"slice_id": "one", "intent": intent, "goal": "override", "plan": "override",
                             "scope": {"allowed": ["src/one.txt"]}}],
                )
                [ticket] = receipt.tickets
                frozen = engine.status(self.repo, receipt.run_id)["run"]["slices"]["one"]["spec"]
                self.assertEqual((frozen["goal"], frozen.get("plan")), (contract.goal, source))
                engine.run_job(self.repo, lease_id=ticket.lease_id, generation=ticket.generation)
                result = engine.wait_any(self.repo, branch=branch, lease_ids=[ticket.lease_id], timeout_sec=0)
                self.assertEqual(result["state"], "ABSORBED", result)
                payload = prompts[-1]
                self.assertEqual(payload["branch_goal"], contract.goal)
                self.assertNotIn("goal", payload)
                self.assertEqual((payload.get("plan"), payload.get("plan_role")), (source, role))
                self.assertEqual(payload.get("intent", ""), intent)

    def test_review_requires_clean_checkout_and_reports_freshness(self):
        engine = WorktreeOccEngine(self.unexpected_worker)
        engine.branch_configure(self.repo, "delivery", BranchContract(goal="Review", agy_session_dir=str(self.root)))
        child = engine.resolve_child_worktree(self.repo, "delivery").child_wt
        report = {"verdict": "PASS", "intent_aligned": True}

        def status():
            return engine.status(self.repo)["branches"][0]["review_status"]

        self.assertEqual(status(), "UNREVIEWED")
        (child / "untracked").touch()
        with self.assertRaises(BbxError) as dirty, engine.open_branch_review(self.repo, "delivery"):
            self.fail("Opened a review on a dirty checkout")
        self.assertEqual(dirty.exception.code, "DIRTY_CHILD_WORKTREE")
        (child / "untracked").unlink()
        with engine.open_branch_review(self.repo, "delivery") as review:
            with self.assertRaises(BbxError):
                engine.commit_branch_review(self.repo, review, {"verdict": "PASS", "intent_aligned": "true"})
            self.assertEqual(status(), "UNREVIEWED")
            engine.commit_branch_review(self.repo, review, report, review_mode="trunk_final",
                                        frozen_objective_reviewed=True)
        self.assertEqual(status(), "FRESH")
        command(child, "commit", "--allow-empty", "-m", "Move child")
        self.assertEqual(status(), "HEAD_ADVANCED")

    def test_retired_or_modeless_trunk_pass_and_derived_delta_cannot_authorize_merge(self):
        engine = WorktreeOccEngine(self.unexpected_worker)
        contract = BranchContract(goal="Review", gate="test -f base.txt", agy_session_dir=str(self.root))
        engine.branch_configure(self.repo, "delivery", contract)
        child = engine.resolve_child_worktree(self.repo, "delivery").child_wt
        report = {"verdict": "PASS", "intent_aligned": True}
        for mode, name in ((None, "feature.txt"), ("trunk_seam", "old.txt"), ("incremental", "extra.txt")):
            with self.subTest(mode=mode):
                (child / name).write_text("change\n", encoding="utf-8")
                commit_paths(child, "Add " + name, name)
                with engine.open_branch_review(self.repo, "delivery") as review:
                    engine.commit_branch_review(
                        self.repo, review, report, review_mode=mode, frozen_objective_reviewed=True,
                        prior_reviewed_sha=review.prior_reviewed_sha,
                    )
                self.assertEqual(engine.status(self.repo)["branches"][0]["review_status"], "UNREVIEWED")
                with self.assertRaises(BbxError) as denied:
                    engine.merge_main(self.repo, "delivery", review.head_sha)
                self.assertEqual(denied.exception.code, "DELIVERY_REVIEW_REQUIRED")
                self.assertEqual(_git.head(self.repo), self.base)

    def test_trunk_merge_rejects_delta_across_child_additions_or_modeless_refresh(self):
        engine = WorktreeOccEngine(self.unexpected_worker)
        contract = BranchContract(goal="Review", gate="test -f base.txt", agy_session_dir=str(self.root))
        snapshot = engine.branch_configure(self.repo, "delivery", contract)
        trunk = engine.resolve_child_worktree(self.repo, "delivery").child_wt
        (trunk / "feature.txt").write_text("feature\n", encoding="utf-8")
        commit_paths(trunk, "Add feature", "feature.txt")
        with engine.open_branch_review(self.repo, "delivery") as review:
            record = engine.commit_branch_review(
                self.repo, review, {"verdict": "PASS", "intent_aligned": True},
                review_mode="trunk_final", frozen_objective_reviewed=True,
            )
        tip = record.reviewed_sha
        first = MergedChildRecord("refs/heads/feat/left", "left", tip, self.base, tip)
        second = MergedChildRecord("refs/heads/feat/right", "right", tip, tip, tip)
        for count, children, mode in ((0, (first,), "incremental"),
                                      (1, (first, second), "incremental"),
                                      (1, (first,), None)):
            with self.subTest(count=count, mode=mode):
                root = replace(record, reviewed_sha=tip if count else self.base, merged_child_count=count)
                middle = replace(record, round=2, review_mode=mode, gate_only_refresh=mode is None,
                                 prior_reviewed_sha=root.reviewed_sha, merged_child_count=len(children))
                delta = replace(middle, round=3, review_mode="incremental", gate_only_refresh=False,
                                prior_reviewed_sha=tip)
                _snapshots.save_branch_snapshot(self.repo_state, replace(
                    snapshot, reviews=(root, middle, delta), merged_children=children,
                ))
                self.assertEqual(engine.status(self.repo)["branches"][0]["review_status"], "UNREVIEWED")
                with self.assertRaises(BbxError) as denied:
                    engine.merge_main(self.repo, "delivery", tip)
                self.assertEqual(denied.exception.code, "DELIVERY_REVIEW_REQUIRED")
                self.assertEqual(_git.head(self.repo), self.base)

    def test_reviews_pin_both_oids_and_append_with_cas(self):
        engine = WorktreeOccEngine(self.unexpected_worker)
        contract = BranchContract(goal="Review", agy_session_dir=str(self.root))
        instance = engine.branch_configure(self.repo, "delivery", contract)
        child = engine.resolve_child_worktree(self.repo, "delivery").child_wt
        report = {"verdict": "PASS", "intent_aligned": True}

        def status():
            return engine.status(self.repo)["branches"][0]["review_status"]

        (child / "base.txt").write_text("child\n", encoding="utf-8")
        command(child, "commit", "-am", "Change child")
        with engine.open_branch_review(self.repo, "delivery") as review:
            first = engine.commit_branch_review(self.repo, review, report, out=self.root / "export.json")
            self.assertEqual(json.loads((self.root / "export.json").read_bytes()), report)
        command(child, "commit", "--allow-empty", "-m", "Move child")
        with engine.open_branch_review(self.repo, "delivery") as review:
            self.assertEqual(review.prior_review, first.out_path)
            second = engine.commit_branch_review(self.repo, review, report, review_mode="trunk_final",
                                                 frozen_objective_reviewed=True)

        (self.repo / "src/protected.txt").write_text("main\n", encoding="utf-8")
        command(self.repo, "commit", "-am", "Advance main")
        self.assertEqual(status(), "MAIN_DRIFTED")
        head, main = _git.head(child), _git.head(self.repo)
        expected = command(child, "diff", "--shortstat", f"{main}...{head}").stdout.strip()
        self.assertNotEqual(expected, command(child, "diff", "--shortstat", main, head).stdout.strip())
        sandbox_at = _review.cow_sandbox_at

        def advance_after_pin(repo, pinned_head, pinned_main, *, base_ref):
            command(child, "commit", "--allow-empty", "-m", "Move child again")
            command(self.repo, "commit", "--allow-empty", "-m", "Move main again")
            return sandbox_at(repo, pinned_head, pinned_main, base_ref=base_ref)

        with (patch.object(_review, "cow_sandbox_at", side_effect=advance_after_pin),
              engine.open_branch_review(self.repo, "delivery") as review):
            self.assertEqual((review.head_sha, review.main_base_sha), (head, main))
            self.assertEqual((_git.head(review.sandbox_cwd), _git.ref_oid(review.sandbox_cwd, _git.MAIN_REF)),
                             (head, main))
            self.assertEqual(review.diff_stat, expected)
            self.assertTrue(review.base_refresh_only)
            self.assertTrue(review.zero_overlap_sync_proven)
            self.assertEqual(review.reviews[-1].round, second.round)
            self.assertEqual(review.prior_review, second.out_path)
            gate = (
                f'test "$(git rev-parse HEAD)" = {head} '
                f'&& test "$(git rev-parse refs/heads/main)" = {main} '
                f'&& git cat-file -e {self.base}^{{commit}} '
                '&& test "$HOME" = "$TMPDIR" && test "$HOME" != "$PWD" '
                '&& test "$PORT" = 0 && test "$PYTHONDONTWRITEBYTECODE" = 1 '
                '&& touch "$TMPDIR/gate-probe" && printf "%s\\n" "$TMPDIR"'
            )
            checked = engine.verify_checkout(review.sandbox_cwd, gate)
            self.assertTrue(checked.ok, checked)
            self.assertFalse(Path(checked.output_tail.strip()).exists())
            with self.assertRaises(BbxError) as moved:
                engine.commit_branch_review(self.repo, review, report)
            self.assertEqual(moved.exception.code, "BRANCH_REVIEW_CAS_FAILED")
            self.assertEqual(status(), "HEAD_ADVANCED")
        with engine.open_branch_review(self.repo, "delivery") as review:
            with ThreadPoolExecutor(2) as workers:
                attempts = [workers.submit(engine.commit_branch_review, self.repo, review, report,
                                           review_mode="trunk_final", frozen_objective_reviewed=True)
                            for _ in range(2)]
            [published] = [job.result() for job in attempts if job.exception() is None]
            [rejected] = [job.exception() for job in attempts if job.exception() is not None]
            self.assertEqual(published.round, 3)
            self.assertEqual(rejected.code, "BRANCH_REVIEW_CAS_FAILED")
            archive_dir = self.root / "scratch" / "bbx-reviews" / instance.instance_id
            self.assertEqual(sorted(path.name for path in archive_dir.iterdir()), ["r1.json", "r2.json", "r3.json"])
        with engine.open_branch_review(self.repo, "delivery") as review:
            with self.assertRaises(BbxError):
                engine.commit_branch_review(self.repo, review, {**report, "verdict": "ISSUES_FOUND"},
                                            out=Path(first.out_path))
            self.assertEqual(json.loads(Path(first.out_path).read_bytes()), report)
            self.assertEqual(status(), "MAIN_DRIFTED")
            rotated = engine.branch_configure(self.repo, "delivery", contract, reset=True)
            self.assertNotEqual(rotated.instance_id, instance.instance_id)
            self.assertEqual(rotated.reviews, ())
            with self.assertRaises(BbxError) as stale:
                engine.commit_branch_review(self.repo, review, report)
            self.assertEqual(stale.exception.code, "BRANCH_REVIEW_CAS_FAILED")
        self.assertFalse(review.sandbox_cwd.exists())
        self.assertEqual(status(), "UNREVIEWED")

    def test_verify_checkout_discards_artifacts_and_rejects_changes_to_pinned_state(self):
        engine = WorktreeOccEngine(self.unexpected_worker)
        engine.branch_configure(self.repo, "delivery", BranchContract(goal="Review"))
        child = engine.resolve_child_worktree(self.repo, "delivery").child_wt
        (child / "base.txt").write_text("child\n", encoding="utf-8")
        command(child, "commit", "-am", "Change child")
        with engine.open_branch_review(self.repo, "delivery") as review:
            checkout = review.sandbox_cwd
            checked = engine.verify_checkout(checkout, 'touch build-output && printf "%s\\n" "$PWD"')
            self.assertTrue(checked.ok, checked)
            gate_checkout = Path(checked.output_tail.strip())
            self.assertNotEqual(gate_checkout, checkout)
            self.assertFalse(gate_checkout.exists())
            for gate, detail in (
                ("git checkout --detach HEAD^", "pinned HEAD"),
                ("git update-ref refs/heads/main HEAD", "pinned refs/heads/main"),
                ('printf "%10000s" x && echo modified > base.txt', "tracked checkout or index"),
                ("git rm --cached base.txt", "tracked checkout or index"),
                ("git update-index --assume-unchanged base.txt && echo modified > base.txt",
                 "tracked checkout or index"),
            ):
                with self.subTest(gate=gate):
                    checked = engine.verify_checkout(checkout, gate)
                    self.assertEqual((checked.ok, checked.exit_code, checked.reason),
                                     (False, 1, "VERIFY_CHECKOUT_CHANGED"))
                    self.assertIn(detail, checked.output_tail)
                    self.assertLessEqual(len(checked.output_tail.encode()), VERIFY_OUTPUT_TAIL_BYTES)
                    self.assertEqual((_git.head(checkout), _git.ref_oid(checkout, _git.MAIN_REF)),
                                     (review.head_sha, review.main_base_sha))
                    self.assertEqual(command(checkout, "status", "--porcelain").stdout, "")

    def test_rebuilt_public_review_commits_once_and_rejects_invalid_start_times(self):
        engine = WorktreeOccEngine(self.unexpected_worker)
        contract = BranchContract(goal="Review", agy_session_dir=str(self.root))
        instance = engine.branch_configure(self.repo, "delivery", contract)
        archive_dir = self.root / "scratch" / REVIEW_ARCHIVE_DIR / instance.instance_id
        report = {"verdict": "PASS", "intent_aligned": True}
        out = self.root / "export.json"
        with engine.open_branch_review(self.repo, "delivery") as review:
            rebuilt = BranchReviewSnapshot(**{
                item.name: getattr(review, item.name) for item in fields(BranchReviewSnapshot)
            })
            self.assertIs(type(review), BranchReviewSnapshot)
            self.assertTrue(review.started_at.strip())
            self.assertEqual(rebuilt, review)
            for started_at in ("", "  ", None):
                invalid = replace(rebuilt, started_at=started_at)
                for existing in (False, True):
                    with self.subTest(started_at=started_at, existing=existing):
                        if existing:
                            out.write_bytes(b"original")
                        with self.assertRaises(BbxError) as denied:
                            engine.commit_branch_review(self.repo, invalid, report, out=out)
                        self.assertEqual(denied.exception.code, "INVALID_REVIEW_HANDLE")
                        if existing:
                            self.assertEqual(out.read_bytes(), b"original")
                            out.unlink()
                        else:
                            self.assertFalse(out.exists())
                        self.assertFalse(archive_dir.exists())
                        self.assertEqual(engine.active_branch(self.repo, "delivery").reviews, ())
            record = engine.commit_branch_review(self.repo, rebuilt, report, out=out)
            self.assertEqual(record.round, 1)
            self.assertEqual(json.loads(out.read_bytes()), report)
            self.assertEqual(json.loads((archive_dir / "r1.json").read_bytes()), report)
            with self.assertRaises(BbxError) as stale:
                engine.commit_branch_review(self.repo, rebuilt, dict(report, verdict="ISSUES_FOUND"), out=out)
            self.assertEqual(stale.exception.code, "BRANCH_REVIEW_CAS_FAILED")
            self.assertEqual(json.loads(out.read_bytes()), report)
            self.assertFalse((archive_dir / "r2.json").exists())
            self.assertEqual(engine.active_branch(self.repo, "delivery").reviews, (record,))

    def test_review_archive_retries_failed_publication_without_overwriting_reports(self):
        engine = WorktreeOccEngine(self.unexpected_worker)
        instance = engine.branch_configure(self.repo, "delivery", BranchContract(goal="Review"))
        report = {"verdict": "PASS", "intent_aligned": True}
        with (engine.open_branch_review(self.repo, "delivery") as review,
              patch.dict(os.environ, BBX_CACHE_DIR=str(self.root))):
            archive = self.root / "bbx-reviews" / instance.instance_id / "r1.json"
            with (patch.object(_review, "save_branch_snapshot", side_effect=OSError("snapshot write failed")),
                  self.assertRaisesRegex(OSError, "snapshot write failed")):
                engine.commit_branch_review(self.repo, review, report)
            self.assertEqual(list(archive.parent.iterdir()), [])
            self.assertEqual(engine.status(self.repo)["branches"][0]["review_status"], "UNREVIEWED")

            orphan = archive.with_name(".r1.json.pending")
            write_json(archive, {"existing": True})
            with self.assertRaises(FileExistsError):
                engine.commit_branch_review(self.repo, review, report)
            self.assertEqual(json.loads(archive.read_bytes()), {"existing": True})
            os.link(archive, orphan)
            recorded = engine.commit_branch_review(self.repo, review, report)
            self.assertEqual((recorded.round, recorded.out_path), (1, str(archive)))
            self.assertEqual(json.loads(archive.read_bytes()), report)
            self.assertEqual(list(archive.parent.iterdir()), [archive])


class OccBranchReviewRefreshExam(OccTestBase):
    def _reviewed_branch(self, *, aligned=True):
        engine = WorktreeOccEngine(self.unexpected_worker)
        engine.branch_configure(self.repo, "delivery", BranchContract(goal="Review", agy_session_dir=str(self.root)))
        child = engine.resolve_child_worktree(self.repo, "delivery").child_wt
        (child / "base.txt").write_text("child\n", encoding="utf-8")
        command(child, "commit", "-am", "Change child")
        with engine.open_branch_review(self.repo, "delivery") as review:
            self.assertFalse(review.zero_overlap_sync_proven)
            record = engine.commit_branch_review(
                self.repo, review, {"verdict": "PASS", "intent_aligned": aligned}, frozen_objective_reviewed=True,
                review_mode="trunk_final",
            )
        return engine, child, record

    def test_clean_sync_merge_can_archive_a_gate_only_refresh(self):
        engine, child, first = self._reviewed_branch()
        self.assertFalse(first.gate_only_refresh)
        (self.repo / "src/protected.txt").write_text("main\n", encoding="utf-8")
        command(self.repo, "commit", "-am", "Advance main")
        command(child, "merge", "--no-edit", "main")
        report = {"verdict": "PASS", "intent_aligned": True}
        with engine.open_branch_review(self.repo, "delivery") as review:
            self.assertTrue(review.zero_overlap_sync_proven)
            self.assertEqual(review.reviews[-1].round, first.round)
            self.assertFalse(review.base_refresh_only)
            with self.assertRaises(BbxError) as missing_mode:
                engine.commit_branch_review(self.repo, review, report, gate_only_refresh=True)
            self.assertEqual(missing_mode.exception.code, "INVALID_REVIEW_REPORT")
            record = engine.commit_branch_review(
                self.repo, review, report, gate_only_refresh=True, review_mode="gate_only_skip",
                prior_reviewed_sha=first.reviewed_sha,
            )
            self.assertEqual((record.reviewed_sha, record.main_base_sha), (_git.head(child), _git.head(self.repo)))
            self.assertTrue(record.gate_only_refresh)
            self.assertTrue(record.frozen_objective_reviewed)
            with self.assertRaises(BbxError) as stale:
                engine.commit_branch_review(self.repo, review, report, gate_only_refresh=True, review_mode="gate_only_skip")
            self.assertEqual(stale.exception.code, "BRANCH_REVIEW_CAS_FAILED")
        [branch] = engine.status(self.repo)["branches"]
        self.assertEqual(branch["review_status"], "FRESH")
        self.assertIs(branch["latest_review"]["gate_only_refresh"], True)

        state = self.repo_state
        snapshot_path = _snapshots._instance_path(state, review.target_ref)
        snapshot_data = json.loads(snapshot_path.read_bytes())
        split_reviews(snapshot_data)
        LegacyReview = namedtuple("LegacyReview", (
            "round", "contract_version", "reviewed_sha", "main_base_sha", "diff_stat",
            "out_path", "verdict", "intent_aligned", "base_refresh_only",
        ))
        ordinary, refresh = (LegacyReview(**row) for row in snapshot_data["reviews"])
        self.assertEqual((ordinary.round, ordinary.out_path), (first.round, first.out_path))
        self.assertEqual((refresh.round, refresh.reviewed_sha, refresh.main_base_sha),
                         (record.round, _git.head(child), _git.head(self.repo)))
        evidence = snapshot_data["review_evidence"]
        self.assertFalse(evidence[str(ordinary.round)]["gate_only_refresh"])
        self.assertTrue(evidence[str(refresh.round)]["gate_only_refresh"])

        del evidence[str(refresh.round)]
        write_json(snapshot_path, snapshot_data)
        command(self.repo, "commit", "--allow-empty", "-m", "Advance main without latest review evidence")
        with engine.open_branch_review(self.repo, "delivery") as review:
            self.assertTrue(review.zero_overlap_sync_proven)
            self.assertFalse(review.reviews[-1].frozen_objective_reviewed)

    def test_git_sync_proof_is_independent_of_frozen_objective_evidence(self):
        engine, _, _ = self._reviewed_branch()
        state = self.repo_state
        snapshot_path = _snapshots._instance_path(state, "refs/heads/feat/delivery")
        snapshot_data = json.loads(snapshot_path.read_bytes())
        split_reviews(snapshot_data)
        del snapshot_data["review_evidence"]
        write_json(snapshot_path, snapshot_data)
        self.assertEqual(engine.status(self.repo)["branches"][0]["review_status"], "UNREVIEWED")
        command(self.repo, "commit", "--allow-empty", "-m", "Advance main")
        with engine.open_branch_review(self.repo, "delivery") as review:
            self.assertTrue(review.base_refresh_only)
            self.assertTrue(review.zero_overlap_sync_proven)
            self.assertFalse(review.reviews[-1].frozen_objective_reviewed)

    def test_review_timings_stay_in_intervals_and_follow_each_archive_into_history(self):
        engine = WorktreeOccEngine(self.edit_worker)
        self.init(engine, "one")
        self.run_and_stage(engine, "one")
        verified = engine.land_batch(self.repo, "batch")["landed_oid"]
        report = {"verdict": "ISSUES_FOUND", "intent_aligned": True}
        cases = (
            ({"preflight_gate_ms": True, "review_llm_ms": -1}, {}),
            ({"preflight_gate_ms": 2.5, "review_llm_ms": 0}, {"review_llm_ms": 0}),
            ({"preflight_gate_ms": 17, "review_llm_ms": 83}, {"preflight_gate_ms": 17, "review_llm_ms": 83}),
        )
        expected = {}
        for supplied, durations in cases:
            with engine.open_branch_review(self.repo, "delivery") as review:
                self.assertEqual(review.head_sha, verified)
                record = engine.commit_branch_review(self.repo, review, report, **supplied)
                expected[record.out_path] = {"started_at": review.started_at, **durations}
                self.assertEqual(json.loads(Path(record.out_path).read_bytes()), report)

        self.approve_delivery(engine)
        path = _snapshots._instance_path(self.repo_state, review.target_ref)
        data = json.loads(path.read_bytes())
        self.assertNotIn("review_evidence", data)
        intervals = data["gate_evidence"]["review_times"]
        approval = data["reviews"][-1]
        self.assertEqual((approval["reviewed_sha"], approval["verdict"]), (verified, "PASS"))
        self.assertNotIn(approval["out_path"], expected)
        expected[approval["out_path"]] = {"started_at": intervals[approval["out_path"]]["started_at"]}
        self.assertEqual(intervals.keys(), expected.keys())
        for row in data["reviews"]:
            self.assertTrue({"preflight_gate_ms", "review_llm_ms"}.isdisjoint(row))
            out = row["out_path"]
            self.assertTrue(intervals[out]["ended_at"])
            expected[out]["ended_at"] = intervals[out]["ended_at"]
            self.assertEqual(intervals[out], expected[out])

        # Persisted timing evidence is independently checked when publishing history.
        intervals[data["reviews"][0]["out_path"]].update(preflight_gate_ms=-1, review_llm_ms=False)
        write_json(path, data)
        receipt = engine.merge_main(self.repo, "delivery", verified, cleanup=True)
        history = json.loads(Path(receipt.merge_record).with_suffix(".history").read_bytes())
        self.assertEqual([row["out_path"] for row in history["reviews"]], list(expected))
        for row in history["reviews"]:
            keys = ("started_at", "ended_at", "preflight_gate_ms", "review_llm_ms")
            self.assertEqual({key: row[key] for key in keys if key in row}, expected[row["out_path"]])

    def test_inline_review_evidence_survives_snapshot_rewrite(self):
        _, _, first = self._reviewed_branch()
        state = self.repo_state
        target = "refs/heads/feat/delivery"
        snapshot_path = _snapshots._instance_path(state, target)
        snapshot_data = json.loads(snapshot_path.read_bytes())
        self.assertNotIn("review_evidence", snapshot_data)
        split_reviews(snapshot_data)
        write_json(snapshot_path, snapshot_data)

        snapshot = _snapshots.load_branch_snapshot(state, target)
        self.assertEqual(snapshot.reviews, (first,))
        _snapshots.save_branch_snapshot(state, snapshot)
        self.assertIn("frozen_objective_reviewed", json.loads(snapshot_path.read_bytes())["reviews"][0])
        self.assertEqual(_snapshots.load_branch_snapshot(state, target), snapshot)

    def test_archive_rejects_rebinding_a_refresh_or_stale_semantic_evidence(self):
        engine = WorktreeOccEngine(self.unexpected_worker)
        plan = self.root / "plan.md"
        plan.write_bytes(b"v1")
        engine.branch_configure(self.repo, "delivery", BranchContract(plan=str(plan), agy_session_dir=str(self.root)))
        report = {"verdict": "PASS", "intent_aligned": True}
        with engine.open_branch_review(self.repo, "delivery") as review:
            def reject(mode, digest, *, refresh=False):
                with self.assertRaises(BbxError) as error:
                    engine.commit_branch_review(self.repo, review, report, gate_only_refresh=refresh,
                                                review_mode=mode, plan_sha256=digest)
                self.assertEqual(error.exception.code, "BRANCH_REVIEW_PLAN_CHANGED")

            reject("trunk_final", None)
            reject("trunk_final", sha256(b"stale").hexdigest())
            plan.write_bytes(b"v2")
            reject("gate_only_skip", sha256(b"v2").hexdigest(), refresh=True)
            reject("trunk_final", review.plan_sha256)
        self.assertEqual(engine.active_branch(self.repo, "delivery").reviews, ())

    def test_plan_refresh_requires_matching_digest_and_supports_legacy_records(self):
        engine = WorktreeOccEngine(self.unexpected_worker)
        plan = self.root / "plan.md"
        plan.write_bytes(b"Deliver the feature.\n")
        digest = sha256(plan.read_bytes()).hexdigest()
        engine.branch_configure(self.repo, "delivery", BranchContract(plan=str(plan), agy_session_dir=str(self.root)))
        report = {"verdict": "PASS", "intent_aligned": True}
        with engine.open_branch_review(self.repo, "delivery") as review:
            record = engine.commit_branch_review(
                self.repo, review, report, frozen_objective_reviewed=True, plan_sha256=digest,
            )
        self.assertEqual(record.plan_sha256, digest)
        command(self.repo, "commit", "--allow-empty", "-m", "Advance main")
        with engine.open_branch_review(self.repo, "delivery") as review:
            self.assertTrue(review.zero_overlap_sync_proven)
            self.assertEqual(review.reviews[-1].plan_sha256, digest)
            for mismatched in (None, sha256(b"Changed plan").hexdigest()):
                with self.assertRaises(BbxError) as error:
                    engine.commit_branch_review(
                        self.repo, review, report, gate_only_refresh=True, review_mode="gate_only_skip",
                        plan_sha256=mismatched,
                    )
                self.assertEqual(error.exception.code, "BRANCH_REVIEW_PLAN_CHANGED")

        state = self.repo_state
        snapshot_path = _snapshots._instance_path(state, "refs/heads/feat/delivery")
        snapshot_data = json.loads(snapshot_path.read_bytes())
        split_reviews(snapshot_data)
        del snapshot_data["review_evidence"][str(record.round)]["plan_sha256"]
        write_json(snapshot_path, snapshot_data)
        with engine.open_branch_review(self.repo, "delivery") as review:
            self.assertTrue(review.base_refresh_only)
            self.assertTrue(review.zero_overlap_sync_proven)
            self.assertIsNone(review.reviews[-1].plan_sha256)

    def test_sync_merge_with_manual_edit_is_ineligible(self):
        engine, child, _ = self._reviewed_branch()
        command(self.repo, "commit", "--allow-empty", "-m", "Advance main")
        command(child, "merge", "--no-commit", "main")
        (child / "src/protected.txt").write_text("extra edit\n", encoding="utf-8")
        command(child, "commit", "-am", "Sync main and edit")
        with engine.open_branch_review(self.repo, "delivery") as review:
            self.assertFalse(review.zero_overlap_sync_proven)

    def test_clean_sync_merge_is_ineligible_when_merge_base_changes_review_diff(self):
        engine = WorktreeOccEngine(self.unexpected_worker)
        engine.branch_configure(self.repo, "delivery", BranchContract(goal="Review", agy_session_dir=str(self.root)))
        child = engine.resolve_child_worktree(self.repo, "delivery").child_wt
        for checkout, message in ((self.repo, "Set main defaults"), (child, "Set branch defaults")):
            (checkout / "settings.txt").write_text("enabled\n", encoding="utf-8")
            commit_paths(checkout, message, "settings.txt")
        intermediate = _git.head(child)
        command(child, "rm", "settings.txt")
        (child / "base.txt").write_text("child\n", encoding="utf-8")
        command(child, "commit", "-am", "Change child and drop settings")
        with engine.open_branch_review(self.repo, "delivery") as review:
            first = engine.commit_branch_review(
                self.repo, review, {"verdict": "PASS", "intent_aligned": True}, frozen_objective_reviewed=True,
            )

        command(self.repo, "merge", "--no-edit", intermediate)
        command(child, "merge", "--no-edit", "main")
        with engine.open_branch_review(self.repo, "delivery") as review:
            prior = f"{first.main_base_sha}...{first.reviewed_sha}"
            current = f"{review.main_base_sha}...{review.head_sha}"
            self.assertEqual(command(review.sandbox_cwd, "diff", "--name-only", prior).stdout.splitlines(),
                             ["base.txt"])
            self.assertEqual(command(review.sandbox_cwd, "diff", "--name-only", current).stdout.splitlines(),
                             ["base.txt", "settings.txt"])
            self.assertFalse(review.zero_overlap_sync_proven)
            self.assertEqual(review.prior_reviewed_sha, first.reviewed_sha)

    def test_base_refresh_rejects_overlap_with_source_of_rename(self):
        engine, _, _ = self._reviewed_branch()
        command(self.repo, "mv", "base.txt", "new\nbase.txt")
        command(self.repo, "commit", "-m", "Rename on main")
        with engine.open_branch_review(self.repo, "delivery") as review:
            self.assertTrue(review.base_refresh_only)
            self.assertFalse(review.zero_overlap_sync_proven)

    def test_sync_proof_and_review_history_are_independent_and_version_bound(self):
        engine, _, _ = self._reviewed_branch(aligned=False)
        command(self.repo, "commit", "--allow-empty", "-m", "Advance main")
        report = {"verdict": "PASS", "intent_aligned": True}
        with engine.open_branch_review(self.repo, "delivery") as review:
            self.assertTrue(review.zero_overlap_sync_proven)
            self.assertFalse(review.reviews[-1].intent_aligned)
            engine.commit_branch_review(self.repo, review, report, frozen_objective_reviewed=True)
        command(self.repo, "commit", "--allow-empty", "-m", "Advance main again")
        with engine.open_branch_review(self.repo, "delivery") as review:
            self.assertTrue(review.zero_overlap_sync_proven)
            engine.commit_branch_review(
                self.repo, review, {**report, "verdict": "ISSUES_FOUND"}, frozen_objective_reviewed=True,
            )
            with self.assertRaises(BbxError) as stale:
                engine.commit_branch_review(self.repo, review, report, gate_only_refresh=True, review_mode="gate_only_skip")
            self.assertEqual(stale.exception.code, "BRANCH_REVIEW_CAS_FAILED")
        command(self.repo, "commit", "--allow-empty", "-m", "Advance main after issues")
        with engine.open_branch_review(self.repo, "delivery") as review:
            self.assertTrue(review.zero_overlap_sync_proven)
            self.assertEqual(review.reviews[-1].verdict, "ISSUES_FOUND")
            engine.commit_branch_review(self.repo, review, report, frozen_objective_reviewed=True)
        command(self.repo, "commit", "--allow-empty", "-m", "Advance main after pass")
        engine.branch_configure(self.repo, "delivery", BranchContract(goal="New objective"))
        with engine.open_branch_review(self.repo, "delivery") as review:
            self.assertFalse(review.zero_overlap_sync_proven)
            self.assertIsNone(review.prior_reviewed_sha)
            self.assertNotEqual(review.reviews[-1].contract_version, review.contract_version)

    def test_amended_prior_commit_missing_from_isolated_clone_allows_full_trunk_review(self):
        engine, child, first = self._reviewed_branch()
        (child / "base.txt").write_text("amended child\n", encoding="utf-8")
        command(child, "commit", "--amend", "-am", "Amend reviewed commit")
        with (patch.object(_clones, "_plain_objects", return_value=False),
              engine.open_branch_review(self.repo, "delivery") as review):
            self.assertFalse(_git.commit_exists(review.sandbox_cwd, first.reviewed_sha))
            self.assertEqual(review.prior_reviewed_sha, first.reviewed_sha)
            self.assertFalse(review.incremental_ancestor_valid)
            self.assertEqual(review.incremental_changed_files, ())
            self.assertFalse(review.zero_overlap_sync_proven)
            self.assertIsNone(review.prior_merge_base_sha)
            self.assertEqual(review.prior_covered_landings, ())
            second = engine.commit_branch_review(
                self.repo, review, {"verdict": "PASS", "intent_aligned": True},
                review_mode="trunk_final", frozen_objective_reviewed=True,
            )
            self.assertEqual(second.round, 2)
        self.assertEqual(engine.status(self.repo)["branches"][0]["review_status"], "FRESH")

    def test_optional_ancestor_propagates_git_execution_errors_without_masking(self):
        engine, child, _ = self._reviewed_branch()
        (child / "base.txt").write_text("next\n", encoding="utf-8")
        command(child, "commit", "-am", "Advance child")
        real_git = _git.git

        def fail_rev_parse(repo, *args, **kwargs):
            if args[:3] == ("rev-parse", "--verify", "--quiet"):
                return real_git(self.root, *args, **kwargs)
            return real_git(repo, *args, **kwargs)

        with patch.object(_git, "git", side_effect=fail_rev_parse):
            with self.assertRaises(BbxError) as failure:
                with engine.open_branch_review(self.repo, "delivery"):
                    self.fail("Expected GIT_FAILED on rev-parse execution error")
            self.assertEqual(failure.exception.code, "GIT_FAILED")

    def test_open_branch_review_memoizes_commit_queries_within_single_snapshot_only(self):
        engine, child, _ = self._reviewed_branch()
        (self.repo / "upstream.txt").write_text("main change\n", encoding="utf-8")
        commit_paths(self.repo, "Advance main", "upstream.txt")
        command(child, "merge", "--no-edit", "main")

        merge_base_pairs = []
        real_umb = _review._unique_merge_base

        def record_umb(repo, base, head):
            merge_base_pairs.append(tuple(sorted((base, head))))
            return real_umb(repo, base, head)

        with (patch.object(_review, "_unique_merge_base", side_effect=record_umb),
              engine.open_branch_review(self.repo, "delivery") as first_sync):
            self.assertTrue(first_sync.zero_overlap_sync_proven)
            self.assertEqual(len(merge_base_pairs), len(set(merge_base_pairs)))
            first_pairs = list(merge_base_pairs)
            engine.commit_branch_review(
                self.repo, first_sync, {"verdict": "PASS", "intent_aligned": True},
                gate_only_refresh=True, review_mode="gate_only_skip",
                prior_reviewed_sha=first_sync.prior_reviewed_sha,
            )

        # Advancing and syncing main again starts a fresh checkout with zero cross-call memoization.
        (self.repo / "upstream2.txt").write_text("second main change\n", encoding="utf-8")
        commit_paths(self.repo, "Advance main again", "upstream2.txt")
        command(child, "merge", "--no-edit", "main")
        merge_base_pairs.clear()
        with (patch.object(_review, "_unique_merge_base", side_effect=record_umb),
              engine.open_branch_review(self.repo, "delivery") as second_sync):
            self.assertTrue(second_sync.zero_overlap_sync_proven)
            self.assertEqual(len(merge_base_pairs), len(set(merge_base_pairs)))
            self.assertNotEqual(second_sync.main_base_sha, first_sync.main_base_sha)
            self.assertTrue(merge_base_pairs and merge_base_pairs != first_pairs)


if __name__ == "__main__":
    unittest.main()
