"""Wire, schema and durable filesystem contracts shared across BBX."""

from hashlib import sha256
from inspect import signature
from io import BytesIO, StringIO
import os
from pathlib import Path
import stat
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from contracts.policies.review_policy import (
    REVIEW_POLICY_PATH, GateExecutionPolicy, get_gate_execution_policy, load_review_policy,
)
from contracts.ports.runner_contract import AttemptIdentity, CodexRunnerPort, runner_authority_for
from contracts.primitives.atomic_io import file_lock, rmtree_owned, try_lock_existing, write_bytes_atomic, write_json_atomic
from contracts.primitives.json_strict import (
    StrictJsonError, dumps_bytes_strict, dumps_strict, load_json_strict, load_strict,
    loads_strict,
)
from contracts.primitives.runtime_env import (
    lead_binding_key, resolve_primary_worktree, sandbox_prefix,
)
from contracts.primitives.schema import check_keys, non_empty_str, str_tuple
from contracts.primitives.source_metrics import collect_hotspot_advisories
from contracts.primitives.text_budget import HeadTailBytesBuffer, clip_utf8, clip_utf8_edges
from vocab import BbxError


class RunnerAuthorityTests(unittest.TestCase):
    def test_authority_uses_resolved_directory(self):
        with TemporaryDirectory() as root:
            config = Path(root)
            expected = {"protocol": 2, "config_dir_sha256": sha256(os.fsencode(config.resolve())).hexdigest()}
            self.assertEqual(runner_authority_for(config / "child" / ".."), expected)
            self.assertNotEqual(runner_authority_for(config / "child"), expected)

    def test_unstarted_fence_without_pool_binding(self):
        interrupt = signature(CodexRunnerPort.interrupt_turn)
        args = interrupt.bind(None, lease_id="l", generation=1, request_id="r", attempt_id="a",
                              allow_unstarted_fence=True)
        args.apply_defaults()
        self.assertIsNone(args.arguments["pool_instance_id"])
        self.assertIs(interrupt.parameters["allow_unstarted_fence"].default, False)
        signature(CodexRunnerPort.fence_offline_unstarted).bind(None, AttemptIdentity("r", "a", "l", 1))


class TextBudgetTests(unittest.TestCase):
    def test_stream_edges_match_one_shot_preview(self):
        raw = ("头\n" * 500 + "尾").encode()
        for limit in (0, 6, 128, len(raw)):
            buffer = HeadTailBytesBuffer(limit)
            for chunk in (raw[:1], b"", raw[1:-2], raw[-2:]):
                buffer.feed(chunk)
                self.assertLessEqual(len(buffer.head), limit)
                self.assertLessEqual(len(buffer.tail), limit)
            self.assertEqual((buffer.size, buffer.lines), (len(raw), 500))
            self.assertEqual(buffer.text(), clip_utf8(raw, limit))

    def test_complete_tiny_and_multibyte_edges(self):
        body = "头🙂\n" * 100 + "尾"
        raw = body.encode()
        self.assertEqual(clip_utf8(raw, len(raw)), body)
        self.assertEqual(clip_utf8(body, 6), "头")
        for limit in range(150):
            preview = clip_utf8(raw, limit)
            self.assertEqual(preview, clip_utf8_edges(raw[:limit], raw[-limit:], len(raw), 100, limit))
            self.assertLessEqual(len(preview.encode()), limit)
            self.assertNotIn("\ufffd", preview)
        self.assertTrue(preview.startswith("头🙂"))
        self.assertTrue(preview.endswith("尾"))

    def test_marker_counts_the_omitted_bytes_and_newlines(self):
        marker = "\n[... elided 101 bytes / 1 lines ...]\n"
        body = "a" * 30 + "b" * 100 + "\n" + "c" * 70
        self.assertEqual(clip_utf8(body, 100 + len(marker)), "a" * 30 + marker + "c" * 70)


class OwnershipTests(unittest.TestCase):
    def test_linked_worktree_resolves_relative_git_pointers(self):
        with TemporaryDirectory() as directory:
            primary = Path(directory).resolve() / "main repo"
            linked = primary.parent / "linked"
            gitdir = primary / ".git/worktrees/linked"
            gitdir.mkdir(parents=True)
            (gitdir / "commondir").write_text("../..\n")
            (linked / "src").mkdir(parents=True)
            (linked / ".git").write_text("gitdir: ../main repo/.git/worktrees/linked\n")
            self.assertEqual(resolve_primary_worktree(primary), primary)
            self.assertEqual(resolve_primary_worktree(linked / "src"), primary)

    def test_aliases_share_identity_and_distinct_roots_do_not(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            alias = root / "alias"
            alias.symlink_to(root)
            self.assertEqual(sandbox_prefix("turn", alias), sandbox_prefix("turn", root))
            self.assertNotEqual(sandbox_prefix("turn", root / "b"), sandbox_prefix("turn", root))
            key = lead_binding_key(resolve_primary_worktree(alias), "one")
            self.assertEqual(key, sha256(f"{root.resolve()}\0one".encode()).hexdigest())
            self.assertNotEqual(key, lead_binding_key(root.resolve(), "two"))


class GateExecutionPolicyTests(unittest.TestCase):
    def test_gate_execution_defaults_and_schema(self):
        self.assertEqual(get_gate_execution_policy(), GateExecutionPolicy(300, 1200, 1800, 1))
        policy = loads_strict(REVIEW_POLICY_PATH.read_bytes())
        preflight = policy["preflight"]
        valid = preflight.pop("gate_execution")
        path = Path(self.enterContext(TemporaryDirectory())) / "policy.json"
        path.write_bytes(dumps_bytes_strict(policy))
        with self.assertRaises(ValueError):
            load_review_policy(path)
        invalid = [None, dict(valid, extra=1), dict(valid, idle_timeout_sec=valid["wall_timeout_sec"] + 1)]
        for key in valid:
            invalid.append({k: v for k, v in valid.items() if k != key})
            invalid.extend({**valid, key: value} for value in (True, 0, -1, 1.5, "2"))
        for candidate in invalid:
            with self.subTest(candidate=candidate):
                preflight["gate_execution"] = candidate
                path.write_bytes(dumps_bytes_strict(policy))
                with self.assertRaisesRegex(ValueError, r"preflight\.gate_execution"):
                    load_review_policy(path)
        preflight["gate_execution"] = dict.fromkeys(valid, 7)
        path.write_bytes(dumps_bytes_strict(policy))
        self.assertEqual(load_review_policy(path).preflight.gate_execution, GateExecutionPolicy(7, 7, 7, 7))


class HotspotTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def write(self, name, source):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8")
        return name

    def test_policy_requires_exact_keys_and_positive_integers(self):
        policy = loads_strict(REVIEW_POLICY_PATH.read_bytes())
        preflight = policy["preflight"]
        valid = preflight.pop("hotspot_advisory")
        path = self.root / "policy.json"
        path.write_bytes(dumps_bytes_strict(policy))
        with self.assertRaises(ValueError):
            load_review_policy(path)
        for key in valid:
            missing = valid.copy()
            del missing[key]
            for invalid in (missing, dict(valid, extra=1), *({**valid, key: v} for v in (True, 0, -1, 1.5, "2"))):
                with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                    preflight["hotspot_advisory"] = invalid
                    path.write_bytes(dumps_bytes_strict(policy))
                    load_review_policy(path)
        preflight["hotspot_advisory"] = dict.fromkeys(valid, 7)
        path.write_bytes(dumps_bytes_strict(policy))
        self.assertEqual(vars(load_review_policy(path).preflight.hotspot_advisory), preflight["hotspot_advisory"])

    def test_function_scopes_and_strict_thresholds(self):
        name = self.write("boxes/example.py", """def outer():
    if ready: return
    async def inner():
        async for item in items:
            for x in item:
                while x:
                    try:
                        if a and b and c: return x if y else z
                    except Error: break
""")
        for limit, expected in ((9, ()), (8, ("boxes/example.py (9 lines, max CC=9 in inner)",))):
            self.assertEqual(collect_hotspot_advisories(
                self.root, [name], max_file_lines=9, max_function_cc=limit, max_items=1,
            ), expected)

    def test_only_growth_above_a_limit_counts_towards_rank(self):
        old = self.write("boxes/old.py", "# old\n" * 20)
        cc = self.write("boxes/check.py", "def f(): return a or b or c\n")
        new = self.write("scripts/new.sh", "x\n" * 5)
        base = {old: "# old\n" * 21, cc: "def f(): return a or b\n"}
        self.assertEqual(collect_hotspot_advisories(
            self.root, [old, new, cc], max_file_lines=4, max_function_cc=2, max_items=2, base_sources=base,
        ), ("boxes/check.py (1 line [+0, was 1], max CC=3 [+1, was 2] in f)", "scripts/new.sh (5 lines [new])"))

    def test_rank_limit_dedup_and_parse_failure(self):
        changed = [
            self.write("scripts/a.sh", "x\n" * 6),
            self.write("contracts/b.js", "x\n" * 6),
            self.write("assembly/c.mjs", "x\n" * 5),
            self.write("vocab/broken.py", "def (\n" * 7),
            self.write("boxes/f.py", "def f(): return a or b or c or d\n"),
        ]
        for names in (changed, list(reversed(changed)) + changed):
            self.assertEqual(collect_hotspot_advisories(
                self.root, names, max_file_lines=4, max_function_cc=2, max_items=4,
            ), ("boxes/f.py (1 line, max CC=4 in f)", "vocab/broken.py (7 lines)",
                "contracts/b.js (6 lines)", "scripts/a.sh (6 lines)"))

    def test_hotspots_across_languages_and_layouts(self):
        files = ["main.go", "crates/lib.rs", "apps/[id]/index.tsx", "lib/mod.ts", "tool.cjs", "src/main.mbt"]
        changed = [self.write(name, "x\nx") for name in files]
        changed.append(self.write("other/check.py", "def f(): return a or b or c\n"))
        self.assertEqual(collect_hotspot_advisories(
            self.root, changed, max_file_lines=1, max_function_cc=1, max_items=len(changed),
        ), ("other/check.py (1 line, max CC=3 in f)", *(f"{name} (2 lines)" for name in sorted(files))))

    def test_only_changed_regular_production_sources(self):
        ignored = [self.write(name, "x\nx") for name in (
            "tests/a.py", "boxes/tests/a.js", "scripts/a.generated.mjs", "assembly/a.txt",
            "src/test/a.ts", "ui/__tests__/test.tsx", "node_modules/a.js", "vendor/x.go",
            "crates/target/gen.rs", "dist/lib.cjs", "build/a.mbt", "docs/sample.py", ".agents/tool.sh",
        )]
        unchanged = self.write("other/a.py", "x\nx")
        (self.root / "boxes/link.py").symlink_to(self.root / unchanged)
        (self.root / "boxes/alias").symlink_to(self.root / "other")
        (self.root / "boxes/unreadable.py").write_bytes(b"\xff\n\xff")
        ignored.extend(["boxes/link.py", "boxes/alias/a.py", "boxes/../other/a.py", "boxes/unreadable.py",
                        "boxes/deleted.py", str(self.root / unchanged)])
        self.assertEqual(collect_hotspot_advisories(
            self.root, ignored, max_file_lines=1, max_function_cc=1, max_items=3,
        ), ())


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

    def test_escaped_surrogates_require_pairs_in_keys_and_values(self):
        for raw in (r'"\ud800"', r'"\udfff"', r'{"a":["before\ud800after"]}',
                    r'[{"\udc00":1}]', r'{"a":{"\ud800":null}}', r'"\ud800\u0041"'):
            for source in (raw, raw.encode(), bytearray(raw.encode())):
                with self.subTest(source=source), self.assertRaises(StrictJsonError):
                    loads_strict(source)
            with self.assertRaises(StrictJsonError):
                load_strict(BytesIO(raw.encode()))
        self.assertEqual(loads_strict(r'[{"\ud83d\ude42":"\ud83d\ude42"}]'), [{"🙂": "🙂"}])
        self.assertEqual(loads_strict(r'"\\ud800"'), r'\ud800')

    def test_invalid_payloads_fail(self):
        for raw in (
            b'', b' \n', b'\xef\xbb\xbf{}', '{}'.encode('utf-16'), b'"\xc0\x80"', b'"\xed\xa0\x80"',
            b'{"a":0,"\\u0061":1}', b'[{"a":{"x":0,"x":1}}]', b'{"x":1,"x":2}',
            b'NaN', b'-Infinity', b'Infinity', b'{"x":[1E999]}', b'-1.8e308',
            b'1.', b'01', b'+1', b'-.2', b'1e+', b'--1', b'false true', b'null\x00',
            b'{"a":1,}', b'[1,]', b'[,0]', b'["a" "b"]', b'{3:null}', b'{"x" true}',
            b'{"s":', b'{"s":[1,2}', b'{"s":false "b":0}', b'["unterminated]',
            b'"\\u123x"', b'"\\a"', b'"a\nb"', b'"x\x1fy"', b'\vnull', b'{} garbage',
        ):
            with self.subTest(raw=raw), self.assertRaises(StrictJsonError):
                loads_strict(raw)

    def test_cli_codes_and_phase(self):
        self.assertEqual(load_json_strict("{}"), {})
        for raw, code in ((b'[{"a":1,"a":2}]', "DUPLICATE_KEY"), ("1e999", "INVALID_JSON"),
                          (b"\xff", "INVALID_JSON"), (r'"\ud800"', "INVALID_JSON"),
                          (r'{"\udfff":0}', "INVALID_JSON")):
            with self.assertRaises(BbxError) as caught:
                load_json_strict(raw, phase="mcp")
            exc = caught.exception
            self.assertEqual((exc.phase, exc.code, exc.exit_code), ("mcp", code, 2))
        with self.assertRaises(BbxError) as caught:
            load_json_strict("[")
        self.assertEqual(caught.exception.phase, "cli")

    def test_encoder_requires_unicode_scalars_in_keys_and_values(self):
        for encode in (dumps_strict, dumps_bytes_strict):
            for ensure_ascii in (True, False):
                for bad in ("\ud800", "\udcff", "before\udfffafter", "\ud83d\ude42"):
                    for obj in (bad, {"items": [(bad,)]}, ({"nested": [{bad: 1}]},)):
                        with self.subTest(encode=encode, ensure_ascii=ensure_ascii, obj=obj), \
                                self.assertRaises(StrictJsonError):
                            encode(obj, ensure_ascii=ensure_ascii)
                valid = {"🙂": ["消息", r"\ud800", "🎫"]}
                self.assertEqual(loads_strict(encode(valid, ensure_ascii=ensure_ascii)), valid)

    def test_encoder_rejects_non_string_keys_and_name_collisions(self):
        for encode in (dumps_strict, dumps_bytes_strict):
            for key, name in ((1, "1"), (1.5, "1.5"), (True, "true"), (False, "false"), (None, "null")):
                for mapping in ({key: 1}, {key: 1, name: 2}):
                    for obj in (mapping, {"items": [mapping]}, (mapping,)):
                        with self.subTest(encode=encode, obj=obj), self.assertRaises(StrictJsonError):
                            encode(obj)
            valid = {"1": 1, "true": [{"1": 2}], "null": None}
            self.assertEqual(loads_strict(encode(valid, sort_keys=True)), valid)

    def test_encoder_rejects_distinct_string_keys_with_identical_wire_names(self):
        class IdentityKey(str):
            __hash__ = object.__hash__
            __eq__ = object.__eq__

        mapping = {IdentityKey("same"): 1, IdentityKey("same"): 2}
        self.assertEqual(len(mapping), 2)
        for encode in (dumps_strict, dumps_bytes_strict):
            for obj in (mapping, [{"nested": mapping}]):
                with self.subTest(encode=encode, obj=obj), self.assertRaises(StrictJsonError):
                    encode(obj)

    def test_encoder_cannot_enable_non_finite_values(self):
        for encode in (dumps_strict, dumps_bytes_strict):
            for bad in (float("nan"), float("inf"), -float("inf")):
                with self.assertRaises(StrictJsonError):
                    encode({"items": [bad]})
            with self.assertRaises(TypeError):
                encode({}, allow_nan=True)

    def test_large_mantissas_and_binary64_overflow_boundary(self):
        threshold = 2**1024 - 2**970
        for raw in (b"1.7976931348623157e308", b"1e-999", b"0e" + b"9" * 10000,
                    b"1" + b"0" * 10000 + b"e-10000", str(threshold - 1).encode() + b".9"):
            loads_strict(raw)
        for raw in (str(threshold).encode() + b".0", b"-0." + b"0" * 10000 + b"2e10309"):
            with self.assertRaises(StrictJsonError):
                loads_strict(raw)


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

    def test_remove_readonly_tree_without_following_links(self):
        module = self.path / "mod"
        module.mkdir(parents=True)
        (module / "go.mod").write_text("module example")
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "keep").touch()
        (module / "link").symlink_to(outside)
        (module / "broken").symlink_to(outside / "missing")
        module.chmod(0o555)
        self.path.chmod(0o555)
        rmtree_owned(self.path)
        self.assertFalse(self.path.exists())
        self.assertTrue((outside / "keep").exists())
        self.path.symlink_to(outside)
        with self.assertRaises(OSError):
            rmtree_owned(self.path)
        self.assertTrue((outside / "keep").exists())

    def test_foreign_directory_rejected_before_chmod_or_removal(self):
        self.path.mkdir()
        (self.path / "keep").touch()
        self.path.chmod(0o555)
        with patch("os.getuid", return_value=os.getuid() + 1), self.assertRaises(PermissionError):
            rmtree_owned(self.path)
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o555)
        self.assertTrue((self.path / "keep").exists())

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

    def test_probe_missing_never_creates_parent_or_lock(self):
        for path in (self.path, self.path / "state.lock"):
            with try_lock_existing(path) as state:
                self.assertEqual(state, "missing")
            self.assertFalse(self.path.exists())

    def test_probe_holds_lock_and_releases_on_caller_error(self):
        self.path.write_bytes(b"unchanged")
        with self.assertRaisesRegex(BlockingIOError, "caller"), try_lock_existing(self.path) as state:
            self.assertEqual(state, "acquired")
            with try_lock_existing(self.path) as contender:
                self.assertEqual(contender, "busy")
            raise BlockingIOError("caller")
        with file_lock(self.path, blocking=False):
            with try_lock_existing(self.path) as state:
                self.assertEqual(state, "busy")
        self.assertEqual(self.path.read_bytes(), b"unchanged")

    def test_probe_rejects_symlink_fifo_and_replaced_lock(self):
        self.path.touch()
        link = self.root / "link"
        link.symlink_to(self.path)
        with self.assertRaises(OSError), try_lock_existing(link):
            self.fail("followed symlink")
        fifo = self.root / "fifo"
        os.mkfifo(fifo)
        with self.assertRaisesRegex(ValueError, "regular"), try_lock_existing(fifo):
            self.fail("accepted FIFO")
        with patch.object(Path, "lstat", return_value=fifo.lstat()):
            with self.assertRaisesRegex(ValueError, "replaced"), try_lock_existing(self.path):
                self.fail("accepted replaced lock")
        with try_lock_existing(self.path) as state:
            self.assertEqual(state, "acquired")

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
