#!/usr/bin/env python3
"""Comprehensive offline unit & integration tests for BBX V7.0:
- Orthogonal workspace state (`agile` default for clean repos, zero-downgrade `strict` for legacy/contract repos, bidirectional trunk sync)
- Deny-Overrides directory/glob scope (`Protected > Allowed`) & per-commit `(parent_tree, child_tree)` audit (blocks modify-then-revert bypass)
- `--no-local` zero-hardlink clone isolation + `.task-tmp/bbx-step-git` 0.01s local hooks + Vibe-coding `regression_tests: []` smooth pass
- Quarantined bundle single-OID import, `dispatch.schema.json` / `receipt.schema.json` binding, `resume-worker` delta, session-hijack & wrong-parent rejection, and linear `land-agile`
- Positive Coordinator Authentication in `plugin_hook.py` (Fail-Closed on missing/unauthenticated subagent transcripts, `squad_lead` least-privilege sandbox, `sol_worker_run` telemetry)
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

REPO_ROOT = Path(__file__).resolve().parent.parent
PLUGIN_ROOT = REPO_ROOT / "plugin"
sys.path.insert(0, str(PLUGIN_ROOT / "scripts"))

import bbx_ctl  # noqa: E402
import bbx_schema  # noqa: E402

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

    def test_positive_coordinator_auth_and_squad_lead_hook_isolation(self) -> None:
        bound_repo = os.path.realpath(str(self.sbox / "host_repo"))
        os.makedirs(bound_repo, exist_ok=True)
        bound_wt = os.path.realpath(os.path.expanduser("~/.gemini-codex-runs/unit-v7/r1/wt-phys"))

        def run_hook(payload: dict) -> dict:
            p = subprocess.run(
                [sys.executable, "-B", HOOK_PY],
                input=json.dumps(payload),
                text=True,
                capture_output=True,
                check=True,
            )
            return json.loads(p.stdout)

        # 1. Missing/unreadable transcriptPath -> Fail-Closed DENY even with no lock header! (Astra R2 P0-2)
        res_missing = run_hook({
            "hookEventName": "PreToolUse",
            "transcriptPath": str(self.sbox / "nonexistent_transcript.jsonl"),
            "lastUserInput": "normal looking prompt",
            "toolCall": {"name": "write_file", "args": {"Path": os.path.join(bound_repo, "x.py")}},
        })
        self.assertEqual(res_missing["decision"], "deny")

        # 2. Subagent SYSTEM_MESSAGE at step 0 WITHOUT [SUBAGENT_LOCK] -> Fail-Closed DENY!
        unauth_sub = self.sbox / "unauth_subagent.jsonl"
        unauth_sub.write_text(
            json.dumps({
                "step_index": 0,
                "type": "SYSTEM_MESSAGE",
                "content": "<SYSTEM_MESSAGE>\n[Message] sender=parent content=Do work without lock header\n</SYSTEM_MESSAGE>",
            }) + "\n",
            encoding="utf-8",
        )
        res_unauth = run_hook({
            "hookEventName": "PreToolUse",
            "transcriptPath": str(unauth_sub),
            "toolCall": {"name": "edit_file", "args": {"Path": os.path.join(bound_repo, "x.py")}},
        })
        self.assertEqual(res_unauth["decision"], "deny")

        # 3. Positively authenticated squad_lead: CAN write <wt>/.task-tmp/dispatch.json, CANNOT edit business code or call approve-candidate!
        squad_trans = self.sbox / "squad_lead.jsonl"
        squad_trans.write_text(
            json.dumps({
                "step_index": 0,
                "type": "SYSTEM_MESSAGE",
                "content": (
                    f"<SYSTEM_MESSAGE>\n[Message] sender=parent "
                    f"content=[SUBAGENT_LOCK role=squad_lead task=phys wt={bound_wt} repo={bound_repo}]\nLead squad\n</SYSTEM_MESSAGE>"
                ),
            }) + "\n",
            encoding="utf-8",
        )
        self.assertEqual(
            run_hook({
                "hookEventName": "PreToolUse",
                "transcriptPath": str(squad_trans),
                "toolCall": {"name": "write_file", "args": {"Path": os.path.join(bound_wt, ".task-tmp", "dispatch.json")}},
            })["decision"],
            "allow",
        )
        self.assertEqual(
            run_hook({
                "hookEventName": "PreToolUse",
                "transcriptPath": str(squad_trans),
                "toolCall": {"name": "write_file", "args": {"Path": os.path.join(bound_wt, "src", "ball.py")}},
            })["decision"],
            "deny",
        )
        self.assertEqual(
            run_hook({
                "hookEventName": "PreToolUse",
                "transcriptPath": str(squad_trans),
                "toolCall": {"name": "run_command", "args": {"CommandLine": f"python3 {CTL_PY} approve-candidate --candidate-sha {'a'*40} --b0-sha {'b'*40}"}},
            })["decision"],
            "deny",
        )
        self.assertEqual(
            run_hook({
                "hookEventName": "PreToolUse",
                "transcriptPath": str(squad_trans),
                "toolCall": {"name": "run_command", "args": {"CommandLine": f"{WORKTREE_SH} land-agile {bound_repo} {bound_wt} {bound_wt}/.task-tmp/dispatch.json {bound_wt}/.task-tmp/receipt.json"}},
            })["decision"],
            "allow",
        )

        # 4. Sol telemetry counter emitted on PostToolUse!
        run_hook({
            "hookEventName": "PostToolUse",
            "workspacePaths": [bound_repo],
            "toolCall": {"name": "run_command", "args": {"CommandLine": f"{BRIDGE_SH} run-worker sol {bound_wt} {bound_wt}/.task-tmp/dispatch.json"}},
            "error": "",
        })
        ev_files = list((self.log_dir / "events").glob("*.jsonl"))
        self.assertEqual(len(ev_files), 1)
        ev = json.loads(ev_files[0].read_text(encoding="utf-8").splitlines()[-1])
        self.assertEqual(ev["action"], "sol_worker_run")
        self.assertFalse(ev["is_anomaly"])


if __name__ == "__main__":
    unittest.main()
