#!/usr/bin/env python3
"""Offline contract tests for workspace state, Git scope, worker steps, and hooks."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import uuid
from unittest.mock import patch

if __package__:
    from .test_v72_parallel_land import prepare_worktree_script
else:
    from test_v72_parallel_land import prepare_worktree_script

REPO_ROOT = Path(__file__).resolve().parent.parent
PLUGIN_ROOT = REPO_ROOT / "plugin"
sys.path.insert(0, str(PLUGIN_ROOT / "scripts"))

import bbx_schema  # noqa: E402
import plugin_hook  # noqa: E402

WORKTREE_SH = str(PLUGIN_ROOT / "runtime" / "worktree.sh")
BRIDGE_SH = str(PLUGIN_ROOT / "runtime" / "codex-bridge.sh")
HOOK_PY = str(PLUGIN_ROOT / "scripts" / "plugin_hook.py")
CTL_PY = str(PLUGIN_ROOT / "scripts" / "bbx_ctl.py")


class TestBBXV7SchemaAndSquad(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.sbox = Path(tmp.name).resolve()
        self.cfg_dir = self.sbox / "cfg"
        self.home = self.sbox / "home"
        self.home.mkdir()
        env = patch.dict(os.environ, HOME=str(self.home), CODEX_BLACKBOX_CONFIG_DIR=str(self.cfg_dir))
        env.start()
        self.addCleanup(env.stop)

    @staticmethod
    def git(repo, *args):
        return subprocess.check_output(["git", "-C", repo, *args], text=True).strip()

    def _init_git_repo(self, path: Path) -> str:
        path.mkdir(parents=True, exist_ok=True)
        subprocess.check_call(["git", "init", "--quiet", "-b", "main", str(path)])
        subprocess.check_call(["git", "-C", str(path), "config", "user.name", "ToTyxp"])
        subprocess.check_call(["git", "-C", str(path), "config", "user.email", "personal@example.com"])
        (path / "README.md").write_text("# Demo\n", encoding="utf-8")
        (path / "src" / "physics").mkdir(parents=True)
        (path / "src" / "physics" / "contract.py").write_text("GRAVITY = 9.8\n", encoding="utf-8")
        (path / "src" / "physics" / "ball.py").write_text("def step(x: int) -> int:\n    return x\n", encoding="utf-8")
        subprocess.check_call(["git", "-C", str(path), "add", "."])
        subprocess.check_call(["git", "-C", str(path), "commit", "--quiet", "-m", "chore: initial baseline"])
        return subprocess.check_output(["git", "-C", str(path), "rev-parse", "HEAD"], text=True).strip()

    def legacy_fixture(self):
        repo = self.sbox / "repo"
        base = self._init_git_repo(repo)
        bare = self.sbox / "release.git"
        writer = self.sbox / "writer"
        self.git(repo, "clone", "--bare", "--quiet", repo, bare)
        self.git(repo, "clone", "--quiet", bare, writer)
        self.git(writer, "config", "user.name", "Fixture Author")
        self.git(writer, "config", "user.email", "author@example.com")
        (writer / "src/physics/ball.py").write_text("def step(x): return x + 1\n", encoding="utf-8")
        self.git(writer, "commit", "--quiet", "-am", "Advance bare main")
        self.git(writer, "push", "--quiet", "origin", "main")
        return repo, base, bare, self.git(writer, "rev-parse", "HEAD")

    def store_legacy(self, repo, bare, paused=False):
        self.cfg_dir.mkdir(exist_ok=True)
        record = {"mode": "paused" if paused else "active", "bare_repo": str(bare)}
        self.state_file.write_text(json.dumps({"workspaces": {str(repo): record}}), encoding="utf-8")

    @property
    def state_file(self):
        return self.cfg_dir / "workspace_state.json"

    def saved_state(self, repo):
        return json.loads(self.state_file.read_text())["workspaces"][str(repo)]

    def test_workspace_state_v3_defaults_and_pause_key_crosses_linked_worktrees(self):
        repo = self.sbox / "repo"
        self._init_git_repo(repo)
        child = self.sbox / "child"
        self.git(repo, "worktree", "add", "--quiet", "-b", "feat/child", child)
        self.assertEqual(bbx_schema.get_workspace_state(str(child)), {
            "schema_version": 3, "paused": False, "workspace_mode": "active",
            "effective_mode": "active", "governance_mode": "agile",
            "updated_at": "", "legacy_bare_warning": "",
        })
        paused = bbx_schema.set_workspace_pause(str(repo), True)
        self.assertTrue(paused["paused"])
        self.assertEqual(paused["workspace_mode"], "paused")
        self.assertEqual(bbx_schema.get_workspace_state(str(child)), paused)
        self.assertFalse(bbx_schema.set_workspace_pause(str(child), False)["paused"])
        self.assertEqual(bbx_schema.get_workspace_state(str(repo))["effective_mode"], "active")
        state = json.loads(self.state_file.read_text())
        self.assertEqual(set(state["workspaces"]), {str(repo)})
        folder = self.sbox / "folder"
        folder.mkdir()
        self.assertTrue(bbx_schema.set_workspace_pause(str(folder), True)["paused"])
        self.assertEqual(bbx_schema.get_workspace_state("")["workspace_mode"], "unscoped")
        with self.assertRaises(bbx_schema.SchemaError) as error:
            bbx_schema.sync_and_switch_governance_mode(str(repo), "strict")
        self.assertEqual(error.exception.exit_code, 64)

    def test_legacy_bare_handoff_keeps_pause_and_fast_forwards_checkout(self):
        repo, _, bare, tip = self.legacy_fixture()
        child = self.sbox / "child"
        self.git(repo, "worktree", "add", "--quiet", "-b", "feat/child", child)
        self.store_legacy(repo, bare, paused=True)
        state = bbx_schema.get_workspace_state(str(child))
        self.assertTrue(state["paused"])
        self.assertEqual(state["legacy_bare_warning"], "")
        self.assertEqual(self.git(repo, "rev-parse", "HEAD"), tip)
        self.assertIn("x + 1", (repo / "src/physics/ball.py").read_text())
        self.assertNotIn("bare_repo", self.saved_state(repo))
        self.assertEqual(bbx_schema.get_workspace_state(str(repo)), state)

    def test_legacy_bare_handoff_preserves_checked_out_observer(self):
        repo, base, bare, tip = self.legacy_fixture()
        self.git(repo, "switch", "--quiet", "-c", "observer")
        tracked = repo / "src/physics/ball.py"
        tracked.write_text("Unsaved observer content\n", encoding="utf-8")
        self.store_legacy(repo, bare)
        self.assertEqual(bbx_schema.get_workspace_state(str(repo))["legacy_bare_warning"], "")
        self.assertEqual(self.git(repo, "rev-parse", "main"), tip)
        self.assertEqual(self.git(repo, "rev-parse", "HEAD"), base)
        self.assertEqual(tracked.read_text(), "Unsaved observer content\n")
        self.assertNotIn("bare_repo", self.saved_state(repo))

    def test_legacy_bare_handoff_keeps_pointer_for_dirty_and_diverged_main(self):
        repo, base, bare, _ = self.legacy_fixture()
        tracked = repo / "src/physics/ball.py"
        tracked.write_text("Unsaved main content\n", encoding="utf-8")
        self.store_legacy(repo, bare)
        dirty = bbx_schema.get_workspace_state(str(repo))
        self.assertIn("tracked edits", dirty["legacy_bare_warning"])
        self.assertEqual(self.git(repo, "rev-parse", "main"), base)
        self.assertEqual(tracked.read_text(), "Unsaved main content\n")
        self.assertEqual(self.saved_state(repo)["bare_repo"], str(bare))
        self.git(repo, "commit", "--quiet", "-am", "Advance main independently")
        local = self.git(repo, "rev-parse", "HEAD")
        diverged = bbx_schema.get_workspace_state(str(repo))
        self.assertIn("diverged", diverged["legacy_bare_warning"])
        self.assertEqual(self.git(repo, "rev-parse", "main"), local)
        self.assertEqual(self.saved_state(repo)["bare_repo"], str(bare))
        self.assertEqual(self.saved_state(repo)["legacy_bare_warning"], diverged["legacy_bare_warning"])

    def test_legacy_bare_pointer_clears_if_already_integrated_or_missing(self):
        repo, _, bare, tip = self.legacy_fixture()
        self.git(repo, "fetch", "--quiet", bare, "main")
        self.git(repo, "merge", "--quiet", "--ff-only", tip)
        for local_case in ("equal", "ahead", "missing"):
            with self.subTest(local_case=local_case):
                if local_case == "ahead":
                    self.git(repo, "commit", "--allow-empty", "-qm", "Local main advances")
                self.store_legacy(repo, self.sbox / "missing.git" if local_case == "missing" else bare)
                self.assertEqual(bbx_schema.get_workspace_state(str(repo))["legacy_bare_warning"], "")
                self.assertNotIn("bare_repo", self.saved_state(repo))

    def test_dispatch_mode_defaults_to_agile_and_scope_flags_are_typed(self):
        dispatch = {
            "schema": "bbx.dispatch.v1", "dispatch_id": str(uuid.uuid4()), "task_id": "mode",
            "module_id": "core", "kind": "initial", "codex_session_id": None,
            "base_sha": "a" * 40, "expected_head_sha": "a" * 40,
            "intent": "Validate default mode and file exceptions.", "acceptance_checks": [], "findings": [],
            "context_refs": [], "scope": {
                "allowed": ["**"], "protected": [], "allow_root_files": True, "allow_large_assets": ["models/**"],
            },
        }
        validated = bbx_schema.validate_dispatch_envelope(dispatch)
        self.assertEqual(validated["mode"], "agile")
        self.assertEqual(validated["scope"], dispatch["scope"])
        for mode in ("strict", "explore", "", None):
            with self.subTest(mode=mode), self.assertRaises(bbx_schema.SchemaError):
                bbx_schema.validate_dispatch_envelope({**dispatch, "mode": mode})
        for key, value in (("allow_root_files", 1), ("allow_large_assets", "models/**"), ("allow_large_assets", [3])):
            with self.subTest(key=key, value=value), self.assertRaises(bbx_schema.SchemaError):
                bbx_schema.validate_dispatch_envelope({**dispatch, "scope": {**dispatch["scope"], key: value}})

    def test_empty_completed_receipt_requires_a_pinned_advanced_continuation(self):
        base, tip = "a" * 40, "b" * 40
        dispatch = {
            "kind": "continuation", "base_sha": base, "expected_head_sha": tip,
            "dispatch_id": str(uuid.uuid4()), "module_id": "physics",
        }
        receipt = {
            "schema": "bbx.receipt.v1", "dispatch_id": dispatch["dispatch_id"], "module_id": "physics",
            "base_sha": base, "head_sha": tip, "state": "completed", "reason_code": "NONE",
            "commits": [], "regression_tests": [], "evidence": "", "assumptions": [],
            "verification": {"executed": True, "command": "test", "exit_code": 0, "checks": []},
        }
        bbx_schema.validate_receipt_envelope(
            receipt, expected_dispatch=dispatch, pinned_tip_oid=tip, actual_new_commits=[],
        )
        for wrong_dispatch, wrong_receipt, pinned in (
            ({**dispatch, "kind": "initial"}, receipt, tip),
            ({**dispatch, "kind": "review_delta"}, receipt, tip),
            ({**dispatch, "expected_head_sha": base}, {**receipt, "head_sha": base}, base),
            (dispatch, receipt, ""),
            (dispatch, {**receipt, "commits": ["invalid"]}, tip),
        ):
            with self.subTest(kind=wrong_dispatch["kind"], pinned=pinned, commits=wrong_receipt["commits"]):
                with self.assertRaises(bbx_schema.SchemaError) as error:
                    bbx_schema.validate_receipt_envelope(
                        wrong_receipt, expected_dispatch=wrong_dispatch, pinned_tip_oid=pinned, actual_new_commits=[],
                    )
                self.assertEqual(error.exception.code, "EMPTY_STEP_DELTA")

    def test_commit_mode_defaults_only_when_omitted(self):
        validate = bbx_schema.validate_commit_message
        msg = (
            "feat(core): fixture\n\nIntent: verify\nApproach: compare\nVerify: unittest\n"
            "BBX-Module: core\nBBX-Role: worker\n"
        )
        self.assertEqual(validate(msg)["mode"], "agile")
        self.assertEqual(validate(msg, expected_mode="agile")["mode"], "agile")
        self.assertEqual(validate(msg + "BBX-Mode: agile")["mode"], "agile")
        for invalid in ("", "strict", "explore"):
            with self.subTest(mode=invalid), self.assertRaisesRegex(bbx_schema.SchemaError, "Invalid BBX-Mode"):
                validate(msg + f"BBX-Mode: {invalid}")
            with self.subTest(expected_mode=invalid), self.assertRaises(bbx_schema.SchemaError):
                validate(msg, expected_mode=invalid)
        with self.assertRaisesRegex(bbx_schema.SchemaError, "Invalid BBX-Mode"):
            validate(msg + "BBX-Mode: strict\nBBX-Mode: agile")

    def test_root_fence_and_openspec_scope(self):
        check = bbx_schema.check_path_scope
        for root in ("README.md", "ARCHITECTURE.md", ".gitignore", "TODO.md", "IDEAS.md", "settings.json"):
            with self.subTest(root=root):
                self.assertFalse(check(root, ["**", "*.md", ".*", "*.json"], [])[0])
                self.assertTrue(check(root, [root], [])[0])
                self.assertTrue(check(root, ["**"], [], allow_root_files=True)[0])
                self.assertFalse(check(root, [root], [root], allow_root_files=True)[0])
        self.assertFalse(check("README.md", ["src/**"], [], allow_root_files=True)[0])
        self.assertTrue(check("openspec/change/plan.md", ["**"], [])[0])
        self.assertFalse(check("openspec/change/plan.md", ["**"], ["openspec/**"])[0])

    def test_check_staged_fences_root_and_measures_index_blob_and_suffix(self):
        repo = self.sbox / "repo"
        self._init_git_repo(repo)
        scope_path = self.sbox / "scope.json"

        def staged(**exceptions):
            scope_path.write_text(json.dumps({"allowed": ["**"], "protected": [], **exceptions}), encoding="utf-8")
            return subprocess.run(
                [sys.executable, "-B", bbx_schema.__file__, "check-staged",
                 "--git-dir", str(repo / ".git"), "--work-tree", str(repo), "--scope-json", str(scope_path)],
                text=True, capture_output=True, check=False,
            )

        rel = "assets/raw.bin"
        blob = repo / rel
        blob.parent.mkdir()
        limit = 2 * 1024 * 1024
        blob.write_bytes(b"\0" * limit)
        self.git(repo, "add", rel)
        self.assertEqual(staged().returncode, 0)
        blob.write_bytes(b"\0" * (limit + 1))
        self.git(repo, "add", rel)
        blob.write_bytes(b"tiny worktree copy")
        rejected = staged()
        self.assertEqual(rejected.returncode, 1, rejected.stderr)
        self.assertIn("exceeds 2097152 bytes", rejected.stderr)
        self.assertEqual(staged(allow_large_assets=["assets/*.bin"]).returncode, 0)
        self.git(repo, "reset", "--quiet", "HEAD", "--", rel)

        asset = "assets/model.SQLITE3"
        (repo / asset).write_bytes(b"small but restricted")
        self.git(repo, "add", asset)
        rejected = staged()
        self.assertEqual(rejected.returncode, 1, rejected.stderr)
        self.assertIn("restricted suffix", rejected.stderr)
        self.assertEqual(staged(allow_large_assets=["assets/**"]).returncode, 0)
        self.git(repo, "commit", "--quiet", "-m", "Fixture asset")
        self.git(repo, "rm", "--quiet", asset)
        self.assertEqual(staged().returncode, 0)

        (repo / "README.md").write_text("Changed root file\n", encoding="utf-8")
        self.git(repo, "add", "README.md")
        self.assertIn("ROOT_FILE_FENCE", staged().stderr)
        self.assertEqual(staged(allow_root_files=True).returncode, 0)

    def test_deny_overrides_glob_and_modify_then_revert_intermediate_commit_blocked(self) -> None:
        repo = self.sbox / "scope_repo"
        b0 = self._init_git_repo(repo)
        allowed = ["src/physics/**", "tests/**"]
        protected = ["src/physics/contract.py"]

        self.assertTrue(bbx_schema.check_path_scope("src/physics/ball.py", allowed, protected)[0])
        self.assertTrue(bbx_schema.check_path_scope("src/physics/sub/helper.py", allowed, protected)[0])
        self.assertFalse(bbx_schema.check_path_scope("src/physics/contract.py", allowed, protected)[0])
        self.assertFalse(bbx_schema.check_path_scope(".task-tmp/probe.py", allowed, protected)[0])

        # Commit 1 tampers with protected contract.py, Commit 2 reverts contract.py and edits ball.py (net diff hides tamper!)
        subprocess.check_call(["git", "-C", str(repo), "checkout", "--quiet", "-b", "sneaky", b0])
        (repo / "src" / "physics" / "contract.py").write_text("GRAVITY = 0.0\n", encoding="utf-8")
        subprocess.check_call(["git", "-C", str(repo), "commit", "--quiet", "-am", "tamper contract"])
        (repo / "src" / "physics" / "contract.py").write_text("GRAVITY = 9.8\n", encoding="utf-8")
        (repo / "src" / "physics" / "ball.py").write_text("def step(x: int) -> int:\n    return x + 1\n", encoding="utf-8")
        subprocess.check_call(["git", "-C", str(repo), "commit", "--quiet", "-am", "revert contract and edit ball"])
        sneaky_tip = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()

        audit = bbx_schema.audit_commit_chain(str(repo), b0, sneaky_tip, allowed, protected)
        self.assertFalse(audit["ok"], "Intermediate commit touching Protected Contract MUST fail audit!")
        self.assertTrue(any("PROTECTED_OVERRIDE" in v for v in audit["violations"]))

    def test_no_local_clone_step_hooks_and_end_to_end_agile_squad_landing(self) -> None:
        repo = self.sbox / "repo agile"
        b0 = self._init_git_repo(repo)

        script = prepare_worktree_script(self.sbox, os.environ)
        worktree = ["sh", str(script)]
        child = Path(subprocess.check_output(
            [*worktree, "child-create", str(repo), "feat/physics"], text=True,
        ).strip())
        wt = subprocess.check_output(
            [*worktree, "create", str(child), "run-v7", "physics", b0], text=True,
        ).strip()
        wt_path = Path(wt)

        # P0-1 assertion: zero shared object inodes between host .git/objects and clone .git/objects!
        host_inodes = {
            p.stat().st_ino for p in (repo / ".git" / "objects").rglob("*") if p.is_file()
        }
        clone_inodes = {
            p.stat().st_ino for p in (wt_path / ".git" / "objects").rglob("*") if p.is_file()
        }
        self.assertEqual(len(host_inodes & clone_inodes), 0, "Clone must NOT hardlink host git objects!")
        self.assertFalse((wt_path / ".git" / "objects" / "info" / "alternates").exists())

        # Write tightened scope.json allowing multi-file creation inside src/physics/** and tests/**, protecting contract.py
        scope = {"allowed": ["src/physics/**", "tests/**"], "protected": ["src/physics/contract.py"]}
        (wt_path / ".task-tmp" / "scope.json").write_text(json.dumps(scope), encoding="utf-8")
        step_git_sh = wt_path / ".task-tmp" / "bbx-step-git"
        self.assertTrue(step_git_sh.is_file())
        self.assertFalse(step_git_sh.is_symlink())
        self.assertEqual(step_git_sh.stat().st_mode & 0o777, 0o755)
        hooks = (PLUGIN_ROOT / "runtime" / "hooks").resolve()
        for key, expected in {
            "core.hooksPath": str(hooks), "bbx.moduleId": "physics", "bbx.mode": "agile",
            "gc.auto": "0", "maintenance.auto": "false",
        }.items():
            self.assertEqual(subprocess.check_output(
                [step_git_sh, "config", "--local", "--get", key], text=True,
            ).strip(), expected)
        self.assertEqual({hook.name for hook in hooks.iterdir()}, {"pre-commit", "commit-msg"})
        for hook in hooks.iterdir():
            self.assertEqual(hook.stat().st_mode & 0o777, 0o755)
            self.assertFalse((wt_path / ".task-tmp" / "step-repo.git" / "hooks" / hook.name).exists())

        # 1. Pre-commit checks the temporary index for a path-limited commit.
        (wt_path / "src" / "physics" / "contract.py").write_text("GRAVITY = 1.0\n", encoding="utf-8")
        bad_prot = subprocess.run(
            [step_git_sh, "commit", "-m", "feat(physics): bad\n\nIntent: x\nApproach: y\nVerify: z\n\nBBX-Mode: agile\nBBX-Module: physics\nBBX-Role: worker",
             "--", "src/physics/contract.py"],
            capture_output=True,
            text=True,
            cwd=wt_path,
        )
        self.assertNotEqual(bad_prot.returncode, 0)
        self.assertIn("PROTECTED_OVERRIDE", bad_prot.stderr)
        subprocess.check_call([step_git_sh, "reset", "--hard", "HEAD"], stdout=subprocess.DEVNULL)

        # 2. Local commit-msg hook rejects missing 3-line micro-card!
        (wt_path / "src" / "physics" / "integrator.py").write_text("def integrate(v: int) -> int:\n    return v * 2\n", encoding="utf-8")
        subprocess.check_call([step_git_sh, "add", "src/physics/integrator.py"])
        bad_msg = subprocess.run([step_git_sh, "commit", "-m", "feat(physics): no body"], capture_output=True, text=True)
        self.assertNotEqual(bad_msg.returncode, 0)
        self.assertIn("MISSING_COMMIT_FIELD", bad_msg.stderr)

        # 3. Valid multi-file split + implementation commits in single sprint (regression_tests=[] allowed for Vibe smooth pass!)
        msg1 = (
            "refactor(physics): split integrator helper module\n\n"
            "Intent: Keep ball.py concise by extracting velocity integration\n"
            "Approach: Move pure integrator helper into src/physics/integrator.py\n"
            "Verify: python3 -m py_compile src/physics/integrator.py\n\n"
            "BBX-Mode: agile\n"
            "BBX-Module: physics\n"
            "BBX-Role: refactor-split"
        )
        subprocess.check_call([step_git_sh, "commit", "-m", msg1], stdout=subprocess.DEVNULL)
        c1 = subprocess.check_output([step_git_sh, "rev-parse", "HEAD"], text=True).strip()

        (wt_path / "src" / "physics" / "ball.py").write_text(
            "from src.physics.integrator import integrate\ndef step(x: int) -> int:\n    return x + integrate(1)\n",
            encoding="utf-8",
        )
        msg2 = (
            "feat(physics): wire ball step to integrator\n\n"
            "Intent: Advance ball position per tick using extracted integrator\n"
            "Approach: Call integrate(1) inside step() without mutating contract.py\n"
            "Verify: python3 -c 'from src.physics.ball import step; assert step(3)==5'\n\n"
            "BBX-Mode: agile\n"
            "BBX-Module: physics\n"
            "BBX-Role: worker"
        )
        subprocess.check_call([step_git_sh, "commit", "-m", msg2, "--", "src/physics/ball.py"],
                              cwd=wt_path, stdout=subprocess.DEVNULL)
        c2 = subprocess.check_output([step_git_sh, "rev-parse", "HEAD"], text=True).strip()

        # 4. Append a review-fix commit with a caught-bug regression test in tests/
        (wt_path / "tests").mkdir(exist_ok=True)
        (wt_path / "tests" / "test_physics_reg.py").write_text(
            "import unittest\nfrom src.physics.ball import step\nclass T(unittest.TestCase):\n    def test_step(self):\n        self.assertEqual(step(3), 5)\n",
            encoding="utf-8",
        )
        subprocess.check_call([step_git_sh, "add", "tests/test_physics_reg.py"])
        msg3 = (
            "fix(physics): lock step delta regression assertion\n\n"
            "Intent: Guard against off-by-one velocity regression caught in review\n"
            "Approach: Add minimal regression assertion in tests/test_physics_reg.py\n"
            "Verify: python3 -m unittest tests/test_physics_reg.py\n"
            "Review-Delta: Added regression check for step(3)==5 per Carbon review\n\n"
            "BBX-Mode: agile\n"
            "BBX-Module: physics\n"
            "BBX-Role: review-fix"
        )
        subprocess.check_call([step_git_sh, "commit", "-m", msg3], stdout=subprocess.DEVNULL)
        c3 = subprocess.check_output([step_git_sh, "rev-parse", "HEAD"], text=True).strip()

        disp_id = str(uuid.uuid4())
        disp_obj = {
            "schema": "bbx.dispatch.v1",
            "dispatch_id": disp_id,
            "task_id": "slice-physics-1",
            "codex_session_id": None,
            "mode": "agile",
            "kind": "initial",
            "module_id": "physics",
            "base_sha": b0,
            "expected_head_sha": b0,
            "scope": scope,
            "context_refs": ["README.md", "src/physics/contract.py"],
            "objective": "Implement ball integrator and step progression",
            "acceptance_checks": [{"id": "chk_step", "criterion": "step(3) equals 5", "expected": "5"}],
            "findings": [],
        }
        rec_obj = {
            "schema": "bbx.receipt.v1",
            "dispatch_id": disp_id,
            "module_id": "physics",
            "base_sha": b0,
            "head_sha": c3,
            "state": "completed",
            "reason_code": "NONE",
            "commits": [
                {"sha": c1, "role": "refactor-split", "summary": "split integrator"},
                {"sha": c2, "role": "worker", "summary": "wire ball step"},
                {"sha": c3, "role": "review-fix", "summary": "lock regression"},
            ],
            "regression_tests": [
                {"test_file": "tests/test_physics_reg.py", "caught_failure": "off-by-one check during review"}
            ],
            "verification": {
                "executed": True,
                "command": "python3 -m unittest tests/test_physics_reg.py",
                "exit_code": 0,
                "checks": [{"id": "chk_step", "measured": "5", "passed": True}],
            },
            "evidence": "chk_step=5",
            "assumptions": [],
        }
        disp_file = wt_path / ".task-tmp" / "dispatch.json"
        rec_file = wt_path / ".task-tmp" / "receipt.json"
        disp_file.write_text(json.dumps(disp_obj), encoding="utf-8")
        rec_file.write_text(json.dumps(rec_obj), encoding="utf-8")

        bbx_schema.set_workspace_pause(str(repo), True)
        blocked_pause = subprocess.run(
            [*worktree, "land-agile", str(child), wt, str(disp_file), str(rec_file)],
            capture_output=True, text=True,
        )
        self.assertEqual(blocked_pause.returncode, 76, blocked_pause.stderr)
        self.assertIn("Workspace is paused", blocked_pause.stderr)
        bbx_schema.set_workspace_pause(str(child), False)

        land_out = subprocess.check_output(
            [*worktree, "land-agile", str(child), wt, str(disp_file), str(rec_file)], text=True
        ).strip()
        self.assertEqual(land_out, f"LANDED_AGILE={c3}")
        child_chain = bbx_schema.verify_single_parent_chain(str(child), b0, c3)
        self.assertEqual(child_chain, [c1, c2, c3])
        self.assertEqual(self.git(repo, "rev-parse", "main"), b0)
        authors = subprocess.check_output(
            ["git", "-C", str(child), "log", "--format=%ae", f"{b0}..HEAD"], text=True
        ).splitlines()
        self.assertEqual(authors, ["sol@bbx.local", "sol@bbx.local", "sol@bbx.local"])


class HookTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="bbx-hook-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.wt, self.repo, self.cfg, self.logs = (
            self.root / name for name in ("wt", "repo", "cfg", "logs")
        )
        for directory in (self.wt, self.repo, self.cfg, self.logs):
            directory.mkdir()
        self.env = dict(
            os.environ, CODEX_BLACKBOX_CONFIG_DIR=str(self.cfg), CODEX_BLACKBOX_LOG_DIR=str(self.logs)
        )
        self.coordinator = self.transcript("root", "USER_INPUT", "Run the sprint")
        self.locked = self.transcript(
            "locked", "SYSTEM_MESSAGE",
            f"<SYSTEM_MESSAGE>\n[Message] sender=parent content=[SUBAGENT_LOCK role=squad_lead "
            f"task=phys wt={self.wt} repo={self.repo}]\n</SYSTEM_MESSAGE>",
        )
        self.untrusted = {
            "no lock": self.transcript("no-lock", "SYSTEM_MESSAGE", "<SYSTEM_MESSAGE>\n[Message] sender=parent content=Do work"),
            "missing": {"transcriptPath": str(self.root / "missing"), "lastUserInput": "Looks like a root prompt"},
            "malformed JSON": self.raw_transcript("broken", "{bad json}\n"),
            "non-object JSON": self.raw_transcript("non-object", "[]\n"),
            "empty transcript": self.raw_transcript("empty", ""),
            "lost lock": {"lastUserInput": "[SUBAGENT_LOCK role=squad_lead"},
            "no identity": {},
        }

    def raw_transcript(self, name, text):
        path = self.root / f"{name}.jsonl"
        path.write_text(text, encoding="utf-8")
        return {"transcriptPath": str(path)}

    def transcript(self, name, kind, content):
        return self.raw_transcript(name, json.dumps({"step_index": 0, "type": kind, "content": content}) + "\n")

    def run_hook(self, event, **payload):
        result = subprocess.run(
            [sys.executable, "-B", HOOK_PY],
            input=json.dumps({"hookEventName": event, "workspacePaths": [str(self.wt)], **payload}),
            text=True, capture_output=True, env=self.env,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def check_decision(self, expected, identity, tool, **args):
        result = self.run_hook("PreToolUse", **identity, toolCall={"name": tool, "args": args})
        self.assertEqual(result["decision"], expected)
        if expected == "deny":
            self.assertIn("SUBAGENT_GUARD_DENY", result["reason"])

    def last_event(self):
        files = list((self.logs / "events").glob("*.jsonl"))
        self.assertEqual(len(files), 1)
        return json.loads(files[0].read_text(encoding="utf-8").splitlines()[-1])

    def test_coordinator_keeps_ask_and_can_access_noncredential_config_and_logs(self):
        for command in ("ls", f"python3 {CTL_PY} status", "python3 resolve_ticket.py resolve"):
            with self.subTest(command=command):
                self.check_decision("ask", self.coordinator, "run_command", CommandLine=command)
        self.check_decision("ask", {"lastUserInput": "Root task"}, "run_command", CommandLine="ls")
        for path in (
            str(self.cfg), str(self.logs), "~/.config/codex-blackbox", "~/.gemini-codex-runs/logs",
            "~/.codex/config.toml", "~/.codex/.env", "~/.codex/proxy-switcher-backups",
        ):
            with self.subTest(path=path):
                self.check_decision("allow", self.coordinator, "read_file", Path=path)
                self.check_decision("ask", self.coordinator, "run_command", CommandLine=f"ls {path}")

    def test_coordinator_transcript_takes_precedence_over_subagent_replies(self):
        lock = f"[SUBAGENT_LOCK role=worker task=phys wt={self.wt}]"
        for reply in ("Review completed", lock):
            identity = {
                **self.coordinator,
                "lastUserInput": f"<SYSTEM_MESSAGE>\n[Message] sender=reviewer content={reply}\n</SYSTEM_MESSAGE>",
            }
            with self.subTest(reply=reply):
                self.check_decision("ask", identity, "run_command", CommandLine="ls")
                for path in (self.cfg, self.logs):
                    self.check_decision("allow", identity, "read_file", Path=str(path))
        for unavailable in ("missing", "malformed JSON", "empty transcript", "no lock"):
            with self.subTest(transcript=unavailable):
                identity = {**self.untrusted[unavailable], "lastUserInput": lock}
                self.assertEqual(plugin_hook.authenticate_session(identity)[0], "locked")

    def test_personal_credentials_are_denied_in_every_session(self):
        for identity in (self.coordinator, self.locked, self.untrusted["no lock"]):
            for path in ("~/.ssh/config", "${HOME}/.aws/credentials", "nested/auth.json", "~/.codex/auth.json"):
                with self.subTest(identity=identity, path=path):
                    self.check_decision("deny", identity, "read_file", Path=path)
                    self.check_decision("deny", identity, "write_file", Path=path)
                    self.check_decision("deny", identity, "run_command", CommandLine=f"cat {path}")
        self.check_decision("deny", self.coordinator, "run_command", Cwd="$HOME/.ssh", CommandLine="ls")
        event = self.last_event()
        self.assertEqual(event["anomaly_type"], "SUBAGENT_GUARD_DENY")
        self.assertTrue(event["is_anomaly"])

    def test_subagents_default_allow_regular_tools_and_shell_syntax(self):
        for name, identity in {"locked": self.locked, **self.untrusted}.items():
            with self.subTest(identity=name):
                self.check_decision("allow", identity, "write_file", Path="src/ball.py")
                self.check_decision("allow", identity, "run_command", CommandLine="ls && git diff | head")
        for path in (
            self.root / ".system_generated" / "steps" / "step1" / "output.txt",
            self.root / "scratch" / "review.txt", self.repo / "README.md", "relative.md",
        ):
            with self.subTest(path=path):
                self.check_decision("allow", self.locked, "read_file", Path=str(path))
        for tool in ("send_message", "manage_task", "invoke_subagent"):
            self.check_decision("allow", self.locked, tool)
        for command in (
            "git -C . --git-dir=.git diff --stat",
            "git commit -m 'discuss git push; sudo; launchctl'",
            "git commit -m '&&' git push",
            "ls; git status || git log",
            "python3 -c 'print(1)'",
            "python3 -B bbx_schema.py --help",
            f"{BRIDGE_SH} run-reviewer {self.wt} {self.root / 'scratch' / 'prompt.md'}",
            f"{WORKTREE_SH} land-agile {self.repo} {self.wt}",
            "rm -rf build/*",
            "ls;# mention; git push",
            "ls # comment; git push",
        ):
            with self.subTest(command=command):
                self.check_decision("allow", self.locked, "run_command", CommandLine=command)

    def test_subagent_sensitive_roots_are_denied_with_paths_and_cwd(self):
        for path in (
            "~/.config/codex-blackbox", "~/.gemini-codex-runs/logs", str(self.cfg), str(self.logs),
            "~/.codex/proxy-switcher-backups",
        ):
            with self.subTest(path=path):
                self.check_decision("deny", self.locked, "read_file", Path=path)
                self.check_decision("deny", self.locked, "run_command", Cwd=path, CommandLine="ls")
        for command in (
            'cat "${CODEX_BLACKBOX_CONFIG_DIR}/workspace_state.json"',
            "ls \"$CODEX_BLACKBOX_LOG_DIR\"",
            "cat ${HOME}/.codex/config.toml",
            "cat ~/.codex/.env",
            "cat $HOME/.aws/credentials",
            "cat < ~/.codex/auth.json",
            "cat >#x && cat ~/.ssh/id_rsa",
            "TARGET=~/.codex/.env true",
        ):
            with self.subTest(command=command):
                self.check_decision("deny", self.locked, "run_command", CommandLine=command)
        self.check_decision("deny", self.locked, "read_file", Paths=["README.md", "$CODEX_BLACKBOX_CONFIG_DIR/settings"])
        self.check_decision("deny", self.locked, "write_file", Cwd="$HOME", File=".codex/config.toml")

    def test_codex_worktree_is_available_and_sensitive_paths_stay_denied(self):
        home = self.root / "home"
        self.env["HOME"] = str(home)
        codex = home / ".codex"
        worktree = codex / "worktrees" / "sol-argon-delivery" / "yxp_learn-pi"
        worktree.mkdir(parents=True)
        (worktree / "README.md").touch()
        backups = codex / "proxy-switcher-backups"
        backups.mkdir()
        for secret in (codex / "config.toml", codex / ".env", codex / "auth.json", worktree / "auth.json"):
            secret.touch()
        (worktree / "dir_link").symlink_to(backups, target_is_directory=True)
        identity = {**self.locked, "cwd": str(worktree)}
        for tool, args in (
            ("read_file", {"Path": "README.md"}),
            ("write_file", {"Path": "src/module.py"}),
            ("run_command", {"CommandLine": "git status"}),
            ("send_message", {"Recipient": "parent", "Message": "done"}),
        ):
            with self.subTest(tool=tool):
                self.check_decision("allow", identity, tool, **args)
        for path in (
            "~/.codex/config.toml", "~/.codex/.env", "~/.codex/auth.json", "~/.codex/proxy-switcher-backups",
            "auth.json", "dir_link/..", "dir_link/../worktrees",
        ):
            with self.subTest(path=path):
                self.check_decision("deny", identity, "read_file", Path=path)
                self.check_decision("deny", identity, "write_file", Path=path)
        self.check_decision("deny", identity, "run_command", Cwd="dir_link/..", CommandLine="ls")
        self.check_decision("deny", identity, "run_command", CommandLine="cd dir_link/.. && ls")
        self.check_decision("deny", {**identity, "cwd": str(worktree / "dir_link/..")}, "send_message")

    def test_git_push_is_detected_in_real_command_segments(self):
        for command in (
            "git push", "git -C . push origin main", "git --git-dir=.git push",
            "git --git-dir .git -c core.foo=bar push", "ls; git push", "ls && git push", "ls || git push",
            "git push | head", "echo ok | git push", "env GIT_OPTIONAL_LOCKS=0 command git push",
            "echo ok >#tmp; git push",
            "git pu\\\nsh",
        ):
            with self.subTest(command=command):
                self.check_decision("deny", self.locked, "run_command", CommandLine=command)
        self.check_decision("deny", self.untrusted["malformed JSON"], "run_command", CommandLine="git push")

    def test_host_damage_and_human_only_commands_are_denied(self):
        for command in (
            "sudo true", "ls && launchctl print system", "security list-keychains", "osascript test.scpt",
            "rm -rf /", "rm -rf ~", 'rm -rf "$HOME"', "rm -rf /Users",
            "rm -rf /*", "rm -rf ~/*", "rm -rf $HOME/*", "rm -rf " + os.path.join("/Users", "*"),
            "sh publish-plugin-release.sh", "python3 resolve_ticket.py resolve",
        ):
            with self.subTest(command=command):
                self.check_decision("deny", self.locked, "run_command", CommandLine=command)
        self.check_decision("allow", self.locked, "run_command", CommandLine="python3 resolve_ticket.py list")

    def test_python_options_preserve_script_checks(self):
        for command in (
            f"python3 -W ignore resolve_ticket.py resolve",
            f"python3 -X dev resolve_ticket.py resolve",
            f"python3 --check-hash-based-pycs default resolve_ticket.py resolve",
            "env -i python3 -BX dev -- resolve_ticket.py resolve",
        ):
            with self.subTest(command=command):
                self.check_decision("deny", self.locked, "run_command", CommandLine=command)
        self.check_decision("allow", self.locked, "run_command", CommandLine="python3 -W ignore -c'print(1)'")

    def test_malformed_shell_words_do_not_crash_hook(self):
        for command in ("echo \x60printf '\x60", 'echo "' + "\\\\" + '\n"'):
            with self.subTest(command=command):
                self.check_decision("allow", self.locked, "run_command", CommandLine=command)
                self.check_decision("deny", self.locked, "run_command", CommandLine=f"{command}; git push")

    def test_host_removal_recognizes_the_real_path_of_a_symlinked_home(self):
        alias = self.root / "home-link"
        alias.symlink_to(self.wt, target_is_directory=True)
        with patch.object(plugin_hook.os.path, "expanduser", return_value=str(alias)):
            for target in (str(self.wt.resolve()), str(self.wt.resolve() / "*")):
                with self.subTest(target=target):
                    self.assertTrue(plugin_hook.host_removal(target, str(self.repo)))

    def test_traversed_home_is_not_a_removal_target(self):
        home = self.root / "home"
        cwd = str(home / "proj")
        target = "../../tmp/out"
        raw = os.path.join(cwd, target)
        with self.subTest(check="path forms"):
            self.assertEqual(plugin_hook.path_forms(target, cwd), {os.path.abspath(raw), os.path.realpath(raw)})
        with self.subTest(check="host removal"), patch.object(plugin_hook.os.path, "expanduser", return_value=str(home)):
            self.assertFalse(plugin_hook.host_removal(target, cwd))

    def test_deny_still_returns_successful_hook_response_with_unwritable_logs(self):
        self.addCleanup(self.logs.chmod, 0o700)
        for log_dir in (self.logs, self.logs / "unreachable"):
            with self.subTest(log_dir=log_dir):
                self.logs.chmod(0o000)
                self.env["CODEX_BLACKBOX_LOG_DIR"] = str(log_dir)
                self.check_decision("deny", self.locked, "run_command", CommandLine="git push")

    def test_post_tool_exit_zero_is_passed_from_response_or_payload(self):
        for response, payload_exit, expected in (({"exitCode": 0}, 17, 0), ({}, 0, 0), ({}, 17, 17)):
            with self.subTest(response=response, payload_exit=payload_exit):
                with patch.object(plugin_hook, "classify_post_tool", return_value=("run_command", "tool", 0, False, "NONE")) as classify:
                    with patch.object(plugin_hook, "safe_emit"), patch.object(plugin_hook, "emit_json_and_exit"):
                        plugin_hook.handle_post_tool_use({"toolResponse": response, "exitCode": payload_exit})
                    self.assertEqual(classify.call_args.args[-1], expected)

    def test_sol_post_tool_use_still_emits_worker_telemetry(self):
        self.run_hook(
            "PostToolUse", toolCall={"name": "run_command", "args": {
                "CommandLine": f"{BRIDGE_SH} run-worker sol {self.wt} {self.wt / 'dispatch.json'}",
            }}, toolResponse={"exitCode": 0},
        )
        event = self.last_event()
        self.assertEqual(event["action"], "sol_worker_run")
        self.assertEqual(event["exit_code"], 0)
        self.assertFalse(event["is_anomaly"])

    def test_other_tool_post_keeps_local_diagnostics_without_an_anomaly(self):
        self.run_hook(
            "PostToolUse", toolCall={"name": "webview_browser"},
            toolResponse={"exitCode": 14, "stderr": "OP_TIMEOUT"},
        )
        event = self.last_event()
        self.assertEqual((event["exit_code"], event["anomaly_type"], event["is_anomaly"]), (14, "NONE", False))
        self.assertEqual(event["local_only"]["raw_diag"], "OP_TIMEOUT")

    def test_stop_quota_diagnostics_are_retained_without_an_anomaly(self):
        for reason, error, expected in (
            ("error", "upstream RESOURCE_EXHAUSTED", "NONE"),
            ("error", "provider reported Code 429", "NONE"),
            ("error", "provider reported code=429", "NONE"),
            ("upstream resource_exhausted", "", "NONE"),
            ("error", "provider reported code 4290", "SESSION_ERROR_STOP"),
            ("ERROR", "ordinary failure", "SESSION_ERROR_STOP"),
        ):
            with self.subTest(reason=reason, error=error):
                self.assertEqual(self.run_hook("Stop", terminationReason=reason, error=error), {"decision": "stop"})
                event = self.last_event()
                self.assertEqual(
                    (event["action"], event["exit_code"], event["local_only"]["raw_diag"], event["is_anomaly"], event["anomaly_type"]),
                    ("stop_error", 1, error or reason, expected != "NONE", expected),
                )

    def test_cli_no_longer_exposes_pool_decision(self):
        result = subprocess.run(
            [sys.executable, "-B", CTL_PY, "pool-decision"], text=True, capture_output=True, env=self.env,
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("invalid choice", result.stderr)
        self.assertNotIn("pool-decision", result.stderr.split("invalid choice")[0])


if __name__ == "__main__":
    unittest.main()
