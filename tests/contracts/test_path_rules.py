"""File ownership, protection and branch syntax contracts."""

import unittest

from contracts.primitives.path_rules import (
    allows_path, compile_scope, conflicts_path, escape_protect_brackets, is_metadata_path, matches, matches_path_globs,
    repo_path, scope_contains, strict_shrink, write_scopes_overlap,
)
from vocab import (
    BbxError, DELEGATION_BRANCH_SEP, HEADS_PREFIX, MAIN_REF, is_ordinary_branch,
    parse_branch_ref, parse_ordinary_branch_ref, short_branch_name,
)


class PathRulesTests(unittest.TestCase):
    def test_route_brackets_are_escaped_only_for_protection(self):
        self.assertEqual(escape_protect_brackets("[locale]"), "[[]locale]")
        for route in ("app/[locale]/page.tsx", "app/[[...slug]]/page.tsx", "pages/[id].ts"):
            pattern = escape_protect_brackets(route)
            self.assertTrue(matches_path_globs(route, [pattern]))
            self.assertTrue(allows_path(route, compile_scope([route])))
            self.assertFalse(allows_path(route, compile_scope([pattern])))
            for scope in (route, pattern):
                with self.assertRaises(ValueError):
                    compile_scope([scope], allow_brackets=False)
        self.assertTrue(matches_path_globs("pages/[id].ts", [escape_protect_brackets("pages/[id].*")]))
        self.assertFalse(matches_path_globs("pages/i.ts", [escape_protect_brackets("pages/[id].*")]))
        self.assertTrue(matches_path_globs("pages/i.ts", ["pages/[id].*"]))

    def test_literal_route_ownership(self):
        for allow_brackets, pattern, path, other in (
            (True, "app/[locale]/**", "app/[locale]/page.tsx", "app/l/page.tsx"),
            (True, "pages/[id].*", "pages/[id].ts", "pages/i.ts"),
            (False, "pages/id].?", "pages/id].a", "pages/id.a"),
        ):
            with self.subTest(pattern=pattern):
                outer = compile_scope([pattern], allow_brackets=allow_brackets)
                inner = compile_scope([path])
                unrelated = compile_scope([other], allow_brackets=False)
                self.assertTrue(allows_path(path, outer))
                self.assertTrue(scope_contains(outer, inner))
                self.assertTrue(strict_shrink(inner, outer))
                self.assertEqual(write_scopes_overlap(outer, inner), path)
                self.assertTrue(conflicts_path(path, outer))
                self.assertFalse(allows_path(other, outer))
                self.assertFalse(scope_contains(outer, unrelated))
                self.assertFalse(strict_shrink(unrelated, outer))
                self.assertIsNone(write_scopes_overlap(outer, unrelated))
                self.assertFalse(conflicts_path(other, outer))

    def test_open_bracket_gate(self):
        for pattern in ("[id].ts", "app/[locale]/**", "pages/[id].*", "d/[é]"):
            with self.subTest(pattern=pattern), self.assertRaises(ValueError):
                compile_scope([pattern], allow_brackets=False)

    def test_branch_namespace(self):
        self.assertEqual(MAIN_REF, HEADS_PREFIX + "main")
        self.assertEqual(short_branch_name(parse_ordinary_branch_ref("feat/topic")), "feat/topic")
        delegated = parse_branch_ref("feat/topic" + DELEGATION_BRANCH_SEP + "sub")
        self.assertFalse(is_ordinary_branch(delegated))
        for name in (delegated, short_branch_name(delegated).upper()):
            with self.assertRaises(BbxError):
                parse_ordinary_branch_ref(name)

    def test_write_language(self):
        scope = compile_scope(("a/src/", "*.md", "tests/test_*occ*.py", "d/??"))
        for path in ("a/src/x", "a/src/b/c", "*.md", "tests/test_occ.py", "tests/test_ui_occ2.py", "d/ab"):
            self.assertTrue(allows_path(path, scope), path)
        for path in ("a/src", "README.md", "tests/x/test_occ.py", "d/a"):
            self.assertFalse(allows_path(path, scope), path)
        for pattern in ("**/*.py", "a/*/x", "d/a?*", "a/../b", "x"*256):
            with self.subTest(pattern=pattern), self.assertRaises(ValueError):
                compile_scope((pattern,))
        with self.assertRaises(ValueError):
            compile_scope(["x"] * 1025)

    def test_wildcard_product_budget(self):
        patterns = compile_scope(tuple(f"d/{i}*" + "a"*200 for i in range(12)))
        with self.assertRaisesRegex(ValueError, "product"):
            write_scopes_overlap(patterns, patterns)
        with self.assertRaisesRegex(ValueError, "product"):
            scope_contains(patterns, patterns)

    def test_representatives(self):
        outer = compile_scope(("d/*a*", "d/??", "src/**"))
        inner = compile_scope(("d/a*.py", "d/b?", "src/sub/**"))
        self.assertTrue(strict_shrink(inner, outer))
        self.assertFalse(strict_shrink(outer + inner, outer))
        self.assertFalse(scope_contains(compile_scope(("d/?", "d/??")), compile_scope(("d/*",))))
        self.assertFalse(scope_contains(compile_scope(("d/*",)), compile_scope(("d/**",))))
        self.assertFalse(scope_contains(compile_scope(("src/**",)), compile_scope(("src",))))
        self.assertTrue(scope_contains(compile_scope(("**",)), outer))

    def test_shortest_conflict(self):
        for a, b, expected in (
            ("src/*_a.py", "src/*_b.py", None), ("src/ab*", "src/*ba", "src/aba"),
            ("d/*", "d/*", "d/a"), ("d/?.", "d/.?", None),
            ("src", "src/a.py", "src"), ("d/a?", "d/ab/c", "d/ab"),
            ("*.md", "README.md", None), ("dir/**", "dir", "dir"),
        ):
            left, right = compile_scope((a,)), compile_scope((b,))
            with self.subTest(a=a, b=b):
                self.assertEqual(write_scopes_overlap(left, right), expected)
                self.assertEqual(write_scopes_overlap(right, left), expected)
        scope = compile_scope(("src/long/sub", "src/b"))
        self.assertEqual(write_scopes_overlap(scope, scope), "src/b")
        for path in ("src", "src/long", "src/b/deeper"):
            self.assertTrue(conflicts_path(path, scope))
        self.assertFalse(conflicts_path("src/long/other", scope))

    def test_overlap_witness_component_limits(self):
        prefix = "a" * 128
        suffix = "b" * 127
        composed = "é" * 255
        for first, second, expected in (
            ("d/" + prefix + "*", "d/*" + suffix, "d/" + prefix + suffix),
            ("d/" + "a" * 127 + "*", "d/*" + "b" * 128, "d/" + "a" * 127 + "b" * 128),
            ("d/" + composed, "d/*", "d/" + composed),
            (composed + "/a*", composed + "/*b", composed + "/ab"),
            (composed, "**", composed),
        ):
            with self.subTest(first=first, second=second):
                left, right = compile_scope([first]), compile_scope([second])
                witness = write_scopes_overlap(left, right)
                self.assertEqual(witness, expected)
                self.assertEqual(repo_path(witness), witness)
                self.assertTrue(allows_path(witness, left))
                self.assertTrue(allows_path(witness, right))
                self.assertEqual(write_scopes_overlap(right, left), witness)

    def test_casefold_expansion_witnesses(self):
        name = "a" * 254 + "ß"
        prefix = "a" * 126 + "ß"
        suffix = "b" * 128
        for first, second, expected in (
            (name, name, name),
            (name, "**", name),
            ("d/" + name, "d/*", "d/" + name),
            ("d/" + name, "d/" + name[:-1] + "ẞ", "d/" + name),
            (name + "/a*", name + "/*b", name + "/ab"),
            (name + "/" + name, name + "/**", name + "/" + name),
            ("d/" + prefix + "*", "d/*" + suffix, "d/" + prefix + suffix),
            ("d/" + "x" * 254 + "ﬃ", "d/*", "d/" + "x" * 254 + "ﬃ"),
        ):
            with self.subTest(first=first, second=second):
                left, right = compile_scope([first]), compile_scope([second])
                witness = write_scopes_overlap(left, right)
                self.assertEqual(witness, expected)
                self.assertEqual(write_scopes_overlap(right, left), witness)
                self.assertEqual(repo_path(witness), witness)
                self.assertTrue(allows_path(witness, left))
                self.assertTrue(allows_path(witness, right))

    def test_ascii_wildcards_recover_unicode_witnesses(self):
        suffix = "b" * 128
        for folded, spelling in (("ss", "ß"), ("fi", "ﬁ"), ("ffi", "ﬃ"), ("ssfi", "ßﬁ")):
            prefix = "a" * (127 - len(spelling))
            left = compile_scope(["d/" + prefix + folded + "*"])
            right = compile_scope(["d/*" + suffix])
            expected = "d/" + prefix + spelling + suffix
            for first, second in ((left, right), (right, left)):
                with self.subTest(folded=folded, first=first):
                    witness = write_scopes_overlap(first, second)
                    self.assertEqual(witness, expected)
                    self.assertEqual(len(witness.split("/")[-1]), 255)
                    self.assertEqual(repo_path(witness), witness)
                    self.assertTrue(allows_path(witness, first))
                    self.assertTrue(allows_path(witness, second))

    def test_ascii_wildcard_contraction_must_fit_component(self):
        left = compile_scope(["d/" + "a" * 127 + "ss*"])
        right = compile_scope(["d/*" + "b" * 128])
        self.assertIsNone(write_scopes_overlap(left, right))
        self.assertIsNone(write_scopes_overlap(right, left))

    def test_wildcard_search_preserves_compressible_orderings(self):
        cases = (
            ("d/" + "a" * 126 + "*i*", "d/*f*" + "b" * 128, "d/" + "a" * 126 + "ﬁ" + "b" * 128),
            ("d/" + "a" * 126 + "*ff*", "d/*i*" + "b" * 128, "d/" + "a" * 126 + "ﬃ" + "b" * 128),
            ("d/" + "a" * 126 + "*\u1161*", "d/*\u1100*" + "b" * 128, "d/" + "a" * 126 + "가" + "b" * 128),
            ("d/" + "a" * 125 + "à\u0316*", "d/*" + "b" * 128, "d/" + "a" * 125 + "à\u0316" + "b" * 128),
        )
        for first_pat, second_pat, expected in cases:
            left, right = compile_scope([first_pat]), compile_scope([second_pat])
            for first, second in ((left, right), (right, left)):
                with self.subTest(first_pat=first_pat, second_pat=second_pat, swapped=first is right):
                    witness = write_scopes_overlap(first, second)
                    self.assertEqual(witness, expected)
                    self.assertEqual(len(witness.split("/")[-1]), 255)
                    self.assertEqual(repo_path(witness), witness)
                    self.assertTrue(allows_path(witness, first))
                    self.assertTrue(allows_path(witness, second))
        for first_pat, second_pat in (
            ("d/" + "a" * 127 + "*i*", "d/*f*" + "b" * 128),
            ("d/" + "a" * 126 + "*i*", "d/*z*" + "b" * 128),
        ):
            left, right = compile_scope([first_pat]), compile_scope([second_pat])
            with self.subTest(no_witness=(first_pat, second_pat)):
                self.assertIsNone(write_scopes_overlap(left, right))
                self.assertIsNone(write_scopes_overlap(right, left))
        for pattern in ("d/" + "é" * 127 + "?" * 128, "d/" + "ᾂ" * 127 + "?" * 4):
            scope = compile_scope([pattern])
            star = compile_scope(["d/*"])
            for first, second in ((scope, scope), (scope, star), (star, scope)):
                with self.subTest(pattern=pattern, second=second):
                    witness = write_scopes_overlap(first, second)
                    self.assertIsNotNone(witness)
                    self.assertEqual(repo_path(witness), witness)
                    self.assertTrue(allows_path(witness, first))
                    self.assertTrue(allows_path(witness, second))
        left = compile_scope(["d/" + "ᾂ" * 126 + "*α*ι*"])
        right = compile_scope(["d/" + "ᾂ" * 126 + "*xxxxx"])
        for first, second in ((left, right), (right, left)):
            witness = write_scopes_overlap(first, second)
            self.assertIsNotNone(witness)
            self.assertEqual(repo_path(witness), witness)
            self.assertTrue(allows_path(witness, first))
            self.assertTrue(allows_path(witness, second))

    def test_expanding_directory_blocks_file_in_both_directions(self):
        name = "a" * 254 + "ß"
        file_scope = compile_scope(["d/*"])
        child_scope = compile_scope(["d/" + name + "/child"])
        for left, right in ((file_scope, child_scope), (child_scope, file_scope)):
            witness = write_scopes_overlap(left, right)
            self.assertEqual(witness, "d/" + name)
            self.assertTrue(conflicts_path(witness, left))
            self.assertTrue(conflicts_path(witness, right))

    def test_overlong_leaf_intersection_has_no_witness(self):
        extra = compile_scope(["other/file"])
        for width in (128, 160):
            left = compile_scope(["d/" + "a" * width + "*"])
            right = compile_scope(["d/*" + "b" * width])
            for first, second in ((left, right), (right, left)):
                with self.subTest(width=width, first=first):
                    self.assertIsNone(write_scopes_overlap(first, second))
                    self.assertEqual(write_scopes_overlap(first + extra, second + extra), "other/file")

    def test_equal_length_overlap_is_symmetric(self):
        left = compile_scope(["d/b", "d/a"])
        right = compile_scope(["d/a", "d/b"])
        self.assertEqual(write_scopes_overlap(left, right), "d/a")
        self.assertEqual(write_scopes_overlap(right, left), "d/a")

    def test_folded_question_marks_and_class_members(self):
        scope = compile_scope(("tests/test_??.py",))
        for name in ("é", "e\u0301", "ß"):
            path = f"tests/test_{name}.py"
            self.assertTrue(allows_path(path, scope))
            self.assertTrue(matches(path, "tests/test_??.py"))
            self.assertTrue(matches_path_globs(path, ("tests/test_??.py",)))
            self.assertTrue(matches_path_globs(f"tests/{name}{name}", ("tests/???",)))
            self.assertFalse(matches_path_globs(path, ("tests/test_?[s\u0301].py",)))
            self.assertFalse(matches(path, "tests/test_?.py"))
            self.assertTrue(matches_path_globs(path, ("tests/test_?.py",)))
            self.assertTrue(matches_path_globs(path, ("tests/test_[éß].py",)))

    def test_protection_units_and_metadata(self):
        patterns = ("**/[éß].py", "docs/**/file[0-9].[!x]", "private/")
        for path in ("É.py", "x/e\u0301.py", "x/y/ß.py", "docs/file3.Y", "private", "private/sub"):
            self.assertTrue(matches_path_globs(path, patterns), path)
        for path in ("e.py", "s.py", "docs/file3.x", "docs/filea.Y"):
            self.assertFalse(matches_path_globs(path, patterns), path)
        for path in (".git/config", "x/.JJ/repo", ".TASK-TMP/scope.json"):
            self.assertTrue(is_metadata_path(path))
