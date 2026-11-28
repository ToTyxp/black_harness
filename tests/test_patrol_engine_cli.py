"""Verify patrol orchestration through the unified CLI, with local fixture repositories."""

from contextlib import redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import plistlib
import shlex
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

PLUGIN = Path(__file__).resolve().parents[1] / "plugin"
sys.path[:0] = [str(PLUGIN), str(PLUGIN / "scripts"), str(PLUGIN / "runtime")]

import bbx
import bbx_patrol as patrol
import bbx_schema
from bbx_adapters import TurnResult
from guards import defaults, policy
import patrol_store
import plugin_hook


def turn(payload, *, session=None):
    raw = payload if isinstance(payload, str) else json.dumps(payload)
    return TurnResult(True, 0, "codex", session_id=session, raw_text=raw)


def probe_spec(name, *, path=None, runtime="python3", script="", args=(), field="exit_code", expected="0"):
    return dict(probe_id=name, target=path or f"{name}.py", input_class="empty-input", runtime=runtime,
                script=script, args=list(args),
                assertions=[dict(assertion_id="exit", field=field, expected=expected)])


def candidate(name):
    return dict(probe_id=name, assertion_id="exit", symbol_or_route="main", kind="regression",
                stable_rule_id="empty-input", title="Accept an empty input", summary="The empty input returns an error.")


def fingerprint(path):
    return patrol_store.stable_fingerprint(path, "main", "regression", "empty-input")


class PatrolEngineCLITests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory(prefix="patrol-engine-"))).resolve()
        self.repo = self.root / "repo"
        self.logs = self.root / "logs"
        self.home = self.root / "home"
        self.home.mkdir()
        self.enterContext(patch.dict(os.environ, {
            "HOME": str(self.home), "CODEX_BLACKBOX_LOG_DIR": str(self.logs),
            "CODEX_BLACKBOX_CONFIG_DIR": str(self.root / "config"),
        }))
        self.init_repo(self.repo)
        self.enterContext(patch.object(patrol, "_runtime_dependencies"))
        self.store = patrol_store.PatrolStore(self.repo)

    def init_repo(self, repo):
        repo.mkdir()
        self.git("init", "-q", "-b", "main", "--template=", repo=repo)
        self.git("config", "user.email", "fixture@example.invalid", repo=repo)
        self.git("config", "user.name", "Patrol Fixture", repo=repo)

    def git(self, *args, repo=None):
        return subprocess.run(["git", "-C", str(repo or self.repo), *args],
                              capture_output=True, check=True, text=True).stdout.strip()

    def commit(self, files):
        for name, source in files.items():
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(source, encoding="utf-8")
        self.git("add", "--all")
        self.git("commit", "-qm", "Fixture")
        return self.git("rev-parse", "HEAD")

    def cli(self, *argv, ok=True):
        stdout = StringIO()
        with redirect_stdout(stdout):
            code = bbx.main(list(map(str, argv)))
        result = json.loads(stdout.getvalue())
        self.assertEqual(code, 0 if ok else 1, result)
        self.assertEqual(result["ok"], ok, result)
        return result

    def patrol(self, *args, **kwargs):
        return self.cli("patrol", self.repo, *args, **kwargs)

    def hook(self, *args, identity="Root request"):
        command = shlex.join(["python3", "-B", str(PLUGIN / "runtime" / "bbx.py"), *map(str, args)])
        result = []

        def emit(value):
            result.append(value)
            raise SystemExit(0)

        with (patch.object(plugin_hook, "emit_json_and_exit", side_effect=emit),
              patch.object(plugin_hook, "safe_emit"), self.assertRaises(SystemExit)):
            plugin_hook.handle_pre_tool_use({
                "cwd": str(self.repo), "lastUserInput": identity,
                "toolCall": {"name": "run_command", "args": {"CommandLine": command}},
            })
        return result[0]["decision"]

    def shell_probe(self):
        """Run the host driver and pinned checkout machinery without nesting Seatbelt."""
        popen = subprocess.Popen

        def run(argv, *args, **kwargs):
            if str(argv[0]) == "/usr/bin/sandbox-exec":
                argv = argv[3:]
            return popen(argv, *args, **kwargs)

        return patch.object(subprocess, "Popen", side_effect=run)

    def test_empty_repository_and_offline_scheduled_runs_do_not_spend_budget(self):
        with patch.object(patrol.bbx_adapters, "run_review") as review:
            self.assertEqual(self.patrol("run")["status"], "SKIPPED_NO_COMMIT")
            self.assertEqual(self.patrol("list")["issues"], [])
            oid = self.commit({"main.py": "print(1)\n"})
            with (patch.object(patrol.bbx_adapters.socket, "create_connection", side_effect=ConnectionRefusedError),
                  patch.object(patrol.bbx_adapters, "record") as telemetry,
                  patch.object(patrol.telemetry_store, "append_event") as events):
                result = self.patrol("run", "--scheduled")
                self.assertEqual((result["status"], result["pinned_oid"]), ("SKIPPED_OFFLINE", oid))
                telemetry.assert_not_called()
                events.assert_not_called()
                review.assert_not_called()
            self.assertFalse(self.logs.exists())
            review.return_value = turn({"probes": [], "candidates": []})
            with patch.object(patrol.bbx_adapters, "check_proxy_health_silent", return_value={"ok": True}):
                self.assertEqual(self.patrol("run", "--scheduled")["status"], "COMPLETED")
                self.assertEqual(self.patrol("run", "--scheduled")["status"], "SKIPPED_OID_BUDGET")
                self.commit({"main.py": "print(2)\n"})
                self.assertEqual(self.patrol("run", "--scheduled")["status"], "SKIPPED_COOLDOWN")
                bbx_schema.set_workspace_pause(str(self.repo), True)
                self.assertEqual(self.patrol("run", "--scheduled")["status"], "SKIPPED_PAUSED")
            review.assert_called_once()

    def test_scheduled_open_draft_quota_precedes_proxy_and_model(self):
        self.commit({"main.py": "print(1)\n"})
        with (patch.object(defaults, "DEFAULT_PATROL_MAX_OPEN_DRAFTS", 0),
              patch.object(patrol.bbx_adapters, "check_proxy_health_silent") as preflight,
              patch.object(patrol.bbx_adapters, "run_review") as review):
            self.assertEqual(self.patrol("run", "--scheduled")["status"], "SKIPPED_DRAFT_LIMIT")
            preflight.assert_not_called()
            review.assert_not_called()
        self.assertFalse(self.logs.exists())

    def test_reject_malformed_explorer_and_skeptic_json(self):
        for index, raw in enumerate(("{broken", "{}", '{"probes":[],"probes":[],"candidates":[]}', '{"probes":[]}')):
            with self.subTest(raw=raw), patch.object(patrol.bbx_adapters, "run_review", return_value=turn(raw)) as review:
                self.commit({"main.py": f"print({index})\n"})
                self.assertIn("Invalid structured patrol output", self.patrol("run", ok=False)["detail"])
                review.assert_called_once()
        for raw in ("{broken", "{}", '{"verdicts":[{"fingerprint":"bad","verdict":"confirmed","evidence":"x"}]}'):
            with self.subTest(raw=raw), self.assertRaisesRegex(patrol.PatrolStoreError, "Invalid structured"):
                patrol._review_output(turn(raw), patrol.PATROL_SKEPTIC_SCHEMA)

    @unittest.skipUnless(sys.platform == "darwin", "Foundation probe runner requires macOS")
    def test_empty_or_broken_probe_resumes_once_with_the_same_session(self):
        session = str(uuid4())
        for first in ([], [probe_spec("syntax")]):
            with self.subTest(first=first), self.shell_probe():
                self.commit({"syntax.py": f"def incomplete{len(first)}(\n"})
                response = turn({"probes": first, "candidates": []}, session=session)
                with patch.object(patrol.bbx_adapters, "run_review", return_value=response) as review:
                    result = self.patrol("run")
                self.assertTrue(result["explorer_retried"], result)
                self.assertEqual(review.call_count, 2)
                retry = review.call_args.kwargs
                self.assertEqual(retry["session_id"], session)
                self.assertEqual(retry["checkout_oid"], result["pinned_oid"])
                if first:
                    self.assertIn("SCRIPT_SYNTAX_ERROR", retry["prompt_text"])
                    self.assertEqual(result["probe_results"], {"SCRIPT_SYNTAX_ERROR": 2})

    @unittest.skipUnless(sys.platform == "darwin", "Foundation probe runner requires macOS")
    def test_pinned_run_classifies_three_target_exit_one_pairs_and_manages_drafts(self):
        names = ("functional", "syntax", "dependency", "second")
        oid = self.commit({
            "functional.py": "raise SystemExit(1)\n",
            "syntax.py": "def incomplete(\n",
            "dependency.py": "import bbx_missing_fixture_dependency\n",
            "second.py": "raise SystemExit(1)\n",
        })
        probes = [probe_spec(name) for name in names]
        probes.append(probe_spec("alias", path="functional.py"))
        candidates = [candidate("alias"), *(candidate(name) for name in names[1:])]
        confirmed = {fingerprint("functional.py"), fingerprint("second.py")}
        attempts = {name: [] for name in names}
        original = patrol.bbx_git.run_patrol_probe_cmd

        def run_probe(repo, *, pinned_oid, probe_cmd, probe_script):
            self.assertEqual(pinned_oid, oid)
            raw = original(repo, pinned_oid=pinned_oid, probe_cmd=probe_cmd, probe_script=probe_script)
            argv = json.loads(shlex.split(probe_cmd)[3])
            name = Path(argv[-1]).stem
            attempts[name].append(raw["result"]["exit_code"])
            return raw

        def review(**kwargs):
            self.assertEqual(kwargs["checkout_oid"], oid)
            if kwargs["role"] == "patrol":
                self.assertIs(kwargs["output_schema"], patrol.PATROL_EXPLORER_SCHEMA)
                self.assertIn("functional.py", kwargs["prompt_text"])
                self.assertIn("empty inputs", kwargs["prompt_text"])
                self.commit({"functional.py": "raise SystemExit(0)\n"})
                return turn({"probes": probes, "candidates": candidates}, session=str(uuid4()))
            self.assertEqual(kwargs["role"], "reviewer")
            self.assertTrue(kwargs["readonly"])
            self.assertIs(kwargs["output_schema"], patrol.PATROL_SKEPTIC_SCHEMA)
            supplied = json.loads(kwargs["prompt_text"].splitlines()[-1])
            self.assertEqual(set(supplied), confirmed)
            for row in supplied.values():
                self.assertEqual(row["evidence"], {
                    "assertion_id": "exit", "field": "exit_code", "expected": "0", "observed": "1",
                })
                self.assertEqual(len(set(row["host_receipts"])), 2)
            return turn({"verdicts": [dict(fingerprint=key, verdict="confirmed", evidence="Pinned exit was unexpected.")
                                      for key in sorted(confirmed)]})

        with (self.shell_probe(), patch.object(patrol.bbx_git, "run_patrol_probe_cmd", side_effect=run_probe),
              patch.object(patrol.bbx_adapters, "run_review", side_effect=review) as model):
            result = self.patrol("run", "--focus", "empty inputs", "--effort", "low", "--model", "sol", "--json")
        self.assertEqual(result["status"], "COMPLETED", result)
        self.assertFalse(result["explorer_retried"])
        self.assertEqual(result["probe_results"], {"ASSERTION_FAILED": 2, "SCRIPT_SYNTAX_ERROR": 1, "MISSING_DEPENDENCY": 1})
        self.assertEqual({name: row[1:] for name, row in attempts.items()}, {name: [1, 1] for name in names})
        self.assertEqual(model.call_count, 2)
        for row in self.store.coverage_frontier().values():
            self.assertRegex(row["host_receipt_digest"], r"^[0-9a-f]{64}$")
            self.assertEqual(row["oid"], oid)

        rows = self.patrol("list", "--status", "VERIFIED_DRAFT")["issues"]
        issues = {row["norm_rel_path"]: row["issue_id"] for row in rows}
        self.assertEqual(set(issues), {"functional.py", "second.py"})
        issue = issues["functional.py"]
        self.assertEqual(self.patrol("show", "--issue", issue)["issue"]["status"], patrol_store.VERIFIED_DRAFT)
        handoff = self.patrol("handoff", "--issue", issue, "--note", "Preserve valid empty values")
        manifest, = json.loads(Path(handoff["manifest"]).read_text(encoding="utf-8"))
        self.assertEqual(manifest["objective"], "Preserve valid empty values")
        self.assertEqual(manifest["context_refs"], ["functional.py"])
        self.assertEqual(json.loads(manifest["disambiguation"])["pinned_oid"], oid)
        self.assertTrue(manifest["verify_cmd"].startswith("python3 -B -m unittest tests/"))

        with patch.object(patrol_store, "_run_gh", side_effect=["[]", "https://github.com/example/repo/issues/42"]) as gh:
            self.assertEqual(self.patrol("publish", "--issue", issue, "--github-repo", "example/repo")["github_issue_number"], 42)
            self.assertEqual(gh.call_count, 2)
        self.assertEqual(self.patrol("list", "--status=PUBLISHED")["issues"][0]["issue_id"], issue)

        dismissed = self.patrol("dismiss", "--issue", issues["second.py"], "--reason", "Accepted behavior",
                                "--note", "Local decision", "--ttl-days", "2")["issue"]
        self.assertEqual(dismissed["status"], patrol_store.CLOSED)
        self.assertTrue(self.store.is_suppressed(stable_rule_id=dismissed["stable_rule_id"],
                                                 norm_rel_path=dismissed["norm_rel_path"],
                                                 target_content_hash=dismissed["target_content_hash"]))

    def test_autopilot_publish_asks_and_mutations_are_coordinator_only(self):
        self.commit({"main.py": "print(1)\n"})
        issue = self.store.add_draft("fixture", {
            "norm_rel_path": "main.py", "symbol_or_route": "main", "kind": "regression",
            "stable_rule_id": "empty-input", "target_content_hash": "a" * 40,
            "title": "Check input", "summary": "The input is rejected.",
        })["issue"]["issue_id"]
        lock = f"[SUBAGENT_LOCK role=squad_lead task=fixture wt={self.root} repo={self.repo}]"
        publish = ("patrol", self.repo, "publish", "--issue", issue, "--github-repo", "example/repo")
        with patch.object(patrol_store, "_run_gh") as gh:
            for autopilot in (False, True):
                bbx_schema.set_workspace_autopilot(str(self.repo), autopilot)
                decision = self.hook(*publish)
                if decision == "allow":
                    self.cli(*publish)
                self.assertEqual(decision, "ask")
                self.assertEqual(self.hook(*publish, identity=lock), "deny")
            gh.assert_not_called()
        for args in (("list",), ("show", "--issue", issue), ("schedule", "--status")):
            self.assertEqual(self.hook("patrol", self.repo, *args, identity=lock), "allow")
        for args in (
            ("run", "--scheduled"), ("dismiss", "--issue", issue, "--reason", "Known"),
            ("handoff", "--issue", issue), ("schedule", "--enable", "--calendar", '{"Hour":4}'),
            ("schedule", "--disable"), ("schedule", "--status", "--disable"),
        ):
            self.assertEqual(self.hook("patrol", self.repo, *args, identity=lock), "deny")

    def test_review_mode_patrol_cannot_write_a_review_record(self):
        self.commit({"main.py": "print(1)\n"})
        prompt = self.root / "prompt.md"
        prompt.write_text("Review this.\n", encoding="utf-8")
        with patch.object(bbx, "run_review") as review:
            result = self.cli("review", self.repo, "--mode", "patrol", "--prompt", prompt, ok=False)
            self.assertEqual(result["reason"], "INVALID_ARGUMENTS")
            review.assert_not_called()
        self.assertFalse((self.repo / ".git" / "bbx" / "reviews").exists())

    def test_reproduction_rejects_changed_observations_missing_receipts_and_timeouts(self):
        self.commit({"main.py": "print(1)\n"})
        probe = probe_spec("main")
        payload = {"probes": [probe], "candidates": [candidate("main")]}

        def observed(code):
            return {"status": "OBSERVED", "exit_code": code, "target_invoked": True,
                    "phase": "target", "stdout": "", "stderr": ""}

        for detail in (observed(2), None, {"timed_out": True}):
            with self.subTest(detail=detail):
                self.commit({"counter.txt": repr(detail)})
                observations = iter((observed(1), observed(1), detail))

                def host(repo, *, pinned_oid, probe_cmd, probe_script):
                    result = next(observations)
                    if result == {"timed_out": True}:
                        return {"ok": False, "exit_code": 124, **result}
                    binding = shlex.split(probe_cmd)[-1]
                    return {"ok": True, "exit_code": 0, "result": {**result, "binding": binding} if result else None}

                with (patch.object(patrol.bbx_git, "run_patrol_probe_cmd", side_effect=host) as run,
                      patch.object(patrol.bbx_adapters, "run_review", return_value=turn(payload)) as model):
                    result = self.patrol("run")
                self.assertEqual(result["issue_ids"], [])
                self.assertEqual(run.call_count, 3)
                model.assert_called_once()

    def test_independent_launchd_calendars_and_failed_update_rollback(self):
        self.commit({"main.py": "print(1)\n"})
        linked = self.root / "linked"
        self.git("worktree", "add", "-qb", "linked", str(linked))
        other = self.root / "second repo"
        self.init_repo(other)
        first_command = ("patrol", self.repo, "schedule")
        other_command = ("patrol", other, "schedule")
        calendar = {"Hour": 4, "Minute": 10}
        with (patch.object(patrol.triage_mailer, "bootout_launchd_service") as bootout,
              patch.object(patrol, "_bootstrap") as bootstrap):
            self.assertFalse(self.cli(*first_command, "--status")["installed"])
            self.assertFalse((self.home / "Library").exists())
            first = self.cli(*first_command, "--enable", "--calendar", json.dumps(calendar))
            self.assertEqual(self.cli("patrol", linked, "schedule", "--status")["label"], first["label"])
            second = self.cli(*other_command, "--enable", "--calendar", '[{"Hour":8},{"Hour":20}]')
            self.assertNotEqual(first["label"], second["label"])
            first_plist, second_plist = Path(first["plist"]), Path(second["plist"])
            data = plistlib.loads(first_plist.read_bytes())
            self.assertEqual(data["StartCalendarInterval"], calendar)
            self.assertIs(data["RunAtLoad"], False)
            command = data["ProgramArguments"]
            self.assertEqual(command[2], str(self.home / policy.BBX_INSTALLED_PLUGIN[2:] / "runtime" / "bbx.py"))
            self.assertEqual(command[3:], ["patrol", str(self.repo), "run", "--scheduled"])
            second_bytes = second_plist.read_bytes()

            bootstrap.side_effect = [subprocess.CalledProcessError(1, ["launchctl"]), None]
            self.cli(*first_command, "--enable", "--calendar", '{"Hour":5}', ok=False)
            self.assertEqual(self.cli(*first_command, "--status")["calendar"], calendar)
            self.assertEqual(self.cli(*other_command, "--status")["calendar"], [{"Hour": 8}, {"Hour": 20}])
            self.assertFalse(self.cli(*first_command, "--disable")["installed"])
            self.assertTrue(bootout.call_args.args[0].endswith("/" + first["label"]))
            self.assertFalse(first_plist.exists())
            self.assertEqual(second_plist.read_bytes(), second_bytes)

    def test_inline_script_anchors_library_target_and_blocks_sandbox_or_empty_stdout_crashes(self):
        self.commit({
            "lib/calc.py": "def double(x):\n    return x + 1\n",
            "ops/nested.sh": "#!/bin/sh\necho 'sandbox_apply: Operation not permitted' >&2\nexit 71\n",
            "ops/crash.py": "import sys\nsys.stderr.write('boom\\n')\nsys.exit(1)\n",
        })
        inline = probe_spec(
            "calc", path="lib/calc.py", runtime="python3",
            script="import lib.calc as c\nprint(f'val={c.double(5)}')\n",
            field="stdout", expected="val=10\n",
        )
        nested = probe_spec("nested", path="ops/nested.sh", runtime="sh", field="stdout", expected="ok\n")
        crash = probe_spec("crash", path="ops/crash.py", runtime="python3", field="stdout", expected="ok\n")
        payload = {
            "probes": [inline, nested, crash],
            "candidates": [candidate("calc"), candidate("nested"), candidate("crash")],
        }
        verdicts = {"verdicts": [{"fingerprint": fingerprint("lib/calc.py"), "verdict": "confirmed", "evidence": "val=6 != val=10"}]}
        with patch.object(patrol.bbx_adapters, "run_review", side_effect=[turn(payload), turn(verdicts)]):
            result = self.patrol("run")
        self.assertEqual(result["probe_results"], {"ASSERTION_FAILED": 1, "SCRIPT_LAUNCH_ERROR": 2})
        self.assertEqual(len(result["issue_ids"]), 1)
        issue = self.patrol("show", "--issue", result["issue_ids"][0])["issue"]
        self.assertEqual(issue["norm_rel_path"], "lib/calc.py")
        repro = next(iter(result["reproduced"].values()))
        self.assertEqual(repro["evidence"]["observed"], "val=6\n")
        self.assertEqual(repro["evidence"]["expected"], "val=10\n")

    def test_node_inline_argv_respects_commonjs_vs_esm(self):
        cjs = probe_spec("cjs", path="lib/a.ts", runtime="node", script="const fs = require('node:fs'); console.log(1);")
        esm = probe_spec("esm", path="lib/a.ts", runtime="node", script="import fs from 'node:fs'; console.log(1);")
        self.assertNotIn("--input-type=module", patrol._probe_argv(cjs))
        self.assertIn("--input-type=module", patrol._probe_argv(esm))
