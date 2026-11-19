import hashlib
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest
import uuid


RUNTIME = Path(__file__).resolve().parents[1] / "plugin" / "runtime"
WORKTREE = RUNTIME / "worktree.sh"
SANDBOX_EXEC = Path("/usr/bin/sandbox-exec")
CONFLICT = "LAND_AGILE_CONFLICT: Overlapping files with advanced main: "


class RuntimeTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="bbx-parallel-land-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        self.config = self.root / "config"
        self.env = dict(
            os.environ,
            HOME=str(self.home),
            CODEX_BLACKBOX_CONFIG_DIR=str(self.config),
            TMPDIR=str(self.root),
            GIT_CONFIG_NOSYSTEM="1",
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_AUTHOR_NAME="BBX Astra",
            GIT_AUTHOR_EMAIL="astra@bbx.local",
            GIT_AUTHOR_DATE="2025-03-17T07:12:00+05:30",
            GIT_COMMITTER_NAME="Test Sender",
            GIT_COMMITTER_EMAIL="sender@bbx.local",
            GIT_COMMITTER_DATE="2025-03-18T13:09:00-04:00",
            BBX_WORKER_GIT_NAME="BBX Sol",
            BBX_WORKER_GIT_EMAIL="sol@bbx.local",
        )

    def run_command(self, *args, text=True, **kwargs):
        return subprocess.run(args, env=self.env, capture_output=True, timeout=30, text=text, **kwargs)

    def assert_success(self, result):
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def write_json(self, path, payload):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path


class TestParallelLand(RuntimeTestCase):
    def setUp(self):
        super().setUp()
        self.worktree_script = self.prepare_worktree_script()
        self.repo = self.root / "host"
        self.repo.mkdir()
        self.ledger = self.repo / ".git" / "gate-receipts"
        self.git("init", "--quiet", "-b", "main")
        (self.repo / "baseline.txt").write_text("Base\n", encoding="utf-8")
        (self.repo / "tasks.md").write_text(
            "- **Module-ID**: goal\n- **Mode**: agile\n\n## Allowed Scope\n- baseline.txt\n",
            encoding="utf-8",
        )
        self.git("add", "--", "baseline.txt", "tasks.md")
        self.git("commit", "--quiet", "-m", "Approved base")
        self.base = self.git("rev-parse", "HEAD").strip()

    def prepare_worktree_script(self):
        if SANDBOX_EXEC.is_file() and self.run_command(
            SANDBOX_EXEC, "-p", "(version 1)(allow default)", "/usr/bin/true"
        ).returncode == 0:
            return WORKTREE

        # Exercise the real Git and gate logic in synthetic repos when Seatbelt cannot nest.
        fixture_plugin = self.root / "plugin"
        runtime = fixture_plugin / "runtime"
        (runtime / "gate").mkdir(parents=True)
        (fixture_plugin / "scripts").symlink_to(RUNTIME.parent / "scripts", target_is_directory=True)
        (runtime / "bbx-step-git.sh").symlink_to(RUNTIME / "bbx-step-git.sh")
        sandbox_stub = fixture_plugin / "sandbox-exec"
        sandbox_stub.write_text('#!/bin/sh\nshift 2\nexec "$@"\n', encoding="utf-8")
        sandbox_stub.chmod(0o700)

        gate = RUNTIME / "gate" / "run-readonly-check.sh"
        for source, token, replacement in (
            (WORKTREE, f'"{SANDBOX_EXEC}"', repr(str(sandbox_stub))),
            (gate, str(SANDBOX_EXEC), shlex.quote(str(sandbox_stub))),
        ):
            code = source.read_text(encoding="utf-8")
            self.assertIn(token, code)
            target = runtime / source.relative_to(RUNTIME)
            target.write_text(code.replace(token, replacement), encoding="utf-8")
            target.chmod(0o700)
        return runtime / WORKTREE.name

    def git(self, *args, **kwargs):
        return self.assert_success(self.run_command("git", "-C", self.repo, *args, **kwargs))

    def worktree(self, action, *args):
        return self.run_command("sh", self.worktree_script, action, self.repo, *args)

    def create(self, module, *opts):
        return Path(self.assert_success(self.worktree("create", "parallel", module, self.base, *opts)).strip())

    def step(self, wt, *args):
        return self.assert_success(self.run_command(wt / ".task-tmp" / "bbx-step-git", *args, cwd=wt))

    def commit_step(self, wt, module, path, text):
        target = wt / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        message = (
            f"feat({module}): update {path}\n\n"
            "Intent: Add content for the landing fixture.\n"
            "Approach: Record an independent atomic step.\n"
            "Verify: Check the landed file.\n\n"
            f"BBX-Mode: agile\nBBX-Module: {module}\nBBX-Role: worker"
        )
        self.step(wt, "add", "--", path)
        self.step(wt, "commit", "--quiet", "-m", message)
        return self.step(wt, "rev-parse", "HEAD").strip()

    def landing_files(self, module, commits, paths):
        dispatch_id = str(uuid.uuid4())
        dispatch = {
            "schema": "bbx.dispatch.v1",
            "dispatch_id": dispatch_id,
            "task_id": module,
            "module_id": module,
            "codex_session_id": None,
            "kind": "initial",
            "mode": "agile",
            "base_sha": self.base,
            "expected_head_sha": self.base,
            "scope": {"allowed": paths, "protected": []},
            "intent": "Verify agile landing in an isolated repository.",
            "context_refs": [],
            "acceptance_checks": [],
            "findings": [],
        }
        receipt = {
            "schema": "bbx.receipt.v1",
            "dispatch_id": dispatch_id,
            "module_id": module,
            "base_sha": self.base,
            "head_sha": commits[-1],
            "state": "completed",
            "reason_code": "NONE",
            "commits": [{"sha": oid, "role": "worker", "summary": "Add fixture content"} for oid in commits],
            "regression_tests": [],
            "verification": {"executed": True, "command": "test", "exit_code": 0, "checks": []},
            "risks": [],
        }
        return (
            self.write_json(self.root / f"{module}-dispatch.json", dispatch),
            self.write_json(self.root / f"{module}-receipt.json", receipt),
            self.ledger / "landed" / f"{dispatch_id}.json",
        )

    def land(self, wt, files):
        return self.worktree("land-agile", wt, *files[:2])

    def parallel_steps(self, first_path, second_path):
        first = self.create("first")
        second = self.create("second")
        first_oid = self.commit_step(first, "first", first_path, "First\n")
        second_oid = self.commit_step(second, "second", second_path, "Second\n")
        first_files = self.landing_files("first", [first_oid], [first_path])
        self.assertEqual(self.assert_success(self.land(first, first_files)), f"LANDED_AGILE={first_oid}\n")
        return first_oid, second, second_oid

    def test_goal_persists_in_both_registrations_and_across_recast(self):
        goal = "统一极简看板与多编队并行"
        wt = self.create("goal", "--tasks", "tasks.md", "--goal", goal)
        long_wt = self.create("long", "--goal", "目\r\n标" + "进" * 300)
        default_wt = self.create("default")

        def goals(clone):
            name = hashlib.sha1(os.fsencode(clone)).hexdigest() + ".json"
            paths = (self.ledger / "worktrees" / name, self.config / "wt-index" / name)
            return [json.loads(path.read_text(encoding="utf-8"))["goal"] for path in paths]

        self.assertEqual(goals(wt), [goal, goal])
        self.assertEqual(goals(long_wt), ["目标" + "进" * 238] * 2)
        self.assertEqual(goals(default_wt), ["", ""])
        self.assert_success(self.worktree("recast", wt, self.base, "tasks.md"))
        self.assertEqual(goals(wt), [goal, goal])

    def test_disjoint_steps_replay_linearly_with_gate_and_both_retry_oids(self):
        self.git("switch", "--quiet", "-c", "observer")
        (self.repo / "baseline.txt").write_text("Observer edit\n", encoding="utf-8")
        self.git("add", "baseline.txt")
        index = (self.repo / ".git" / "index").read_bytes()

        first_path, second_path, third_path = "src/mod_a.py", "src/mod_b.py", "src/mod_b_extra.py"
        first_oid, second, source_first = self.parallel_steps(first_path, second_path)
        source_oid = self.commit_step(second, "second", third_path, "Third\n")
        files = self.landing_files("second", [source_first, source_oid], [second_path, third_path])
        marker_path = files[2]
        gate_path = self.ledger / "dispatches" / marker_path.name
        self.write_json(gate_path, {"gate_cmd": f"test ! -e {first_path}"})
        rejected = self.land(second, files)
        self.assertEqual(rejected.returncode, 75, rejected.stderr)
        self.assertEqual(self.git("rev-parse", "main").strip(), first_oid)
        self.assertFalse(marker_path.exists())

        self.write_json(gate_path, {"gate_cmd": f"test -f {second_path} && test -f {third_path}"})
        landed = self.assert_success(self.land(second, files))
        tip = self.git("rev-parse", "main").strip()
        self.assertEqual(landed, f"LANDED_AGILE={tip}\n")
        self.assertNotEqual(tip, source_oid)
        chain = [line.split() for line in self.git("rev-list", "--reverse", "--parents", f"{first_oid}..{tip}").splitlines()]
        self.assertEqual(len(chain), 2)
        self.assertEqual(chain, [[chain[0][0], first_oid], [tip, chain[0][0]]])

        def author_and_message(oid):
            header, message = self.git("cat-file", "commit", oid, text=False).split(b"\n\n", 1)
            author = next(line for line in header.splitlines() if line.startswith(b"author "))
            return author, message

        for (replayed, _), source in zip(chain, (source_first, source_oid)):
            self.assertEqual(author_and_message(replayed), author_and_message(source))
            self.assertEqual(self.git("show", "-s", "--format=%cn <%ce>", replayed), "BBX Sol <sol@bbx.local>\n")

        for path, content in zip((first_path, second_path, third_path), ("First\n", "Second\n", "Third\n")):
            self.assertEqual(self.git("show", f"main:{path}"), content)
            self.assertFalse((self.repo / path).exists())
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), self.base)
        self.assertEqual((self.repo / "baseline.txt").read_text(), "Observer edit\n")
        self.assertEqual((self.repo / ".git" / "index").read_bytes(), index)

        marker = json.loads(marker_path.read_text())
        self.assertEqual(marker, {
            "dispatch_id": marker_path.stem, "landed_oid": tip, "source_oid": source_oid,
            "base_sha": self.base, "rebased_onto": first_oid,
        })
        review = json.loads((self.ledger / "reviews" / f"{tip}.json").read_text())
        self.assertEqual((review["b0_sha"], review["module_sha"], review["commits"], review["verdict"]),
                         (first_oid, tip, [oid for oid, _ in chain], "PASS"))
        self.assertEqual(self.assert_success(self.land(second, files)), landed)
        self.step(second, "fetch", "--quiet", "--update-head-ok", self.repo, "+refs/heads/main:refs/heads/step")
        self.assertEqual(self.assert_success(self.land(second, files)), landed)
        self.assertEqual(self.git("rev-parse", "main").strip(), tip)
        self.assertEqual(json.loads(marker_path.read_text()), marker)

    def assert_conflict(self, wt, files, main, detail=""):
        result = self.land(wt, files)
        self.assertEqual(result.returncode, 77, result.stderr)
        self.assertIn(CONFLICT + detail, result.stderr)
        self.assertEqual(self.git("rev-parse", "main").strip(), main)
        self.assertFalse(files[2].exists())

    def test_overlapping_paths_conflict(self):
        path = "src/shared.py"
        main, second, source = self.parallel_steps(path, path)
        files = self.landing_files("second", [source], [path])
        self.assert_conflict(second, files, main, path)

    def test_merge_tree_file_directory_conflict(self):
        main, second, source = self.parallel_steps("data", "data/file.txt")
        files = self.landing_files("second", [source], ["data/file.txt"])
        self.assert_conflict(second, files, main)

    def test_non_ancestor_main_conflicts(self):
        second = self.create("second")
        source = self.commit_step(second, "second", "second.txt", "Second\n")
        files = self.landing_files("second", [source], ["second.txt"])
        unrelated = self.git("commit-tree", f"{self.base}^{{tree}}", "-m", "Recreated main").strip()
        self.git("update-ref", "refs/heads/main", unrelated, self.base)
        self.assert_conflict(second, files, unrelated, f"base {self.base} is not an ancestor")

    def test_conflicting_untracked_file_stages_replay_but_unrelated_file_is_preserved(self):
        main, second, source = self.parallel_steps("first.txt", "second.txt")
        files = self.landing_files("second", [source], ["second.txt"])
        blocker = self.repo / "second.txt"
        blocker.write_text("Untracked content\n", encoding="utf-8")
        unrelated = self.repo / "notes.txt"
        unrelated.write_text("Unrelated content\n", encoding="utf-8")
        result = self.land(second, files)
        self.assertEqual(result.returncode, 78, result.stderr)
        tip = result.stderr.strip().split("refs/bbx/ready/")[-1]
        self.assertEqual(self.git("rev-parse", f"refs/bbx/ready/{tip}").strip(), tip)
        self.assertEqual(self.git("rev-parse", f"{tip}^").strip(), main)
        self.assertEqual(self.git("rev-parse", "main").strip(), main)
        self.assertEqual(blocker.read_text(), "Untracked content\n")
        self.assertFalse(files[2].exists())
        blocker.unlink()
        self.assertEqual(self.assert_success(self.land(second, files)), f"LANDED_AGILE={tip}\n")
        self.assertEqual(blocker.read_text(), "Second\n")
        self.assertEqual(unrelated.read_text(), "Unrelated content\n")


class TestThinBridge(RuntimeTestCase):
    def test_shell_delegates_receipt_and_prepends_neutral_plan_header(self):
        bridge = (RUNTIME / "codex-bridge.sh").read_text(encoding="utf-8")
        self.assertNotIn("PY_RECEIPT", bridge)
        self.assertIn('python3 -B "$POOL_BRIDGE" render-receipt', bridge)
        self.assertIn('printf \'%s\\n\\n\' "# Target Plan Document for Review"\n        cat "$PROMPT_FILE"', bridge)
        self.assertLessEqual(len((RUNTIME / "bbx_pool_bridge.py").read_text().splitlines()), 300)

    def test_render_receipt_preserves_bytes_and_optional_output(self):
        raw_path = self.write_json(self.root / "raw.json", {
            "state": "completed", "head_sha": "a" * 40,
            "commits": [{"summary": "One step"}],
            "verification": {"command": "test", "exit_code": 0},
            "risks": ["Hint"],
        })
        receipt_path = self.root / "task" / "receipt.json"
        receipt_path.parent.mkdir()
        sid_file = self.root / "session"
        sid = str(uuid.uuid4())
        sid_file.write_text(sid + "\n", encoding="utf-8")
        out = self.root / "output.json"
        dispatch_path = self.write_json(self.root / "dispatch.json", {})
        for output in ("", str(out)):
            with self.subTest(output=output):
                result = self.run_command(
                    sys.executable, "-B", RUNTIME / "bbx_pool_bridge.py", "render-receipt",
                    "--wt-meta", "{}", "--dispatch", dispatch_path, "--raw-receipt", raw_path,
                    "--receipt-out", receipt_path, "--out-file", output, "--sid-file", sid_file,
                )
                self.assertEqual(json.loads(self.assert_success(result)), {
                    "status": "completed", "head_sha": "a" * 40, "session_id": sid,
                    "git_stat": "0 files changed", "evidence": "", "assumptions": ["Hint"],
                    "board": (
                        "🎯 发信冻结: [无]\n"
                        "📦 Git 真值: 0 files changed | resolved_tier=unknown spawn_ms=- "
                        "tok_per_sec=- compaction_count=- suppressed_output_bytes=-\n"
                        "⚠️ 中文暗礁: Hint"
                    ),
                })
                self.assertEqual(receipt_path.read_bytes(), raw_path.read_bytes())
                self.assertEqual(out.exists(), bool(output))
                if output:
                    self.assertEqual(out.read_bytes(), raw_path.read_bytes())


if __name__ == "__main__":
    unittest.main()
