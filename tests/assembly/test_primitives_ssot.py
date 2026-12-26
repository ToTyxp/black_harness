"""Exercise primitive ownership fences against isolated source trees."""

import contextlib
import io
from pathlib import Path
import tempfile
import unittest

from scripts.checks import check_box_boundaries, check_primitives_ssot as gate, check_repo_layout


class PrimitiveGateTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        for layer in ("assembly", "boxes", "contracts", "vocab"):
            (self.root / layer).mkdir()

    def write(self, name, source):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8")
        return path

    def test_canonical_path_and_relay_ownership(self):
        definition = "def resolve_canonical_path(path): return path"
        relay = "boxes/agy_relay/__init__.py"
        self.assertFalse(list(gate.findings(gate.ENV_OWNER, definition)))
        self.assertTrue(list(gate.findings(relay, definition)))
        spawn = "import subprocess\nsubprocess.Popen([], start_new_session=True)"
        self.assertFalse(list(gate.findings(relay, spawn)))
        self.assertTrue(list(gate.findings("boxes/worktree_occ/_git.py", spawn)))

    def test_primitives_only_depend_on_stdlib_vocab_and_self(self):
        path = "contracts/primitives/example.py"
        self.write(path, "import math, vocab.ids\nfrom . import schema\nfrom contracts import primitives\n"
                   "from contracts.primitives.json_strict import loads_strict\n")
        self.assertEqual(check_box_boundaries.scan_repository(self.root), [])
        for source in (
            "import contracts", "from contracts import policies as policy",
            "from .. import ports", "from ..policies.model_policy import X",
            "from ...os import path", "import contracts.primitives_extra",
            "def f():\n    import boxes.security_guard", "import assembly", "import typing_extensions",
            "from importlib import import_module as load\nload('contracts.ports.guard_contract')",
        ):
            with self.subTest(source=source):
                self.write(path, source)
                self.assertEqual([i.file for i in check_box_boundaries.scan_repository(self.root)], [path])

    def test_direct_aliased_and_dynamic_json(self):
        for source in (
            "import os, json as j", "from json.decoder import JSONDecoder as D",
            "__import__('json')", "import importlib as lib\nlib.import_module('json.tool')",
            "from importlib import import_module as load\nload(name='json')",
            "load = __import__\nload('json')", "getattr(importlib, 'import_module')('json')",
            "importlib.import_module('js' + 'on')",
        ):
            with self.subTest(source=source):
                self.assertEqual(len(list(gate.findings(gate.ATOMIC_OWNER, source))), 1)
                self.assertFalse(list(gate.findings(gate.JSON_OWNER, source)))
        self.assertFalse(list(gate.findings("assembly/a.py", "import jsonschema\n__import__('math')\n'import json'")))

    def test_path_algebra_has_one_owner(self):
        for source in (
            "import fnmatch as glob", "from fnmatch import fnmatchcase as match", "from glob import fnmatch as fn",
            "from importlib import import_module as load\nload('fnmatch')",
            "import unicodedata as u\nu.normalize('NFD', path).casefold()",
            "from unicodedata import normalize as n\nn('NFD', path)",
            "norm = unicodedata.normalize\nnorm(form='NFD', unistr=path)",
            "def patterns_overlap(left, right): return True",
            "def _may_overlap(left, right): return False",
            "def _glob_intersection(a, b): pass",
            "def _wildcard(text, tokens): pass",
            "def scope_contains(outer, inner): pass",
            "def collide(a, b): return any('**' in pair for pair in zip(a.split('/'), b.split('/')))",
            "def search(q):\n    while q:\n        if q.popleft() == '*': q.appendleft(1)",
        ):
            with self.subTest(source=source):
                issue, = gate.findings("boxes/example/rules.py", source)
                self.assertIn(gate.PATH_OWNER, issue.prescription)
                self.assertFalse(list(gate.findings(gate.PATH_OWNER, source)))
        clean = ("import unicodedata as u\nfrom contracts.primitives.path_rules import write_scopes_overlap\n"
                 "u.normalize('NFC', value)\nwrite_scopes_overlap(a, b)")
        self.assertFalse(list(gate.findings("assembly/example.py", clean)))

    def test_atomic_owner_and_safe_temporary_files(self):
        for source in (
            "import tempfile as t\nt.mkstemp()", "from tempfile import mkstemp as make\nmake()",
            "from tempfile import NamedTemporaryFile as tmp\ntmp(delete=False)",
            "tempfile.NamedTemporaryFile(**{'delete': False})",
            "NamedTemporaryFile('w', -1, None, None, None, None, None, None, False)",
            "stream.truncate()", "stream.truncate(0)", "clear = stream.truncate\nclear()",
        ):
            with self.subTest(source=source):
                self.assertEqual(len(list(gate.findings(gate.JSON_OWNER, source))), 1)
                self.assertFalse(list(gate.findings(gate.ATOMIC_OWNER, source)))
        self.assertFalse(list(gate.findings("boxes/a.py", "NamedTemporaryFile()\nNamedTemporaryFile(delete=True)")))
        scratch = "f = stack.enter_context(TemporaryFile())\nf.truncate(size)\nf.truncate()"
        self.assertEqual([i.line for i in gate.findings(gate.JSON_OWNER, scratch)], [2, 3])

    def test_only_runtime_env_reads_host_overrides_and_filters_git_keys(self):
        for source in (
            "os.getenv('BBX_CONFIG_DIR')", "os.environ['CODEX_HOME']",
            "from os import getenv as read\nread(key='CODEX_BIN')",
            "from os import environ as source\nsource.pop('BBX_OUTPUT_PROFILE')",
            "read = os.environ.get\nread('BBX_' + 'LOG_DIR')",
            "source = os.environ.copy()\nsource['BBX_PRIVATE']",
            "os.environb.get(b'CODEX_HOME')",
            "key = 'CODEX_HOME'\nos.environ.get(key)", "'BBX_UNKNOWN' in os.environ",
            "{k: v for k, v in os.environ.items() if not k.startswith('GIT_')}",
            "for k in list(env):\n    if k.startswith('GIT_'): del env[k]",
            "env.pop('GIT_DIR', None)",
        ):
            with self.subTest(source=source):
                issue, = gate.findings("assembly/example.py", source)
                self.assertIn(gate.ENV_OWNER, issue.prescription)
                self.assertFalse(list(gate.findings(gate.ENV_OWNER, source)))
        clean = ("from contracts.primitives.runtime_env import clean_git_env\n"
                 "env = {**clean_git_env(), 'BBX_OUTPUT_PROFILE': 'mcp'}\n"
                 "env['CODEX_HOME'] = home\nos.getenv('PATH')\n"
                 "messages.get('CODEX_ERROR')\n'BBX_EXIT' in codes\n"
                 "any(word.startswith('GIT_') for word in argv)")
        self.assertFalse(list(gate.findings("boxes/example/worker.py", clean)))

    def test_single_box_imports_and_tests_do_not_establish_reuse(self):
        path = "contracts/primitives/example.py"
        self.write(path, "def check(): pass")
        self.write("contracts/primitives/__init__.py", "from .example import check\ncheck()")
        use = "from contracts.primitives.example import check as verify\nverify()"
        self.write("boxes/a/first.py", use)
        self.write("boxes/a/second.py", use)
        self.write("tests/example.py", use)
        self.write("boxes/b/__init__.py", "from contracts.primitives.example import check\n__all__ = ['check']")
        issue, = gate.scan_repository(self.root)
        self.assertEqual(issue.file, path)
        self.assertIn("two independent production callers", issue.invariant)
        self.write("boxes/b/consumer.py", "import contracts.primitives.example as helper\nhelper.check()")
        self.assertEqual(gate.scan_repository(self.root), [])
        self.assertEqual(gate.scan_repository(self.root, [path]), [])

    def test_runtime_paths_require_independent_callers_per_function(self):
        self.write(gate.ENV_OWNER, "def resolve_host_home(): pass\ndef resolve_plugins_dir(): pass\n")
        use = "from contracts.primitives import runtime_env as env\nenv.resolve_host_home()\n"
        plugins = "from contracts.primitives.runtime_env import resolve_plugins_dir as locate\nlocate()\n"
        self.write("assembly/a.py", use)
        self.write("boxes/a/first.py", use + plugins)
        self.write("boxes/a/second.py", plugins)
        self.write("tests/example.py", plugins)
        self.write("scripts/run_tests_parallel.py", plugins)
        issue, = gate.scan_repository(self.root, [gate.ENV_OWNER])
        self.assertEqual((issue.file, issue.line), (gate.ENV_OWNER, 2))
        self.assertIn("resolve_plugins_dir", issue.invariant)
        self.write("scripts/publish-release.sh", f"python3 <<'PY'\n{plugins}PY\n")
        self.assertEqual(gate.scan_repository(self.root), [])

    def test_cross_layer_calls_and_unused_primitive(self):
        self.write("contracts/primitives/example.py", "def check(): pass")
        unused = "contracts/primitives/unused.py"
        self.write(unused, "def check(): pass")
        self.write("contracts/ports/a_contract.py", "from ..primitives import example as helper\nhelper.check()")
        self.write("assembly/a.py", "import contracts.primitives.example\ncontracts.primitives.example.check()")
        self.assertEqual([i.file for i in gate.scan_repository(self.root)], [unused])

    def test_contract_package_alias_uses_base_before_member_expansion(self):
        self.write("contracts/primitives/example.py", "def check(): pass")
        self.write("contracts/ports/a_contract.py", "from .. import policies, primitives as p\np.example.check()")
        self.write("assembly/a.py", "from contracts.primitives.example import check as run\nrun()")
        self.assertEqual(gate.scan_repository(self.root), [])

    def test_default_scope_hooks_heredocs_and_paths(self):
        self.write("vocab/a.py", "import math")
        self.write("contracts/primitives/json_strict.py", "import json\ndef loads(raw): return json.loads(raw)")
        for name in ("guard_policy", "review_policy"):
            self.write(f"contracts/policies/{name}.py", "from ..primitives.json_strict import loads\nloads('{}')")
        self.write("tests/example.py", "import json")
        self.write("scripts/checks/example.py", "import json")
        self.write("boxes/test/hooks/pre-commit", "#!/usr/bin/env python3\nimport json")
        self.write("assembly/a.py", "from json import loads")
        self.write("scripts/codex-mode.py", "tempfile.mkstemp()")
        self.write("scripts/publish-release.sh",
                   "cat <<EOF\nimport json\nEOF\nexec python3 -B - \"$@\" <<'PY'\nimport json\nPY\n")
        self.assertEqual([(i.file, i.line) for i in gate.scan_repository(self.root)], [
            ("assembly/a.py", 1), ("boxes/test/hooks/pre-commit", 2),
            ("scripts/codex-mode.py", 1), ("scripts/publish-release.sh", 5),
        ])
        args = ["--root", str(self.root), "--paths"]
        self.assertEqual(gate.main(args + ["vocab", "contracts"]), 0)
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(gate.main(args + ["assembly/a.py"]), 1)
        self.assertIn("assembly/a.py:1:", output.getvalue())
        self.assertNotIn("pre-commit", output.getvalue())

    def test_unparseable_python_fails_closed(self):
        self.write("scripts/publish-release.sh", "python3 <<PY\nimport (\nPY\n")
        issue, = gate.scan_repository(self.root)
        self.assertEqual(issue.line, 2)
        self.assertIn("syntax error", issue.invariant)

    def test_layout_rejects_nonfinite_numbers_before_schema_validation(self):
        for value in ("NaN", "Infinity", "-Infinity", "1e999", "-1e999"):
            with self.subTest(value=value):
                path = self.write("repo-layout.json", '{"extra_top_dirs": [' + value + ']}')
                with self.assertRaisesRegex(ValueError, "non-finite"):
                    check_repo_layout._read_config(path, optional=False)
