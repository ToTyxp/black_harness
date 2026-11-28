"""Exercise the patrol journals and their host-facing contracts without live services."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import datetime as dt
import hashlib
import json
from pathlib import Path
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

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

    def test_publication_blocks_sensitive_allowlisted_fields_before_any_command(self):
        unsafe = (
            ("title", "Failure in /" + "Users/fixture/probe.py"),
            ("summary", "Path: %252F" + "home%252Ffixture%252Fprobe.py"),
            ("summary", "Token " + "ghp_" + "x" * 36),
            ("summary", "Authorization: Bearer " + "x" * 36),
            ("summary", 'client_secret="' + "fake-placeholder" + '"'),
            ("summary", "-----BEGIN " + "PRIVATE KEY-----"),
            ("summary", "First line\nExtra probe output"),
        )
        with patch.object(patrol.subprocess, "run") as run:
            for index, (field, value) in enumerate(unsafe):
                with self.subTest(field=field, index=index):
                    report = {**finding(f"unsafe-{index}"), field: value}
                    issue = self.store.add_draft(f"run-{index}", report)["issue"]
                    with self.assertRaisesRegex(patrol.PatrolStoreError, "GitHub output field"):
                        self.store.publish_issue_to_github(issue["issue_id"], "Owner/Repo")
            run.assert_not_called()

    def test_publication_allowlists_body_and_binds_created_number_to_repo(self):
        marker_like_text = "<!-- bbx-patrol-fp:caller-mark -->"
        report = {
            **finding(), "summary": f"Observed a different result. {marker_like_text}",
            "raw_probe_log": "Full native trace with /" + "home/fixture/diagnostic",
            "arbitrary": "Unapproved detail",
        }
        issue = self.store.add_draft("run-1", report)["issue"]
        with patch.object(patrol.subprocess, "run", side_effect=[
            subprocess.CompletedProcess([], 0, "[]"),
            subprocess.CompletedProcess([], 0, "https://github.com/owner/repo/issues/17\n"),
        ]) as run:
            self.assertEqual(self.store.publish_issue_to_github(issue["issue_id"], "Owner/Repo"), 17)
            argv_list, argv_create = (call.args[0] for call in run.call_args_list)
            self.assertEqual(argv_list[:5], ["gh", "issue", "list", "--repo", "github.com/owner/repo"])
            self.assertIn("all", argv_list)
            self.assertEqual(argv_create[:5], ["gh", "issue", "create", "--repo", "github.com/owner/repo"])
            self.assertEqual(argv_create[5], f"--title={report['title']}")
            body = argv_create[6].removeprefix("--body=")
            self.assertEqual(body.splitlines()[-1], f"<!-- bbx-patrol-fp:{issue['fingerprint']} -->")
            self.assertIn("src/restore.py", body)
            self.assertNotIn(marker_like_text, body)
            self.assertNotIn(report["raw_probe_log"], body)
            self.assertNotIn(report["arbitrary"], body)
            self.assertEqual(self.store.publish_issue_to_github(issue["issue_id"], "owner/repo"), 17)
            with self.assertRaisesRegex(patrol.PatrolStoreError, "different GitHub repository"):
                self.store.publish_issue_to_github(issue["issue_id"], "other/repo")
            self.assertEqual(run.call_count, 2)
        stored = self.store.read_issues()[0]
        self.assertEqual((stored["status"], stored["github_issue_number"]), (patrol.PUBLISHED, 17))

    def test_timed_out_create_reconciles_across_store_instances_without_recreating(self):
        issue = self.store.add_draft("run-1", finding())["issue"]
        issue_id = issue["issue_id"]
        marker = f"<!-- bbx-patrol-fp:{issue['fingerprint']} -->"
        remote = [{"number": 42, "body": f"A matching report.\n\n{marker}\n"}]
        with patch.object(patrol.subprocess, "run", side_effect=[
            subprocess.CompletedProcess([], 0, "[]"),
            subprocess.TimeoutExpired(["gh", "issue", "create"], timeout=1),
            subprocess.CompletedProcess([], 0, "[]"),
            subprocess.CompletedProcess([], 0, json.dumps(remote)),
        ]) as run:
            with self.assertRaisesRegex(patrol.PatrolStoreError, "create timed out"):
                self.store.publish_issue_to_github(issue_id, "owner/repo", timeout=1)
            reopened = patrol.PatrolStore(self.repo, log_dir=self.logs)
            with self.assertRaisesRegex(patrol.PatrolStoreError, "different GitHub repository"):
                reopened.publish_issue_to_github(issue_id, "different/repo")
            with self.assertRaisesRegex(patrol.PatrolStoreError, "pending reconciliation"):
                reopened.publish_issue_to_github(issue_id, "owner/repo")
            self.assertEqual(reopened.publish_issue_to_github(issue_id, "owner/repo"), 42)
            self.assertEqual(reopened.publish_issue_to_github(issue_id, "owner/repo"), 42)
            self.assertEqual([call.args[0][2] for call in run.call_args_list], ["list", "create", "list", "list"])
        events = jsonl(self.store.root / "basket/issues.jsonl")
        self.assertEqual([event["action"] for event in events], ["created", "publish_pending", "published"])
        self.assertEqual(events[-1]["github_issue_number"], 42)

    def test_invalid_or_incomplete_remote_listing_cannot_trigger_creation(self):
        issue_id = self.store.add_draft("run-1", finding())["issue"]["issue_id"]
        for output, reason in (("not JSON", "invalid JSON"), ('[{"number": 1}]', "invalid issue"),
                               ('[{"number": 1, "body": ""}]', "limit reached")):
            with (
                self.subTest(reason=reason),
                patch.object(patrol, "_GITHUB_LIST_LIMIT", 1),
                patch.object(patrol.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, output)) as run,
            ):
                with self.assertRaisesRegex(patrol.PatrolStoreError, reason):
                    self.store.publish_issue_to_github(issue_id, "owner/repo")
                run.assert_called_once()
                self.assertEqual(run.call_args.args[0][2], "list")


if __name__ == "__main__":
    unittest.main()
