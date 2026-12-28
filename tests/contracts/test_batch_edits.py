"""Frozen-tree batch edits and context requests."""

from dataclasses import FrozenInstanceError, asdict
from unittest import TestCase

from contracts.primitives.batch_edits import (
    BatchEdit, ContextRead, ContextRef, VALID_BATCH_EDIT_OPS, apply_batch_edits, check_python_syntax_batch,
    parse_batch_edits, parse_context_reads, parse_context_ref,
)


class BatchTests(TestCase):
    def test_operations_preserve_base_and_opaque_bytes(self):
        self.assertEqual(VALID_BATCH_EDIT_OPS, ("create", "edit", "delete", "rename"))
        edits = parse_batch_edits([
            {"path": "dst", "op": "rename", "from_path": "src"},
            {"path": "empty", "op": "create", "new": ""},
            {"path": "remove", "op": "delete"},
            {"path": "text", "op": "edit", "old": "z", "new": ""},
            {"path": "text", "op": "edit", "old": "a", "new": "字z"},
        ])
        self.assertEqual(parse_batch_edits([asdict(item) for item in edits]), edits)
        with self.assertRaises(FrozenInstanceError):
            edits[0].path = "changed"
        base = {"src": b"\xff", "remove": b"\x80", "text": b"a\r\nz", "keep": b"x"}
        self.assertEqual(apply_batch_edits(base, edits),
                         {"dst": b"\xff", "empty": b"", "text": "字z\r\n".encode(), "keep": b"x"})
        self.assertEqual(base["src"], b"\xff")
        self.assertEqual(base["text"], b"a\r\nz")

    def test_invalid_wire_shapes(self):
        self.assertEqual(parse_batch_edits([], allow_empty=True), ())
        for raw in (None, [], {}, [None], [{"op": "create"}], [{"path": "x"}]):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                parse_batch_edits(raw)
        for row in (
            dict(op="add"), dict(op="create"), dict(op="create", old="", new="x"),
            dict(op="edit", old="", new="x"), dict(op="edit", old="a", new="a"),
            dict(op="edit", old="a"), dict(op="edit", old=1, new="x"),
            dict(op="create", new="\0"), dict(op="create", new=1), dict(op="delete", new=""),
            dict(op="delete", from_path="y"), dict(op="delete", typo=True), dict(op="rename"),
            dict(op="rename", from_path="X"), dict(op="rename", from_path=".git/HEAD"),
        ):
            with self.subTest(row=row), self.assertRaises(ValueError):
                parse_batch_edits([{"path": "x", **row}])

    def test_rename_endpoints_cannot_be_reused_in_either_order(self):
        rename = dict(op="rename", path="b", from_path="a")
        for other in (dict(op="rename", path="c", from_path="b"), dict(op="rename", path="a", from_path="b"),
                      dict(op="rename", path="c", from_path="a"), dict(op="delete", path="A"),
                      dict(op="create", path="b", new="")):
            for rows in ([rename, other], [other, rename]):
                with self.subTest(rows=rows), self.assertRaises(ValueError):
                    parse_batch_edits(rows)

    def test_atomic_failure_for_missing_existing_ambiguous_or_overlapping_edits(self):
        base = {"a": b"aaabc", "bin": b"\xff", "z": b"x\0"}
        for edits in (
            (), (BatchEdit("create", "a", new="x"),), (BatchEdit("rename", "a", from_path="bin"),),
            (BatchEdit("rename", "new", from_path="missing"),), (BatchEdit("delete", "missing"),),
            (BatchEdit("edit", "missing", "x", "y"),), (BatchEdit("edit", "bin", "x", "y"),),
            (BatchEdit("edit", "z", "x", "y"),), (BatchEdit("edit", "a", "ab", "x"), BatchEdit("edit", "a", "bc", "y")),
            (BatchEdit("edit", "a", "aa", "x"),),
            (BatchEdit("delete", "bin"), BatchEdit("edit", "a", "missing", "y")),
        ):
            with self.subTest(edits=edits), self.assertRaises(ValueError):
                apply_batch_edits(base, edits)
            self.assertEqual(base["bin"], b"\xff")

    def test_syntax_check_never_executes_and_identifies_path(self):
        check_python_syntax_batch({"safe.py": b"raise RuntimeError", "binary": b"\xff"})
        with self.assertRaises(SyntaxError) as error:
            check_python_syntax_batch({"src/bad.py": b"def broken("})
        self.assertEqual(error.exception.filename, "src/bad.py")


class ContextTests(TestCase):
    def test_whole_files_globs_and_one_based_closed_ranges(self):
        self.assertEqual(parse_context_ref("a"), ContextRef("a"))
        self.assertEqual(parse_context_ref("src/**/*.py"), ContextRef("src/**/*.py"))
        self.assertEqual(parse_context_ref("src/a.py:2-2"), ContextRef("src/a.py", 2, 2))
        reads = parse_context_reads([{"path": "a", "start_line": 1, "end_line": 3}])
        self.assertEqual(reads, (ContextRead("a", 1, 3),))
        self.assertEqual(parse_context_reads([], allow_empty=True), ())

    def test_paths_share_repo_and_metadata_rules(self):
        for path in ("", " ", "../x", "/abs", "./x", "src//x", ".Git/HEAD", "a/.JJ/b", ".task-tmp/x", "a\\b"):
            with self.subTest(path=path):
                with self.assertRaises(ValueError):
                    parse_context_ref(path)
                with self.assertRaises(ValueError):
                    parse_context_reads([dict(path=path, start_line=1, end_line=2)])
                with self.assertRaises(ValueError):
                    parse_batch_edits([dict(path=path, op="delete")])

    def test_invalid_ranges_and_reads(self):
        for ref in (None, "a:", "a:1", "a:0-2", "a:2-1", "a:1-2:3-4", "a:1-", "*.py:1-2"):
            with self.subTest(ref=ref), self.assertRaises(ValueError):
                parse_context_ref(ref)
        read = dict(path="a", start_line=1, end_line=2)
        for raw in (None, [], [None], [{"path": "a"}], [dict(read, extra=True)], [dict(read, path="*")],
                    [dict(read, start_line=True)], [dict(read, end_line=2.0)], [dict(read, start_line=3)]):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                parse_context_reads(raw)
