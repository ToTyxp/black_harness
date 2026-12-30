"""Exercise the generated architecture inventory and document contracts in a small repository."""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
import tempfile
import unittest

from contracts.ports.runner_contract import WORKER_RECEIPT_SCHEMA
from scripts import gen_architecture_index as index
from scripts.checks import check_architecture_docs as gate, check_docs_and_notes, markdown_sources
from tests._support.fixtures import change, git, init_repo


OVERVIEW = "docs/architecture.md"
EXECUTION = "docs/architecture/execution-occ.md"
BEGIN = "<!-- BEGIN GENERATED: bbx-architecture-index -->"
END = "<!-- END GENERATED: bbx-architecture-index -->"
DIAGRAM = "```mermaid\nflowchart LR\n  A --> B\n```"
DOMAINS = {
    "execution-occ": (("boxes/worker/", "assembly/host.py"), ("contracts/ports/job.py",)),
    "security-guard": (("boxes/guard/",), ("contracts/policies/guard.py",)),
    "review-delivery": (("boxes/review/",), ("contracts/ports/review.py",)),
    "runtime-surface": (("boxes/ui/", "assembly/_defaults.py"), ("contracts/cli/cli_contract.py",)),
}
README = """# BBX
## 软件目的与设计
## 核心能力
## 在 Codex 项目中启用 BBX
## 架构文档与维护哲学
## `bbx` 子命令参数速查（自动生成）
## 常用门禁与发布命令
"""
DOMAIN = """# {slug}

- Domain: {slug}
- Owns: {owns}
- Contracts: {contracts}

## 1. 边界与职责
## 2. 核心流与接缝
## 3. 状态与不变式
## 4. 策略与门禁归因
"""
MAP = """# Architecture

## 1. 分层拓扑
{diagram}

## 2. 按域路由

| 域文档 | 认领范围 | 核心接缝 | 阅读时机 |
| :--- | :--- | :--- | :--- |
{routes}

## 3. 代码真源清单（自动生成）

{begin}
{end}

## 4. 全局架构红线
"""


def _paths(items):
    return ", ".join(f"`{path}`" for path in items)


class ArchitectureDocsTests(unittest.TestCase):
    def write(self, file, text=""):
        path = self.root / file
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def setUp(self):
        repo = tempfile.TemporaryDirectory()
        self.addCleanup(repo.cleanup)
        self.root = Path(repo.name)
        self.write("README.md", README)
        routes = []
        for slug, (owns, contracts) in DOMAINS.items():
            self.write(f"docs/architecture/{slug}.md",
                       DOMAIN.format(slug=slug, owns=_paths(owns), contracts=_paths(contracts)))
            routes.append(f"| [{slug}](architecture/{slug}.md) | scope | seam | when |")
            for path in owns + contracts:
                if path.endswith("/"):
                    path += "plugin.json" if path == "boxes/ui/" else "__init__.py"
                self.write(path)
        self.write(OVERVIEW, MAP.format(diagram=DIAGRAM, routes="\n".join(routes), begin=BEGIN, end=END))
        for file in ("assembly/__init__.py", "contracts/ports/__init__.py", "contracts/cli/_options.py",
                     "contracts/primitives/shared.py", "vocab/ids.py", "boxes/__pycache__/noise.pyc",
                     "guard-policy.json", "repo-layout.json", "doc-budgets.json", "ignored.json"):
            self.write(file)
        self.write("contracts/ports/job.py", """from typing import Protocol
class ZPort(Protocol): pass
class APort(typing.Protocol[T]): pass
class PlainPort: pass
class _PrivatePort(Protocol): pass
class Other(Protocol): pass
raise RuntimeError("must not import")
""")
        self.write("scripts/checks/check_sample.py", '#!/usr/bin/env python3\n"""First | line\nSecond line."""\n')
        self.command(index, 0, "--write")

    def command(self, script, expected, *args):
        output = StringIO()
        with redirect_stdout(output), redirect_stderr(output):
            result = script.main(["--root", str(self.root), *args])
        self.assertEqual(result, expected, output.getvalue())
        return output.getvalue()

    def reject(self, file, old, new, error):
        source = (self.root / file).read_text(encoding="utf-8")
        self.assertIn(old, source)
        self.write(file, source.replace(old, new, 1))
        try:
            self.assertIn(error, self.command(gate, 1))
        finally:
            self.write(file, source)

    def test_valid_inventory_and_schema(self):
        self.command(gate, 0)
        self.command(index, 0, "--check")
        path = self.root / OVERVIEW
        source = path.read_text(encoding="utf-8")
        self.command(index, 0, "--write")
        self.assertEqual(source, path.read_text(encoding="utf-8"))
        for value in ("vocab/", "ids.py", "contracts/primitives/", "shared.py", "guard.py", "cli_contract.py",
                      "_options.py", "assembly/", "_defaults.py", "host.py", "boxes/worker/` | Python 运行盒",
                      "boxes/ui/` | 非 Python 插件包", "guard-policy.json", "repo-layout.json", "doc-budgets.json",
                      "scripts/checks/check_sample.py", r"First \| line", "APort", "ZPort"):
            self.assertIn(value, source)
        for value in ("Second line", "ignored.json", "__pycache__", "__init__.py",
                      "PlainPort", "_PrivatePort", "Other"):
            self.assertNotIn(value, source)
        self.assertLess(source.index("APort"), source.index("ZPort"))
        self.assertLess(source.index("boxes/guard/"), source.index("boxes/worker/"))

    def test_drift_is_read_only_and_custom_path_preserves_crlf(self):
        path = self.root / "copy.md"
        original = f"before\r\n{BEGIN}\r\nstale\r\n{END}\r\nafter\r\n".encode()
        path.write_bytes(original)
        self.assertIn("stale", self.command(index, 1, "--check", "--path", path.name))
        self.assertEqual(path.read_bytes(), original)
        self.command(index, 0, "--write", "--path", str(path))
        generated = index.render(self.root).replace("\n", "\r\n")
        self.assertEqual(path.read_bytes(), f"before\r\n{generated}\r\nafter\r\n".encode())
        self.command(index, 0, "--check", "--path", path.name)
        self.write("scripts/checks/check_extra.py", '"""Added gate."""')
        self.assertIn("stale", self.command(index, 1, "--check"))

    def test_invalid_python_does_not_replace_the_index(self):
        path = self.root / OVERVIEW
        original = path.read_bytes()
        self.write("contracts/ports/job.py", "class BrokenPort(")
        self.assertIn("job.py", self.command(index, 1, "--write"))
        self.assertEqual(path.read_bytes(), original)

    def test_marker_errors_do_not_rewrite_the_document(self):
        source = (self.root / OVERVIEW).read_text(encoding="utf-8")
        for malformed in ("", BEGIN + "\n" + BEGIN, "inline " + BEGIN, END):
            with self.subTest(malformed=malformed):
                self.write(OVERVIEW, source.replace(BEGIN, malformed))
                self.assertIn("markers", self.command(index, 1, "--write"))
                self.assertEqual((self.root / OVERVIEW).read_text(encoding="utf-8"), source.replace(BEGIN, malformed))
                self.assertIn("markers", self.command(gate, 1))
        self.write(OVERVIEW, source)
        self.reject(OVERVIEW, BEGIN, "extra\n" + BEGIN, "only the architecture index")

    def test_sections_are_ordered_and_cannot_be_faked_in_examples(self):
        for file, first, second in ((OVERVIEW, "## 1. 分层拓扑", "## 2. 按域路由"),
                                    (EXECUTION, "## 1. 边界与职责", "## 2. 核心流与接缝"),
                                    ("README.md", "## 软件目的与设计", "## 核心能力")):
            with self.subTest(file=file):
                self.reject(file, first, f"```md\n{first}\n```\n> {first}\n<!-- {first} -->", "sections")
                self.reject(file, first, first + "\n" + first, "sections")
                source = (self.root / file).read_text(encoding="utf-8")
                swapped = source.replace(first, "TEMP").replace(second, first).replace("TEMP", second)
                self.reject(file, source, swapped, "sections")

    def test_mermaid_limits(self):
        ten = "~~~Mermaid\n" + "A --> B\n" * 10 + "~~~"
        self.reject(OVERVIEW, DIAGRAM, ten.replace("~~~Mermaid", "~~~Mermaid\nflowchart LR"), "10 lines")
        self.reject(OVERVIEW, DIAGRAM, DIAGRAM + "\n" + ten, "unexpected Mermaid")
        self.reject(EXECUTION, "## 1.", DIAGRAM + "\n## 1.", "unexpected Mermaid")
        self.write(OVERVIEW, (self.root / OVERVIEW).read_text(encoding="utf-8").replace(DIAGRAM, ten))
        self.write(EXECUTION, (self.root / EXECUTION).read_text(encoding="utf-8") + f"````md\n{DIAGRAM}\n````\n")
        self.command(gate, 0)

    def test_commented_mermaid_is_hidden_but_body_diagrams_are_checked(self):
        overview = (self.root / OVERVIEW).read_text(encoding="utf-8")
        domain = (self.root / EXECUTION).read_text(encoding="utf-8")
        for fence in ("```", "~~~"):
            with self.subTest(fence=fence):
                diagram = f"{fence}mermaid\ngraph TD\nA\n{fence}"
                hidden = f"<!--\n{diagram}\n-->\n"
                self.write(OVERVIEW, overview.replace(DIAGRAM, hidden + DIAGRAM))
                self.write(EXECUTION, domain + hidden)
                self.command(gate, 0)
                self.reject(EXECUTION, hidden, hidden + diagram, "unexpected Mermaid")
                self.reject(OVERVIEW, hidden, hidden + diagram + "\n", "unexpected Mermaid")

    def test_first_comment_terminator_exposes_trailing_text_inside_mermaid_example(self):
        for fence in ("```", "~~~"):
            with self.subTest(fence=fence):
                source = f"<!--\n{fence}mermaid\ngraph TD\nA --> B\n{fence}\n-->\n"
                rows = list(markdown_sources.rows(source))
                self.assertEqual(rows[3].text.strip(), "B")
                self.assertEqual(rows[3].number, 4)

    def test_budget_skips_comment_lines_and_reports_physical_overflow(self):
        limits = {"max_words": 1, "max_lines": 1}
        for fence in ("```", "~~~"):
            with self.subTest(fence=fence):
                diagram = f"{fence}mermaid\ngraph TD\nA\n{fence}"
                source = f"<!--\n{diagram}\n-->\nvisible\n"
                self.assertEqual(list(check_docs_and_notes._budget_findings(OVERVIEW, source, limits)), [])
                findings = list(check_docs_and_notes._budget_findings(OVERVIEW, source + diagram, limits))
                self.assertEqual(len(findings), 2)
                for gate_name, finding in findings:
                    self.assertEqual(gate_name, "doc-budget")
                    self.assertIn(f"{OVERVIEW}:8", finding.format(gate_name))

    def test_metadata_header_and_exact_paths(self):
        for old, new, message in (
            ("# execution-occ", "Title", "header"),
            ("- Domain: execution-occ", "- Domain: different", "header"),
            ("- Owns:", "- Other:", "Owns"),
            ("`boxes/worker/`", "boxes/worker/", "Owns"),
            ("`boxes/worker/`", "`boxes/worker/` extra", "Owns"),
            ("`boxes/worker/`", "`boxes/gone/`", "unknown Owns"),
            ("`boxes/worker/`", "`contracts/ports/job.py`", "unknown Owns"),
            ("`contracts/ports/job.py`", "`assembly/host.py`", "unknown Contracts"),
            ("## 1.", "- Owns: `boxes/worker/`\n## 1.", "duplicate domain metadata"),
        ):
            with self.subTest(new=new):
                self.reject(EXECUTION, old, new, message)

    def test_every_module_needs_one_claim(self):
        for path in ("boxes/extra/", "assembly/new.py", "contracts/ports/new.py",
                     "contracts/policies/new.py", "contracts/cli/new.py"):
            with self.subTest(path=path):
                self.write(path + "__init__.py" if path.endswith("/") else path)
                self.assertIn("unclaimed path " + path, self.command(gate, 1))

    def test_claims_must_be_unique_within_and_across_domains(self):
        for path in ("boxes/guard/", "boxes/worker/", "assembly/_defaults.py", "contracts/ports/review.py",
                     "contracts/policies/guard.py", "contracts/cli/cli_contract.py"):
            with self.subTest(path=path):
                field = "- Contracts: " if path.startswith("contracts/") else "- Owns: "
                self.reject(EXECUTION, field, field + f"`{path}`, ", "duplicate claim for " + path)

    def test_other_columns_cannot_replace_a_domain_row(self):
        link = "[execution-occ](architecture/execution-occ.md)"
        row = f"| {link} | scope | seam | when |\n"
        other = "| [security-guard](architecture/security-guard.md) | scope | seam | when |"
        for column in ("scope", "seam", "when"):
            with self.subTest(column=column):
                self.reject(OVERVIEW, row + other, other.replace(column, link),
                            "execution-occ.md occurs 0 times in the first column")

    def test_route_requires_a_link_use(self):
        target = "architecture/execution-occ.md"
        link = f"[execution-occ]({target})"
        declaration = f"[execution]: {target}"
        self.reject(OVERVIEW, link, declaration, "invalid domain route")
        self.reject(OVERVIEW, link, "[worker][execution]", "invalid domain route")
        source = (self.root / OVERVIEW).read_text(encoding="utf-8") + f"\n{declaration}\n"
        for use in (link, "[worker][Execution]", "[execution][]", "[execution]"):
            with self.subTest(use=use):
                self.write(OVERVIEW, source.replace(link, use, 1))
                self.command(gate, 0)
        self.reject(OVERVIEW, "| [execution] |", f"| {declaration} |", "invalid domain route")
        self.reject(OVERVIEW, "| [execution] |", "| icon ![worker][execution] |", "invalid domain route")

    def test_routing_table_is_one_to_one(self):
        target = "architecture/execution-occ.md"
        self.reject(OVERVIEW, "域文档 |", "文档 |", "routing table")
        self.reject(OVERVIEW, target, "architecture/obsolete.md", "obsolete.md")
        self.reject(OVERVIEW, target, "architecture/security-guard.md", "security-guard.md occurs 2 times")
        link = f"[execution-occ]({target})"
        self.reject(OVERVIEW, link, f"`{link}`", "invalid domain route")
        self.reject(OVERVIEW, link, "!" + link, "invalid domain route")
        self.reject(OVERVIEW, "scope", link, "execution-occ.md occurs 2 times")
        self.reject(OVERVIEW, "scope", "[old](architecture/gone.md)", "gone.md")
        row = f"| {link} | scope | seam | when |\n"
        self.reject(OVERVIEW, row, row + "\n", "routing table")
        self.reject(OVERVIEW, row, "", "execution-occ.md occurs 0 times")
        self.write("docs/architecture/extra.md", "# Extra")
        output = self.command(gate, 1)
        self.assertIn("found 5 domain documents", output)
        self.assertIn("extra.md occurs 0 times", output)


class ArchiveHistoryTests(unittest.TestCase):
    archive = ".agents/notes/archived/a.md"

    def archive_repo(self, algorithm="sha1"):
        repo = tempfile.TemporaryDirectory()
        self.addCleanup(repo.cleanup)
        root = Path(repo.name).resolve()
        git(root, "init", "--template=", f"--object-format={algorithm}")
        base = init_repo(root, {self.archive: "Original archive\n"})
        return root, base

    def assert_history(self, root, base, expected):
        output = StringIO()
        with redirect_stdout(output):
            result = check_docs_and_notes.main([
                "--root", str(root), "--mode", "history", "--base-sha", base,
            ])
        self.assertEqual(result, expected, output.getvalue())
        if expected == 1:
            self.assertIn("existing archive entry was changed or removed", output.getvalue())

    def test_history_accepts_uppercase_base_sha(self):
        for algorithm, length in (("sha1", 40), ("sha256", 64)):
            with self.subTest(algorithm=algorithm):
                root, base = self.archive_repo(algorithm)
                self.assertEqual(len(base), length)
                self.assert_history(root, base.upper(), 0)

    def test_history_rejects_empty_base_sha(self):
        with redirect_stderr(StringIO()), self.assertRaises(SystemExit) as error:
            check_docs_and_notes.main(["--mode", "history", "--base-sha", ""])
        self.assertEqual(error.exception.code, 2)

    def test_history_rejects_worktree_archive_edit(self):
        root, base = self.archive_repo()
        (root / self.archive).write_text("Modified archive\n", encoding="utf-8")
        self.assert_history(root, base.upper(), 1)

    def test_history_rejects_committed_archive_edit_before_later_commit(self):
        root, base = self.archive_repo()
        change(root, self.archive, "Modified archive\n")
        change(root, "README.md", "Latest documentation\n")
        self.assert_history(root, base, 1)


class RepositoryArchitectureTests(unittest.TestCase):
    def test_worker_execution_and_legacy_state_are_separate(self):
        root = Path(__file__).resolve().parents[2]
        overview = (root / OVERVIEW).read_text(encoding="utf-8").split(END)[-1]
        execution = (root / EXECUTION).read_text(encoding="utf-8")
        security = (root / "docs/architecture/security-guard.md").read_text(encoding="utf-8")
        self.assertIn("`policy_lock → run_lock → slice_lock`", overview)
        self.assertNotRegex(overview + execution + security, r"instance_jj_lock|MIN_JJ_VERSION|worker:worktree|jj workspace")
        for state in WORKER_RECEIPT_SCHEMA["properties"]["state"]["enum"]:
            self.assertIn(f"`{state}`", execution)
        for token in ("dynamic_read_pins", "API_PIN_DRIFT", "worker_context", "local_verify", "join_verify",
                      "REBASE_NON_TEXT_CONFLICT"):
            self.assertIn(f"`{token}`", execution)
        for token in ("worker:readonly", ".worker-cwd", "guard:rpc.worker_tools_denied"):
            self.assertIn(f"`{token}`", security)

        lifecycle = (root / "docs/lifecycle.md").read_text(encoding="utf-8")
        rollback = (root / "docs/rollback.md").read_text(encoding="utf-8")
        for token in ("branch_jj", "expected_op_id", "JJ_OP_CONFLICT"):
            self.assertIn(f"`{token}`", lifecycle)
        for token in ("ready=true", "LEASE_REQUIRED", "WORKER_GIT_DENY", "attempts_used"):
            self.assertIn(f"`{token}`", rollback)

    def test_wait_and_absorb_documents_isolated_verification(self):
        root = Path(__file__).resolve().parents[2]
        execution = (root / EXECUTION).read_text(encoding="utf-8")
        _, heading, rest = execution.partition("\n### 等待与吸纳\n")
        self.assertTrue(heading, EXECUTION)
        section = rest.partition("\n##")[0]
        for phrase in ("同提交多命令", "单次 `verify_many` 内共用单提交模板", "私有 CoW 副本",
                       "`max_parallel_verifies` 限并发", "`(tree_oid, cmd)` 缓存成败",
                       "按命令字典序报首败", "`planned_slices`", "同一 `run_id`", "组终态",
                       "本组及同批已吸纳片", "去重排序", "保序二分", "原子发布健康前缀",
                       "后续片保持 `SUBMITTED`", "单次 CAS", "全组转 `ABSORBED`，逐片记 `join_verify`"):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, section)

    def test_group_receipts_and_recovery_document_the_same_contract(self):
        root = Path(__file__).resolve().parents[2]
        execution = (root / EXECUTION).read_text(encoding="utf-8")
        rollback = (root / "docs/rollback.md").read_text(encoding="utf-8")
        workflows = (root / "boxes/conductor/rules/WORKFLOWS.md").read_text(encoding="utf-8")
        wait = workflows.partition("## `bbx_wait` 吸纳与 `bbx_abort` 中止")[2].partition("\n## ")[0]
        for token in ("group_lease_ids", "group_landed_oid", "failure_attribution", "failure_class",
                      "tree_oid", "failed_cmd", "contributing_slices", "SUBMITTED", "ESCALATED"):
            with self.subTest(receipt=token):
                self.assertIn(f"`{token}`", execution)
                self.assertIn(f"`{token}`", wait)
        for failure in ("local_candidate_failure", "nondeterministic_command", "regression_obligation",
                        "multi_candidate_interaction", "interaction_failure"):
            with self.subTest(failure=failure):
                self.assertIn(f"`{failure}`", execution)
        for token in ("pending_landing", "pending_f3_landing", 'mode="absorb_group"', "lease_ids",
                      "group_verifies", "publication_leases"):
            with self.subTest(landing=token):
                self.assertIn(f"`{token}`", execution)
                self.assertIn(f"`{token}`", rollback)
        recovery = rollback.partition("**组对账**")[2].partition("\n\n")[0]
        for phrase in ("`open_leases`", "`wait`、`abort`、`land-batch` 均拒绝放行",
                       "可达则全组补结为 `ABSORBED`", "恢复检出，全组回到 `SUBMITTED`", "不重复发布"):
            with self.subTest(recovery=phrase):
                self.assertIn(phrase, recovery)

    def test_repository(self):
        self.assertEqual(index.main(["--check"]), 0)
        self.assertEqual(gate.main([]), 0)
