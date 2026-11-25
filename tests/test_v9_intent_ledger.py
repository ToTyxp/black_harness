"""Exercise branch identity and passive ledger snapshots."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
import hashlib
import json
import os
from unittest.mock import patch

from tests import test_v9_core_and_guards as core

import bbx_ledger as ledger


class IntentLedgerTests(core.RepoFixture):
    ref = "refs/heads/feat/intent"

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

        source = ledger.intent_source_path(self.repo, self.ref)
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

    def test_intent_source_revisions_are_idempotent_scoped_and_atomic(self):
        instance = ledger.ensure_branch_instance(self.repo, self.ref)
        entry = {"kind": "file", "ref": "notes.md", "digest": "first", "excerpt": "目标"}
        path = ledger.write_intent_source(self.repo, self.ref, instance, entry)
        self.assertEqual(path, ledger.intent_source_path(self.repo, self.ref))
        before = path.read_bytes()
        ledger.write_intent_source(self.repo, self.ref, instance, {**entry, "updated_at": "later"})
        self.assertEqual(path.read_bytes(), before)
        with patch.object(os, "replace", side_effect=OSError("failed publish")):
            with self.assertRaisesRegex(OSError, "failed publish"):
                ledger.write_intent_source(self.repo, self.ref, instance, {**entry, "excerpt": "updated"})
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(list(path.parent.glob(f".{path.name}.*")), [])

        ledger.write_intent_source(self.repo, self.ref, instance, {**entry, "excerpt": "updated"})
        ledger.write_intent_source(self.repo, self.ref, instance, {**entry, "digest": "second", "excerpt": "updated"})
        record = ledger.read_intent_source(self.repo, self.ref, expected_instance_id=instance)
        self.assertEqual(record["schema"], "bbx.intent_source.v1")
        self.assertEqual(record["instance_id"], instance)
        self.assertEqual(record["target_ref"], self.ref)
        self.assertEqual(
            [(rev["digest"], rev["excerpt"]) for rev in record["revisions"]],
            [("first", "目标"), ("first", "updated"), ("second", "updated")],
        )
        self.assertEqual(record["updated_at"], record["revisions"][-1]["updated_at"])
        self.assertEqual(record["kind"], entry["kind"])
        self.assertEqual(record["ref"], entry["ref"])
        self.assertIsNone(ledger.read_intent_source(self.repo, self.ref, expected_instance_id="stale"))
        with self.assertRaises(ledger.LedgerError) as stale:
            ledger.write_intent_source(self.repo, self.ref, "stale", entry)
        self.assertEqual(stale.exception.code, "BRANCH_INSTANCE_MISMATCH")

        path.unlink()
        external = self.root / "external-source"
        external.write_bytes(before)
        path.symlink_to(external)
        self.assertIsNone(ledger.read_intent_source(self.repo, self.ref))
        with self.assertRaises(ledger.LedgerError):
            ledger.write_intent_source(self.repo, self.ref, instance, entry)
        self.assertEqual(external.read_bytes(), before)
        self.assertTrue(path.is_symlink())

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
            "intent_source": source, "runs": ["legacy", "late", "early", "new"],
            "run_entries": [early, {**late, "ledger_offset": 51, "has_merged_evidence": True}],
            "reviews": ["r1", "r2"],
        }])
