"""Compare literal shell words with argv from POSIX sh and zsh."""

import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from tests import test_v9_core_and_guards as core

from guards.shell_guard import _scan_literal_words, extract_script_command


SHELLS = (("/bin/sh",), ("/bin/zsh", "-f"))
PRINT_ARGV = shlex.join([sys.executable, "-B", "-c", "import json, sys; print(json.dumps(sys.argv[1:]))"])


class LiteralShellWordsTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory())).resolve()

    def shell_argv(self, shell, source):
        return json.loads(subprocess.check_output(
            [*shell, "-c", f"{PRINT_ARGV} {source}"],
            env={**os.environ, "HOME": str(self.home), "BBX_LEXER_VALUE": "expanded"},
            text=True,
        ))

    def test_literal_words_match_both_shells(self):
        samples = (
            (r'''"%s\n" "%s\q" "\"" "\\" "\$TMPDIR" "\`"''', [r"%s\n", r"%s\q", '"', "\\", "$TMPDIR", "`"]),
            ("""'' "" pre' single '"double"post 'can'\\''t'""", ["", "", "pre single doublepost", "can't"]),
            ("'line1\n\\\nline2' \"first\nsecond\" \"line1\\\nline2\" un\\\nquoted",
             ["line1\n\\\nline2", "first\nsecond", "line1line2", "unquoted"]),
            ("\\\n \t\\\n one\\ two \\[id\\] escaped\\; \\$VAR --note=plain",
             ["one two", "[id]", "escaped;", "$VAR", "--note=plain"]),
            (r"""~ ~//cache ~/"two words" '~/literal' \~literal "=literal" \=literal""",
             [str(self.home), f"{self.home}//cache", f"{self.home}/two words", "~/literal", "~literal",
              "=literal", "=literal"]),
        )
        for source, expected in samples:
            for shell in SHELLS:
                with self.subTest(shell=shell[0], source=source):
                    self.assertEqual(self.shell_argv(shell, source), expected)
                    self.assertEqual(_scan_literal_words(source, self.home), (expected, ""))

    def test_expansion_in_double_quotes_is_dynamic_in_both_shells(self):
        for source in ('"$BBX_LEXER_VALUE"', '"$(printf expanded)"', '"`printf expanded`"'):
            for shell in SHELLS:
                with self.subTest(shell=shell[0], source=source):
                    self.assertEqual(self.shell_argv(shell, source), ["expanded"])
                    words, reason = _scan_literal_words(source, self.home)
                    self.assertEqual(words, [])
                    self.assertIn("double quotes trigger shell expansion. Use single quotes.", reason)

    def test_opaque_or_ambiguous_words_fail_closed(self):
        for source, reason_fragment in (
            ("git status\ntrue", "Unquoted newlines"),
            ("git *", "Unquoted shell metacharacter"),
            ("git > output", "Unquoted shell metacharacter"),
            ("git $VAR", "Unquoted $"),
            ("PATH=/usr/bin git", "environment assignment"),
            ("PA\\\nTH=/usr/bin git", "environment assignment"),
            ("git ~user/cache", "leading tilde"),
            ("git =sh", "leading unquoted '='"),
            ("git ''=sh", "leading unquoted '='"),
            ('git ""~/cache', "leading tilde"),
            ("git 'x\ry'", "U+000D"),
            ('git "x\x7fy"', "U+007F"),
            ("git x\x00y", "U+0000"),
            ("git 'unclosed", "Unclosed single quote"),
            ('git "unclosed', "Unclosed double quote"),
            ("git trailing\\", "Trailing backslash"),
        ):
            with self.subTest(source=source):
                words, reason = _scan_literal_words(source, self.home)
                self.assertEqual(words, [])
                self.assertIn(reason_fragment, reason)

    def test_extract_script_command_uses_literal_argv(self):
        prefix = "python3 -B /tmp/bbx.py run"
        cmd = prefix + r""" --note "%s\n" --findings '' pre' one 'post"""
        self.assertEqual(extract_script_command(cmd, {"bbx.py"}),
                         ["bbx.py", "run", "--note", r"%s\n", "--findings", "", "pre one post"])
        self.assertEqual(extract_script_command('TAG="audit run" env PATH=/bin ' + prefix, {"bbx.py"}),
                         ["bbx.py", "run"])
        for cmd in (prefix + ' --note "$VAR"', prefix + " --note 'unclosed"):
            with self.subTest(cmd=cmd):
                self.assertEqual(extract_script_command(cmd, {"bbx.py"}), [])


class LiteralBbxHookTests(unittest.TestCase):
    def setUp(self):
        self.fixture = core.PreToolUseTests()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()

    def test_literal_escapes_pass_and_expansion_keeps_hook_routing(self):
        fixture = self.fixture
        run = f"{fixture.command} run {fixture.repo} run v9 --note"
        literal = run + r''' "\$TMPDIR %s\n \" \\ \`"'''
        for identity in ("Root request", fixture.lock):
            with self.subTest(identity=identity):
                self.assertEqual(fixture.pre_tool_use(literal, identity=identity), {"decision": "allow"})

        for command, reason_fragment in (
            (run + ' "$TMPDIR"', "double quotes trigger shell expansion. Use single quotes."),
            (run + ' "$(printf expanded)"', "double quotes trigger shell expansion. Use single quotes."),
            (run + ' "`printf expanded`"', "double quotes trigger shell expansion. Use single quotes."),
            ("PATH=/usr/bin " + run + " ok", "environment assignment"),
            (run + " 'a\rb'", "U+000D"),
            (run + ' "unclosed', "Unclosed double quote"),
        ):
            with self.subTest(command=command):
                self.assertEqual(fixture.pre_tool_use(command), {"decision": "ask"})
                result = fixture.pre_tool_use(command, identity=fixture.lock)
                self.assertEqual(result["decision"], "deny")
                self.assertIn("SUBAGENT_GUARD_DENY: BBX", result["reason"])
                self.assertIn(reason_fragment, result["reason"])
        self.assertEqual(fixture.pre_tool_use('printf "%s" "$TMPDIR"', identity=fixture.lock), {"decision": "allow"})
        self.assertEqual(fixture.pre_tool_use('printf "%s" "$TMPDIR"'), {"decision": "ask"})

        core.bbx_schema.set_workspace_autopilot(str(fixture.repo), True)
        self.assertEqual(fixture.pre_tool_use(literal), {"decision": "allow"})
        self.assertEqual(fixture.pre_tool_use(run + ' "$TMPDIR"'), {"decision": "ask"})
