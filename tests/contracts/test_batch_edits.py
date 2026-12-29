"""Frozen-tree batch edits and context requests."""

from dataclasses import FrozenInstanceError, asdict
from unittest import TestCase

from contracts.primitives.batch_edits import (
    BatchEdit, ContextRead, ContextRef, VALID_BATCH_EDIT_OPS, apply_batch_edits, check_python_syntax_batch,
    parse_batch_edits, parse_context_reads, parse_context_ref,
)


class BatchTests(TestCase):
    def test_operations_preserve_base_and_opaque_bytes(self):
        self.assertEqual(VALID_BATCH_EDIT_OPS, ("create", "replace", "edit", "delete", "rename"))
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

    def test_replace_rewrites_existing_text_including_empty_files_verbatim(self):
        base = {"empty": b"", "text": b"before\r\n", "clear": b"x"}
        edits = parse_batch_edits([
            dict(op="replace", path="empty", new="字\n"),
            dict(op="replace", path="text", new="after"),
            dict(op="replace", path="clear", new=""),
        ])
        self.assertEqual(parse_batch_edits([asdict(item) for item in edits]), edits)
        self.assertEqual(apply_batch_edits(base, edits),
                         {"empty": "字\n".encode(), "text": b"after", "clear": b""})
        self.assertEqual(base, {"empty": b"", "text": b"before\r\n", "clear": b"x"})

    def test_replace_requires_existing_text_and_a_file_delta(self):
        base = {"empty": b"", "text": b"x", "binary": b"\xff", "nul": b"a\0b"}
        for path, new in (("missing", "x"), ("empty", ""), ("text", "x"), ("binary", "x"), ("nul", "x")):
            with self.subTest(path=path), self.assertRaises(ValueError):
                apply_batch_edits(base, (BatchEdit("create", "other", new="ok"), BatchEdit("replace", path, new=new)))
            self.assertNotIn("other", base)

    def test_replace_reserves_the_whole_path(self):
        replace = dict(op="replace", path="a", new="all")
        for other in (replace, dict(op="create", path="a", new="x"), dict(op="delete", path="A"),
                      dict(op="edit", path="a", old="x", new="y"),
                      dict(op="edit", path="a", start_line=1, end_line=1, new="y"),
                      dict(op="rename", path="b", from_path="a"), dict(op="rename", path="a", from_path="b")):
            for rows in ([replace, other], [other, replace]):
                with self.subTest(rows=rows), self.assertRaises(ValueError):
                    parse_batch_edits(rows)

    def test_ranges_and_literal_anchors_share_frozen_character_offsets(self):
        original = "首\v行\u2028字\r\n重复\n重复\r尾".encode()
        edits = parse_batch_edits([
            dict(op="edit", path="a", start_line=3, end_line=3, new="第三"),
            dict(op="edit", path="a", old="尾", new="末尾"),
            dict(op="edit", path="a", start_line=1, end_line=2, new="新\r\n尾"),
        ])
        self.assertEqual(parse_batch_edits([asdict(item) for item in edits]), edits)
        for batch in (edits, edits[::-1]):
            self.assertEqual(apply_batch_edits({"a": original}, batch), {"a": "新\r\n尾\n第三\r末尾".encode()})

    def test_range_preserves_last_terminator_unless_explicit_or_deleted(self):
        for ending in ("\r\n", "\n", "\r", ""):
            tail = "next" if ending else ""
            base = {"a": ("first\nold" + ending + tail).encode()}
            for new in ("new", "new\n", "new\r", "new\r\n", "", "one\ntwo"):
                with self.subTest(ending=ending, new=new):
                    edit = BatchEdit("edit", "a", new=new, start_line=2, end_line=2)
                    expected = new + ending if new in ("new", "one\ntwo") else new
                    self.assertEqual(apply_batch_edits(base, (edit,)), {"a": ("first\n" + expected + tail).encode()})
        delete = BatchEdit("edit", "a", new="", start_line=1, end_line=2)
        self.assertEqual(apply_batch_edits({"a": b"x\r\n\n"}, (delete,)), {"a": b""})

    def test_range_rejects_invalid_base_overlap_and_unchanged_spans(self):
        first = BatchEdit("edit", "a", new="changed", start_line=1, end_line=1)
        for data in (b"", b"\xff", b"x\0"):
            with self.subTest(data=data), self.assertRaises(ValueError):
                apply_batch_edits({"a": data}, (first,))
        base = {"a": b"a\r\nb\n"}
        for other in (
            BatchEdit("edit", "a", new="x", start_line=2, end_line=3),
            BatchEdit("edit", "a", new="x", start_line=1, end_line=2),
            BatchEdit("edit", "a", "\r\n", "\n"),
            BatchEdit("edit", "a", new="b", start_line=2, end_line=2),
            BatchEdit("edit", "a", new="b\n", start_line=2, end_line=2),
        ):
            for edits in ((first, other), (other, first)):
                with self.subTest(edits=edits), self.assertRaises(ValueError):
                    apply_batch_edits(base, edits)
                self.assertEqual(base, {"a": b"a\r\nb\n"})
        cancelling = (BatchEdit("edit", "a", "a", ""), BatchEdit("edit", "a", "b", "ab"))
        with self.assertRaises(ValueError):
            apply_batch_edits({"a": b"ab"}, (*cancelling, BatchEdit("create", "other", new="x")))

    def test_line_range_requires_exactly_one_complete_edit_anchor(self):
        row = dict(op="edit", path="a", start_line=1, end_line=2, new="x")
        for changes in (
            dict(start_line=None), dict(end_line=None), dict(start_line=0), dict(start_line=-1),
            dict(start_line=True), dict(end_line=True), dict(start_line=1.0), dict(end_line="2"),
            dict(start_line=3), dict(old="a"), dict(old=""), dict(path="*.py"), dict(new=None),
            dict(new="\0"), dict(new="\ud800"), dict(from_path="b"), dict(op="replace"),
            dict(op="create"), dict(op="delete", new=None), dict(op="rename", new=None, from_path="b"),
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                parse_batch_edits([row | changes])

    def test_invalid_wire_shapes(self):
        self.assertEqual(parse_batch_edits([], allow_empty=True), ())
        for raw in (None, [], {}, [None], [{"op": "create"}], [{"path": "x"}]):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                parse_batch_edits(raw)
        for row in (
            dict(op="add"), dict(op="create"), dict(op="create", old="", new="x"),
            dict(op="replace"), dict(op="replace", new=1), dict(op="replace", new="\0"),
            dict(op="replace", old="a", new="x"), dict(op="replace", new="x", from_path="y"),
            dict(op="edit", new="x"),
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
