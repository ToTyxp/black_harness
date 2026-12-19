"""Wire, schema and durable filesystem contracts shared across BBX."""

from io import BytesIO, StringIO
from mmap import ACCESS_READ, mmap
import os
from pathlib import Path
import stat
from tempfile import TemporaryDirectory, TemporaryFile
import tracemalloc
import unittest
from unittest.mock import patch

from contracts.primitives.atomic_io import file_lock, write_bytes_atomic, write_json_atomic
from contracts.primitives.json_strict import (
    StrictJsonError, dumps_bytes_strict, dumps_strict, load_json_strict, load_strict,
    loads_strict, scan_json_strict, scan_object_fields,
)
from contracts.primitives.schema import check_keys, non_empty_str, str_tuple
from vocab import BbxError


class StrictJsonTests(unittest.TestCase):
    def test_text_bytes_and_streams(self):
        obj = {"消息": [True, None, 1.25, "🎫"], "a": {}}
        raw = dumps_strict(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        self.assertEqual(raw, '{"a":{},"消息":[true,null,1.25,"🎫"]}')
        encoded = dumps_bytes_strict(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        self.assertEqual(encoded, raw.encode())
        for value in (raw, encoded, bytearray(encoded)):
            self.assertEqual(loads_strict(value), obj)
        for stream in (StringIO(raw), BytesIO(encoded)):
            self.assertEqual(load_strict(stream), obj)
            self.assertFalse(stream.closed)
        with self.assertRaises(StrictJsonError):
            load_strict(BytesIO(b'"\xff"'))
        with self.assertRaises(StrictJsonError):
            loads_strict('"\ud800"')

    def test_invalid_payloads_fail_in_both_decoders(self):
        for raw in (
            b'', b' \n', b'\xef\xbb\xbf{}', '{}'.encode('utf-16'), b'"\xc0\x80"', b'"\xed\xa0\x80"',
            b'{"a":0,"\\u0061":1}', b'[{"a":{"x":0,"x":1}}]', b'{"x":1,"x":2}',
            b'NaN', b'-Infinity', b'Infinity', b'{"x":[1E999]}', b'-1.8e308',
            b'1.', b'01', b'+1', b'-.2', b'1e+', b'--1', b'false true', b'null\x00',
            b'{"a":1,}', b'[1,]', b'[,0]', b'["a" "b"]', b'{3:null}', b'{"x" true}',
            b'{"s":', b'{"s":[1,2}', b'{"s":false "b":0}', b'["unterminated]',
            b'"\\u123x"', b'"\\a"', b'"a\nb"', b'"x\x1fy"', b'\vnull', b'{} garbage',
        ):
            for decode in (loads_strict, scan_json_strict):
                with self.subTest(raw=raw, decode=decode), self.assertRaises(StrictJsonError):
                    decode(raw)

    def test_cli_codes_and_phase(self):
        self.assertEqual(load_json_strict("{}"), {})
        for raw, code in ((b'[{"a":1,"a":2}]', "DUPLICATE_KEY"), ("1e999", "INVALID_JSON"),
                          (b"\xff", "INVALID_JSON")):
            with self.assertRaises(BbxError) as caught:
                load_json_strict(raw, phase="mcp")
            exc = caught.exception
            self.assertEqual((exc.phase, exc.code, exc.exit_code), ("mcp", code, 2))
        with self.assertRaises(BbxError) as caught:
            load_json_strict("[")
        self.assertEqual(caught.exception.phase, "cli")

    def test_encoder_cannot_enable_non_finite_values(self):
        for encode in (dumps_strict, dumps_bytes_strict):
            for bad in (float("nan"), float("inf"), -float("inf")):
                with self.assertRaises(StrictJsonError):
                    encode({"items": [bad]})
            with self.assertRaises(TypeError):
                encode({}, allow_nan=True)


class ScanTests(unittest.TestCase):
    def test_top_level_ranges_exclude_space_and_use_bytes(self):
        data = ' \t{"\\u0061" : ["消息",{},{"a":0}] , "🎫": "x\\"},:", "": -1.2E+2 }\r\n'.encode()
        spans = scan_object_fields(data)
        self.assertEqual({key: data[a:b] for key, (a, b) in spans.items()}, {
            "a": '["消息",{},{"a":0}]'.encode(), "🎫": b'"x\\"},:"', "": b'-1.2E+2',
        })
        self.assertEqual(scan_object_fields(data, {"", "missing"}), {"": spans[""]})
        self.assertEqual(scan_object_fields(b" {} "), {})
        with self.assertRaises(StrictJsonError):
            scan_object_fields(b"[]")
        scan_json_strict(b'[{"x":[]},{"x":[false,null,true]},-0,1e-9,"\\b\\t\\n\\r\\f\\/\\\\"]')

    def test_mmap_checks_unselected_megabytes_and_suffix(self):
        with TemporaryFile() as stream:
            stream.write(b'{"ok":true,"ignored":["')
            stream.write(b'x' * 2_000_000)
            stream.write(b'"]}')
            stream.flush()
            with mmap(stream.fileno(), 0, access=ACCESS_READ) as data:
                tracing = tracemalloc.is_tracing()
                if not tracing:
                    tracemalloc.start()
                try:
                    self.assertEqual(scan_object_fields(data, {"ok"}), {"ok": (6, 10)})
                    if not tracing:
                        self.assertLess(tracemalloc.get_traced_memory()[1], 1_000_000)
                finally:
                    if not tracing:
                        tracemalloc.stop()
            for suffix in (b'\\q"]}', b'\xff"]}', b'",{"a":0,"a":1}]}', b'",1e999]}', b'"]}x'):
                stream.seek(2_000_000)
                stream.write(suffix)
                stream.truncate()
                stream.flush()
                with mmap(stream.fileno(), 0, access=ACCESS_READ) as data, self.assertRaises(StrictJsonError):
                    scan_object_fields(data, {"ok"})

    def test_deep_and_wide_objects_and_long_equivalent_keys(self):
        levels = 2048
        prefix = b'{"a":[' * levels
        suffix = b']}' * levels
        scan_json_strict(prefix + b'null' + suffix)
        with self.assertRaises(StrictJsonError):
            scan_json_strict(prefix + b'null' + suffix[:-1])
        members = b",".join(b'"%d":0' % n for n in range(2000))
        self.assertEqual(scan_object_fields(b"{" + members + b"}", {"0"}), {"0": (5, 6)})
        with self.assertRaisesRegex(StrictJsonError, "Duplicate"):
            scan_json_strict(b"{" + members + b',"1999":1}')
        key = b"x" * 1_100_000
        with self.assertRaisesRegex(StrictJsonError, "Duplicate"):
            scan_object_fields(b'{"' + key + '🎫":0,"'.encode() + key + b'\\ud83c\\udfab":1}', {"ok"})

    def test_large_mantissas_and_binary64_overflow_boundary(self):
        threshold = 2**1024 - 2**970
        for raw in (b"1.7976931348623157e308", b"1e-999", b"0e" + b"9" * 10000,
                    b"1" + b"0" * 10000 + b"e-10000", str(threshold - 1).encode() + b".9"):
            scan_json_strict(raw)
        for raw in (str(threshold).encode() + b".0", b"-0." + b"0" * 10000 + b"2e10309"):
            with self.assertRaises(StrictJsonError):
                scan_json_strict(raw)


class SchemaTests(unittest.TestCase):
    def test_required_optional_trimmed_and_unique_values(self):
        obj = {"a": 1, "b": 2}
        self.assertIs(check_keys(obj, {"a"}, "root", optional={"b"}), obj)
        for bad in ([], {}, obj, {"a\x00": 1}):
            with self.assertRaises(ValueError):
                check_keys(bad, {"a"}, "root")
        with self.assertRaises(ValueError):
            check_keys({"a\x00": 1}, {"a\x00"}, "root")
        self.assertEqual(str_tuple(["a", "b"], "items"), ("a", "b"))
        for bad in (None, "", " x", "x ", "a\x00b"):
            with self.assertRaises(ValueError):
                non_empty_str(bad, "name")
            with self.assertRaises(ValueError):
                str_tuple([bad], "items")
        for bad in ("a", [], ["x", "x"]):
            with self.assertRaises(ValueError):
                str_tuple(bad, "items")


class AtomicIoTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.path = self.root / "state"

    def test_replace_sync_order_permissions_and_json(self):
        events = []
        sync, replace = os.fsync, os.replace

        def record_sync(fd):
            events.append("directory" if stat.S_ISDIR(os.fstat(fd).st_mode) else "file")
            sync(fd)

        def record_replace(src, dst):
            self.assertEqual(Path(src).parent, self.root)
            events.append("replace")
            replace(src, dst)

        with patch.object(os, "fsync", record_sync), patch.object(os, "replace", record_replace):
            write_bytes_atomic(self.path, b"old", mode=0o640)
        self.assertEqual(events, ["file", "replace", "directory"])
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o640)
        with self.path.open("rb") as old:
            write_json_atomic(self.path, {"text": "消息"})
            self.assertEqual(old.read(), b"old")
        self.assertEqual(loads_strict(self.path.read_bytes()), {"text": "消息"})
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)

    def test_errors_before_replace_leave_no_temporary_or_partial_data(self):
        self.path.write_bytes(b"old")
        for step in ("fchmod", "fsync", "replace"):
            with self.subTest(step=step), patch.object(os, step, side_effect=OSError), self.assertRaises(OSError):
                write_bytes_atomic(self.path, b"new")
        with self.assertRaises(StrictJsonError):
            write_json_atomic(self.path, [float("inf")])
        self.assertEqual(self.path.read_bytes(), b"old")
        self.assertEqual(list(self.root.iterdir()), [self.path])

    def test_sidecar_lock_survives_multiple_data_replacements_and_unlocks(self):
        lock = self.root / "state.lock"
        with file_lock(lock):
            inode = lock.stat().st_ino
            for value in (1, 2):
                write_json_atomic(self.path, value)
                with self.assertRaises(BlockingIOError), file_lock(lock, blocking=False):
                    self.fail("concurrent lock acquired")
        with file_lock(lock, blocking=False):
            self.assertEqual(lock.stat().st_ino, inode)
        link = self.root / "symlink"
        link.symlink_to(lock)
        with self.assertRaises(OSError), file_lock(link):
            self.fail("symlink followed")
