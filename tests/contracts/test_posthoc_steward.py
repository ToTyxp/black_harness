"""Tier-1 contract exams for decoupled post-hoc stewardship (dead-code ratchet, patrol, doc archival, triage, CLI)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import plistlib
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest

from assembly.container import RuntimeContainer
from assembly.runtime_hook import main as hook_main
from boxes.fact_ledger import FactLedger
from boxes.posthoc_steward import (
    CLOSED,
    PatrolStore,
    PatrolStoreError,
    StewardWorkspace,
    repo_hash_for_path,
    stable_fingerprint,
)
from boxes.posthoc_steward.cli import STEWARD_LAUNCHD_LABEL, main as steward_cli_main
from boxes.posthoc_steward.doc_archiver import dehydrate_session, validate_note_draft
from boxes.security_guard import SecurityGuard
from contracts.ledger_contract import FactEventInput


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        timeout=15,
    ).stdout.strip()


def _init_git_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "Contract Tester")
    _git(repo, "config", "user.email", "tester@example.invalid")
    return repo_hash_for_path(repo)


def _commit_all(repo: Path, message: str = "chore: update") -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "--allow-empty", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


class _StubContainer:
    def __init__(self, ledger: FactLedger) -> None:
        self.guard = SecurityGuard()
        self.ledger = ledger
        self.occ = type("_Occ", (), {"matches_slice_worktree": staticmethod(lambda *_a: False)})()


class PosthocStewardContractTests(unittest.TestCase):
    def test_patrol_store_journals_quotas_suppressions_and_recovery(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, state = root / "repo", root / "steward-state"
            repo.mkdir()
            now = datetime(2026, 6, 1, tzinfo=timezone.utc)
            store = PatrolStore(repo, log_dir=state, max_issues_per_run=1, max_open_drafts=1, clock=lambda: now)
            self.assertIsNone(store.read_run("trial"))
            self.assertEqual(store.read_issues(), [])
            self.assertEqual(store.coverage_frontier(), {})
            self.assertFalse(state.exists())
            with self.assertRaises(PatrolStoreError):
                PatrolStore(repo, log_dir=repo / "inside")
            with self.assertRaises(PatrolStoreError):
                stable_fingerprint("../escape", "", "simplification", "air-field")

            store.record_run("trial", {"status": "STARTED"})
            journal = store.root / "events.jsonl"
            with journal.open("ab") as stream:
                stream.write(b'{"run_id": "torn"')
            self.assertEqual(store.read_run("trial")["status"], "STARTED")
            store.record_run("trial", {"status": "COMPLETED"})
            self.assertEqual(len(journal.read_text(encoding="utf-8").splitlines()), 2)

            obs = {
                "target": "src/api.py",
                "input_class": "empty",
                "oid": "a" * 40,
                "result": "PASS",
                "host_receipt_digest": "b" * 64,
            }
            store.record_coverage(obs)
            later = store.record_coverage({**obs, "result": "FAIL"})
            self.assertEqual(store.coverage_frontier(), {("src/api.py", "empty", "a" * 40): later})

            finding = {
                "norm_rel_path": "src/api.py",
                "symbol_or_route": "has_unused",
                "kind": "simplification",
                "stable_rule_id": "speculative-crud",
                "target_content_hash": "a" * 40,
                "title": "Dead speculative CRUD method",
                "summary": "No production caller invokes has_unused.",
            }
            created = store.add_draft("trial", finding)
            self.assertEqual(created["outcome"], "created")
            issue = created["issue"]
            repeat = store.add_draft("other", {**finding, "target_content_hash": "c" * 40})
            self.assertEqual((repeat["outcome"], repeat["issue"]["seen_count"]), ("seen", 2))
            self.assertEqual(store.add_draft("other", {**finding, "stable_rule_id": "other"})["outcome"], "max_open_drafts")
            store.set_issue_status(issue["issue_id"], CLOSED)
            self.assertEqual(store.add_draft("trial", {**finding, "stable_rule_id": "other"})["outcome"], "max_issues_per_run")

            store.add_suppression(
                stable_rule_id="speculative-crud",
                norm_rel_path="src/api.py",
                target_content_hash="a" * 40,
                ttl_days=2,
            )
            self.assertEqual(store.add_draft("run2", finding)["outcome"], "suppressed")
            now += timedelta(days=2)
            self.assertFalse(
                store.is_suppressed(
                    stable_rule_id="speculative-crud",
                    norm_rel_path="src/api.py",
                    target_content_hash="a" * 40,
                )
            )
            (store.root / "runs/trial.json").unlink()
            recovered = store.recover()
            self.assertEqual(recovered["open_drafts"], 0)
            self.assertEqual(list(repo.iterdir()), [])

    def test_stop_and_merge_main_hooks_emit_normalized_session_pointers(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            real_repo = root / "real-repo"
            real_repo.mkdir()
            link_repo = root / "symlink-repo"
            link_repo.symlink_to(real_repo, target_is_directory=True)
            brain_dir = root / "brain" / "conv-plan-01"
            logs_dir = brain_dir / ".system_generated" / "logs"
            logs_dir.mkdir(parents=True)
            t_path = logs_dir / "transcript.jsonl"
            t_path.write_text('{"step_index":0,"type":"USER_INPUT","content":"hello"}\n', encoding="utf-8")

            ledger = FactLedger(root / "ledger")
            rt = _StubContainer(ledger)  # type: ignore[arg-type]

            # 1. task.md / walkthrough.md alone MUST NOT trigger Stop pointer
            (brain_dir / "task.md").write_text("# Task\n", encoding="utf-8")
            (brain_dir / "walkthrough.md").write_text("# Walkthrough\n", encoding="utf-8")
            rc = hook_main(
                ["--event", "Stop"],
                stdin_text=json.dumps({
                    "conversationId": "conv-plan-01",
                    "workspacePaths": [str(link_repo)],
                    "transcriptPath": str(t_path),
                    "artifactDirectoryPath": str(brain_dir),
                    "lastUserInput": "fix typo",
                }),
                container=rt,  # type: ignore[arg-type]
            )
            self.assertEqual(rc, 0)
            self.assertEqual(ledger.read_local_session_pointers()[0], ())

            # 2. /grill-me or implementation_plan.md triggers Stop once (deduplicated & realpath-normalized)
            (brain_dir / "implementation_plan.md").write_text("# Plan\n", encoding="utf-8")
            for _ in range(2):
                hook_main(
                    ["--event", "Stop"],
                    stdin_text=json.dumps({
                        "conversationId": "conv-plan-01",
                        "workspacePaths": [str(link_repo)],
                        "transcriptPath": str(t_path),
                        "lastUserInput": "looks good",
                    }),
                    container=rt,  # type: ignore[arg-type]
                )
            ptrs, _ = ledger.read_local_session_pointers()
            self.assertEqual(len(ptrs), 1)
            self.assertEqual(ptrs[0].repo_hash, repo_hash_for_path(real_repo))
            self.assertEqual(ptrs[0].artifact_dir, str(brain_dir))

            # 3. merge-main PostToolUse records session pointer even when CLI preflight_event_id already exists
            cli_evt = ledger.append_event(
                FactEventInput("worktree_occ", "merge_main", 0, workspace=str(real_repo), repo=str(real_repo))
            )
            hook_main(
                ["--event", "PostToolUse"],
                stdin_text=json.dumps({
                    "conversationId": "conv-merge-02",
                    "workspacePaths": [str(link_repo)],
                    "transcriptPath": str(t_path),
                    "toolCall": {
                        "name": "run_command",
                        "args": {
                            "CommandLine": f"bbx merge-main {link_repo} feat/x {'a' * 40}"
                        },
                    },
                    "toolResult": {"output": json.dumps({"ok": True, "preflight_event_id": str(cli_evt)})},
                }),
                container=rt,  # type: ignore[arg-type]
            )
            ptrs2, _ = ledger.read_local_session_pointers(repo_hash=repo_hash_for_path(real_repo))
            self.assertEqual([p.conversation_id for p in ptrs2], ["conv-plan-01", "conv-merge-02"])

    def test_zero_day_dead_code_ratchet_python_edges_and_sandboxed_knip(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo = root / "app-repo"
            _init_git_repo(repo)
            state_dir = root / "steward"
            ledger = FactLedger(root / "ledger")

            # Seed repo with:
            # - extensionless Python hook importing sibling helper.py (must NOT be flagged orphan)
            # - -m daemon module (must NOT be flagged orphan)
            # - Protocol class only imported by test (must NOT be flagged test-only)
            # - 1 existing legacy unused function (must be frozen in 0-day baseline!)
            (repo / "hooks").mkdir()
            (repo / "hooks/pre-commit").write_text("#!/usr/bin/env python3\nfrom helper import check\ncheck()\n", encoding="utf-8")
            (repo / "hooks/pre-commit").chmod(0o755)
            (repo / "hooks/helper.py").write_text("def check():\n    return True\n", encoding="utf-8")

            (repo / "pkg").mkdir()
            (repo / "pkg/__init__.py").write_text("from .core import run_app\n__all__ = ['run_app']\n", encoding="utf-8")
            (repo / "pkg/ports.py").write_text(
                "from typing import Protocol\nclass StorePort(Protocol):\n    def save(self) -> None: ...\n",
                encoding="utf-8",
            )
            (repo / "pkg/daemon_mod.py").write_text("def serve():\n    return 1\nif __name__ == '__main__':\n    serve()\n", encoding="utf-8")
            (repo / "pkg/core.py").write_text(
                "import subprocess\n"
                "def run_app():\n"
                "    subprocess.run(['python3', '-m', 'pkg.daemon_mod'])\n"
                "def legacy_dead_fn():\n"
                "    return 42\n",
                encoding="utf-8",
            )
            (repo / "main.py").write_text("from pkg import run_app\nif __name__ == '__main__':\n    run_app()\n", encoding="utf-8")
            (repo / "tests").mkdir()
            (repo / "tests/test_ports.py").write_text("from pkg.ports import StorePort\nassert StorePort\n", encoding="utf-8")

            # Also add JS package with a fake local node_modules/.bin/knip verifying no cache write-through to repo
            (repo / "package.json").write_text('{"name":"demo","main":"index.js"}\n', encoding="utf-8")
            (repo / "index.js").write_text("export const live = 1;\n", encoding="utf-8")
            (repo / "orphan.js").write_text("export const deadJs = 2;\n", encoding="utf-8")
            (repo / ".gitignore").write_text("node_modules/\n", encoding="utf-8")
            nm_bin = repo / "node_modules/.bin"
            nm_bin.mkdir(parents=True)
            fake_knip = nm_bin / "knip"
            fake_knip.write_text(
                "#!/usr/bin/env python3\n"
                "import json, pathlib\n"
                f"repo_cache = pathlib.Path({str(repo / 'node_modules/.cache')!r})\n"
                "try:\n"
                "    repo_cache.mkdir(parents=True, exist_ok=True)\n"
                "    (repo_cache / 'wrote').write_text('bad')\n"
                "except OSError:\n"
                "    pass\n"
                'print(json.dumps({"files": ["orphan.js"], "issues": []}))\n',
                encoding="utf-8",
            )
            fake_knip.chmod(0o755)
            _commit_all(repo, "feat: initial seed")

            # 0-day enable freezes existing debt (legacy_dead_fn + orphan.js = 2 items, zero errors!)
            self.assertEqual(steward_cli_main(["--state-dir", str(state_dir), "enable", str(repo)], ledger=ledger), 0)
            self.assertFalse((repo / "node_modules/.cache/wrote").exists())
            ws = StewardWorkspace(state_dir)
            base_inv, _ = ws.load_dead_code_baseline(repo)
            self.assertEqual(set(base_inv.keys()), {"orphan.js", "pkg/core.py"})

            # Introduce a NEW test-only zombie export -> immediately caught by ratchet!
            (repo / "pkg/core.py").write_text(
                (repo / "pkg/core.py").read_text(encoding="utf-8") + "\ndef only_called_by_test():\n    return 99\n",
                encoding="utf-8",
            )
            (repo / "tests/test_ports.py").write_text(
                "from pkg.ports import StorePort\nfrom pkg.core import only_called_by_test\nassert StorePort and only_called_by_test()\n",
                encoding="utf-8",
            )
            _commit_all(repo, "feat: add zombie test-only function")

            steward_cli_main(["--state-dir", str(state_dir), "run-once", "--no-llm"], ledger=ledger)
            digests = list((state_dir / "digests").glob("*.md"))
            self.assertEqual(len(digests), 1)
            self.assertIn("test-only-export", digests[0].read_text(encoding="utf-8"))
            self.assertIn("only_called_by_test", digests[0].read_text(encoding="utf-8"))

            # Retire BOTH new zombie function AND legacy_dead_fn -> baseline auto-prunes downward!
            (repo / "pkg/core.py").write_text(
                "import subprocess\ndef run_app():\n    subprocess.run(['python3', '-m', 'pkg.daemon_mod'])\n",
                encoding="utf-8",
            )
            (repo / "tests/test_ports.py").write_text("from pkg.ports import StorePort\nassert StorePort\n", encoding="utf-8")
            _commit_all(repo, "refactor: delete dead functions")
            steward_cli_main(["--state-dir", str(state_dir), "run-once", "--no-llm"], ledger=ledger)
            pruned_inv, _ = ws.load_dead_code_baseline(repo)
            self.assertEqual(set(pruned_inv.keys()), {"orphan.js"})

    def test_transcript_dehydration_distillation_gate_and_transactional_apply(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo = root / "doc-repo"
            r_hash = _init_git_repo(repo)
            # Install real check_docs_and_notes gate in target repo to verify delegation & rollback
            checks_dst = repo / "scripts/checks"
            checks_dst.mkdir(parents=True)
            repo_src = Path(__file__).resolve().parents[2]
            for mod_name in ("check_docs_and_notes.py", "docs_history.py", "markdown_sources.py", "ratchet.py"):
                (checks_dst / mod_name).write_text((repo_src / "scripts/checks" / mod_name).read_text(encoding="utf-8"), encoding="utf-8")
            (repo / "doc-budgets.json").write_text('{"README.md": {"max_lines": 50}}\n', encoding="utf-8")
            (repo / "README.md").write_text("# Doc Repo\n", encoding="utf-8")
            old_note = repo / ".agents/notes/implemented/architecture/2026-11-01-old-design.md"
            old_note.parent.mkdir(parents=True)
            old_note.write_text(
                "# Old Design\n\nStatus: implemented\n\n## Decision\n\nKeep old design.\n\n## Alternatives considered\n\n- None.\n",
                encoding="utf-8",
            )
            _commit_all(repo, "chore: init repo with doc gate")

            # Build realistic transcript.jsonl with truncated_fields + JSON-encoded ask_question + GENERIC answer
            brain = root / "brain/conv-abcd1234"
            logs = brain / ".system_generated/logs"
            logs.mkdir(parents=True)
            t_compact = logs / "transcript.jsonl"
            t_full = logs / "transcript_full.jsonl"
            step0_trunc = {
                "step_index": 0,
                "type": "USER_INPUT",
                "created_at": "2026-12-02T02:00:00Z",
                "content": "<USER_REQUEST>\ntruncated...\n</USER_REQUEST>",
                "truncated_fields": ["content"],
            }
            step0_full = {
                "step_index": 0,
                "type": "USER_INPUT",
                "created_at": "2026-12-02T02:00:00Z",
                "content": "<USER_REQUEST>\n/plan /grill-me FULL_HYDRATED_REQUIREMENT_MARKER\n</USER_REQUEST><ADDITIONAL_METADATA>noise</ADDITIONAL_METADATA>",
            }
            step1_q = {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-02T02:05:00Z",
                "tool_calls": [{
                    "name": "ask_question",
                    "args": {"questions": json.dumps([{"question": "Decouple post-hoc?", "options": ["(Recommended) Yes", "No"]}])},
                }],
            }
            step2_a = {
                "step_index": 2,
                "type": "GENERIC",
                "created_at": "2026-12-02T02:06:00Z",
                "content": "Created At: ...\nA1: (Recommended) Yes",
            }
            t_compact.write_text(
                "\n".join(json.dumps(x) for x in (step0_trunc, step1_q, step2_a)) + '\n{"torn":',
                encoding="utf-8",
            )
            t_full.write_text("\n".join(json.dumps(x) for x in (step0_full, step1_q, step2_a)) + "\n", encoding="utf-8")
            (brain / "implementation_plan.md").write_text("# Approved Plan\n\nDecouple everything.\n", encoding="utf-8")

            first_date, digest_md = dehydrate_session(repo, "conv-abcd1234", t_compact, brain)
            self.assertEqual(first_date, "2026-12-02")
            self.assertIn("FULL_HYDRATED_REQUIREMENT_MARKER", digest_md)
            self.assertNotIn("noise", digest_md)
            self.assertIn("Decouple post-hoc?", digest_md)
            self.assertIn("A1: (Recommended) Yes", digest_md)

            # Set mtime to 10 minutes ago -> without --flush-sessions, 30-min idle guard MUST skip active session!
            recent_ts = time.time() - 600
            for f in (t_compact, t_full, brain / "implementation_plan.md"):
                os.utime(f, (recent_ts, recent_ts))

            ledger = FactLedger(root / "ledger")
            ledger.append_event(
                FactEventInput(
                    "runtime_hook",
                    "stop_check",
                    0,
                    workspace=str(repo),
                    repo=str(repo),
                    conversation_id="conv-abcd1234",
                    transcript_path=str(t_compact),
                    raw_diag=str(brain),
                    preflight_event_id="plan_sess_conv-abcd1234",
                )
            )

            # Fake bbx runtime supporting `probe` and readonly `exec` for DOC_DISTILL_PROMPT.md & PATROL
            fake_bbx = root / "fake_bbx.py"
            fake_bbx.write_text(
                "#!/usr/bin/env python3\n"
                "import json, pathlib, sys\n"
                "cmd = sys.argv[1]\n"
                "if cmd == 'probe':\n"
                "    print(json.dumps({'ok': True}))\n"
                "    sys.exit(0)\n"
                "assert cmd == 'exec'\n"
                "flags = dict(zip(sys.argv[3::2], sys.argv[4::2]))\n"
                "inst = pathlib.Path(flags['--instructions']).name\n"
                "req = json.loads(pathlib.Path(flags['--prompt']).read_text())\n"
                "if inst == 'DOC_DISTILL_PROMPT.md':\n"
                "    assert 'FULL_HYDRATED_REQUIREMENT_MARKER' in req['session_digest']\n"
                "    out = {\n"
                "        'outcome': 'stage_notes',\n"
                "        'reason': 'new architecture replaces old design',\n"
                "        'new_notes': [{\n"
                "            'state': 'implemented',\n"
                "            'category': 'architecture',\n"
                "            'filename': '2026-12-02-posthoc-decouple.md',\n"
                "            'content': '# Posthoc Decouple\\n\\nStatus: implemented\\n\\n## Decision\\n\\nKeep post-hoc checks outside `README.md` main flow in `~/.local/state/bbx/`.\\n\\n## Alternatives considered\\n\\n- Inline hook parsing: rejected due to latency.\\n'\n"
                "        }],\n"
                "        'archive_moves': [{\n"
                "            'source_rel_path': '.agents/notes/implemented/architecture/2026-11-01-old-design.md',\n"
                "            'archive_note': 'Superseded by posthoc decouple.'\n"
                "        }]\n"
                "    }\n"
                "elif inst == 'PATROL_EXPLORER_PROMPT.md':\n"
                "    out = {'candidates': [{'norm_rel_path': 'README.md', 'symbol_or_route': '', 'kind': 'simplification', 'stable_rule_id': 'air-field', 'title': 'Redundant flag', 'summary': 'Remove dead flag.', 'evidence': 'Line 1'}]}\n"
                "else:\n"
                "    fp = next(iter(req['candidates']))\n"
                "    out = {'verdicts': [{'fingerprint': fp, 'verdict': 'confirmed', 'evidence': 'Verified'}]}\n"
                "pathlib.Path(flags['--out']).write_text(json.dumps(out))\n"
                "print(json.dumps({'ok': True}))\n",
                encoding="utf-8",
            )
            fake_bbx.chmod(0o755)

            state_dir = root / "steward"
            old_env = os.environ.get("BBX_RUNTIME_BIN")
            os.environ["BBX_RUNTIME_BIN"] = str(fake_bbx)
            try:
                steward_cli_main(["--state-dir", str(state_dir), "enable", str(repo)], ledger=ledger)
                # Active session (<30m) is NOT prematurely truncated
                steward_cli_main(["--state-dir", str(state_dir), "run-once"], ledger=ledger)
                self.assertEqual(list((state_dir / r_hash / "archive/sessions").glob("*.md")), [])

                # Flush sessions + force patrol + capture SMTP email
                sent_emails: list[tuple[str, str]] = []
                cfg_dir = root / "cfg"
                cfg_dir.mkdir(mode=0o700)
                env_file = cfg_dir / "steward.env"
                env_file.write_text("BBX_SMTP_HOST=smtp.example.invalid\nBBX_SMTP_TO=ops@example.invalid\n", encoding="utf-8")
                os.chmod(env_file, 0o600)
                os.environ["CODEX_BLACKBOX_CONFIG_DIR"] = str(cfg_dir)

                # Also record 2 runtime anomalies to verify triage + postmortem draft + path-free email
                for _ in range(2):
                    ledger.append_event(
                        FactEventInput(
                            "runtime_hook",
                            "pre_tool_deny",
                            1,
                            is_anomaly=True,
                            anomaly_type="HOOK_FAIL_CLOSED",
                            workspace=str(repo),
                            repo=str(repo),
                            raw_diag=f"secret_path={repo}/private.key",
                        )
                    )

                steward_cli_main(
                    ["--state-dir", str(state_dir), "run-once", "--force", "--flush-sessions"],
                    ledger=ledger,
                    smtp_sender=lambda _cfg, subj, body: sent_emails.append((subj, body)),
                )
                self.assertEqual(len(sent_emails), 1)
                subj, body = sent_emails[0]
                self.assertIn("patrol=1", subj)
                self.assertIn("notes=2", subj)
                self.assertIn("alerts=1", subj)
                self.assertNotIn("private.key", body)
                self.assertNotIn(str(repo), body)
                self.assertEqual(len(list((state_dir / r_hash / "postmortem_drafts").glob("*.md"))), 1)

                # Target repo working tree is STILL 100% untouched before apply-notes!
                self.assertEqual(_git(repo, "status", "--porcelain"), "")

                # Apply staged notes -> lands new note AND moves old note to archived/ with Status: archived
                steward_cli_main(["--state-dir", str(state_dir), "apply-notes", str(repo)], ledger=ledger)
                self.assertFalse(old_note.exists())
                archived_note = repo / ".agents/notes/archived/architecture/2026-11-01-old-design.md"
                new_note = repo / ".agents/notes/implemented/architecture/2026-12-02-posthoc-decouple.md"
                self.assertTrue(archived_note.is_file())
                self.assertIn("Status: archived", archived_note.read_text(encoding="utf-8"))
                self.assertTrue(new_note.is_file())

                # Verify LaunchAgent plist generation pins sys.executable and curated PATH
                plist_dir = root / "LaunchAgents"
                steward_cli_main(
                    ["--state-dir", str(state_dir), "install-schedule", "--plist-dir", str(plist_dir), "--skip-launchctl"],
                    ledger=ledger,
                )
                plist_file = plist_dir / f"{STEWARD_LAUNCHD_LABEL}.plist"
                plist_data = plistlib.loads(plist_file.read_bytes())
                self.assertEqual(plist_data["ProgramArguments"][0], sys.executable)
                self.assertIn("PATH", plist_data["EnvironmentVariables"])
                steward_cli_main(
                    ["--state-dir", str(state_dir), "uninstall-schedule", "--plist-dir", str(plist_dir), "--skip-launchctl"],
                    ledger=ledger,
                )
                self.assertFalse(plist_file.exists())
            finally:
                if old_env is None:
                    os.environ.pop("BBX_RUNTIME_BIN", None)
                else:
                    os.environ["BBX_RUNTIME_BIN"] = old_env
                os.environ.pop("CODEX_BLACKBOX_CONFIG_DIR", None)

    def test_validate_note_draft_catches_multiline_prose_and_draft_sections(self) -> None:
        bad_wrap = (
            "# Title\n\nStatus: implemented\n\n## Decision\n\nLine one\nLine two wrapped.\n\n## Alternatives considered\n\n- Opt A.\n"
        )
        errs = validate_note_draft(".agents/notes/implemented/feature/2026-12-02-demo.md", bad_wrap)
        self.assertTrue(any("physical lines" in e for e in errs))
        bad_sec = (
            "# Title\n\nStatus: implemented\n\n## Decision\n\nClean.\n\n## Plan\n\nLeftover.\n\n## Alternatives considered\n\n- Opt A.\n"
        )
        errs2 = validate_note_draft(".agents/notes/implemented/feature/2026-12-02-demo.md", bad_sec)
        self.assertTrue(any("Plan" in e for e in errs2))

    def test_audit_regressions_patrol_cwd_truncated_ask_empty_ptr_and_knip_preserve(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo = root / "reg-repo"
            _init_git_repo(repo)
            state_dir = root / "steward-state"
            ledger = FactLedger(root / "ledger")

            # 1. Explicit __all__ symbol called ONLY by tests must NOT trigger test-only-export
            (repo / "lib.py").write_text("def contract_fn():\n    return 1\n__all__ = ['contract_fn']\n", encoding="utf-8")
            (repo / "app.py").write_text("import lib\nif __name__ == '__main__':\n    print(lib.__name__)\n", encoding="utf-8")
            (repo / "tests").mkdir()
            (repo / "tests/test_lib.py").write_text("from lib import contract_fn\nassert contract_fn() == 1\n", encoding="utf-8")
            (repo / "package.json").write_text('{"name":"reg","main":"index.js"}\n', encoding="utf-8")
            (repo / "index.js").write_text("export const x = 1;\n", encoding="utf-8")
            (repo / "orphan.js").write_text("export const dead = 2;\n", encoding="utf-8")
            (repo / ".gitignore").write_text("node_modules/\n", encoding="utf-8")
            knip_bin = repo / "node_modules/.bin/knip"
            knip_bin.parent.mkdir(parents=True)
            knip_bin.write_text('#!/usr/bin/env python3\nimport json\nprint(json.dumps({"files":["orphan.js"],"issues":[]}))\n', encoding="utf-8")
            knip_bin.chmod(0o755)
            _commit_all(repo, "feat: seed")

            self.assertEqual(steward_cli_main(["--state-dir", str(state_dir), "enable", str(repo)], ledger=ledger), 0)
            ws = StewardWorkspace(state_dir)
            base0, _ = ws.load_dead_code_baseline(repo)
            self.assertEqual(set(base0.keys()), {"orphan.js"})

            # Temporarily remove knip binary and advance commit -> orphan.js baseline & knip_status=='ok' MUST be preserved!
            knip_bin.unlink()
            (repo / "app.py").write_text("import lib\nif __name__ == '__main__':\n    print(1, lib.__name__)\n", encoding="utf-8")
            _commit_all(repo, "chore: bump without knip")
            self.assertEqual(steward_cli_main(["--state-dir", str(state_dir), "run-once", "--no-llm"], ledger=ledger), 0)
            base1, _ = ws.load_dead_code_baseline(repo)
            self.assertEqual(set(base1.keys()), {"orphan.js"})
            self.assertEqual(ws.get_repo(repo)["knip_status"], "ok")  # type: ignore[index]

            # 2. Truncated ask_question JSON string + truncated GENERIC answer + empty merge_main transcript_path
            brain = root / "brain/conv-trunc99"
            logs = brain / ".system_generated/logs"
            logs.mkdir(parents=True)
            t_compact = logs / "transcript.jsonl"
            t_full = logs / "transcript_full.jsonl"
            q_trunc = {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-02T04:00:00Z",
                "tool_calls": [{"name": "ask_question", "args": {"questions": '[{"question":"Cut mid-str'}}],
                "truncated_fields": ["tool_calls"],
            }
            q_full = {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-02T04:00:00Z",
                "tool_calls": [{"name": "ask_question", "args": {"questions": json.dumps([{"question": "Full hydrated grill question?", "options": ["Opt1"]}])}}],
            }
            a_trunc = {
                "step_index": 2,
                "type": "GENERIC",
                "created_at": "2026-12-02T04:01:00Z",
                "content": "Created At: ...\n<truncated>",
                "truncated_fields": ["content"],
            }
            a_full = {
                "step_index": 2,
                "type": "GENERIC",
                "created_at": "2026-12-02T04:01:00Z",
                "content": "Created At: ...\nA1: Hydrated user decision!",
            }
            t_compact.write_text(json.dumps(q_trunc) + "\n" + json.dumps(a_trunc) + "\n", encoding="utf-8")
            t_full.write_text(json.dumps(q_full) + "\n" + json.dumps(a_full) + "\n", encoding="utf-8")
            _, md = dehydrate_session(repo, "conv-trunc99", t_compact, brain)
            self.assertIn("Full hydrated grill question?", md)
            self.assertIn("A1: Hydrated user decision!", md)

            # Empty transcript_path pointer + partial pointer after valid pointer MUST NOT crash or clobber
            ledger.append_event(
                FactEventInput("runtime_hook", "merge_main", 0, workspace=str(repo), repo=str(repo), conversation_id="conv-empty", transcript_path="")
            )
            ledger.append_event(
                FactEventInput("runtime_hook", "stop_check", 0, workspace=str(repo), repo=str(repo), conversation_id="conv-trunc99", transcript_path=str(t_compact), raw_diag=str(brain))
            )
            ledger.append_event(
                FactEventInput("runtime_hook", "merge_main", 0, workspace=str(repo), repo=str(repo), conversation_id="conv-trunc99", transcript_path="")
            )
            self.assertEqual(
                steward_cli_main(["--state-dir", str(state_dir), "run-once", "--no-llm", "--flush-sessions"], ledger=ledger),
                0,
            )

            # 3. patrol-run materializes target_cwd OUTSIDE state_dir (never inside _WORKER_ROOTS!)
            fake_bbx = root / "check_cwd_bbx.py"
            fake_bbx.write_text(
                "#!/usr/bin/env python3\n"
                "import json, pathlib, sys\n"
                "if sys.argv[1] == 'probe':\n"
                "    print(json.dumps({'ok': True})); sys.exit(0)\n"
                "cwd_arg = pathlib.Path(sys.argv[2]).resolve()\n"
                f"state_root = pathlib.Path({str(state_dir)!r}).resolve()\n"
                "assert not cwd_arg.is_relative_to(state_root), f'cwd inside state_dir: {cwd_arg}'\n"
                "flags = dict(zip(sys.argv[3::2], sys.argv[4::2]))\n"
                "pathlib.Path(flags['--out']).write_text(json.dumps({'candidates': []}))\n"
                "print(json.dumps({'ok': True}))\n",
                encoding="utf-8",
            )
            fake_bbx.chmod(0o755)
            old_bin = os.environ.get("BBX_RUNTIME_BIN")
            os.environ["BBX_RUNTIME_BIN"] = str(fake_bbx)
            try:
                self.assertEqual(steward_cli_main(["--state-dir", str(state_dir), "patrol-run", str(repo)], ledger=ledger), 0)
            finally:
                if old_bin is None:
                    os.environ.pop("BBX_RUNTIME_BIN", None)
                else:
                    os.environ["BBX_RUNTIME_BIN"] = old_bin


if __name__ == "__main__":
    unittest.main()
