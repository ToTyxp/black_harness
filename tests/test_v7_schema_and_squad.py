#!/usr/bin/env python3
"""Comprehensive offline unit & integration tests for BBX V7.0:
- Orthogonal workspace state (`agile` default for clean repos, zero-downgrade `strict` for legacy/contract repos, bidirectional trunk sync)
- Deny-Overrides directory/glob scope (`Protected > Allowed`) & per-commit `(parent_tree, child_tree)` audit (blocks modify-then-revert bypass)
- `--no-local` zero-hardlink clone isolation + `.task-tmp/bbx-step-git` 0.01s local hooks + Vibe-coding `regression_tests: []` smooth pass
- Quarantined bundle single-OID import, `dispatch.schema.json` / `receipt.schema.json` binding, `resume-worker` delta, session-hijack & wrong-parent rejection, and linear `land-agile`
- Coordinator authentication, explicit hook denials, and lifecycle telemetry
"""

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

REPO_ROOT = Path(__file__).resolve().parent.parent
PLUGIN_ROOT = REPO_ROOT / "plugin"
sys.path.insert(0, str(PLUGIN_ROOT / "scripts"))

import bbx_ctl  # noqa: E402
import bbx_schema  # noqa: E402
import plugin_hook  # noqa: E402

WORKTREE_SH = str(PLUGIN_ROOT / "runtime" / "worktree.sh")
BRIDGE_SH = str(PLUGIN_ROOT / "runtime" / "codex-bridge.sh")
HOOK_PY = str(PLUGIN_ROOT / "scripts" / "plugin_hook.py")
CTL_PY = str(PLUGIN_ROOT / "scripts" / "bbx_ctl.py")


class TestBBXV7SchemaAndSquad(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.sbox = Path(self._tmp.name)
        self.cfg_dir = self.sbox / "cfg"
        self.log_dir = self.sbox / "logs"
        self.cfg_dir.mkdir(mode=0o700)
        self.log_dir.mkdir(mode=0o700)
        self._old_cfg = os.environ.get("CODEX_BLACKBOX_CONFIG_DIR")
        self._old_log = os.environ.get("CODEX_BLACKBOX_LOG_DIR")
        os.environ["CODEX_BLACKBOX_CONFIG_DIR"] = str(self.cfg_dir)
        os.environ["CODEX_BLACKBOX_LOG_DIR"] = str(self.log_dir)
        self.created_wts: list[tuple[str, str]] = []

    def tearDown(self) -> None:
        for repo_p, wt_p in self.created_wts:
            subprocess.run([WORKTREE_SH, "cleanup", repo_p, wt_p], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            wt_repo_dir = Path(wt_p).parent.parent
            if wt_repo_dir.name.startswith("repo-") or wt_repo_dir.exists():
                subprocess.run(["rm", "-rf", str(wt_repo_dir)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if self._old_cfg is None:
            os.environ.pop("CODEX_BLACKBOX_CONFIG_DIR", None)
        else:
            os.environ["CODEX_BLACKBOX_CONFIG_DIR"] = self._old_cfg
        if self._old_log is None:
            os.environ.pop("CODEX_BLACKBOX_LOG_DIR", None)
        else:
            os.environ["CODEX_BLACKBOX_LOG_DIR"] = self._old_log
        self._tmp.cleanup()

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

    def test_workspace_mode_defaults_migration_and_bidirectional_sync(self) -> None:
        # 1. Brand-new ordinary repo -> defaults to agile!
        new_repo = self.sbox / "brand_new_app"
        b0 = self._init_git_repo(new_repo)
        st_new = bbx_schema.get_workspace_state(str(new_repo))
        self.assertEqual(st_new["governance_mode"], "agile")
        self.assertFalse(st_new["paused"])
        self.assertEqual(st_new["effective_mode"], "agile")

        # 2. Unmarked repo with openspec/changes/<id> -> preserved as strict (zero silent downgrade!)
        legacy_contract_repo = self.sbox / "legacy_contract_repo"
        self._init_git_repo(legacy_contract_repo)
        (legacy_contract_repo / "openspec" / "changes" / "feat-1").mkdir(parents=True)
        st_leg = bbx_schema.get_workspace_state(str(legacy_contract_repo))
        self.assertEqual(st_leg["governance_mode"], "strict")

        # 3. Legacy v6 {"mode": "paused"} migrates to (strict, paused=True), NOT unpausing!
        v6_paused_repo = self.sbox / "v6_paused_repo"
        self._init_git_repo(v6_paused_repo)
        ws_real = os.path.realpath(str(v6_paused_repo))
        st_file = self.cfg_dir / "workspace_state.json"
        st_file.write_text(json.dumps({"workspaces": {ws_real: {"mode": "paused"}}}), encoding="utf-8")
        st_mig = bbx_schema.get_workspace_state(ws_real)
        self.assertEqual(st_mig["governance_mode"], "strict")
        self.assertTrue(st_mig["paused"])
        self.assertEqual(st_mig["effective_mode"], "paused")
        self.assertEqual(st_mig["workspace_mode"], "paused")

        # 4. Bidirectional handoff agile -> strict (initializes bare repo at b0) -> advance bare -> strict -> agile syncs main!
        bare_repo = self.sbox / "release.git"
        sw_strict = bbx_schema.sync_and_switch_governance_mode(str(new_repo), "strict", bare_repo=str(bare_repo))
        self.assertEqual(sw_strict["governance_mode"], "strict")
        bare_main = subprocess.check_output(["git", f"--git-dir={bare_repo}", "rev-parse", "refs/heads/main"], text=True).strip()
        self.assertEqual(bare_main, b0)

        # Simulate a promoted commit in bare_repo
        tmp_clone = self.sbox / "tmp_prom"
        subprocess.check_call(["git", "clone", "--quiet", str(bare_repo), str(tmp_clone)])
        subprocess.check_call(["git", "-C", str(tmp_clone), "config", "user.name", "BBX Sol"])
        subprocess.check_call(["git", "-C", str(tmp_clone), "config", "user.email", "sol@bbx.local"])
        (tmp_clone / "README.md").write_text("# Demo v2\n", encoding="utf-8")
        subprocess.check_call(["git", "-C", str(tmp_clone), "commit", "--quiet", "-am", "feat: v2"])
        b1 = subprocess.check_output(["git", "-C", str(tmp_clone), "rev-parse", "HEAD"], text=True).strip()
        subprocess.check_call(["git", "-C", str(tmp_clone), "push", "--quiet", "origin", "main"])

        sw_agile = bbx_schema.sync_and_switch_governance_mode(str(new_repo), "agile")
        self.assertEqual(sw_agile["governance_mode"], "agile")
        ws_main_after = subprocess.check_output(["git", "-C", str(new_repo), "rev-parse", "refs/heads/main"], text=True).strip()
        self.assertEqual(ws_main_after, b1)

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
        repo = self.sbox / "repo-agile"
        b0 = self._init_git_repo(repo)

        wt = subprocess.check_output(
            [WORKTREE_SH, "create", str(repo), "run-v7", "physics", b0, "--mode", "agile"], text=True
        ).strip()
        self.created_wts.append((str(repo), wt))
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
        step_git_sh = str(wt_path / ".task-tmp" / "bbx-step-git")

        # 1. Local pre-commit hook rejects touching protected contract.py in 0.01s!
        (wt_path / "src" / "physics" / "contract.py").write_text("GRAVITY = 1.0\n", encoding="utf-8")
        subprocess.check_call([step_git_sh, "add", "src/physics/contract.py"])
        bad_prot = subprocess.run(
            [step_git_sh, "commit", "-m", "feat(physics): bad\n\nIntent: x\nApproach: y\nVerify: z\n\nBBX-Mode: agile\nBBX-Module: physics\nBBX-Role: worker"],
            capture_output=True,
            text=True,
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
        subprocess.check_call([step_git_sh, "add", "src/physics/ball.py"])
        msg2 = (
            "feat(physics): wire ball step to integrator\n\n"
            "Intent: Advance ball position per tick using extracted integrator\n"
            "Approach: Call integrate(1) inside step() without mutating contract.py\n"
            "Verify: python3 -c 'from src.physics.ball import step; assert step(3)==5'\n\n"
            "BBX-Mode: agile\n"
            "BBX-Module: physics\n"
            "BBX-Role: worker"
        )
        subprocess.check_call([step_git_sh, "commit", "-m", msg2], stdout=subprocess.DEVNULL)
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

        # Pausing workspace MUST block land-agile (Astra P0-6)!
        bbx_ctl.set_workspace_mode(str(repo), "paused")
        blocked_pause = subprocess.run(
            [WORKTREE_SH, "land-agile", str(repo), wt, str(disp_file), str(rec_file)],
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(blocked_pause.returncode, 0)
        bbx_ctl.set_workspace_mode(str(repo), "active")
        # Refresh wt mode_epoch to current epoch after pause/resume test
        cg = Path(bbx_schema._repo_common_git(os.path.realpath(str(repo))))
        for mp in (cg / "gate-receipts" / "worktrees").glob("*.json"):
            with open(mp, encoding="utf-8") as mf:
                md = json.load(mf)
            md["mode_epoch"] = bbx_schema.get_workspace_state(str(repo))["mode_epoch"]
            bbx_schema._atomic_write_json(str(mp), md)

        seatbelt = Path("/usr/bin/sandbox-exec")
        if seatbelt.is_file():
            probe = subprocess.run(
                [str(seatbelt), "-p", "(version 1) (allow default)", "/usr/bin/true"],
                text=True, capture_output=True,
            )
            if probe.returncode and "sandbox_apply: Operation not permitted" in probe.stderr:
                self.skipTest("The enclosing macOS sandbox forbids the nested Seatbelt bundle export")

        # Land agile cleanly and verify ALL 3 linear commits + dedicated BBX Sol author are preserved on main!
        land_out = subprocess.check_output(
            [WORKTREE_SH, "land-agile", str(repo), wt, str(disp_file), str(rec_file)], text=True
        ).strip()
        self.assertEqual(land_out, f"LANDED_AGILE={c3}")
        main_chain = bbx_schema.verify_single_parent_chain(str(repo), b0, c3)
        self.assertEqual(main_chain, [c1, c2, c3])
        authors = subprocess.check_output(
            ["git", "-C", str(repo), "log", "--format=%ae", f"{b0}..HEAD"], text=True
        ).splitlines()
        self.assertEqual(authors, ["sol@bbx.local", "sol@bbx.local", "sol@bbx.local"])


class HookTests(unittest.TestCase):
    RECEIPT = "gate-receipts/candidates/abc.human.json"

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
        for path in (str(self.cfg), str(self.logs), "~/.config/codex-blackbox", "~/.gemini-codex-runs/logs"):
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
        self.check_decision("allow", {**self.coordinator, "lastUserInput": lock}, "write_file", Path=self.RECEIPT)
        for unavailable in ("missing", "malformed JSON", "empty transcript", "no lock"):
            with self.subTest(transcript=unavailable):
                identity = {**self.untrusted[unavailable], "lastUserInput": lock}
                self.assertEqual(plugin_hook.authenticate_session(identity)[0], "locked")

    def test_personal_credentials_are_denied_in_every_session(self):
        for identity in (self.coordinator, self.locked, self.untrusted["no lock"]):
            for path in ("~/.ssh/config", "${HOME}/.aws/credentials", "nested/auth.json"):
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
            "git commit -m 'document $(git push)'",
            "ls; git status || git log",
            "python3 -c 'print(1)'",
            "python3 -B bbx_schema.py --help",
            f"{BRIDGE_SH} run-reviewer {self.wt} {self.root / 'scratch' / 'prompt.md'}",
            f"{WORKTREE_SH} land-agile {self.repo} {self.wt}",
            "rm -rf build/*",
            "cat <<'DATA'\ngit push\nDATA",
            "ls;# mention; git push",
        ):
            with self.subTest(command=command):
                self.check_decision("allow", self.locked, "run_command", CommandLine=command)

    def test_subagent_sensitive_roots_are_denied_with_paths_cwd_and_inline_arguments(self):
        for path in ("~/.codex", "~/.config/codex-blackbox", "~/.gemini-codex-runs/logs", str(self.cfg), str(self.logs)):
            with self.subTest(path=path):
                self.check_decision("deny", self.locked, "read_file", Path=path)
                self.check_decision("deny", self.locked, "run_command", Cwd=path, CommandLine="ls")
        for command in (
            'cat "${CODEX_BLACKBOX_CONFIG_DIR}/workspace_state.json"',
            "ls \"$CODEX_BLACKBOX_LOG_DIR\"",
            "ls ${HOME}/.codex",
            "cat $HOME/.aws/credentials",
            "python3 -c 'from pathlib import Path; Path(\"~/.ssh/config\").expanduser().read_text()'",
            "python3 -c 'from pathlib import Path; (Path.home() / \".aws/credentials\").read_text()'",
            "python3 - <<'PY'\nfrom pathlib import Path\nPath(\"~/.codex/config.toml\").expanduser().read_text()\nPY",
            'sh -c \'cd "$CODEX_BLACKBOX_LOG_DIR"; ls\'',
        ):
            with self.subTest(command=command):
                self.check_decision("deny", self.locked, "run_command", CommandLine=command)
        self.check_decision("deny", self.locked, "read_file", Paths=["README.md", "$CODEX_BLACKBOX_CONFIG_DIR/settings"])
        self.check_decision("deny", self.locked, "write_file", Cwd="$HOME", File=".codex/config.toml")

    def test_human_receipt_write_denied_for_locked_and_untrusted_sessions(self):
        for name, identity in {"locked": self.locked, **self.untrusted}.items():
            with self.subTest(identity=name):
                self.check_decision("deny", identity, "edit_file", Path=str(self.repo / self.RECEIPT))
                self.check_decision(
                    "deny", identity, "write_file", Cwd=str(self.repo / "gate-receipts" / "candidates"),
                    Path="abc.human.json",
                )
                for command in (
                    f"echo data >{self.RECEIPT}", f"cp sample {self.RECEIPT}", f"tee -a {self.RECEIPT}",
                ):
                    self.check_decision("deny", identity, "run_command", CommandLine=command)
        for command in (
            f"echo data 2>> '{self.RECEIPT}'",
            "cd gate-receipts/candidates && touch abc.human.json",
            "cp abc.human.json gate-receipts/candidates/",
            "cp -t gate-receipts/candidates abc.human.json",
            f"dd if=sample of={self.RECEIPT}",
            f"perl -pi -e 's/foo/bar/' {self.RECEIPT}",
            f"python3 -c 'open(\"{self.RECEIPT}\", \"w\")'",
            f"python3 -B -c 'from pathlib import Path; Path(\"{self.RECEIPT}\").write_text(\"data\")'",
            f"python3 -c 'import sys; open(sys.argv[1], mode=\"a\")' {self.RECEIPT}",
        ):
            with self.subTest(command=command):
                self.check_decision("deny", self.locked, "run_command", CommandLine=command)
        for command in (
            f"cat {self.RECEIPT}", f"cat < {self.RECEIPT}", f"cp {self.RECEIPT} backup.json",
            f"python3 -c 'open(\"{self.RECEIPT}\", \"r\").read()'",
            f"python3 -c 'from pathlib import Path; Path(\"note\").write_text(\"{self.RECEIPT}\")'",
            "(cd gate-receipts/candidates); touch abc.human.json",
        ):
            with self.subTest(command=command):
                self.check_decision("allow", self.locked, "run_command", CommandLine=command)
        self.check_decision("allow", self.locked, "read_file", Path=self.RECEIPT)

    def test_git_push_is_detected_in_real_command_segments(self):
        for command in (
            "git push", "git -C . push origin main", "git --git-dir=.git push",
            "git --git-dir .git -c core.foo=bar push", "ls; git push", "ls && git push", "ls || git push",
            "git push | head", "echo ok | git push", "sh -c 'git push'", 'bash -lc "git -C . push"',
            "echo $(git push)", 'echo "$(git push)"', "env GIT_OPTIONAL_LOCKS=0 command git push",
            'echo "$(git -C "$PWD" push)"',
            "git pu\\\nsh", "sh <<'SCRIPT'\ngit push\nSCRIPT",
        ):
            with self.subTest(command=command):
                self.check_decision("deny", self.locked, "run_command", CommandLine=command)
        self.check_decision("deny", self.untrusted["malformed JSON"], "run_command", CommandLine="git push")

    def test_host_damage_and_human_only_commands_are_denied(self):
        for command in (
            "sudo true", "ls && launchctl print system", "security list-keychains", "sh -c 'osascript test.scpt'",
            "rm -rf /", "rm -rf ~", 'rm -rf "$HOME"', "rm -rf /Users",
            "rm -rf /*", "rm -rf ~/*", "rm -rf $HOME/*", "rm -rf " + os.path.join("/Users", "*"),
            "approve-candidate", f"python3 -B {CTL_PY} approve-candidate",
            "python3 record-receipt.py human", "sh publish-plugin-release.sh", "python3 resolve_ticket.py resolve",
        ):
            with self.subTest(command=command):
                self.check_decision("deny", self.locked, "run_command", CommandLine=command)
        self.check_decision("allow", self.locked, "run_command", CommandLine="python3 resolve_ticket.py list")

    def test_python_options_preserve_script_and_inline_checks(self):
        for command in (
            f"python3 -W ignore {CTL_PY} approve-candidate",
            f"python3 -X dev {CTL_PY} approve-candidate",
            f"python3 --check-hash-based-pycs default {CTL_PY} approve-candidate",
            """python3 -c'open("~/.ssh/config")'""",
            """python3 -Wignore -X dev -c 'open("~/.ssh/config")'""",
            """python3 -BX dev -Bc'open("~/.ssh/config")'""",
            """guard_flag=-c; python3 "$guard_flag" 'open("~/.ssh/config")'""",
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
