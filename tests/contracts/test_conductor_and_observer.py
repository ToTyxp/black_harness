"""Contract exams for the declarative conductor, observer, and standalone patrol."""

from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import runpy
import shlex
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from contracts import parse_bbx_subcommand_args

ROOT = Path(__file__).resolve().parents[2]
CONDUCTOR = ROOT / "boxes/conductor"
OBSERVER = ROOT / "boxes/observer_ui"
SIDECAR = OBSERVER / "sidecars/bbx_observer"
PATROL = ROOT / "boxes/exp_patrol"
RUNTIME = "~/.gemini/config/plugins/bbx-runtime/bin/bbx"


def _snapshot(root):
    return {
        path.relative_to(root): (path.lstat().st_mtime_ns, path.lstat().st_size)
        for path in [root, *root.rglob("*")]
    }


def _write_records(path, *records, tail=""):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row) + "\n" for row in records) + tail, encoding="utf-8")


def _git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True, timeout=10,
    ).stdout.strip()


class ConductorTests(unittest.TestCase):
    def test_declarative_plugin_and_current_cli_contract(self):
        manifest = json.loads((CONDUCTOR / "plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["name"], "bbx-conductor")
        self.assertEqual(list(CONDUCTOR.rglob("*.py")), [])
        self.assertFalse((CONDUCTOR / ".gitkeep").exists())
        required = (
            "rules/GEMINI.md", "rules/WORKFLOWS.md", "rules/REPO_HYGIENE.md",
            "agents/bbx-squad-lead.md", "skills/bbx-plan-max/SKILL.md",
            "prompts/CODE_REVIEW_PROMPT.md", "prompts/PLAN_AUDIT_PROMPT.md",
        )
        self.assertFalse((CONDUCTOR / "prompts/WORKER_AGENTS.md").exists())
        text = {name: (CONDUCTOR / name).read_text(encoding="utf-8") for name in required}
        self.assertTrue(all(content.strip() for content in text.values()))
        self.assertIn("Proceed", text["rules/GEMINI.md"])
        self.assertIn("invoke_subagent", text["rules/GEMINI.md"])
        self.assertIn("LEARNINGS.md", text["rules/GEMINI.md"])
        workflows = text["rules/WORKFLOWS.md"]
        self.assertIn("force_ask", workflows)
        self.assertIn("BBX_RUNTIME_BIN", workflows)
        exec_commands = set()
        for source in text.values():
            for line in source.splitlines():
                if not line.startswith(RUNTIME + " "):
                    continue
                _, command, *args = shlex.split(line)
                options, positionals = parse_bbx_subcommand_args(command, args)
                self.assertIsNotNone(options, line)
                if command == "exec":
                    self.assertEqual(positionals, ["<repo>"])
                    self.assertIn("--prompt", options)
                    template = options["--instructions"].split("/")[-1]
                    self.assertIn(f"prompts/{template}", text)
                    exec_commands.add((options["--sandbox"], template))
        self.assertEqual(exec_commands, {
            ("cow", "CODE_REVIEW_PROMPT.md"), ("readonly", "PLAN_AUDIT_PROMPT.md"),
        })


class ObserverTests(unittest.TestCase):
    def _query(self, repo, logs):
        completed = subprocess.run(
            [sys.executable, "-B", str(SIDECAR / "ro_query.py"), "--repo", str(repo), "--log-dir", str(logs)],
            check=True, capture_output=True, text=True, timeout=10,
        )
        return json.loads(completed.stdout)

    def test_query_does_not_create_files_in_empty_workspace(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            before = _snapshot(root)
            self.assertEqual(self._query(root, root / "missing-logs"), {"runs": [], "merges": [], "events": []})
            self.assertEqual(_snapshot(root), before)

    def test_query_reads_linked_worktree_ledgers_without_touching_mtimes(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo, linked, logs = root / "repo", root / "linked", root / "logs"
            repo.mkdir()
            _git(repo, "init", "-q")
            _git(repo, "-c", "user.name=Contract", "-c", "user.email=contract@example.invalid",
                 "commit", "--allow-empty", "-qm", "fixture")
            _git(repo, "worktree", "add", "-q", "--detach", str(linked))
            bbx = repo / ".git/bbx"
            _write_records(bbx / "runs" / "demo.jsonl",
                           {"type": "run_created", "target_ref": "refs/heads/feat/demo", "ts": "2026-01-01"},
                           {"type": "slice_staged", "ts": "2026-01-02"}, tail='{"type": "batch')
            run_json = bbx / "runs" / "modern.json"
            run_json.write_text(json.dumps({
                "run_id": "modern",
                "target_ref": "refs/heads/feat/modern",
                "goal": "Ship V10",
                "planned_slices": ["s1", "s2"],
                "slices": {"s1": {"staged_oid": "b" * 40}, "s2": {"staged_oid": None}},
                "ts": "2026-01-05",
            }))
            merge = bbx / "merges" / "demo.json"
            merge.parent.mkdir()
            merge.write_text(json.dumps({"verified_sha": "a" * 40, "merged_at": "2026-01-03"}))
            event_path = logs / "events/2026-01-03.jsonl"
            repo_hash = "repo_" + sha256(os.fsencode(repo)).hexdigest()[:12]
            _write_records(event_path,
                           {"repo_hash": repo_hash, "event_id": "older", "action": "probe"},
                           {"repo_hash": "repo_others", "event_id": "unrelated"},
                           {"repo_hash": repo_hash, "event_id": "newer", "action": "merge_main",
                            "local_only": {"raw_diag": "internal data"}}, tail='{"event_id": "torn"}')
            (event_path.parent / "2006-01-04.jsonl").symlink_to(event_path)
            before = _snapshot(root)

            status = self._query(linked, logs)

            self.assertEqual([row["run_id"] for row in status["runs"]], ["modern", "demo"])
            self.assertEqual(
                (status["runs"][0]["goal"], status["runs"][0]["staged_slices"], status["runs"][0]["total_slices"]),
                ("Ship V10", 1, 2),
            )
            self.assertEqual(status["runs"][1]["last_event"], "slice_staged")
            self.assertEqual(status["merges"], [{"verified_sha": "a" * 40, "merged_at": "2026-01-03"}])
            self.assertEqual(status["events"], [
                {"event_id": "newer", "action": "merge_main"}, {"event_id": "older", "action": "probe"},
            ])
            self.assertEqual(_snapshot(root), before)

    def test_sidecar_registers_read_only_routes_and_polls_runtime(self):
        self.assertEqual(json.loads((OBSERVER / "plugin.json").read_text())["name"], "bbx-observer")
        config = json.loads((SIDECAR / "sidecar.json").read_text())
        self.assertEqual(config["args"], ["main.mjs"])
        self.assertFalse(config["agent_permissions"]["allows_user_interactions"])
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            sidecar = root / "sidecar"
            shutil.copytree(SIDECAR, sidecar)
            sdk = sidecar / "node_modules/sidecar_sdk"
            sdk.mkdir(parents=True)
            (sdk / "package.json").write_text('{"type":"module","exports":"./index.js"}')
            (sdk / "index.js").write_text("""
export const routes = [];
export class SidecarApp {
  page(path, handler) { routes.push({path, handler, method: 'GET'}); }
  api(path, handler, method) { routes.push({path, handler, method}); }
  run() {}
}
export class Response {
  constructor(body, options) { Object.assign(this, { body, ...options }); }
}
""")
            fake_bbx = root / "runtime with spaces"
            fake_bbx.write_text(
                "#!/bin/sh\n"
                '[ "$#" -eq 2 ] && [ "$1" = status ] && [ "$2" = --pool ] || exit 1\n'
                """printf '%s\\n' '{"pool":{"running":true,"active_turns":2,"private":"hidden"}}'\n"""
            )
            fake_bbx.chmod(0o700)
            repo = root / "empty"
            repo.mkdir()
            script = """
import assert from 'node:assert/strict';
import { pathToFileURL } from 'node:url';
import './main.mjs';
import { routes } from 'sidecar_sdk';

assert.deepEqual(routes.map(({ path, method }) => [path, method]), [
  ['/', 'GET'], ['/styles.css', 'GET'], ['/app.js', 'GET'],
  ['/api/status', 'POST'], ['/api/pool-live', 'POST'],
]);
const route = (path) => routes.find((entry) => entry.path === path).handler;
assert.match(route('/')(), /BBX Observer/);
assert.match(route('/styles.css')().contentType, /^text\\/css/);
assert.match(route('/app.js')().body, /\\/api\\/pool-live/);
const { ok, pool } = await route('/api/pool-live')();
assert.equal(ok, true);
assert.equal(pool.running, true);
assert.equal(pool.active_turns, 2);
assert.equal('private' in pool, false);
const status = await route('/api/status')({ workspaceUri: pathToFileURL(process.argv[1]).href });
assert.deepEqual(status, { ok: true, status: { runs: [], merges: [], events: [] } });
"""
            before = _snapshot(repo)
            result = subprocess.run(
                ["node", "--input-type=module", "-e", script, str(repo)], cwd=sidecar,
                env={**os.environ, "BBX_RUNTIME_BIN": str(fake_bbx), "BBX_LOG_DIR": str(root / "missing")},
                capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(_snapshot(repo), before)
            self.assertFalse((root / "missing").exists())


class PatrolTests(unittest.TestCase):
    def test_storage_identity_coverage_quotas_and_recovery(self):
        store_api = runpy.run_path(str(PATROL / "patrol_store.py"))
        Store, StoreError = store_api["PatrolStore"], store_api["PatrolStoreError"]
        fingerprint = store_api["stable_fingerprint"]
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, logs = root / "repo", root / "state"
            repo.mkdir()
            now = datetime(2026, 1, 1, tzinfo=timezone.utc)
            store = Store(repo, log_dir=logs, max_issues_per_run=1, max_open_drafts=1, clock=lambda: now)
            self.assertIsNone(store.read_run("trial"))
            self.assertEqual(store.read_issues(), [])
            self.assertEqual(store.coverage_frontier(), {})
            self.assertFalse(logs.exists())
            with self.assertRaises(StoreError):
                Store(repo, log_dir=repo / "state")
            with self.assertRaises(StoreError):
                fingerprint("../outside", "", "contract", "rule")

            store.record_run("trial", {"status": "STARTED"})
            journal = store.root / "events.jsonl"
            with journal.open("ab") as stream:
                stream.write(b'{"run_id": "torn"}')
            self.assertEqual(store.read_run("trial")["status"], "STARTED")
            store.record_run("trial", {"status": "COMPLETED"})
            self.assertEqual(len(journal.read_text().splitlines()), 2)
            observation = {"target": "src/api.py", "input_class": "empty", "oid": "a" * 40,
                           "result": "PASS", "host_receipt_digest": "b" * 64}
            with self.assertRaises(StoreError):
                store.record_coverage({**observation, "host_receipt_digest": "invalid"})
            store.record_coverage(observation)
            later = store.record_coverage({**observation, "result": "FAIL"})
            self.assertEqual(store.coverage_frontier(), {("src/api.py", "empty", "a" * 40): later})

            finding = {"norm_rel_path": "src/api.py", "symbol_or_route": "GET /demo", "kind": "contract",
                       "stable_rule_id": "response-shape", "target_content_hash": "a" * 40,
                       "title": "Wrong response shape", "summary": "The response has no data key."}
            created = store.add_draft("trial", finding)
            self.assertEqual(created["outcome"], "created")
            issue = created["issue"]
            self.assertEqual(issue["fingerprint"], fingerprint("src/./api.py", "GET /demo", "contract", "response-shape"))
            repeat = store.add_draft("other", {**finding, "target_content_hash": "c" * 40})
            self.assertEqual((repeat["outcome"], repeat["issue"]["seen_count"]), ("seen", 2))
            other = {**finding, "stable_rule_id": "different"}
            self.assertEqual(store.add_draft("other", other)["outcome"], "max_open_drafts")
            store.set_issue_status(issue["issue_id"], "CLOSED")
            self.assertEqual(store.add_draft("trial", other)["outcome"], "max_issues_per_run")
            key = {field: finding[field] for field in ("stable_rule_id", "norm_rel_path", "target_content_hash")}
            store.add_suppression(**key, ttl_days=2)
            self.assertEqual(store.add_draft("other", finding)["outcome"], "suppressed")
            self.assertFalse(store.is_suppressed(**{**key, "target_content_hash": "c" * 40}))
            now += timedelta(days=2)
            self.assertFalse(store.is_suppressed(**key))

            projection = store.root / "runs/trial.json"
            projection.unlink()
            state = store.recover()
            self.assertEqual(state, {"run_ids": ["trial"], "coverage_count": 1, "open_drafts": 0})
            self.assertEqual(json.loads(projection.read_text()), store.read_run("trial"))
            draft = store.root / "basket/drafts" / f"{issue['issue_id']}.md"
            self.assertIn("Status: CLOSED", draft.read_text())
            self.assertEqual(list(repo.iterdir()), [])

    def test_cli_invokes_readonly_exec_for_explorer_and_skeptic(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, logs = root / "repo", root / "patrol-data"
            repo.mkdir()
            (repo / "api.py").write_text("def handler():\n    return {}\n")
            _git(repo, "init", "-q")
            _git(repo, "add", "api.py")
            _git(repo, "-c", "user.name=Contract", "-c", "user.email=contract@example.invalid",
                 "commit", "-qm", "fixture")
            oid = _git(repo, "rev-parse", "HEAD")
            fake = root / "fake bbx"
            fake.write_text("""#!/usr/bin/env python3
from pathlib import Path
import json
import sys

_, command, repo, *args = sys.argv
assert command == "exec"
flags = dict(zip(args[::2], args[1::2]))
assert set(flags) == {"--sandbox", "--instructions", "--prompt", "--out"}
assert flags["--sandbox"] == "readonly"
request = json.loads(Path(flags["--prompt"]).read_text())
assert len(request["pinned_oid"]) in (40, 64)
assert request["focus"] == "empty response"
template = Path(flags["--instructions"])
assert template.is_file()
if template.name == "PATROL_EXPLORER_PROMPT.md":
    result = {"candidates": [{
        "norm_rel_path": "api.py", "symbol_or_route": "handler", "kind": "contract",
        "stable_rule_id": "body", "title": "Missing response", "summary": "No data key",
        "evidence": "handler returns an empty object",
    }]}
else:
    assert template.name == "PATROL_SKEPTIC_PROMPT.md"
    fp, candidate = next(iter(request["candidates"].items()))
    assert len(candidate["target_content_hash"]) in (40, 64)
    result = {"verdicts": [{"fingerprint": fp, "verdict": "confirmed", "evidence": "No other return path"}]}
Path(flags["--out"]).write_text(json.dumps(result))
""")
            fake.chmod(0o700)
            before = _snapshot(repo)
            command = [sys.executable, "-B", str(PATROL / "patrol_cli.py"), str(repo), "--log-dir", str(logs)]
            env = {**os.environ, "BBX_RUNTIME_BIN": str(fake)}
            result = subprocess.run(
                [*command, "run", "--focus", "empty response"], env=env, check=True,
                capture_output=True, text=True, timeout=20,
            )
            run = json.loads(result.stdout)
            self.assertEqual((run["status"], run["pinned_oid"]), ("COMPLETED", oid))
            result = subprocess.run(
                [*command, "list"], env=env, check=True, capture_output=True, text=True, timeout=10,
            )
            issues = json.loads(result.stdout)["issues"]
            self.assertEqual([issue["issue_id"] for issue in issues], run["issue_ids"])
            self.assertEqual([issue["title"] for issue in issues], ["Missing response"])
            self.assertEqual(_snapshot(repo), before)


if __name__ == "__main__":
    unittest.main()
