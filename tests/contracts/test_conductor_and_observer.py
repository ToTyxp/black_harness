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

from contracts.cli_contract import (
    BBX_SUBCOMMANDS,
    MCP_EXPOSED_SUBCOMMANDS,
    mcp_tool_name,
    parse_bbx_subcommand_args,
    validate_bbx_subcommand_options,
)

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


def _write_json(path, value):
    path.write_text(json.dumps(value), encoding="utf-8")


def _publish_atlas(steward, repo, *, enabled=True, delta=None):
    repo_hash = "repo_" + sha256(str(repo.resolve()).encode("utf-8")).hexdigest()[:12]
    atlas = steward / repo_hash / "atlas"
    version = "v1.deterministic"
    build = atlas / "builds" / version
    build.mkdir(parents=True)
    _write_json(steward / "registry.json", {"repos": {repo_hash: {"enabled": enabled}}})
    manifest = {
        "version_id": version,
        "head_oid": "a" * 40,
        "checked_oid": "b" * 40,
        "mode": "deterministic",
        "audit_path": f"builds/{version}/atlas.audit.json",
        "html_path": f"builds/{version}/atlas.html",
        "delta_html_path": f"builds/{version}/atlas.delta.html",
    }
    audit = {
        "summary": {"module_count": 1, "violation_count": 1, "wide_surface_count": 1},
        "modules": [{"module_id": "sample", "label": "样例", "export_count": 40, "flags": ["wide_surface"]}],
        "violations": [{"rule_id": "boundary", "subject_id": "sample"}],
    }
    _write_json(atlas / "current.json", manifest)
    _write_json(build / "atlas.audit.json", audit)
    (build / "atlas.html").write_text("<!doctype html><p>完整地图</p>", encoding="utf-8")
    if delta is not None:
        (build / "atlas.delta.html").write_text(delta, encoding="utf-8")
    return atlas, manifest, audit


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
        for path in CONDUCTOR.rglob("*"):
            if path.is_file():
                self.assertNotRegex(path.read_text(encoding="utf-8"),
                                    r"(?<![\w-])(?:child-create|batch-init|run-batch|stage|probe(?!=))\b",
                                    str(path))
        gemini = text["rules/GEMINI.md"]
        for anchor in ("Proceed", "force_ask", "invoke_subagent", "LEARNINGS.md", "`bbx_work`", "`agy_session`"):
            self.assertIn(anchor, gemini)
        self.assertNotIn("(Recommended)", gemini)
        workflows = text["rules/WORKFLOWS.md"]
        self.assertIn("BBX_RUNTIME_BIN", workflows)
        self.assertIn("零拷贝", workflows)
        squad = text["agents/bbx-squad-lead.md"]
        self.assertIn("`run_command`", squad)
        self.assertIn("`status --probe`", squad)
        self.assertIn("`reverify --auto-stage`", squad)
        self.assertIn("`pending_stage`", squad)
        self.assertNotRegex(squad, r"`bbx_\w+`")
        skill = text["skills/bbx-plan-max/SKILL.md"].split("## 核验后派工", 1)[1]
        for name, guide in (("GEMINI", gemini), ("WORKFLOWS", workflows), ("bbx-plan-max", skill)):
            with self.subTest(guide=name):
                self.assertRegex(guide, r"`merge-main`[^。\n]*`update-spec`[^。\n]*`ask`")
                self.assertRegex(guide, r"`git push`[^。\n]*`gc --apply`[^。\n]*发布脚本[^。\n]*`force_ask`")
                for command in ("git merge", "git rebase", "git reset"):
                    self.assertRegex(guide, rf"主控[^。\n]*`{command}`[^。\n]*`force_ask`")
                self.assertRegex(guide, r"多波次[^\n]*`feat/<slug>`[^\n]*中途禁止 `merge-main`")
                self.assertRegex(guide, r"`child_wt`[^\n]*确定性预检")
                self.assertRegex(guide, r"`/goal`[^\n]*输出审阅结果[^\n]*`feat/<slug>`[^\n]*跳过合并")
                self.assertIn("`verified_sha`", guide)
        for command in ("work", "exec", "merge-main"):
            self.assertIn(f"`{mcp_tool_name(command)}`", skill)
            self.assertIn(f"`bbx {command}`", skill)
        self.assertIn("`agy_session`", skill)
        for command in BBX_SUBCOMMANDS:
            if command in MCP_EXPOSED_SUBCOMMANDS:
                self.assertIn(f"`{mcp_tool_name(command)}` | `bbx {command}`", workflows)
            else:
                self.assertNotIn(f"`{mcp_tool_name(command)}`", workflows)
        exec_commands = set()
        multi_agent_modes = set()
        examples = set()
        work_examples = []
        for source in text.values():
            for line in source.splitlines():
                if not line.startswith(RUNTIME + " "):
                    continue
                _, command, *args = shlex.split(line)
                options, positionals = parse_bbx_subcommand_args(command, args)
                self.assertIsNotNone(options, line)
                self.assertIsNone(validate_bbx_subcommand_options(command, options, positionals=positionals), line)
                examples.add((command, frozenset(options)))
                if command in {"work", "exec"}:
                    self.assertEqual(options.get("--agy-session"), "<cid>")
                if command == "work":
                    work_examples.append(options)
                if command == "exec":
                    self.assertEqual(positionals, ["<child_wt>" if options["--sandbox"] == "cow" else "<repo>"])
                    self.assertIn("--prompt", options)
                    template = options["--instructions"].split("/")[-1]
                    self.assertIn(f"prompts/{template}", text)
                    exec_commands.add((options["--sandbox"], template))
                    if "--multi-agent" in options:
                        multi_agent_modes.add(options["--sandbox"])
        self.assertEqual(exec_commands, {
            ("cow", "CODE_REVIEW_PROMPT.md"), ("readonly", "PLAN_AUDIT_PROMPT.md"),
        })
        self.assertEqual(multi_agent_modes, {"cow", "readonly"})
        self.assertEqual({command for command, _ in examples}, set(BBX_SUBCOMMANDS))
        self.assertTrue(any("--intent" in opts and "--race" not in opts for opts in work_examples))
        self.assertTrue(any("--slices-file" in opts and "--verify-cmd" in opts for opts in work_examples))
        self.assertTrue(any(opts.get("--race") == "2" and json.loads(opts.get("--protect", "[]"))
                            for opts in work_examples))
        self.assertTrue({
            ("status", frozenset({"--probe", "--stats"})),
            ("reverify", frozenset({"--auto-stage"})),
            ("land-batch", frozenset({"--handoff"})),
            ("run", frozenset({"--rebase-target", "--auto-stage"})),
        }.issubset(examples))


class ObserverTests(unittest.TestCase):
    def _query(self, repo, logs, steward=None):
        args = ["--steward-dir", str(steward)] if steward is not None else []
        completed = subprocess.run(
            [sys.executable, "-B", str(SIDECAR / "ro_query.py"), "--repo", str(repo), "--log-dir", str(logs), *args],
            check=True, capture_output=True, text=True, timeout=10,
        )
        return json.loads(completed.stdout)

    def _html(self, repo, steward, variant, *args):
        return subprocess.run(
            [sys.executable, "-B", str(SIDECAR / "ro_query.py"), "--repo", str(repo),
             "--steward-dir", str(steward), "--atlas-html", variant, *args],
            capture_output=True, timeout=10,
        )

    def test_query_does_not_create_files_in_empty_workspace(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            before = _snapshot(root)
            self.assertEqual(self._query(root, root / "missing-logs", root / "missing-steward"), {
                "runs": [], "merges": [], "events": [], "atlas": None,
            })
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

    def test_query_reads_enabled_atlas_and_legacy_registry_without_mutation(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo, steward = root / "repo's workspace", root / "steward"
            repo.mkdir()
            atlas, manifest, audit = _publish_atlas(steward, repo)
            (steward / "registry.json").rename(steward / "repos.json")
            before = _snapshot(root)

            self.assertEqual(self._query(repo, root / "missing-logs", steward)["atlas"], {
                "version_id": manifest["version_id"], "head_oid": manifest["head_oid"],
                "checked_oid": manifest["checked_oid"], "mode": manifest["mode"], **audit,
                "reviews": {}, "html_available": True, "delta_available": False,
                "html_path": str(atlas / manifest["html_path"]),
                "steward_cmd": f"bbx-steward atlas {shlex.quote(str(repo))}",
            })
            latest = self._html(repo, steward, "latest", "--version", manifest["version_id"])
            self.assertEqual(latest.returncode, 0, latest.stderr)
            self.assertEqual(latest.stdout, (atlas / manifest["html_path"]).read_bytes())
            self.assertNotEqual(self._html(repo, steward, "delta").returncode, 0)
            self.assertEqual(_snapshot(root), before)

    def test_atlas_rejects_manifest_path_traversal_and_symlinks(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo, steward = root / "repo", root / "steward"
            repo.mkdir()
            atlas, manifest, _ = _publish_atlas(steward, repo)
            current = atlas / "current.json"
            build = atlas / "builds" / manifest["version_id"]
            (build / "linked.html").symlink_to(build / "atlas.html")
            (build / "linked-dir").symlink_to(build, target_is_directory=True)
            for changes in (
                {"version_id": ".."},
                {"html_path": f"builds/{manifest['version_id']}/../other/atlas.html"},
                {"html_path": str(build / "atlas.html")},
                {"html_path": "builds/other/atlas.html"},
                {"html_path": f"builds/{manifest['version_id']}/linked.html"},
                {"html_path": f"builds/{manifest['version_id']}/linked-dir/atlas.html"},
            ):
                with self.subTest(changes=changes):
                    _write_json(current, {**manifest, **changes})
                    before = _snapshot(root)
                    self.assertIsNone(self._query(repo, root / "missing-logs", steward)["atlas"])
                    html = self._html(repo, steward, "latest")
                    self.assertNotEqual(html.returncode, 0)
                    self.assertEqual(html.stdout, b"")
                    self.assertEqual(_snapshot(root), before)

    def test_atlas_raw_html_rejects_over_limit_and_non_utf8(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo, steward = root / "repo", root / "steward"
            repo.mkdir()
            atlas, manifest, _ = _publish_atlas(steward, repo)
            target = atlas / manifest["html_path"]
            for payload in (b"a" * (12 * 1024 * 1024 + 1), b"\xff"):
                target.write_bytes(payload)
                before = _snapshot(root)
                html = self._html(repo, steward, "latest")
                self.assertNotEqual(html.returncode, 0)
                self.assertEqual(html.stdout, b"")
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
                """printf '%s\\n' "$BBX_TEST_POOL_JSON"\n"""
            )
            fake_bbx.chmod(0o700)
            repo = root / "empty"
            repo.mkdir()
            steward = root / "steward"
            disabled = root / "disabled"
            disabled.mkdir()
            _publish_atlas(disabled, repo, enabled=False)
            delta = "<!doctype html><p>" + "架构增量🔎" * 220_000 + "</p>"
            _publish_atlas(steward, repo, delta=delta)
            self.assertGreater(len(delta.encode("utf-8")), 2.5 * 1024 * 1024)
            # A legacy enabled entry cannot override the disabled entry in the current registry.
            shutil.copyfile(steward / "registry.json", disabled / "repos.json")
            script = """
import assert from 'node:assert/strict';
import { pathToFileURL } from 'node:url';
import './main.mjs';
import { routes } from 'sidecar_sdk';

assert.deepEqual(routes.map(({ path, method }) => [path, method]), [
  ['/', 'GET'], ['/styles.css', 'GET'], ['/app.js', 'GET'],
  ['/api/status', 'POST'], ['/api/pool-live', 'POST'], ['/api/atlas-html', 'POST'],
]);
const route = (path) => routes.find((entry) => entry.path === path).handler;
const page = route('/')();
assert.match(page, /BBX Observer/);
assert.match(page, /frame-src 'self'; child-src 'self'/);
assert.match(page, /sandbox="allow-scripts" referrerpolicy="no-referrer"/);
assert.match(page, /id="live-turns-wrap" hidden/);
assert.match(route('/styles.css')().contentType, /^text\\/css/);
assert.match(route('/app.js')().body, /\\/api\\/pool-live/);
const getPool = (data) => {
  process.env.BBX_TEST_POOL_JSON = JSON.stringify(data);
  return route('/api/pool-live')();
};
const turn = {
  session_id: 'session-01', turn_id: 'turn.01', step_count: 0, elapsed_sec: 3.5,
  last_tool_kind: 'commandExecution', effort: 'high', subagent_spawns: 2, tok_per_sec: 10.25,
};
const { ok, pool } = await getPool({ pool: {
  running: true, active_turns: 2, private: '/private/pool',
  live_turns: [
    { ...turn, cwd: '/private/worktree', prompt: 'private text', input_tokens: 3000 },
    { session_id: '/private/session', turn_id: 'turn-02', step_count: '9', elapsed_sec: -1,
      last_tool_kind: '../private', effort: { path: '/secret' }, subagent_spawns: 3.5, tok_per_sec: null },
    'non-object', [], null, { cwd: '/private/only' },
  ],
} });
assert.equal(ok, true);
assert.equal(pool.running, true);
assert.equal(pool.active_turns, 2);
assert.equal('private' in pool, false);
assert.deepEqual(pool.live_turns, [turn, { turn_id: 'turn-02', tok_per_sec: null }]);
assert.deepEqual((await getPool({ running: false, active_turns: 0, live_turns: [] })).pool.live_turns, []);
assert.deepEqual((await getPool({ running: true })).pool.live_turns, []);
assert.deepEqual((await getPool({ running: true, live_turns: {} })).pool.live_turns, []);
const workspaceUri = pathToFileURL(process.argv[1]).href;
const getStatus = () => route('/api/status')({ workspaceUri });
const getHtml = route('/api/atlas-html');
const unavailable = { ok: false, error: 'ATLAS_HTML_UNAVAILABLE' };
const originalSteward = process.env.BBX_STEWARD_STATE_DIR;
process.env.BBX_STEWARD_STATE_DIR = process.argv[2];
assert.deepEqual(await getStatus(), { ok: true, status: { runs: [], merges: [], events: [], atlas: null } });
assert.deepEqual(await getHtml({ workspaceUri, variant: 'latest' }), unavailable);

process.env.BBX_STEWARD_STATE_DIR = originalSteward;
const { status } = await getStatus();
const versionId = status.atlas.version_id;
assert.equal(status.atlas.delta_available, true);
const result = await getHtml({ workspaceUri, variant: 'delta', versionId });
assert.equal(result.ok, true);
assert.equal(result.variant, 'delta');
assert.equal(result.versionId, versionId);
assert.equal(result.html, '<!doctype html><p>' + '架构增量🔎'.repeat(220_000) + '</p>');
assert.deepEqual(await getHtml({ workspaceUri, variant: 'delta', versionId: 'old' }), unavailable);
assert.deepEqual(await getHtml({ workspaceUri, variant: 'delta', versionId: '../v1' }), unavailable);
assert.deepEqual(await getHtml({ workspaceUri, variant: 'unsupported', versionId }), unavailable);
assert.deepEqual(await getHtml({ workspaceUri: 'https://example.invalid', variant: 'latest' }), unavailable);
"""
            before = _snapshot(root)
            result = subprocess.run(
                ["node", "--input-type=module", "-e", script, str(repo), str(disabled)], cwd=sidecar,
                env={**os.environ, "BBX_RUNTIME_BIN": str(fake_bbx), "BBX_LOG_DIR": str(root / "missing"),
                     "BBX_STEWARD_STATE_DIR": str(steward), "BBX_PYTHON": sys.executable},
                capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(_snapshot(root), before)
            self.assertFalse((root / "missing").exists())


if __name__ == "__main__":
    unittest.main()
