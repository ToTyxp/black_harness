"""Exercise /bbx-init through its public command, using only temporary repositories."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ENTRY = Path(__file__).resolve().parents[2] / ".agents/skills/bbx-init/scripts/bbx_init.py"
SKILL = ".agents/skills/use-project-docs/SKILL.md"
NOTE = ".agents/notes/implemented/architecture"
EXAMPLE = "# Auth\n\nStatus: implemented\n\n## Decision\n\nLocal sessions.\n\n## Alternatives considered\n\nGuest sessions."
POSTMORTEM = "# Report\n\n## Guardrails\n\nTest the public entrypoint."


class DocumentationInitTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.repo = self.root / "repo 示例"
        self.repo.mkdir()
        self.receipt = self.repo / ".git/bbx/docs-init.json"
        self.exclude = self.repo / ".git/info/exclude"
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        self.env.update(HOME=str(self.root), GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
        self.git("init", "--template=", "--initial-branch=main", "-q")

    def git(self, *argv):
        return subprocess.check_output([
            "git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.org",
            "-c", "core.hooksPath=/dev/null", *argv,
        ], cwd=self.repo, env=self.env, text=True).strip()

    def write(self, name, text):
        file = self.repo / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text, encoding="utf-8")
        return file

    def commit(self, name="fixture"):
        self.git("add", ".")
        self.git("commit", "--allow-empty", "-m", name)
        return self.git("rev-parse", "HEAD")

    def run_init(self, approval=None, *, spec=None, repo=None, error=None):
        cmd = [sys.executable, "-B", str(ENTRY), "apply" if approval is not None else "plan",
               "--repo-path", str(repo or self.repo)]
        if approval is not None:
            cmd += ["--approval-id", approval]
        if spec is not None:
            path = self.root / "options.json"
            path.write_text(json.dumps(spec))
            cmd += ["--spec", str(path)]
        result = subprocess.run(cmd, env=self.env, text=True, capture_output=True, check=False, cwd=self.root)
        self.assertEqual(result.returncode, int(error is not None), result.stderr or result.stdout[:400])
        data = json.loads(result.stdout)
        if error:
            self.assertEqual(data["error"]["code"], error, data)
        return data

    def bootstrap(self, spec=None):
        preview = self.run_init(spec=spec)
        self.assertEqual(preview["status"], "needs_approval")
        result = self.run_init(preview["approval_id"], spec=spec)
        self.assertEqual(result["status"], "initialized")
        self.assertEqual(result["changes"], preview["changes"])
        receipt = json.loads(self.receipt.read_text())
        self.assertEqual(receipt, preview["receipt"])
        return receipt

    def snapshot(self):
        return {str(p.relative_to(self.repo)): (p.stat().st_mode, p.read_bytes())
                for p in self.repo.rglob("*") if p.is_file()}

    def test_empty_main_requires_exact_approval_is_unstaged_and_idempotent(self):
        before = self.snapshot()
        preview = self.run_init()
        self.assertEqual(self.snapshot(), before)
        self.assertEqual({c["path"] for c in preview["changes"]},
                         {"AGENTS.md", SKILL, "<git-common-dir>/bbx/docs-init.json"})
        self.run_init("not-the-approved-diff", error="STALE_PLAN")
        self.assertEqual(self.snapshot(), before)
        receipt = self.bootstrap()
        self.assertTrue(receipt["write_enabled"])
        self.assertEqual(receipt["baseline_oid"], "")
        self.assertEqual(receipt["schema_version"], 1)
        self.assertEqual(receipt["main_worktree"], str(self.repo))
        self.assertEqual(receipt["repo_key"], hashlib.sha256(str(self.repo / ".git").encode()).hexdigest()[:12])
        self.assertEqual(receipt["branch"], "main")
        self.assertEqual(self.receipt.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.git("ls-files"), "")
        self.assertIn(SKILL, (self.repo / "AGENTS.md").read_text())
        self.assertFalse((self.repo / "README.md").exists())
        self.assertFalse((self.repo / "docs").exists())
        self.assertEqual(set(self.git("ls-files", "--others", "--exclude-standard").splitlines()),
                         {"AGENTS.md", SKILL})
        first = self.snapshot()
        self.run_init(preview["approval_id"], error="STALE_PLAN")
        current = self.run_init()
        self.assertEqual((current["status"], current["changes"]), ("unchanged", []))
        self.assertEqual(self.run_init(current["approval_id"])["status"], "unchanged")
        self.assertEqual(first, self.snapshot())

    def test_committing_the_approved_files_preserves_the_initial_baseline(self):
        self.write("README.md", "# Guide")
        original = self.commit()
        self.bootstrap()
        self.commit("accept document integration")
        self.assertEqual(self.run_init()["status"], "unchanged")
        self.write("example.py", "pass")
        self.commit("unrelated change")
        again = self.run_init()
        self.assertEqual((again["changes"], again["receipt"]["baseline_oid"]), ([], original))
        self.write("docs/architecture.md", "# Runtime")
        changed = self.commit("new document")
        proposed = self.run_init()
        self.assertEqual(proposed["status"], "needs_approval")
        self.assertEqual(proposed["receipt"]["baseline_oid"], changed)
        self.assertEqual(json.loads(self.receipt.read_text())["baseline_oid"], original)

    def test_new_clone_has_shared_skill_but_no_write_marker(self):
        self.write("README.md", "# Guide")
        self.commit()
        before = self.bootstrap()
        self.commit("share documentation entry")
        clone = self.root / "clone"
        self.git("clone", "--quiet", "--no-local", "--template=", str(self.repo), str(clone))
        self.assertTrue((clone / SKILL).exists())
        self.assertFalse((clone / ".git/bbx/docs-init.json").exists())
        proposed = self.run_init(repo=clone)
        self.assertEqual([f["path"] for f in proposed["changes"]], ["<git-common-dir>/bbx/docs-init.json"])
        self.assertNotEqual(proposed["receipt"]["repo_key"], before["repo_key"])
        self.assertFalse((clone / ".git/bbx/docs-init.json").exists())

    def test_reading_repo_reuses_guide_and_skill_location(self):
        self.write("README.md", "# Library\nSee the map.")
        self.write("notes/map.md", "# Map\nCurrent learning path.")
        self.write(".agent/skills/study/SKILL.md", "# Existing study workflow.")
        oid = self.commit()
        receipt = self.bootstrap({"roles": {"notes/map.md": "design"}, "routes": {"feature": ["notes/map.md"]}})
        self.assertEqual(receipt["skill_path"], ".agent/skills/use-project-docs/SKILL.md")
        self.assertEqual(receipt["baseline_oid"], oid)
        skill = (self.repo / receipt["skill_path"]).read_text()
        self.assertIn("notes/map.md", skill)
        self.assertIn("pending_docs", skill)
        self.assertNotIn(str(self.repo), skill)
        self.assertFalse((self.repo / "docs").exists())
        self.assertFalse((self.repo / "Makefile").exists())
        self.assertEqual(self.git("diff", "--name-only", "HEAD"), "")
        self.assertEqual(self.git("rev-parse", "HEAD"), oid)

    def test_repository_layout_and_existing_work_remain_intact(self):
        layout = {"allowed_top_level_dirs": ["docs"], "allowed_top_level_files": ["AGENTS.md", "README.md"]}
        self.write("repo-layout.json", json.dumps(layout))
        self.write("README.md", "# App")
        guide = self.write("AGENTS.md", "# Project\n\nRead local rules.\n")
        self.commit()
        guide.write_bytes(b"# Project\r\n\r\nUncommitted rule.\r\n")
        before = guide.read_bytes()
        receipt = self.bootstrap({"additions": {"docs/architecture.md": "# Engine\n\nThe parser validates inputs."}})
        self.assertTrue(guide.read_bytes().startswith(before))
        self.assertEqual(receipt["skill_path"], "docs/skills/use-project-docs/SKILL.md")
        self.assertIn("docs/architecture.md", (self.repo / receipt["skill_path"]).read_text())
        self.assertEqual(self.git("diff", "--cached", "--name-only"), "")
        self.assertFalse((self.repo / ".agents").exists())

    def test_explicit_local_file_registration_does_not_create_personal_notes(self):
        self.write("TODO.md", "private todo")
        self.write("IDEAS.md", "private idea")
        self.write(".git/info/exclude", "/LEARNINGS.md\n# keep")
        spec = {"personal": ["LEARNINGS.md"]}
        preview = self.run_init(spec=spec)
        self.assertNotIn("private todo", str(preview))
        self.assertNotIn("private idea", str(preview))
        self.assertEqual(self.exclude.read_text(), "/LEARNINGS.md\n# keep")
        receipt = self.bootstrap(spec)
        self.assertEqual({r["path"] for r in receipt["documents"] if r["access"] == "local"},
                         {"IDEAS.md", "TODO.md", "LEARNINGS.md"})
        self.assertFalse((self.repo / "LEARNINGS.md").exists())
        self.assertEqual(self.exclude.read_text(), "/LEARNINGS.md\n# keep\n/TODO.md\n/IDEAS.md\n")
        self.assertNotIn("TODO.md", self.git("status", "--porcelain"))
        self.assertEqual(self.run_init(spec=spec)["changes"], [])

    def test_scope_and_template_admission_respect_original_constraints(self):
        note = NOTE + "/2026-12-12-local.md"
        self.write(note, EXAMPLE)
        self.write(".agents/notes/archived/architecture/history.md", EXAMPLE)
        self.write("docs/postmortem/README.md", "# Reports\n\n```markdown\n" + POSTMORTEM + "\n```\n")
        self.write("docs/generated.md", "<!-- generated -->\nDo not edit.")
        self.write("docs/design/system.md", "# System")
        self.write("docs/design/frozen/archive.md", "# Past")
        self.write("AGENTS.md", "# Rules\nRead the design.")
        self.write("app.py", "raise SystemExit(1)")
        self.write("tests/fixtures/README.md", "example fixture")
        self.write("lib/prompts/query.md", "# A tool prompt")
        self.write("lib/format.md", "# Not declared as a shared document")
        self.commit()
        receipt = self.bootstrap()
        grants = {r["path"]: r["access"] for r in receipt["documents"]}
        self.assertEqual({k for k, a in grants.items() if a != "read"}, {"docs/design/system.md"})
        self.assertNotIn("app.py", grants)
        self.assertEqual(grants["lib/prompts/query.md"], "read")
        self.assertEqual(grants["tests/fixtures/README.md"], "read")
        self.assertEqual(receipt["templates"], [
            {"directory": NOTE, "category": "agent_note", "source": note},
            {"directory": "docs/postmortem", "category": "postmortem", "source": "docs/postmortem/README.md"},
        ])
        self.run_init(spec={"roles": {"docs/generated.md": "architecture"}}, error="INVALID_INIT")
        self.run_init(spec={"roles": {"lib/prompts/query.md": "design"}}, error="INVALID_INIT")
        self.run_init(spec={"templates": {".agents/notes/archived/architecture": note}}, error="INVALID_INIT")
        self.run_init(spec={"templates": {NOTE: note}, "read_only": [".agents/notes"]}, error="INVALID_INIT")
        self.assertEqual(self.run_init(spec={"read_only": ["docs/postmortem"]})["receipt"]["templates"],
                         receipt["templates"][:1])

    def test_repeat_preserves_reviewed_limits_and_new_restrictions_narrow_grants(self):
        self.write("docs/design/module.md", "# Context\nPurpose")
        self.write("docs/design/another.md", "# Context\nPurpose")
        self.write("docs/architecture.md", "# Overview")
        self.write(".agents/notes/rejected/architecture/past.md", "# History\n禁止回灌")
        self.commit()
        spec = {"read_only": ["docs/design"], "routes": {"contract": ["docs/architecture.md"]}}
        receipt = self.bootstrap(spec)
        self.assertEqual(receipt["options"], spec)
        self.assertTrue(receipt["write_enabled"])
        again = self.run_init()
        self.assertEqual(again["status"], "unchanged")
        self.assertIn("相同正文", str(again["conflicts"]))
        self.assertEqual({r["path"] for r in receipt["documents"] if r["access"] == "edit"},
                         {"docs/architecture.md"})
        self.write("docs/architecture.md", "# Rules\n事后报告禁止回灌本仓。")
        restricted = self.run_init(spec={"write_enabled": True, "roles": {"docs/architecture.md": "reference"}})
        self.assertFalse(restricted["receipt"]["write_enabled"])
        self.assertIn("docs/architecture.md", str(restricted["conflicts"]))
        self.assertIn("docs/architecture.md", restricted["receipt"]["rules_sha256"])

    def test_ambiguous_templates_remain_disabled_until_selected(self):
        first, second = NOTE + "/one.md", NOTE + "/two.md"
        self.write(first, EXAMPLE)
        self.write(second, EXAMPLE.replace("sessions", "credentials"))
        result = self.run_init()
        self.assertEqual(result["receipt"]["templates"], [])
        self.assertIn(NOTE, str(result["conflicts"]))
        self.run_init(spec={"read_only": ["AGENTS.md"]}, error="INVALID_INIT")
        approved = self.bootstrap({"templates": {NOTE: first}})
        self.assertEqual(approved["templates"], [{"directory": NOTE, "category": "agent_note", "source": first}])
        self.assertEqual(self.run_init()["changes"], [])

    def test_rules_cover_final_bytes_ancestors_and_templates_but_not_ordinary_readme_edits(self):
        rules = {"AGENTS.md", "docs/AGENTS.md", "docs/design/CLAUDE.md", "docs/postmortem/AGENTS.md",
                 ".agents/rules/guide.md", "doc-budgets.json", "repo-layout.json"}
        for name in rules:
            if name.endswith(".json"):
                self.write(name, "{}\n")
            else:
                self.write(name, "\ufeff# Rules\r\n\r\nUse local guidance.\r\n")
        self.write(".gitignore", "docs/design/CLAUDE.md\n")
        self.write("docs/design/service.md", "# Service")
        self.write("docs/postmortem/example.md", POSTMORTEM)
        self.write("offtopic/AGENTS.md", "# Other branch of the docs")
        readme = self.write("README.md", "# Product\n\nRead the guide.")
        self.commit()
        receipt = self.bootstrap()
        self.assertEqual(receipt["rules_sha256"], {
            name: hashlib.sha256((self.repo / name).read_bytes()).hexdigest() for name in rules
        })
        readme.write_text("# Product\n\nRead the updated guide.")
        self.commit("ordinary readme edit")
        self.assertEqual(self.run_init()["status"], "unchanged")
        self.write("docs/AGENTS.md", "# New limits")
        changed = self.run_init()
        self.assertNotEqual(changed["receipt"]["rules_sha256"], receipt["rules_sha256"])
        self.assertEqual(changed["status"], "needs_approval")
        self.write("docs/design/CLAUDE.md", "禁止回灌")
        self.run_init(changed["approval_id"], error="STALE_PLAN")
        denied = self.run_init()["receipt"]
        self.assertFalse(denied["write_enabled"])
        self.assertEqual(denied["templates"], [])
        self.assertEqual(json.loads(self.receipt.read_text()), receipt)

    def test_domain_data_constraints_do_not_disable_review_of_ordinary_docs(self):
        self.write("AGENTS.md", "受保护的合同见 [语义表](docs/design/vocabulary.md) 与 `docs/design/types.md`。")
        self.write("README.md", "# 文档入口\n单元可以稳健细化，不回写地图。")
        self.write("docs/authoring.md", "旧unknown字段不回写，以本次记录为准。")
        self.write("docs/design/vocabulary.md", "组件细化不回写设计。")
        self.write("docs/design/types.md", "只改授权单元，不回写粗图或原始回执。")
        self.write("docs/design/JSON-CONTRACT.md", "不自动回写地图。")
        self.write("docs/design/material-library/GOAL.md", "不回写素材地图。")
        self.write("docs/guide.md", "The old field must not write back the current value.")
        self.commit()
        receipt = self.bootstrap()
        self.assertTrue(receipt["write_enabled"])
        self.assertEqual({r["path"] for r in receipt["documents"] if r["access"] == "edit"},
                         {"README.md", "docs/authoring.md", "docs/guide.md"})
        self.assertEqual(set(receipt["rules_sha256"]), {"AGENTS.md"})
        for line in ("事后平台不得回写仓库。", "仓库禁止回灌", "禁止回灌", "- **不得回写**",
                     "Do not write back.", "Hermes must not write back to this workspace."):
            with self.subTest(line=line):
                self.write("docs/guide.md", line)
                denied = self.run_init(spec={"write_enabled": True})["receipt"]
                self.assertFalse(denied["write_enabled"])
                self.assertIn("docs/guide.md", denied["rules_sha256"])

    def test_external_read_only_context_does_not_protect_the_host_entry(self):
        original = ("- **目标仓业务源码严格只读，零假设前置治理**：仅以已建项目为发现源，"
                    "且绝不假设目标仓做过 `bbx init`、具备 `AGENTS.md` 或 `Makefile`；严禁修改目标仓源码。")
        self.write("AGENTS.md", original + "\n子树入口 [AGENTS.md](docs/AGENTS.md) 本身禁止修改。")
        self.write("docs/AGENTS.md", "子目录内的 `AGENTS.md` 本身禁止修改。")
        self.write("docs/guide.md", "# Usage")
        self.commit()
        receipt = self.bootstrap()
        self.assertTrue(receipt["write_enabled"])
        self.assertTrue((self.repo / "AGENTS.md").read_text().startswith(original))
        self.assertEqual((self.repo / "docs/AGENTS.md").read_text(), "子目录内的 `AGENTS.md` 本身禁止修改。")

    def test_explicit_entry_protection_still_blocks_bootstrap(self):
        for rule in ("AGENTS.md 本身禁止修改", "`AGENTS.md` 只读", "禁止编辑 [入口](AGENTS.md)"):
            with self.subTest(rule=rule):
                self.write("AGENTS.md", rule)
                self.run_init(error="INVALID_INIT")
                self.assertEqual((self.repo / "AGENTS.md").read_text(), rule)
                self.assertFalse(self.receipt.exists())

    def test_no_writeback_rule_cannot_be_overridden_by_spec(self):
        self.write("AGENTS.md", "# 规则\n本仓永不回灌本仓代码或阻塞主流程。")
        self.write("docs/architecture.md", "# Overview")
        self.write(NOTE + "/example.md", EXAMPLE)
        self.commit()
        receipt = self.bootstrap({"write_enabled": True})
        self.assertFalse(receipt["write_enabled"])
        self.assertFalse(receipt["templates"])
        self.assertEqual({doc["access"] for doc in receipt["documents"]}, {"read"})

    def test_blocked_parent_or_existing_symlink_cannot_retarget_apply(self):
        outside = self.root / "outside"
        outside.mkdir()
        preview = self.run_init()
        (self.repo / ".agents").symlink_to(outside, target_is_directory=True)
        self.run_init(preview["approval_id"], error="UNSAFE_FILE")
        self.assertEqual(list(outside.iterdir()), [])
        self.assertFalse(self.receipt.exists())
        (self.repo / ".agents").unlink()
        (self.repo / ".git/bbx").symlink_to(outside, target_is_directory=True)
        self.run_init(error="UNSAFE_FILE")
        self.assertEqual(list(outside.iterdir()), [])

    def test_changed_governance_or_head_invalidates_review(self):
        guide = self.write("docs/service.md", "initial")
        self.commit()
        preview = self.run_init()
        guide.write_text("changed")
        self.run_init(preview["approval_id"], error="STALE_PLAN")
        self.assertFalse(self.receipt.exists())
        preview = self.run_init()
        self.commit("different")
        self.run_init(preview["approval_id"], error="STALE_PLAN")
        self.run_init(spec={"additions": {"docs/service.md": "rewrite"}}, error="INVALID_INIT")
        self.run_init(spec={"additions": {"docs/../app.py": "# x\nCode"}}, error="INVALID_PATH")
        self.run_init(spec={"additions": {"app.py": "print(1)"}}, error="INVALID_INIT")
        self.run_init(spec={"personal": ["TODO.md"]}, error="INVALID_INIT")
        self.assertFalse((self.repo / "AGENTS.md").exists())

    def test_unsupported_branch_and_linked_worktree_are_never_initialized(self):
        self.commit()
        self.git("switch", "-qc", "dev")
        self.run_init(error="NOT_MAIN")
        other = self.root / "linked"
        self.git("worktree", "add", "-q", str(other), "main")
        self.run_init(repo=other, error="NOT_PRIMARY")
        self.assertFalse((other / "AGENTS.md").exists())
        self.assertFalse(self.receipt.exists())

    def test_exclusion_conflict_rolls_back_all_new_files(self):
        self.write("TODO.md", "private todo")
        self.write(".gitignore", "!TODO.md\n")
        preview = self.run_init()
        before = self.snapshot()
        self.run_init(preview["approval_id"], error="LOCAL_EXCLUSION_FAILED")
        self.assertEqual(self.snapshot(), before)
        self.assertFalse((self.repo / ".agents").exists())

    def test_limits_and_existing_skill_cannot_be_silently_bypassed(self):
        self.write("doc-budgets.json", json.dumps({"AGENTS.md": {"max_lines": 2}}))
        self.run_init(error="DOCUMENT_BUDGET")
        self.write("doc-budgets.json", "{}")
        existing = self.write(SKILL, "# My own skill")
        self.run_init(error="INVALID_INIT")
        self.assertEqual(existing.read_text(), "# My own skill")
        self.assertFalse(self.receipt.exists())


if __name__ == "__main__":
    unittest.main()
