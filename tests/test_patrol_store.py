"""Exercise the patrol journals and their host-facing contracts without live services."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import datetime as dt
import hashlib
import json
from pathlib import Path
import stat
import sys
from tempfile import TemporaryDirectory
import unittest

SCRIPTS = Path(__file__).resolve().parents[1] / "plugin" / "scripts"
sys.path.insert(0, str(SCRIPTS))

import patrol_store as patrol
import telemetry_store


def digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def finding(name="restore"):
    return {
        "norm_rel_path": f"src/{name}.py",
        "symbol_or_route": name,
        "kind": "regression",
        "stable_rule_id": "result-preservation",
        "target_content_hash": digest(name),
        "title": f"Preserve the {name} result",
        "summary": "The result differs after the value is restored.",
    }


def jsonl(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


class PatrolStoreTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.repo = root / "repo"
        self.repo.mkdir()
        self.logs = root / "logs"
        self.now = dt.datetime(2026, 11, 28, tzinfo=dt.timezone.utc)
        self.store = patrol.PatrolStore(self.repo, log_dir=self.logs, clock=lambda: self.now)

    def test_coverage_requires_receipt_and_advances_only_its_key(self):
        observation = {
            "target": "main", "input_class": "normal", "oid": digest("base"),
            "result": "PASS",
        }
        journal = self.store.root / "coverage.jsonl"
        with self.assertRaisesRegex(patrol.PatrolStoreError, "host_receipt_digest"):
            self.store.record_coverage(observation)
        with self.assertRaisesRegex(patrol.PatrolStoreError, "host_receipt_digest"):
            self.store.record_coverage({**observation, "host_receipt_digest": "unverified"})
        self.assertFalse(journal.exists())

        first = self.store.record_coverage({**observation, "host_receipt_digest": digest("first receipt")})
        for field, value in (("target", "next"), ("input_class", "empty"), ("oid", digest("next"))):
            self.store.record_coverage({**first, field: value})
        with journal.open("ab") as stream:
            stream.write(b'{"host_receipt_digest":')
        self.assertEqual(len(self.store.coverage_frontier()), 4)
        latest = self.store.record_coverage({
            **first, "result": "FAIL", "host_receipt_digest": digest("later receipt"),
        })
        frontier = self.store.coverage_frontier()
        self.assertEqual(frontier["main", "normal", observation["oid"]], latest)
        self.assertEqual(frontier["main", "empty", observation["oid"]]["result"], "PASS")
        self.assertEqual(len(jsonl(journal)), 5)

    def test_recover_ignores_projections_and_rebuilds_them(self):
        self.assertEqual(self.store.root, self.logs / "patrol" / telemetry_store.hash_repo(str(self.repo)))
        record = self.store.record_run("run-1", {"state": "finished"})
        run_file = self.store.root / "runs/run-1.json"
        issue = self.store.add_draft("run-1", finding())["issue"]
        draft = self.store.root / "basket/drafts" / f"{issue['issue_id']}.md"
        expected = draft.read_bytes()
        draft.unlink()
        run_file.write_text("{}", encoding="utf-8")
        (self.store.root / "state.json").write_text('{"open_drafts": 99}', encoding="utf-8")
        reopened = patrol.PatrolStore(self.repo, log_dir=self.logs)
        self.assertEqual(reopened.recover(), {"run_ids": ["run-1"], "coverage_count": 0, "open_drafts": 1})
        self.assertEqual(json.loads(run_file.read_text(encoding="utf-8")), record)
        self.assertEqual(draft.read_bytes(), expected)
        self.assertEqual(stat.S_IMODE(self.store.root.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(draft.stat().st_mode), 0o600)
        self.assertTrue((self.store.root / ".patrol.lock").is_file())
        with self.assertRaisesRegex(patrol.PatrolStoreError, "outside"):
            patrol.PatrolStore(self.repo, log_dir=self.repo / "logs")

    def test_fingerprint_uses_stable_identity_and_rejects_transient_coordinates(self):
        fingerprint = patrol.stable_fingerprint
        expected = digest("src/restore.py|restore|regression|result-preservation")
        self.assertEqual(fingerprint("./src//restore.py", "restore", "regression", "result-preservation"), expected)
        self.assertNotEqual(fingerprint("src/restore.py", "restore", "regression", "other-rule"), expected)
        self.assertEqual(
            fingerprint("src/server.py", "GET /items/{id}", "regression", "result-preservation"),
            digest("src/server.py|GET /items/{id}|regression|result-preservation"),
        )
        for path in ("/" + "tmp/probe.py", "C:/scratch/probe.py", "../src/restore.py",
                     ".task-tmp/probe.py", "src/restore.py:17", "src/restore.py#L17"):
            with self.subTest(path=path), self.assertRaises(patrol.PatrolStoreError):
                fingerprint(path, "restore", "regression", "result-preservation")
        with self.assertRaises(patrol.PatrolStoreError):
            fingerprint("src/restore.py", "/tmp/probe.py", "regression", "result-preservation")

    def test_suppression_ignores_slug_and_expires_on_content_change_or_ttl(self):
        report = finding()
        key = {field: report[field] for field in ("stable_rule_id", "norm_rel_path", "target_content_hash")}
        self.store.add_suppression(**key, ttl_days=2)
        alias = {**report, "norm_rel_path": "./src/restore.py", "slug": "renamed-by-model", "line": 42}
        self.assertEqual(self.store.add_draft("run-1", alias)["outcome"], "suppressed")
        self.assertTrue(self.store.is_suppressed(**key))

        updated = {**alias, "target_content_hash": digest("edited")}
        first = self.store.add_draft("run-1", updated)
        self.assertEqual(first["outcome"], "created")
        repeat = self.store.add_draft("run-2", {**updated, "slug": "another-name", "line": 65})
        self.assertEqual(repeat["outcome"], "seen")
        self.assertEqual(repeat["issue"]["issue_id"], first["issue"]["issue_id"])
        self.assertEqual(repeat["issue"]["seen_count"], 2)

        self.store.set_issue_status(first["issue"]["issue_id"], patrol.CLOSED)
        self.now += dt.timedelta(days=2)
        self.assertFalse(self.store.is_suppressed(**key))
        second = self.store.add_draft("run-2", alias)
        self.assertEqual(second["outcome"], "created")
        self.assertNotEqual(second["issue"]["issue_id"], first["issue"]["issue_id"])
        self.assertEqual(second["issue"]["fingerprint"], first["issue"]["fingerprint"])

    def test_concurrent_stores_share_run_and_open_draft_quotas(self):
        def admit(item):
            run_id, name = item
            store = patrol.PatrolStore(self.repo, log_dir=self.logs)
            return store.add_draft(run_id, finding(name))

        with ThreadPoolExecutor(max_workers=8) as workers:
            same_run = list(workers.map(admit, (("run-1", f"case-{n}") for n in range(20))))
            self.assertEqual(Counter(row["outcome"] for row in same_run), {
                "created": 5, "max_issues_per_run": 15,
            })
            inputs = ((f"run-{n + 2}", f"other-{n}") for n in range(20))
            other_runs = list(workers.map(admit, inputs))
            self.assertEqual(Counter(row["outcome"] for row in other_runs), {
                "created": 10, "max_open_drafts": 10,
            })
            issue = next(row["issue"] for row in same_run if row["outcome"] == "created")
            name = Path(issue["norm_rel_path"]).stem
            repeats = list(workers.map(admit, (("run-1", name) for _ in range(8))))
        self.assertTrue(all(row["outcome"] == "seen" for row in repeats))
        issues = self.store.read_issues()
        self.assertEqual(len(issues), 15)
        self.assertEqual(next(row["seen_count"] for row in issues if row["issue_id"] == issue["issue_id"]), 9)
        self.store.set_issue_status(issue["issue_id"], patrol.TRIAGED)
        self.assertEqual(admit(("run-1", "same-run"))["outcome"], "max_issues_per_run")
        self.assertEqual(admit(("new-run", "new-case"))["outcome"], "created")


if __name__ == "__main__":
    unittest.main()
