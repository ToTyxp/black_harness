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


if __name__ == "__main__":
    unittest.main()
