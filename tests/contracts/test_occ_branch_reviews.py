"""Review pinning, freshness, and archival for delivery branch snapshots."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import fields, replace
from hashlib import sha256
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

from boxes.worktree_occ import WorktreeOccEngine
from boxes.worktree_occ import _snapshots, _git, _review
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


if __name__ == "__main__":
    unittest.main()
