"""Exercise branch identity and passive ledger snapshots."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, redirect_stdout
from datetime import datetime, timedelta
import hashlib
from io import StringIO
import json
import os
from pathlib import Path
from unittest.mock import patch

from tests import test_v9_core_and_guards as core

import bbx
import bbx_git
import bbx_ledger as ledger
import bbx_schema
from plugin_hook import _write_intent_source


class IntentLedgerTests(core.RepoFixture):
    ref = "refs/heads/feat/intent"

    def intent_path(self) -> Path:
        return ledger.instance_path(self.repo, self.ref).with_suffix(".intent.json")

    def cli(self, command, *args, ok=True):
        output = StringIO()
        with redirect_stdout(output):
            code = bbx.main([command, str(self.repo), *args])
        result = json.loads(output.getvalue())
        self.assertIs(result["ok"], ok, result)
        self.assertEqual(code, 0 if ok else 1, result)
        return result

    def test_instance_create_is_serialized_and_removal_is_conditional(self):
        self.assertEqual(ledger.instance_key(self.ref), hashlib.sha256(os.fsencode(self.ref)).hexdigest()[:16])
        path = ledger.instance_path(self.repo, self.ref)
        self.assertEqual(path.parent, self.repo / ".git/bbx/instances")
        self.assertIsNone(ledger.ensure_branch_instance(self.repo, self.ref, create_if_missing=False))
        self.assertFalse(path.parent.exists())
        self.assertIsNone(ledger.verify_branch_instance(self.repo, self.ref, None))
        with self.assertRaises(ledger.LedgerError) as missing:
            ledger.verify_branch_instance(self.repo, self.ref, "inst_" + "0" * 16)
        self.assertEqual(missing.exception.code, "BRANCH_INSTANCE_MISMATCH")

        with ThreadPoolExecutor(max_workers=4) as pool:
            identities = list(pool.map(lambda _: ledger.ensure_branch_instance(self.repo, self.ref), range(8)))
        instance = identities[0]
        self.assertRegex(instance, ledger.INSTANCE_ID_RE)
        self.assertEqual(identities, [instance] * 8)
        self.assertEqual(ledger.verify_branch_instance(self.repo, self.ref, instance), instance)
        self.assertEqual(ledger.verify_branch_instance(self.repo, self.ref, None), instance)

        source = self.intent_path()
        source.write_text("{}")
        self.assertFalse(ledger.remove_branch_instance(self.repo, self.ref, expected_instance_id="stale"))
        self.assertTrue(source.exists())
        self.assertTrue(ledger.remove_branch_instance(self.repo, self.ref, expected_instance_id=instance))
        self.assertFalse(path.exists())
        self.assertFalse(source.exists())

        source.write_text("{}")
        self.assertFalse(ledger.remove_branch_instance(self.repo, self.ref))
        self.assertTrue(source.exists())
        self.assertNotEqual(ledger.ensure_branch_instance(self.repo, self.ref), instance)

    def test_instance_and_metadata_directory_symlinks_are_rejected(self):
        path = ledger.instance_path(self.repo, self.ref)
        path.parent.mkdir(parents=True)
        external = self.root / "external-instance"
        external.write_text("inst_" + "a" * 16 + "\n")
        path.symlink_to(external)
        self.assertIsNone(ledger.read_branch_instance(self.repo, self.ref))
        self.assertFalse(ledger.remove_branch_instance(self.repo, self.ref))
        with self.assertRaises(ledger.LedgerError):
            ledger.ensure_branch_instance(self.repo, self.ref)
        self.assertTrue(path.is_symlink())
        self.assertEqual(external.read_text(), "inst_" + "a" * 16 + "\n")

        reviews = ledger.reviews_dir(self.repo)
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        reviews.symlink_to(elsewhere, target_is_directory=True)
        self.assertEqual(ledger.read_review_records(self.repo), [])
        with self.assertRaises(ledger.LedgerError):
            ledger.write_review_record(self.repo, {"review_id": "one"})
        self.assertEqual(list(elsewhere.iterdir()), [])

    def test_new_instance_is_unpublished_when_atomic_replace_fails(self):
        path = ledger.instance_path(self.repo, self.ref)
        with patch.object(os, "replace", side_effect=OSError("failed publish")):
            with self.assertRaisesRegex(OSError, "failed publish"):
                ledger.ensure_branch_instance(self.repo, self.ref)
        self.assertFalse(path.exists())
        self.assertEqual(list(path.parent.glob(f".{path.name}.*")), [])
        self.assertRegex(ledger.ensure_branch_instance(self.repo, self.ref), ledger.INSTANCE_ID_RE)

    def test_intent_source_revisions_are_idempotent_scoped_and_atomic(self):
        instance = ledger.ensure_branch_instance(self.repo, self.ref)
        entry = {"kind": "user_confirmed", "ref": "notes.md", "digest": "first", "excerpt": "目标"}
        path = self.intent_path()
        self.assertTrue(_write_intent_source(self.repo, self.ref, instance, entry))
        before = path.read_bytes()
        self.assertTrue(_write_intent_source(self.repo, self.ref, instance, entry))
        self.assertEqual(path.read_bytes(), before)
        with patch.object(os, "replace", side_effect=OSError("failed publish")):
            with self.assertRaisesRegex(OSError, "failed publish"):
                _write_intent_source(self.repo, self.ref, instance, {**entry, "excerpt": "updated"})
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(list(path.parent.glob(f".{path.name}.*")), [])

        self.assertTrue(_write_intent_source(self.repo, self.ref, instance, {**entry, "excerpt": "updated"}))
        latest = {**entry, "digest": "second", "excerpt": "updated"}
        self.assertTrue(_write_intent_source(self.repo, self.ref, instance, latest))
        record = ledger.read_intent_source(self.repo, self.ref, expected_instance_id=instance)
        self.assertEqual(record["schema"], "bbx.intent_source.v1")
        self.assertEqual(record["instance_id"], instance)
        self.assertEqual(record["target_ref"], self.ref)
        self.assertEqual(
            [{key: rev[key] for key in entry} for rev in record["revisions"]],
            [entry, {**entry, "excerpt": "updated"}],
        )
        self.assertEqual({key: record[key] for key in entry}, latest)
        self.assertEqual(record["revisions"][0]["updated_at"], json.loads(before)["updated_at"])
        self.assertIsNone(ledger.read_intent_source(self.repo, self.ref, expected_instance_id="stale"))
        self.assertFalse(_write_intent_source(self.repo, self.ref, "stale", entry))
        self.assertEqual(ledger.read_intent_source(self.repo, self.ref), record)

        path.unlink()
        external = self.root / "external-source"
        external.write_bytes(before)
        path.symlink_to(external)
        self.assertIsNone(ledger.read_intent_source(self.repo, self.ref))
        with self.assertRaises(OSError):
            _write_intent_source(self.repo, self.ref, instance, entry)
        self.assertEqual(external.read_bytes(), before)
        self.assertTrue(path.is_symlink())

    def test_intent_source_reads_legacy_revisions_that_include_the_current_entry(self):
        instance = ledger.ensure_branch_instance(self.repo, self.ref)
        entry = {"kind": "user_confirmed", "ref": "notes.md", "digest": "legacy", "excerpt": "Proceed",
                 "updated_at": "2025-01-01T00:00:00+00:00"}
        record = {"schema": "bbx.intent_source.v1", "target_ref": self.ref, "instance_id": instance,
                  **entry, "revisions": [entry]}
        self.intent_path().write_text(json.dumps(record))
        self.assertEqual(ledger.read_intent_source(self.repo, self.ref, expected_instance_id=instance), record)
        ledger.instance_path(self.repo, self.ref).write_text(f"inst_{'0' * 16}\n")
        self.assertIsNone(ledger.read_intent_source(self.repo, self.ref))

    def test_run_projection_and_complete_offset_include_only_complete_bytes(self):
        created = {"type": "run_created", "planned_slices": [], "base_sha": self.base, "target_ref": self.ref}
        self.assertIsNone(ledger.project_run([{**created, "run_id": "legacy"}])["ts"])
        self.assertIsNone(ledger.project_run([{**created, "run_id": "legacy"}])["instance_id"])
        self.assertEqual(ledger.run_log_complete_offset(self.repo, "run"), 0)
        instance = ledger.ensure_branch_instance(self.repo, self.ref)
        event = ledger.append_event(self.repo, "run", {**created, "instance_id": instance, "goal": "目标"})
        self.assertEqual(datetime.fromisoformat(event["ts"]).utcoffset(), timedelta(0))
        state = ledger.load_run_state(self.repo, "run")
        self.assertEqual((state["ts"], state["instance_id"]), (event["ts"], instance))

        path = ledger.run_log_path(self.repo, "run")
        complete = path.read_bytes()
        with path.open("ab") as stream:
            stream.write(b'{"type":"run_abandoned"}')
        self.assertEqual(ledger.run_log_complete_offset(self.repo, "run"), len(complete))
        self.assertGreater(path.stat().st_size, len(complete))
        ledger.append_event(self.repo, "run", {"type": "run_abandoned"})
        self.assertEqual(ledger.run_log_complete_offset(self.repo, "run"), path.stat().st_size)
        explicit = ledger.append_event(self.repo, "explicit", {**created, "ts": "2026-01-01T00:00:00Z"})
        self.assertEqual(ledger.project_run([explicit])["ts"], explicit["ts"])
        broken = ledger.run_log_path(self.repo, "symlink")
        broken.symlink_to(path)
        with self.assertRaises(OSError):
            ledger.run_log_complete_offset(self.repo, "symlink")

    def test_run_entry_points_refuse_a_redirected_run_directory(self):
        directory = ledger.runs_dir(self.repo)
        directory.parent.mkdir()
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        data = {"type": "run_created", "run_id": "foreign", "target_ref": self.ref,
                "base_sha": self.base, "planned_slices": []}
        foreign = elsewhere / "foreign.jsonl"
        foreign.write_text(json.dumps(data) + "\n")
        directory.symlink_to(elsewhere, target_is_directory=True)
        for operation, args, kwargs in (
            (ledger.append_event, ("foreign", {"type": "run_abandoned"}), {}),
            (ledger.load_run_state, ("foreign",), {}),
            (ledger.load_run_state, ("foreign",), {"readonly": True}),
            (ledger.list_run_ids, (), {}),
            (ledger.read_events, ("foreign",), {}),
            (ledger.run_log_complete_offset, ("foreign",), {}),
        ):
            with self.subTest(operation=operation.__name__, kwargs=kwargs):
                with self.assertRaises(ledger.LedgerError) as denied:
                    operation(self.repo, *args, **kwargs)
                self.assertEqual(denied.exception.code, "BAD_LEDGER_PATH")
        with self.assertRaises(ledger.LedgerError) as denied:
            with ledger.run_lock(self.repo, "foreign"):
                self.fail("Locked a redirected run ledger")
        self.assertEqual(denied.exception.code, "BAD_LEDGER_PATH")
        self.assertEqual(list(elsewhere.iterdir()), [foreign])
        self.assertEqual(json.loads(foreign.read_text()), data)

    def test_run_directory_creation_refuses_a_parent_replaced_during_validation(self):
        parent = ledger.bbx_dir(self.repo)
        parent.mkdir()
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        lstat = Path.lstat

        def redirect_parent(path, *args, **kwargs):
            info = lstat(path, *args, **kwargs)
            if path == parent:
                parent.rename(self.root / "displaced-bbx")
                parent.symlink_to(elsewhere, target_is_directory=True)
            return info

        with patch.object(Path, "lstat", redirect_parent):
            with self.assertRaises(OSError):
                with ledger.run_lock(self.repo, "foreign"):
                    self.fail("Locked a redirected run ledger")
        self.assertEqual(list(elsewhere.iterdir()), [])

    def test_listing_skips_unpublished_runs_but_status_reports_later_corruption(self):
        created = {"type": "run_created", "base_sha": self.base, "target_ref": self.ref}
        with self.assertRaises(ledger.LedgerError) as invalid:
            ledger.append_event(self.repo, "invalid", created)
        self.assertEqual(invalid.exception.code, "BAD_EVENT")
        self.assertFalse(ledger.run_log_path(self.repo, "invalid").exists())

        event = ledger.append_event(self.repo, "complete", {**created, "planned_slices": []})
        ledger.run_log_path(self.repo, "empty").touch()
        ledger.run_log_path(self.repo, "torn").write_bytes(b'{"type":"run_crea')
        ledger.run_log_path(self.repo, "malformed").write_text(json.dumps({**created, "run_id": "malformed"}) + "\n")
        self.assertEqual(ledger.list_run_ids(self.repo), ["complete"])
        self.assertEqual([run["run_id"] for run in self.cli("status")["runs"]], ["complete"])

        path = ledger.run_log_path(self.repo, "complete")
        path.write_bytes(path.read_bytes() + b"bad event\n")
        self.assertEqual(ledger.list_run_ids(self.repo), ["complete"])
        self.assertEqual(self.cli("status", ok=False)["reason"], "LEDGER_CORRUPT")
        with self.assertRaises(ledger.LedgerError) as corrupt:
            ledger.append_event(self.repo, "complete", {"type": "run_abandoned"})
        self.assertEqual(corrupt.exception.code, "LEDGER_CORRUPT")
        self.assertEqual(json.loads(path.read_bytes().splitlines()[0]), event)

    def test_unrelated_child_merge_ignores_unpublished_run_ledgers(self):
        directory = ledger.runs_dir(self.repo)
        directory.mkdir(parents=True)
        empty = ledger.run_log_path(self.repo, "empty")
        empty.touch()
        torn = ledger.run_log_path(self.repo, "torn")
        partial = b'{"type":"run_created","run_id":"torn"'
        torn.write_bytes(partial)
        branch = "feat/unrelated"
        child = bbx_git.child_create(self.repo, branch)
        wt = Path(child["child_wt"])
        core.git(wt, "commit", "--allow-empty", "-qm", "verified change")
        verified = core.git(wt, "rev-parse", "HEAD")

        merged = self.cli("merge-main", branch, verified)
        self.assertEqual((merged["main_after"], merged["run_ids"]), (verified, []))
        self.assertEqual(core.git(self.repo, "rev-parse", "main"), verified)
        self.assertEqual((empty.read_bytes(), torn.read_bytes()), (b"", partial))
        self.assertEqual({path.name for path in directory.iterdir()}, {empty.name, torn.name})

    def test_status_reads_archived_ledgers_without_locks_or_directory_creation(self):
        directory = ledger.runs_dir(self.repo)
        self.assertEqual(self.cli("status", "missing", ok=False)["reason"], "RUN_NOT_FOUND")
        self.assertFalse(directory.exists())

        created = {"type": "run_created", "base_sha": self.base, "target_ref": self.ref, "planned_slices": []}
        ledger.append_event(self.repo, "archive", created)
        path = ledger.run_log_path(self.repo, "archive")
        path.with_suffix(".lock").unlink()
        directory.chmod(0o555)
        try:
            self.assertEqual(self.cli("status", "missing", ok=False)["reason"], "RUN_NOT_FOUND")
            self.assertEqual(self.cli("status", "archive")["run"]["run_id"], "archive")
            self.assertEqual([run["run_id"] for run in self.cli("status")["runs"]], ["archive"])
            self.assertEqual(list(directory.iterdir()), [path])
        finally:
            directory.chmod(0o700)

    def test_run_readers_reject_case_aliases_and_mismatched_first_event(self):
        created = {"type": "run_created", "base_sha": self.base, "target_ref": self.ref, "planned_slices": []}
        event = ledger.append_event(self.repo, "OWNER", created)
        ledger.run_log_path(self.repo, "forged").write_text(json.dumps(event) + "\n")
        for run_id in ("owner", "forged"):
            for read in (ledger.read_events, ledger.load_run_state):
                with self.subTest(run_id=run_id, read=read.__name__):
                    with self.assertRaises(ledger.LedgerError) as conflict:
                        read(self.repo, run_id)
                    self.assertEqual(conflict.exception.code, "RUN_ID_CASE_CONFLICT")
        self.assertEqual(ledger.list_run_ids(self.repo), ["OWNER"])
        self.assertEqual(ledger.read_events(self.repo, "OWNER"), [event])

    def test_run_id_may_share_its_spelling_with_another_runs_log_filename(self):
        created = {"type": "run_created", "base_sha": self.base, "target_ref": self.ref, "planned_slices": []}
        ledger.append_event(self.repo, "owner", created)
        ledger.append_event(self.repo, "OWNER.JSONL", created)
        self.assertEqual(ledger.list_run_ids(self.repo), ["OWNER.JSONL", "owner"])

    def test_batch_init_rejects_invalid_runs_and_slices_before_creating_anything(self):
        for run_id, slices, reason in (
            ("children", ["left"], "BAD_ID"),
            ("CHILDREN", ["left"], "BAD_ID"),
            ("sprint..2", ["left"], "BAD_BRANCH"),
            ("valid", ["left", "right."], "BAD_BRANCH"),
            ("valid", ["Left", "left"], "DUPLICATE_SLICE"),
        ):
            with self.subTest(run_id=run_id, slices=slices):
                result = self.cli("batch-init", "--branch", "feat/intent", "--goal", "deliver",
                                  "--run-id", run_id, "--slices", json.dumps(slices), ok=False)
                self.assertEqual(result["reason"], reason)
                self.assertFalse(ledger.runs_dir(self.repo).exists())
                self.assertFalse(bbx_git._repo_runs(self.repo).exists())
                self.assertEqual(core.git(self.repo, "branch", "--list", "feat/intent"), "")

    def test_batch_init_rejects_existing_run_id_aliases_on_reentry(self):
        args = ("--branch", "feat/intent", "--goal", "deliver", "--slices", '["left"]', "--run-id")
        original = self.cli("batch-init", *args, "OWNER")
        existing = self.cli("batch-init", *args, "OWNER")
        self.assertEqual(existing["run"], original["run"])
        alias = self.cli("batch-init", *args, "owner", ok=False)
        self.assertEqual(alias["reason"], "RUN_ID_CASE_CONFLICT")
        self.assertEqual(ledger.list_run_ids(self.repo), ["OWNER"])

    def test_batch_init_rejects_managed_run_aliases_without_an_existing_ledger(self):
        directory = bbx_git._repo_runs(self.repo)
        (directory / "OWNER").mkdir(parents=True)
        (directory / "OTHER").touch()
        for run_id in ("owner", "other"):
            with self.subTest(run_id=run_id):
                result = self.cli("batch-init", "--branch", "feat/intent", "--goal", "deliver",
                                  "--run-id", run_id, "--slices", '["left"]', ok=False)
                self.assertEqual(result["reason"], "RUN_ID_CASE_CONFLICT")
                self.assertEqual(core.git(self.repo, "branch", "--list", "feat/intent"), "")
                self.assertEqual(ledger.list_run_ids(self.repo), [])
        self.assertEqual({path.name for path in directory.iterdir()}, {"OWNER", "OTHER"})

    def test_review_records_filter_and_publish_atomically(self):
        record = {"review_id": "review-01", "target_ref": self.ref, "instance_id": "inst_" + "a" * 16}
        path = ledger.write_review_record(self.repo, record)
        self.assertEqual(path, self.repo / ".git/bbx/reviews/review-01.json")
        first = {**record, "schema": "bbx.review_ref.v1"}
        self.assertEqual(ledger.read_review_records(self.repo), [first])
        ledger.write_review_record(self.repo, {**record, "review_id": "review-02", "instance_id": "other"})
        ledger.write_review_record(self.repo, {**record, "review_id": "review-03", "target_ref": "refs/heads/feat/other"})
        self.assertEqual(
            ledger.read_review_records(self.repo, target_ref=self.ref, instance_id=record["instance_id"]), [first],
        )
        with patch.object(os, "replace", side_effect=OSError("failed publish")):
            with self.assertRaisesRegex(OSError, "failed publish"):
                ledger.write_review_record(self.repo, {**record, "result": "changed"})
        self.assertEqual(json.loads(path.read_bytes()), first)
        self.assertEqual(list(path.parent.glob(f".{path.name}.*")), [])

        symlink = path.with_name("symlink.json")
        symlink.symlink_to(path)
        self.assertEqual(len(ledger.read_review_records(self.repo)), 3)
        with self.assertRaises(ledger.LedgerError):
            ledger.write_review_record(self.repo, {**record, "review_id": "symlink"})
        with self.assertRaises(ledger.LedgerError):
            ledger.write_review_record(self.repo, {**record, "review_id": "../escape"})
        self.assertTrue(symlink.is_symlink())

    def test_merge_record_upgrades_legacy_file_and_preserves_first_observation(self):
        verified = "a" * 40
        metadata = {"verified_sha": verified, "target_ref": self.ref, "main_before": self.base, "main_after": verified}
        directory = ledger.merges_dir(self.repo)
        directory.mkdir(parents=True)
        path = directory / f"{verified}.json"
        legacy = {**metadata, "runs": ["legacy"]}
        path.write_text(json.dumps(legacy))
        self.assertEqual(ledger.read_merge_records(self.repo), [legacy])
        instance = ledger.ensure_branch_instance(self.repo, self.ref)
        merged_at = "2026-11-25T04:00:00Z"
        late = dict(run_id="late", created_at="2026-11-25T03:00:00Z", ledger_offset=42, has_merged_evidence=False)
        early = dict(run_id="early", created_at="2026-11-25T03:00:00+01:00", ledger_offset=23, has_merged_evidence=True)
        source = {"digest": "example"}
        self.assertEqual(ledger.write_merge_record(
            self.repo, **metadata, run_ids=["late", "legacy"], run_entries=[late, early],
            instance_id=instance, merged_at=merged_at, intent_source=source, reviews=["r1", "r1"],
        ), path)
        ledger.write_merge_record(
            self.repo, **{**metadata, "main_before": verified}, run_ids=["late", "new"],
            run_entries=[{**late, "ledger_offset": 51, "has_merged_evidence": True}, {**early, "ledger_offset": 15}],
            merged_at="2026-11-26T04:00:00Z", reviews=["r1", "r2"],
        )
        ledger.write_merge_record(self.repo, **metadata)
        self.assertEqual(ledger.read_merge_records(self.repo), [{
            **metadata, "schema": "bbx.merge.v2", "instance_id": instance, "merged_at": merged_at,
            "intent_source": source, "runs": ["legacy", "late", "new"],
            "run_entries": [early, {**late, "ledger_offset": 51, "has_merged_evidence": True}],
            "reviews": ["r1", "r2"],
        }])

        before = path.read_bytes()
        with patch.object(os, "replace", side_effect=OSError("failed publish")):
            with self.assertRaisesRegex(OSError, "failed publish"):
                ledger.write_merge_record(self.repo, **metadata, run_ids=["unpublished"])
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(list(path.parent.glob(f".{path.name}.*")), [])
        with self.assertRaises(ledger.LedgerError) as conflict:
            ledger.write_merge_record(self.repo, **metadata, instance_id="different")
        self.assertEqual(conflict.exception.code, "MERGE_RECORD_CONFLICT")


class BranchInstanceTests(core.RepoFixture):
    branch = "feat/instance"
    ref = f"refs/heads/{branch}"

    def intent_path(self) -> Path:
        return ledger.instance_path(self.repo, self.ref).with_suffix(".intent.json")

    def test_child_identity_survives_checkout_removal_and_changes_after_deletion(self):
        core.git(self.repo, "branch", self.branch)
        self.assertIsNone(ledger.read_branch_instance(self.repo, self.ref))
        child = bbx_git.child_create(self.repo, self.branch)
        wt = Path(child["child_wt"])
        instance = child["instance_id"]
        self.assertEqual(child["base_sha"], self.base)
        self.assertEqual(ledger.read_branch_instance(wt, self.ref), instance)
        self.assertTrue(_write_intent_source(self.repo, self.ref, instance, {"digest": "one", "excerpt": "intent"}))

        core.git(self.repo, "worktree", "remove", str(wt))
        self.assertEqual(ledger.read_branch_instance(self.repo, self.ref), instance)
        self.assertEqual(bbx_git.child_create(self.repo, self.branch), child)
        bbx_git.merge_child_to_main(self.repo, self.branch, self.base, cleanup=True, expected_instance_id=instance)
        self.assertIsNone(ledger.read_branch_instance(self.repo, self.ref))
        self.assertFalse(self.intent_path().exists())

        recreated = bbx_git.child_create(self.repo, self.branch)
        self.assertEqual(recreated["base_sha"], child["base_sha"])
        self.assertNotEqual(recreated["instance_id"], instance)
        with self.assertRaises(ledger.LedgerError) as stale:
            bbx_git.merge_child_to_main(self.repo, self.branch, self.base, cleanup=True, expected_instance_id=instance)
        self.assertEqual(stale.exception.code, "BRANCH_INSTANCE_MISMATCH")
        self.assertTrue(wt.is_dir())
        self.assertEqual(core.git(self.repo, "rev-parse", self.ref), self.base)

    def test_child_create_rotates_stale_metadata_for_a_missing_branch(self):
        child = bbx_git.child_create(self.repo, self.branch)
        instance = child["instance_id"]
        path = self.intent_path()
        self.assertTrue(_write_intent_source(self.repo, self.ref, instance, {"digest": "one", "excerpt": "old"}))
        core.git(self.repo, "worktree", "remove", child["child_wt"])
        core.git(self.repo, "branch", "-d", self.branch)
        recreated = bbx_git.child_create(self.repo, self.branch)
        self.assertEqual(recreated["base_sha"], child["base_sha"])
        self.assertNotEqual(recreated["instance_id"], instance)
        self.assertFalse(path.exists())

    def test_replay_and_advance_check_identity_in_run_then_shared_lock_order(self):
        child = bbx_git.child_create(self.repo, self.branch)
        wt = Path(child["child_wt"])
        instance = child["instance_id"]
        (wt / "source.txt").write_text("staged\n")
        core.git(wt, "commit", "-qam", "stage")
        tip = core.git(wt, "rev-parse", "HEAD")
        core.git(wt, "reset", "--hard", self.base)
        bbx_git.pin_staged_ref(self.repo, "run", "slice", tip)
        request = {
            "run_id": "run", "target_ref": self.ref, "base_sha": self.base,
            "slices": [{"slice_id": "slice", "staged_oid": tip, "commits": [tip], "touched_paths": ["source.txt"]}],
        }
        shared_locks = bbx_schema.acquire_shared_locks

        @contextmanager
        def verify_lock_order(repo):
            self.assertTrue(ledger._HELD_RUN_LOCKS)
            with shared_locks(repo):
                yield

        with patch.object(bbx_schema, "acquire_shared_locks", verify_lock_order):
            with self.assertRaises(ledger.LedgerError) as stale:
                bbx_git.prepare_and_replay_batch(self.repo, **request, expected_instance_id="stale")
            self.assertEqual(stale.exception.code, "BRANCH_INSTANCE_MISMATCH")
            replay = bbx_git.prepare_and_replay_batch(self.repo, **request, expected_instance_id=instance)
            self.assertEqual(replay["landed_oid"], tip)
            with ledger.run_lock(self.repo, "run"):
                with self.assertRaises(ledger.LedgerError) as mismatch:
                    bbx_git.advance_target_branch(self.repo, self.ref, self.base, tip, expected_instance_id="stale")
                self.assertEqual(mismatch.exception.code, "BRANCH_INSTANCE_MISMATCH")
                self.assertEqual(core.git(self.repo, "rev-parse", self.ref), self.base)
                bbx_git.advance_target_branch(self.repo, self.ref, self.base, tip, expected_instance_id=instance)
        self.assertEqual(core.git(self.repo, "rev-parse", self.ref), tip)
        self.assertEqual((wt / "source.txt").read_text(), "staged\n")

    def test_merge_rejects_main_drift_and_wrong_identity_then_allows_cleanup_retry(self):
        child = bbx_git.child_create(self.repo, self.branch)
        wt = Path(child["child_wt"])
        instance = child["instance_id"]
        core.git(wt, "commit", "--allow-empty", "-qm", "intermediate")
        intermediate = core.git(wt, "rev-parse", "HEAD")
        core.git(wt, "commit", "--allow-empty", "-qm", "verified")
        verified = core.git(wt, "rev-parse", "HEAD")
        core.git(self.repo, "merge", "--ff-only", intermediate)
        source = self.intent_path()
        self.assertTrue(_write_intent_source(self.repo, self.ref, instance, {"digest": "one", "excerpt": "merge"}))

        with self.assertRaises(bbx_schema.SchemaError) as moved:
            bbx_git.merge_child_to_main(self.repo, self.branch, verified, cleanup=True,
                                       expected_main_before=self.base, expected_instance_id=instance)
        self.assertEqual(moved.exception.code, "MAIN_MOVED")
        with self.assertRaises(ledger.LedgerError) as mismatch:
            bbx_git.merge_child_to_main(self.repo, self.branch, verified, cleanup=True,
                                       expected_main_before=intermediate, expected_instance_id="stale")
        self.assertEqual(mismatch.exception.code, "BRANCH_INSTANCE_MISMATCH")
        self.assertEqual(core.git(self.repo, "rev-parse", "main"), intermediate)
        self.assertTrue(wt.is_dir())
        self.assertTrue(source.exists())

        merged = bbx_git.merge_child_to_main(self.repo, self.branch, verified,
                                            expected_main_before=intermediate, expected_instance_id=instance)
        self.assertEqual(merged, {"target_ref": self.ref, "main_before": intermediate, "main_after": verified})
        self.assertEqual(ledger.read_branch_instance(self.repo, self.ref), instance)
        bbx_git.merge_child_to_main(self.repo, self.branch, verified, cleanup=True,
                                   expected_main_before=intermediate, expected_instance_id=instance)
        self.assertFalse(wt.exists())
        self.assertFalse(source.exists())
        self.assertIsNone(ledger.read_branch_instance(self.repo, self.ref))
        self.assertEqual(core.git(self.repo, "branch", "--list", self.branch), "")

    def test_legacy_merge_cleanup_leaves_unbound_intent_in_place(self):
        child = bbx_git.child_create(self.repo, self.branch)
        wt = Path(child["child_wt"])
        core.git(wt, "commit", "--allow-empty", "-qm", "legacy")
        verified = core.git(wt, "rev-parse", "HEAD")
        ledger.instance_path(self.repo, self.ref).unlink()
        source = self.intent_path()
        source.write_text("{}")

        with self.assertRaises(ledger.LedgerError) as missing:
            bbx_git.merge_child_to_main(self.repo, self.branch, verified, expected_instance_id=child["instance_id"])
        self.assertEqual(missing.exception.code, "BRANCH_INSTANCE_MISMATCH")
        merged = bbx_git.merge_child_to_main(self.repo, self.branch, verified, cleanup=True,
                                            expected_main_before=self.base)
        self.assertEqual(merged["main_after"], verified)
        self.assertFalse(wt.exists())
        self.assertEqual(core.git(self.repo, "branch", "--list", self.branch), "")
        self.assertTrue(source.exists())

    def test_recast_excerpt_is_bounded_and_refuses_symlinks(self):
        wt = self.repo
        directory = wt / ".task-tmp"
        directory.mkdir()
        self.assertEqual(bbx_git.read_recast_notes_excerpt(wt), "")
        notes = directory / "recast-notes.md"
        notes.write_text("目标 Example")
        self.assertEqual(bbx_git.read_recast_notes_excerpt(wt, limit=2), "目标")
        self.assertEqual(bbx_git.read_recast_notes_excerpt(wt, limit=0), "")
        external = self.root / "external-notes"
        external.write_text("outside")
        notes.unlink()
        notes.symlink_to(external)
        self.assertEqual(bbx_git.read_recast_notes_excerpt(wt), "")
        notes.unlink()
        directory.rmdir()
        directory.symlink_to(self.root, target_is_directory=True)
        (self.root / "recast-notes.md").write_text("outside via directory")
        self.assertEqual(bbx_git.read_recast_notes_excerpt(wt), "")
        (wt / "recast-notes.md").write_text("root fallback")
        self.assertEqual(bbx_git.read_recast_notes_excerpt(wt), "root fallback")
