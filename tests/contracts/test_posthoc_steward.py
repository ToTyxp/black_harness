"""Tier-1 contract exams for post-hoc stewardship, including architecture atlas state."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import plistlib
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

from assembly.runtime_hook import main as hook_main
from boxes.fact_ledger import FactLedger
from boxes.posthoc_steward import (
    CLOSED,
    IGNORED,
    NEW,
    WRITTEN,
    StewardWorkspace,
    repo_hash_for_path,
)
from boxes.posthoc_steward.cli import STEWARD_LAUNCHD_LABEL, main as steward_cli_main
from boxes.posthoc_steward import publication
from boxes.posthoc_steward.notify import send_stdlib_smtp_email
from boxes.posthoc_steward.doc_archiver import dehydrate_session, validate_note_draft
from boxes.posthoc_steward.snapshot import materialize_commit_tree
from boxes.security_guard import SecurityGuard
from contracts.atlas_contract import (
    ATLAS_AUDIT_FILENAME, ATLAS_BUILDS_SUBDIR, ATLAS_CURRENT_MANIFEST, AtlasBuildResult, AtlasPort, StructuralSnapshot,
)
from contracts.ledger_contract import FactEventInput
from vocab import CommitOid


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

            sent = []
            with patch.dict(os.environ, {"BBX_SMTP_HOST": "localhost", "BBX_SMTP_TO": "test@example.invalid"}):
                steward_cli_main(
                    ["--state-dir", str(state_dir), "run-once", "--no-llm"], ledger=ledger,
                    smtp_sender=lambda *message: sent.append(message),
                )
                steward_cli_main(
                    ["--state-dir", str(state_dir), "run-once", "--no-llm", "--force"], ledger=ledger,
                    smtp_sender=lambda *message: sent.append(message),
                )
            self.assertEqual(len(sent), 1)
            digests = list((state_dir / "digests").glob("*.md"))
            self.assertEqual(len(digests), 1)
            self.assertIn("New dead-code regressions: 1", digests[0].read_text(encoding="utf-8"))

            # Retire BOTH new zombie function AND legacy_dead_fn -> baseline auto-prunes downward!
            (repo / "pkg/core.py").write_text(
                "import subprocess\ndef run_app():\n    subprocess.run(['python3', '-m', 'pkg.daemon_mod'])\n",
                encoding="utf-8",
            )
            (repo / "tests/test_ports.py").write_text("from pkg.ports import StorePort\nassert StorePort\n", encoding="utf-8")
            _commit_all(repo, "refactor: delete dead functions")
            steward_cli_main(["--state-dir", str(state_dir), "run-once", "--no-llm"], ledger=ledger, smtp_sender=lambda *_: None)
            pruned_inv, _ = ws.load_dead_code_baseline(repo)
            self.assertEqual(set(pruned_inv.keys()), {"orphan.js"})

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
                "if sys.argv[1:] == ['status', '--probe']:\n"
                "    print(json.dumps({'ok': True})); sys.exit(0)\n"
                "cwd_arg = pathlib.Path(sys.argv[2]).resolve()\n"
                f"state_root = pathlib.Path({str(state_dir)!r}).resolve()\n"
                "assert not cwd_arg.is_relative_to(state_root), f'cwd inside state_dir: {cwd_arg}'\n"
                "flags = dict(zip(sys.argv[3::2], sys.argv[4::2]))\n"
                "pathlib.Path(flags['--out']).write_text(json.dumps({'outcome': 'ignore', 'reason': 'No findings'}))\n"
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


def _note(state: str, name: str) -> str:
    return f".agents/notes/{state}/process/2026-12-02-{name}.md"


def _content(state: str) -> str:
    return f"# Decision\n\nStatus: {state}\n\n## Decision\n\nUse repository-local state.\n\n## Alternatives considered\n\nKeep a shared queue.\n"


def _ignore(*prune) -> dict:
    return {"outcome": "ignore", "reason": "Routine", "files": [], "archive_moves": [], "prune_suggestions": list(prune)}


def _write(*files: dict, moves: list[dict] | None = None, prune: list | None = None) -> dict:
    return {"outcome": "write", "reason": "Evidence supports a durable record", "files": list(files),
            "archive_moves": moves or [], "prune_suggestions": prune or []}


def _file(state: str, name: str, **metadata) -> dict:
    return {"rel_path": _note(state, name), "content": _content(state), **metadata}


class _Crash(BaseException):
    pass


class FakeAtlasPort:
    def __init__(self) -> None:
        self.extracted: list[tuple[str, Path]] = []
        self.deterministic: list[str] = []
        self.reviewed: list[tuple[str, str | None]] = []
        self.checked: list[str] = []
        self.review_failure: str | Exception | None = None
        self.build_failure: str | None = None
        self.version = 0

    def extract_structural_snapshot(self, snapshot_dir, *, repo_root, head_oid) -> StructuralSnapshot:
        self.extracted.append((head_oid, snapshot_dir))
        surface = snapshot_dir / "surface.txt"
        fingerprint = surface.read_text(encoding="utf-8").splitlines()[0] if surface.is_file() else "empty"
        return StructuralSnapshot(CommitOid(head_oid), repo_root.name, "", False, "flat", "test", fingerprint, "",
                                  (), (), ())

    def _build(
        self, snapshot, atlas_dir, mode, llm_fingerprint, checked_oid, *, error=None,
    ) -> AtlasBuildResult:
        if error:
            return AtlasBuildResult("error", mode, "", str(snapshot.head_oid), "", snapshot.fingerprint, "", error=error)
        self.version += 1
        version_id = f"v{self.version}"
        manifest = atlas_dir / ATLAS_CURRENT_MANIFEST
        audit = atlas_dir / ATLAS_BUILDS_SUBDIR / version_id / ATLAS_AUDIT_FILENAME
        audit.parent.mkdir(parents=True)
        audit.write_text('{"modules":[],"violations":[]}', encoding="utf-8")
        manifest.write_text(json.dumps({
            "version_id": version_id, "checked_oid": checked_oid, "audit_rel": audit.relative_to(atlas_dir).as_posix(),
        }), encoding="utf-8")
        return AtlasBuildResult("ok", mode, version_id, str(snapshot.head_oid), "", snapshot.fingerprint,
                                llm_fingerprint, manifest_path=manifest, audit_path=audit)

    def build_deterministic_atlas(self, snapshot, atlas_dir, *, repo_root, checked_oid=None) -> AtlasBuildResult:
        self.deterministic.append(checked_oid)
        return self._build(snapshot, atlas_dir, "deterministic", "cached-review", checked_oid, error=self.build_failure)

    def enrich_atlas_with_llm(
        self, snapshot, atlas_dir, *, bbx_bin, repo_root, snapshot_dir, model=None, effort="low",
    ) -> AtlasBuildResult:
        self.reviewed.append((str(snapshot.head_oid), model))
        if isinstance(self.review_failure, Exception):
            raise self.review_failure
        return self._build(snapshot, atlas_dir, "llm_enriched", snapshot.fingerprint, str(snapshot.head_oid),
                           error=self.review_failure)

    def mark_checked_oid(self, atlas_dir, *, checked_oid) -> bool:
        self.checked.append(checked_oid)
        manifest = atlas_dir / ATLAS_CURRENT_MANIFEST
        data = json.loads(manifest.read_text(encoding="utf-8"))
        manifest.write_text(json.dumps({**data, "checked_oid": checked_oid}), encoding="utf-8")
        return True


class StewardEventContractTests(unittest.TestCase):
    def setUp(self) -> None:
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.repo = self.root / "repo"
        self.repo_hash = _init_git_repo(self.repo)
        self.head = _commit_all(self.repo)
        self.state_dir = self.root / "state"
        self.store = StewardWorkspace(self.state_dir)
        self.ledger = FactLedger(self.root / "ledger")
        self.config_dir = self.root / "config"
        self.config_dir.mkdir()
        env = self.config_dir / "steward.env"
        env.write_text("BBX_SMTP_HOST=localhost\nBBX_SMTP_TO=dev@example.invalid\n", encoding="utf-8")
        env.chmod(0o600)
        self.addCleanup(patch.stopall)
        patch.dict(os.environ, {"CODEX_BLACKBOX_CONFIG_DIR": str(self.config_dir)}).start()
        patch("boxes.posthoc_steward.cli.check_codex_runtime_ready", return_value=(True, "")).start()
        self.judge = patch("boxes.posthoc_steward.events.judge_event", return_value=_ignore()).start()
        self.mail: list[tuple[str, str]] = []
        self.atlas: AtlasPort | None = None

    def cli(self, *args: str, exit_code=0) -> dict:
        with redirect_stdout(io.StringIO()) as output:
            result = steward_cli_main(
                ["--state-dir", str(self.state_dir), *args], ledger=self.ledger, atlas=self.atlas,
                smtp_sender=lambda _, subject, body: self.mail.append((subject, body)),
            )
        self.assertEqual(result, exit_code, output.getvalue())
        return json.loads(output.getvalue())

    def enable(self) -> dict:
        return self.cli("enable", str(self.repo))["repo"]

    def run_once(self, *args: str) -> tuple[dict, str]:
        result = self.cli("run-once", *args)
        return result["repos"][0], result["digest"]["email_status"]

    def events(self, kind: str | None = None) -> list[dict]:
        events = self.store.load_events(self.repo_hash)["events"].values()
        return [event for event in events if kind is None or event["kind"] == kind]

    def write(self, path: str, content: str) -> Path:
        dest = self.repo / path
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(content, encoding="utf-8")
        return dest

    def anomaly(self, diagnostic: str, repo: Path | None = None) -> None:
        self.ledger.append_event(FactEventInput(
            "bbx_cli", "verify_failed", 1, is_anomaly=True, anomaly_type="VERIFY_CMD_FAILED",
            repo=str(repo or self.repo), raw_diag=diagnostic,
        ))

    def pointer(self, cid: str, path: Path | None) -> None:
        self.ledger.append_event(FactEventInput(
            "runtime_hook", "stop_check", 0, repo=str(self.repo), conversation_id=cid,
            transcript_path=str(path) if path else "",
        ))

    def test_enable_seeds_deterministic_atlas_on_the_baseline_tree(self) -> None:
        self.atlas = atlas = FakeAtlasPort()
        self.write("surface.txt", "committed exports\n")
        head = _commit_all(self.repo)
        surface = self.write("surface.txt", "uncommitted change\n")
        with patch("boxes.posthoc_steward.cli.materialize_commit_tree", wraps=materialize_commit_tree) as materialize:
            entry = self.enable()
        materialize.assert_called_once()
        self.assertEqual(atlas.extracted, [(head, materialize.call_args.args[2].resolve())])
        self.assertEqual(atlas.deterministic, [head])
        self.assertEqual(atlas.reviewed, [])
        self.assertEqual(entry["last_atlas_fingerprint"], "committed exports")
        self.assertEqual((entry["last_atlas_checked_oid"], entry["last_atlas_oid"]), (head, head))
        self.assertEqual(entry["last_atlas_llm_fingerprint"], "")
        self.assertEqual((entry["atlas_mode"], entry["atlas_version_id"]), ("deterministic", "v1"))
        self.assertTrue((self.store.atlas_dir(self.repo_hash) / ATLAS_CURRENT_MANIFEST).is_file())
        self.assertEqual(surface.read_text(encoding="utf-8"), "uncommitted change\n")
        self.cli("disable", str(self.repo))
        self.assertEqual(self.enable()["atlas_version_id"], "v1")
        self.assertEqual(atlas.deterministic, [head])

    def test_legacy_registry_can_run_atlas_without_reenabling(self) -> None:
        self.enable()
        registry = self.state_dir / "registry.json"
        data = json.loads(registry.read_text(encoding="utf-8"))
        entry = data["repos"][self.repo_hash]
        for key in tuple(entry):
            if key.startswith(("atlas_", "last_atlas_")):
                del entry[key]
        registry.write_text(json.dumps(data), encoding="utf-8")

        status = self.cli("status", str(self.repo))["repos"][0]
        self.assertEqual(status["atlas_mode"], "none")
        self.assertIsNone(status["atlas_audit_path"])
        for key in ("atlas_version_id", "last_atlas_oid", "last_atlas_checked_oid"):
            self.assertEqual(status[key], "")
        self.atlas = atlas = FakeAtlasPort()
        self.assertEqual(self.run_once("--no-llm")[0]["atlas"]["mode"], "deterministic")
        self.assertEqual(atlas.deterministic, [self.head])
        self.assertEqual(self.store.get_repo(self.repo)["last_atlas_checked_oid"], self.head)

    def test_status_exposes_current_atlas_audit_without_mutating_state(self) -> None:
        self.atlas = FakeAtlasPort()
        version = self.enable()["atlas_version_id"]
        atlas = self.store.atlas_dir(self.repo_hash)
        current = atlas / ATLAS_CURRENT_MANIFEST
        audit_rel = f"{ATLAS_BUILDS_SUBDIR}/{version}/{ATLAS_AUDIT_FILENAME}"
        (self.state_dir / ".registry.lock").unlink()
        self.state_dir.chmod(0o750)
        atlas.parent.chmod(0o750)

        def snapshot():
            entries = {}
            for path in [self.state_dir, *self.state_dir.rglob("*")]:
                info = path.lstat()
                entries[path] = (info.st_mode, info.st_mtime_ns, info.st_size)
            return entries

        for field in ("audit_rel", "audit_path"):
            with self.subTest(field=field):
                current.write_text(json.dumps({"version_id": version, field: audit_rel}), encoding="utf-8")
                before = snapshot()
                status = self.cli("status", str(self.repo))["repos"][0]
                self.assertEqual(status["atlas_audit_path"], str(atlas / audit_rel))
                self.assertEqual(snapshot(), before)

    def test_status_withholds_untrusted_or_missing_atlas_audit_paths(self) -> None:
        self.atlas = FakeAtlasPort()
        version = self.enable()["atlas_version_id"]
        atlas = self.store.atlas_dir(self.repo_hash)
        current = atlas / ATLAS_CURRENT_MANIFEST
        manifest = json.loads(current.read_text(encoding="utf-8"))
        audit = atlas / manifest["audit_rel"]
        (audit.parent / "link.json").symlink_to(audit)
        (audit.parent / "link-dir").symlink_to(audit.parent, target_is_directory=True)
        prefix = audit.parent.relative_to(atlas).as_posix()
        other = audit.parent.with_name("older") / audit.name
        other.parent.mkdir()
        other.write_text("{}", encoding="utf-8")
        cases = (
            {"version_id": "superseded"},
            {"audit_rel": None},
            {"audit_rel": str(audit)},
            {"audit_rel": f"{prefix}/../{version}/{audit.name}"},
            {"audit_rel": f"{prefix}/link.json"},
            {"audit_rel": f"{prefix}/link-dir/{audit.name}"},
            {"audit_rel": other.relative_to(atlas).as_posix()},
            {"audit_rel": f"{prefix}/missing.json"},
            {"audit_path": f"{prefix}/conflicting.json"},
        )
        for changes in cases:
            with self.subTest(changes=changes):
                current.write_text(json.dumps({**manifest, **changes}), encoding="utf-8")
                self.assertIsNone(self.cli("status", str(self.repo))["repos"][0]["atlas_audit_path"])

        current.write_text(json.dumps(manifest), encoding="utf-8")
        moved = current.rename(atlas / "saved.json")
        current.symlink_to(moved)
        self.assertIsNone(self.cli("status", str(self.repo))["repos"][0]["atlas_audit_path"])
        current.unlink()
        moved.rename(current)
        moved_build = audit.parent.rename(audit.parent.with_name("saved-build"))
        audit.parent.symlink_to(moved_build, target_is_directory=True)
        self.assertIsNone(self.cli("status", str(self.repo))["repos"][0]["atlas_audit_path"])

    def test_internal_commit_reuses_head_tree_and_only_marks_atlas_checked(self) -> None:
        self.atlas = atlas = FakeAtlasPort()
        self.write("surface.txt", "same exports\nold implementation\n")
        original = _commit_all(self.repo)
        self.enable()
        self.run_once()
        old_version = self.store.get_repo(self.repo)["atlas_version_id"]

        self.write("surface.txt", "same exports\nnew implementation\n")
        head = _commit_all(self.repo)
        with patch("boxes.posthoc_steward.cli.materialize_commit_tree", wraps=materialize_commit_tree) as materialize:
            result, _ = self.run_once()
            self.assertEqual(self.run_once()[0]["atlas"], {"skipped": "watermark_unchanged"})
        materialize.assert_called_once()
        self.assertEqual(atlas.extracted[-1], (head, materialize.call_args.args[2].resolve()))
        self.assertEqual(result["atlas"], {"skipped": "structural_fingerprint_unchanged"})
        self.assertEqual(atlas.checked, [head])
        self.assertEqual([oid for oid, _ in atlas.reviewed], [original])
        self.assertEqual(atlas.deterministic, [original])
        entry = self.cli("status", str(self.repo))["repos"][0]
        self.assertEqual((entry["last_atlas_checked_oid"], entry["last_atlas_oid"]), (head, original))
        self.assertEqual((entry["atlas_version_id"], entry["atlas_mode"]), (old_version, "llm_enriched"))
        manifest = self.store.atlas_dir(self.repo_hash) / ATLAS_CURRENT_MANIFEST
        self.assertEqual(json.loads(manifest.read_text())["checked_oid"], head)

    def test_offline_atlas_build_catches_up_online_on_the_same_commit(self) -> None:
        self.atlas = atlas = FakeAtlasPort()
        self.enable()
        self.run_once()
        self.write("surface.txt", "changed exports\n")
        head = _commit_all(self.repo)
        result, _ = self.run_once("--no-llm")
        self.assertEqual(result["atlas"]["mode"], "deterministic")
        entry = self.store.get_repo(self.repo)
        self.assertEqual(entry["last_atlas_checked_oid"], head)
        self.assertEqual(entry["last_atlas_llm_fingerprint"], "empty")
        self.assertEqual(self.run_once("--no-llm")[0]["atlas"], {"skipped": "watermark_unchanged"})

        with patch.dict(os.environ, {"BBX_ATLAS_MODEL": "scheduled-model"}):
            result, _ = self.run_once()
        self.assertEqual(result["dead_code"], {"skipped": "watermark_unchanged"})
        self.assertEqual(result["atlas"]["mode"], "llm_enriched")
        self.assertEqual(atlas.reviewed[-1], (head, "scheduled-model"))
        self.assertEqual(self.store.get_repo(self.repo)["last_atlas_llm_fingerprint"], "changed exports")

    def test_atlas_enrichment_failures_fall_back_and_keep_review_due(self) -> None:
        self.atlas = atlas = FakeAtlasPort()
        self.enable()
        for failure in ("review rejected", TimeoutError("review timed out")):
            with self.subTest(failure=failure):
                atlas.review_failure = failure
                result, _ = self.run_once()
                self.assertEqual(result["atlas"]["mode"], "deterministic")
                self.assertEqual(result["atlas"]["llm_error"], str(failure))
                self.assertEqual(self.store.get_repo(self.repo)["last_atlas_llm_fingerprint"], "")
        self.assertEqual(atlas.deterministic, [self.head] * 3)
        self.assertEqual([oid for oid, _ in atlas.reviewed], [self.head] * 2)
        atlas.review_failure = None
        self.assertEqual(self.run_once()[0]["atlas"]["mode"], "llm_enriched")

    def test_atlas_rebuilds_missing_or_invalid_current_manifest_and_retries_failed_build(self) -> None:
        self.atlas = atlas = FakeAtlasPort()
        self.enable()
        manifest = self.store.atlas_dir(self.repo_hash) / ATLAS_CURRENT_MANIFEST
        for invalid in (None, "not JSON", '{"version_id":"other-version"}'):
            with self.subTest(invalid=invalid):
                if invalid is None:
                    manifest.unlink()
                else:
                    manifest.write_text(invalid, encoding="utf-8")
                previous = self.store.get_repo(self.repo)["atlas_version_id"]
                atlas.build_failure = "render failed"
                self.assertEqual(self.run_once("--no-llm")[0]["atlas"], {"error": "render failed"})
                self.assertEqual(self.store.get_repo(self.repo)["atlas_version_id"], previous)
                atlas.build_failure = None
                result, _ = self.run_once("--no-llm")
                self.assertNotEqual(result["atlas"]["version_id"], previous)
                self.assertEqual(self.run_once("--no-llm")[0]["atlas"], {"skipped": "watermark_unchanged"})
        self.assertEqual(atlas.checked, [])

    def test_manual_atlas_accepts_model_force_and_no_llm(self) -> None:
        self.atlas = atlas = FakeAtlasPort()
        self.enable()
        command = ("atlas", str(self.repo))
        with patch.dict(os.environ, {"BBX_ATLAS_MODEL": "scheduled-model"}):
            result = self.cli(*command, "--model", "manual-model")
        self.assertEqual(result["atlas"]["mode"], "llm_enriched")
        self.assertEqual(atlas.reviewed, [(self.head, "manual-model")])
        self.assertEqual(self.cli(*command)["atlas"], {"skipped": "watermark_unchanged"})
        result = self.cli(*command, "--force", "--model", "forced-model")
        self.assertEqual(result["atlas"]["mode"], "llm_enriched")
        self.assertEqual(atlas.reviewed[-1], (self.head, "forced-model"))
        result = self.cli(*command, "--force", "--no-llm", "--model", "unused-model")
        self.assertEqual(result["atlas"]["mode"], "deterministic")
        self.assertEqual(atlas.deterministic, [self.head, self.head])
        self.assertEqual(len(atlas.reviewed), 2)
        self.assertEqual(self.store.get_repo(self.repo)["last_atlas_llm_fingerprint"], "empty")
        self.assertEqual(self.run_once()[0]["atlas"]["mode"], "llm_enriched")
        self.judge.assert_not_called()

    def test_manual_atlas_rejects_unregistered_and_disabled_repositories(self) -> None:
        self.atlas = atlas = FakeAtlasPort()
        command = ("atlas", str(self.repo), "--force")
        self.assertIn("not registered", self.cli(*command, exit_code=1)["error"])
        self.enable()
        self.cli("disable", str(self.repo))
        before = self.store.get_repo(self.repo)
        self.assertIn("disabled", self.cli(*command, exit_code=1)["error"])
        self.assertEqual(atlas.deterministic, [self.head])
        self.assertEqual(atlas.reviewed, [])
        self.assertEqual(self.store.get_repo(self.repo), before)

    def test_atlas_and_dead_code_share_head_while_patrol_retries_its_pinned_commit(self) -> None:
        self.atlas = atlas = FakeAtlasPort()
        self.enable()
        self.judge.side_effect = [TimeoutError("retry patrol"), _ignore()]
        with patch("boxes.posthoc_steward.events.time.time", return_value=1000):
            self.cli("patrol-run", str(self.repo))
        self.write("surface.txt", "new exports\n")
        head = _commit_all(self.repo)
        with (
            patch("boxes.posthoc_steward.events.time.time", return_value=1061),
            patch("boxes.posthoc_steward.events.materialize_commit_tree", wraps=materialize_commit_tree) as patrol_tree,
            patch("boxes.posthoc_steward.cli.materialize_commit_tree", wraps=materialize_commit_tree) as head_tree,
        ):
            result, _ = self.run_once()
        self.assertEqual(result["event_errors"], [])
        head_tree.assert_called_once()
        patrol_tree.assert_called_once()
        self.assertEqual(head_tree.call_args.args[1], head)
        self.assertEqual(patrol_tree.call_args.args[1], self.head)
        self.assertEqual(atlas.extracted[-1], (head, head_tree.call_args.args[2].resolve()))
        self.assertEqual(self.events("patrol")[0]["state"], IGNORED)

    def test_p0_0001_replay_tail_fence_and_evidence_before_cursor(self) -> None:
        historical = self.root / "historical.jsonl"
        historical.write_text('{"type":"USER_INPUT","content":"Old session"}\n', encoding="utf-8")
        self.pointer("old", historical)
        self.anomaly("old failure")
        tail = self.ledger.current_tail_cursor()
        entry = self.enable()
        self.assertEqual((entry["anomaly_cursor"], entry["session_cursor"]), (tail, tail))
        self.assertTrue((self.state_dir / self.repo_hash / "dead_code.baseline.json").is_file())
        self.anomaly("unknown repo failure", self.root / "foreign")
        self.anomaly("Compiler failed in /tmp/run-123/file.py:25")
        self.anomaly("compiler FAILED in /tmp/run-321/file.py:84")
        self.anomaly("Network was down")
        self.pointer("recent", historical)
        with patch.object(StewardWorkspace, "save_events", side_effect=_Crash), self.assertRaises(_Crash):
            self.run_once("--no-llm")
        self.assertEqual(self.store.get_repo(self.repo)["anomaly_cursor"], tail)
        self.assertEqual(self.store.get_repo(self.repo)["session_cursor"], tail)

        original = StewardWorkspace.update_repo

        def crash_on_cursor(store, repo_hash, **updates):
            if "anomaly_cursor" in updates:
                self.assertEqual(len(self.events("anomaly")), 2)
                self.assertEqual(self.events("session")[0]["evidence"]["conversation_id"], "recent")
                raise _Crash()
            return original(store, repo_hash, **updates)

        with patch.object(StewardWorkspace, "update_repo", crash_on_cursor), self.assertRaises(_Crash):
            self.run_once("--no-llm")
        self.assertEqual(self.store.get_repo(self.repo)["session_cursor"], tail)
        report, email = self.run_once("--flush-sessions")
        self.assertEqual(report["event_errors"], [])
        self.assertEqual(email, "NONE_SILENT")
        self.assertEqual(len(self.events()), 3)
        self.assertEqual({e["state"] for e in self.events()}, {IGNORED})
        self.assertEqual(self.judge.call_count, 3)

        self.cli("disable", str(self.repo))
        self.anomaly("Disabled interval")
        self.enable()
        self.run_once()
        self.assertEqual(len(self.events()), 3)
        self.assertEqual(self.judge.call_count, 3)

    def test_session_idle_flush_and_mtime_versions(self) -> None:
        self.enable()
        transcript = self.root / "session.jsonl"
        transcript.write_text('{"type":"USER_INPUT","content":"Plan the durable change"}\n', encoding="utf-8")
        self.pointer("session", transcript)
        self.pointer("session", None)
        self.run_once()
        first = self.events("session")[0]
        self.assertEqual(first["state"], NEW)
        self.judge.assert_not_called()
        self.run_once("--flush-sessions")
        self.assertIn("Plan the durable change", self.judge.call_args.args[3]["evidence"]["digest"])
        self.assertEqual(self.events("session")[0]["state"], IGNORED)
        self.run_once("--flush-sessions")
        self.assertEqual(self.judge.call_count, 1)
        later = first["evidence_version"] + 1_000_000_000
        os.utime(transcript, ns=(later, later))
        self.run_once("--flush-sessions")
        self.assertEqual({event["evidence_version"] for event in self.events("session")}, {first["evidence_version"], later})
        self.assertEqual(self.judge.call_count, 2)
        older = time.time_ns() - 1801 * 1_000_000_000
        os.utime(transcript, ns=(older, older))
        self.run_once()
        self.assertEqual(self.judge.call_count, 3)

    def test_patrol_deduplicates_each_finding_on_pinned_blob_hashes(self) -> None:
        self.write("src.txt", "original\n")
        self.write("other.txt", "independent\n")
        _commit_all(self.repo)
        self.enable()
        findings = [
            _file("proposed", "first", finding_key="unused branch", target_paths=["src.txt"]),
            _file("proposed", "second", finding_key="obsolete configuration", target_paths=["other.txt"]),
        ]
        self.judge.return_value = _write(*findings)
        self.cli("patrol-run", str(self.repo))
        self.assertEqual(self.judge.call_args.args[3]["kind"], "patrol")
        self.assertFalse(self.judge.call_args.args[1].is_relative_to(self.state_dir))
        self.assertEqual(len([e for e in self.events() if "finding_key" in e["evidence"]]), 2)

        self.write("src.txt", "modified\n")
        head = _commit_all(self.repo)
        findings[0]["rel_path"] = _note("proposed", "updated")
        original = StewardWorkspace.update_repo

        def check_watermark(store, repo_hash, **updates):
            if "last_patrol_oid" in updates:
                finding = next(e for e in self.events("patrol")
                               if e["evidence"].get("finding_key") == "unused branch" and e["evidence"]["head_oid"] == head)
                self.assertEqual(finding["evidence"]["target_hashes"], {"src.txt": _git(self.repo, "rev-parse", f"{head}:src.txt")})
            return original(store, repo_hash, **updates)

        with patch.object(StewardWorkspace, "update_repo", check_watermark):
            out = self.cli("patrol-run", str(self.repo))["run"]
        self.assertEqual(out["written_files"], [_note("proposed", "updated")])
        self.assertEqual(self.store.get_repo(self.repo)["last_patrol_oid"], head)
        self.assertEqual(len([e for e in self.events() if "finding_key" in e["evidence"]]), 3)
        self.cli("patrol-run", str(self.repo))
        self.assertEqual(self.judge.call_count, 2)

    def test_full_overlay_archive_and_crash_recovery(self) -> None:
        source, dest = _note("implemented", "major-milestone"), _note("archived", "major-milestone")
        source_content = _content("implemented").replace(
            "# Decision\n\n", "# Decision\n\n```text\nStatus: proposed\n```\n\n",
        )
        self.write(source, source_content)
        self.write(_note("archived", "hidden"), _content("archived"))
        self.write("docs/postmortem/archived/0007-hidden.md", "archive")
        self.write("docs/postmortem/0008-existing.md", "active")
        candidate = _file("proposed", "follow-up")
        path = candidate["rel_path"]
        # The same gate invocation sees both destinations and an untracked neighboring file.
        gate_source = f"""
import argparse
from pathlib import Path
parser = argparse.ArgumentParser()
parser.add_argument('--root', type=Path)
parser.add_argument('--mode')
args = parser.parse_args()
assert args.mode == 'fast' and args.root == Path.cwd()
assert (args.root / 'untracked.txt').read_text() == 'working'
assert not (args.root / {source!r}).exists()
assert 'Status: archived' in (args.root / {dest!r}).read_text()
assert '<!-- bbx-steward-doc: ' in (args.root / {path!r}).read_text()
"""
        gate = self.write("scripts/checks/check_docs_and_notes.py", gate_source)
        head = _commit_all(self.repo)
        self.write("untracked.txt", "working")
        self.enable()
        self.anomaly("Milestone completed")
        self.judge.return_value = _write(candidate, moves=[{
            "source": source, "dest": dest, "reason": "The new distribution is in production",
        }])
        with patch.object(publication, "_remove_archive_source", side_effect=_Crash), self.assertRaises(_Crash):
            self.run_once()
        manifest = self.events()[0]["publish_manifest"]
        self.assertEqual(self.events()[0]["state"], NEW)
        self.assertEqual(manifest["gate"], "repo_gate")
        self.assertTrue((self.repo / dest).is_file())
        self.assertTrue((self.repo / source).is_file())
        self.assertFalse((self.repo / path).exists())
        self.assertEqual(self.mail, [])
        inventory = self.judge.call_args.args[3]["active_inventory"]
        self.assertEqual(set(inventory), {source, "docs/postmortem/0008-existing.md"})

        self.write(source, "A concurrent edit")
        report, email = self.run_once("--no-llm")
        self.assertIn("Archive source has changed", report["event_errors"][0])
        self.assertEqual(email, "NONE_SILENT")
        self.assertEqual((self.repo / source).read_text(), "A concurrent edit")
        self.write(source, source_content)
        archived_doc = next(doc for doc in manifest["docs"] if doc["rel_path"] == dest)
        temp_name = f".bbx-steward-{archived_doc['doc_id']}.tmp"
        leftover = (self.repo / dest).with_name(temp_name)
        leftover.write_text(archived_doc["content"][:40])
        report, email = self.run_once("--no-llm")
        self.assertEqual(set(report["written_files"]), {dest, path})
        self.assertEqual(email, "SENT")
        self.assertFalse((self.repo / source).exists())
        self.assertFalse(leftover.exists())
        self.assertEqual(gate.read_text(), gate_source)
        self.assertEqual(_git(self.repo, "rev-parse", "HEAD"), head)
        self.assertEqual(self.events()[0]["state"], WRITTEN)
        self.assertRegex((self.repo / dest).read_text(), r"<!-- bbx-steward-doc: [0-9a-f]{32} -->")
        self.assertEqual(self.judge.call_count, 1)
        self.assertEqual(self.run_once("--no-llm")[1], "NONE_SILENT")

    def test_reconcile_working_rename_topic_delivery_and_dismissal(self) -> None:
        self.enable()
        self.anomaly("Two related files")
        self.anomaly("A separate failure")
        _git(self.repo, "switch", "-c", "topic")
        keep = _file("implemented", "keep")
        drop1 = _file("implemented", "drop-first")
        drop2 = _file("implemented", "drop-second")
        self.judge.side_effect = lambda *args: (
            _write(keep, drop1) if args[3]["evidence"]["raw_diag"] == "Two related files" else _write(drop2)
        )
        self.run_once()
        _git(self.repo, "add", keep["rel_path"])
        _git(self.repo, "mv", keep["rel_path"], "renamed.md")
        self.run_once("--no-llm")
        self.assertEqual({e["state"] for e in self.events()}, {WRITTEN})

        (self.repo / drop1["rel_path"]).unlink()
        (self.repo / drop2["rel_path"]).unlink()
        with patch.object(publication, "run_git", side_effect=publication.PatrolStoreError("git failed")):
            report, _ = self.run_once("--no-llm")
        self.assertIn("git failed", report["event_errors"][0])
        self.assertEqual({e["state"] for e in self.events()}, {WRITTEN})
        topic = _commit_all(self.repo)
        self.run_once("--no-llm")
        by_reason = {e["evidence"]["raw_diag"]: e for e in self.events()}
        self.assertEqual(by_reason["A separate failure"]["disposition"], "dismissed")
        self.assertEqual(by_reason["Two related files"]["state"], WRITTEN)

        _git(self.repo, "switch", "main")
        _git(self.repo, "merge", "--ff-only", topic)
        _, email = self.run_once("--no-llm")
        results = self.events()
        self.assertEqual({e["state"] for e in results}, {CLOSED})
        self.assertEqual({e["disposition"] for e in results}, {"committed", "dismissed"})
        self.assertEqual(email, "NONE_SILENT")

    def test_registry_reread_aborts_publish_and_unregistered_never_scans(self) -> None:
        with patch.object(self.ledger, "read_local_anomaly_events") as anomalies, \
                patch.object(self.ledger, "read_local_session_pointers") as sessions:
            outcome = self.cli("run-once", "--repo", str(self.repo))["repos"][0]
            self.assertEqual(outcome["skipped"], "unregistered")
            self.assertEqual(self.cli("patrol-run", str(self.repo))["run"]["skipped"], "unregistered")
            anomalies.assert_not_called()
            sessions.assert_not_called()
        self.enable()
        self.anomaly("One durable finding")
        doc = _file("proposed", "disabled")

        def disable_during_judge(*_):
            # Simulate a registry change outside the CLI's lock protocol.
            self.store.disable_repo(self.repo)
            return _write(doc)

        self.judge.side_effect = disable_during_judge
        report, email = self.run_once()
        self.assertEqual(report["skipped"], "disabled")
        self.assertEqual(email, "NONE_SILENT")
        self.assertEqual(self.events()[0]["state"], NEW)
        self.assertFalse((self.repo / doc["rel_path"]).exists())
        stale_entry = {**self.store.get_repo(self.repo), "enabled": True}
        with patch.object(StewardWorkspace, "list_repos", return_value=[stale_entry]):
            self.assertEqual(self.run_once()[0]["skipped"], "disabled")
        self.enable()
        self.assertEqual(self.run_once("--no-llm")[0]["written_files"], [doc["rel_path"]])
        self.assertEqual(self.judge.call_count, 1)

    def test_timeout_backoff_gate_rejection_pause_and_new_session_version(self) -> None:
        self.enable()
        transcript = self.root / "session.jsonl"
        transcript.write_text('{"type":"USER_INPUT","content":"Plan"}\n')
        self.pointer("plan", transcript)
        rejected = _file("proposed", "invalid")
        rejected["content"] = "# Missing headings and status"
        self.judge.side_effect = [subprocess.TimeoutExpired("judge", 1), *[_write(rejected)] * 3, _ignore()]
        with patch("boxes.posthoc_steward.events.time.time", return_value=1000):
            self.run_once("--flush-sessions")
            self.run_once("--flush-sessions")
        self.assertEqual(self.judge.call_count, 1)
        self.assertEqual(self.events()[0]["retry_at"], 1060)

        with patch("boxes.posthoc_steward.events.time.time", return_value=1061):
            for _ in range(4):
                self.run_once("--flush-sessions")
        self.assertEqual(self.judge.call_count, 4)
        paused = self.events()[0]
        self.assertEqual((paused["state"], paused["gate_rejections"]), (NEW, 3))
        self.assertIn("builtin_fallback", paused["gate_error"])
        version = paused["evidence_version"] + 1_000_000_000
        os.utime(transcript, ns=(version, version))
        self.run_once("--flush-sessions")
        self.assertEqual(self.judge.call_count, 5)
        self.assertEqual({e["state"] for e in self.events()}, {IGNORED})
        self.assertEqual(self.mail, [])

    def test_concurrent_cli_publication_obeys_proposed_cap(self) -> None:
        for index in range(4):
            self.write(_note("proposed", f"preexisting-{index}"), _content("proposed"))
        self.write("target.txt", "Patrol target")
        _commit_all(self.repo)
        self.enable()
        self.anomaly("Actionable")
        replies = {
            "patrol": _write(_file("proposed", "patrol", finding_key="verified gap", target_paths=["target.txt"])),
            "anomaly": _write(_file("proposed", "anomaly")),
        }
        runtime = self.root / "fake_bbx.py"
        runtime.write_text(f"""
import json, sys, time
from pathlib import Path
if sys.argv[1:] == ['status', '--probe']:
    sys.exit(0)
flags = dict(zip(sys.argv[3::2], sys.argv[4::2]))
assert flags['--sandbox'] == 'readonly'
assert Path(flags['--instructions']).name == 'STEWARD_JUDGE_PROMPT.md'
kind = json.loads(Path(flags['--prompt']).read_text())['kind']
time.sleep(0.3)
Path(flags['--out']).write_text(json.dumps({replies!r}[kind]))
""")
        entrypoint = Path(__file__).resolve().parents[2] / "assembly/steward_cli.py"
        config = {**os.environ, "BBX_LOG_DIR": str(self.root / "ledger"), "BBX_RUNTIME_BIN": str(runtime),
                  "BBX_SMTP_HOST": "", "BBX_SMTP_TO": "", "CODEX_BLACKBOX_CONFIG_DIR": str(self.root / "unconfigured")}

        def cli(*argv):
            proc = subprocess.run(
                [sys.executable, "-B", str(entrypoint), "--state-dir", str(self.state_dir), *argv],
                env=config, capture_output=True, text=True, check=True, timeout=30,
            )
            return json.loads(proc.stdout)

        with ThreadPoolExecutor(2) as pool:
            normal = pool.submit(cli, "run-once")
            patrol = pool.submit(cli, "patrol-run", str(self.repo))
            reports = [normal.result()["repos"][0], patrol.result()["run"]]
        self.assertEqual(sum(len(report["written_files"]) for report in reports), 1)
        self.assertEqual(sum(len(report.get("deferred", [])) for report in reports), 1)
        self.assertEqual(len(list((self.repo / ".agents/notes/proposed").rglob("*.md"))), 5)
        (self.repo / _note("proposed", "preexisting-0")).unlink()
        report, _ = self.run_once("--no-llm")
        self.assertEqual(len(report["written_files"]), 1)
        self.assertEqual(len(list((self.repo / ".agents/notes/proposed").rglob("*.md"))), 5)
        self.judge.assert_not_called()

    def test_postmortem_and_prune_reminder_are_path_and_diagnostic_free(self) -> None:
        guard = "tests/test_steward.py"
        self.write(guard, "def test_cursor(): pass\n")
        keep = self.write(_note("implemented", "keep"), _content("implemented"))
        _commit_all(self.repo)
        self.enable()
        raw_diag = "private /home/user/log.jsonl diagnostic"
        self.anomaly(raw_diag)
        path = "docs/postmortem/0001-steward-cursor-replay.md"
        self.judge.return_value = _write({
            "rel_path": path,
            "content": "# P0 0001 | Steward replays pre-opt-in facts\n\n"
                       "## Executive summary\n\n"
                       "A global anomaly cursor and an unpinned session cursor admit historical or unrelated facts. "
                       "Tests that register a fresh empty ledger miss the replay. Per-repository tail pins and durable "
                       "evidence before checkpointing fence the replay.\n\n"
                       "## Guardrails\n\n- Exercise tail pinning and the evidence-save crash window in "
                       "[the cursor regression test](../../tests/test_steward.py).\n",
        }, prune=[f"Review {keep} after investigating {raw_diag}"])
        result, email = self.run_once()
        self.assertEqual(email, "SENT")
        self.assertEqual(result["written_files"], [path])
        event = self.events()[0]
        self.assertEqual(event["publish_manifest"]["gate"], "builtin_fallback")
        self.assertIn("P0 0001", (self.repo / path).read_text())
        self.assertEqual(result["prune_suggestions"], self.judge.return_value["prune_suggestions"])
        self.assertTrue(keep.exists())
        mail = " ".join(self.mail[0])
        self.assertNotIn(str(self.root), mail)
        self.assertNotIn(raw_diag, mail)
        self.assertNotIn(path, mail)
        _commit_all(self.repo)
        self.assertEqual(self.run_once()[1], "NONE_SILENT")
        self.assertEqual(self.events()[0]["disposition"], "committed")
        self.anomaly("Separate prune-only decision")
        self.judge.return_value = _ignore(f"Review {keep}")
        result, email = self.run_once()
        self.assertEqual((result["written_files"], email), ([], "SENT"))
        self.assertEqual(len(self.mail), 2)
        self.assertTrue(keep.exists())

    def test_smtp_timeout_and_daily_launch_agent(self) -> None:
        with patch("boxes.posthoc_steward.notify.smtplib.SMTP_SSL") as smtp:
            smtp.return_value.quit.side_effect = TimeoutError
            send_stdlib_smtp_email({"BBX_SMTP_HOST": "localhost", "BBX_SMTP_TO": "x@example.invalid"}, "Local", "Reminder")
            self.assertEqual(smtp.call_args.kwargs["timeout"], 15)
            smtp.return_value.send_message.assert_called_once()
        launch = self.root / "launch"
        with patch.dict(os.environ, {"BBX_ATLAS_MODEL": "scheduled-model"}):
            out = self.cli("install-schedule", "--plist-dir", str(launch), "--skip-launchctl")
        plist = plistlib.loads(Path(out["plist"]).read_bytes())
        self.assertEqual(plist["Label"], STEWARD_LAUNCHD_LABEL)
        self.assertEqual(plist["ProgramArguments"][-1], "run-once")
        self.assertEqual(plist["StartCalendarInterval"], {"Hour": 3, "Minute": 30})
        self.assertEqual(plist["EnvironmentVariables"]["BBX_ATLAS_MODEL"], "scheduled-model")
        self.assertTrue(self.cli("uninstall-schedule", "--plist-dir", str(launch), "--skip-launchctl")["removed"])
