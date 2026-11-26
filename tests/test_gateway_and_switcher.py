#!/usr/bin/env python3
"""Offline Seatbelt-compatible unit tests for codex_net_gateway, proxy_switcher, and codex-bridge.sh.

Runs 100% deterministically under `run-readonly-check.sh` (`deny network*` + default-deny $HOME).
"""

from __future__ import annotations

import ctypes
import errno
import inspect
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "plugin" / "scripts"))
sys.path.insert(0, str(REPO_ROOT / "plugin" / "switcher"))

import codex_net_gateway as gw  # noqa: E402
import proxy_switcher as sw  # noqa: E402
import triage_mailer as triage  # noqa: E402
from guards import defaults  # noqa: E402


class DummyWriter:
    def __init__(self) -> None:
        self.buffer = bytearray()
        self.closed = False

    def write(self, data: bytes) -> None:
        self.buffer.extend(data)

    def close(self) -> None:
        self.closed = True


class TestDesktopSwitcherInstaller(unittest.TestCase):
    script = REPO_ROOT / "scripts" / "install-desktop-switcher.sh"

    def test_rejects_invalid_arguments_before_touching_target(self) -> None:
        # A well-formed SHA that cannot reach the compiler even if parsing regresses.
        sha = "0" * 40
        invalid_args = [
            ("--build_only", sha),
            ("--buildonly", sha),
            ("--unknown", sha),
            ("--help", "--unknown", sha),
            ("--backup-dir", "--unknown", sha),
            ("extra", sha),
            (sha, "extra"),
        ]
        for option in ("--build-only", "--target-app", "--backup-dir"):
            invalid_args.extend([(sha, option), (option, "", sha)])

        with tempfile.TemporaryDirectory() as tmp:
            target_app = Path(tmp) / "Existing Switcher.app"
            target_app.mkdir()
            marker = target_app / "existing"
            marker.write_text("original bundle")
            target_inode = target_app.stat().st_ino
            env = {**os.environ, "HOME": tmp, "TMPDIR": tmp}
            for args in invalid_args:
                with self.subTest(args=args):
                    result = subprocess.run(
                        [self.script, "--target-app", str(target_app), *args],
                        env=env, capture_output=True, text=True, timeout=10,
                    )
                    self.assertEqual(result.returncode, 64, result.stderr)
                    self.assertIn("SWITCHER_INSTALL_REJECT", result.stderr)
                    self.assertEqual(target_app.stat().st_ino, target_inode)
                    self.assertEqual(marker.read_text(), "original bundle")
                    self.assertEqual(list(Path(tmp).iterdir()), [target_app])

    def _load_replacement(self):
        # Exercise the installer implementation without compiling or signing an app.
        script = self.script.read_text(encoding="utf-8")
        _, opening, body = script.partition("<<'PY_REPLACE_APP'\n")
        source, closing, _ = body.partition("\nPY_REPLACE_APP\n")
        self.assertTrue(opening and closing)
        namespace = {"__name__": "desktop_switcher_replacement"}
        exec(compile(source, str(self.script), "exec"), namespace)
        return namespace["replace_app"]

    @staticmethod
    def _make_app(path: Path, contents: str) -> Path:
        path.mkdir(parents=True)
        (path / "payload").write_text(contents)
        return path

    @unittest.skipUnless(sys.platform == "darwin", "requires macOS renamex_np")
    def test_replaces_existing_app_with_native_swap(self) -> None:
        replace_app = self._load_replacement()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target_app = self._make_app(root / "Switcher.app", "original bundle")
            stage_app = self._make_app(root / ".staging" / "Switcher.app", "new bundle")
            previous_inode = target_app.stat().st_ino
            staged_inode = stage_app.stat().st_ino
            rmtree = shutil.rmtree

            def remove_previous_app(path):
                self.assertEqual(path, stage_app)
                self.assertEqual(stage_app.stat().st_ino, previous_inode)
                self.assertEqual((stage_app / "payload").read_text(), "original bundle")
                self.assertEqual(target_app.stat().st_ino, staged_inode)
                self.assertEqual((target_app / "payload").read_text(), "new bundle")
                rmtree(path)

            with patch.object(os, "rename", side_effect=AssertionError("expected a single native swap")), \
                    patch.object(shutil, "rmtree", side_effect=remove_previous_app) as remove:
                replace_app(stage_app, target_app)
            remove.assert_called_once_with(stage_app)
            self.assertEqual((target_app / "payload").read_text(), "new bundle")
            self.assertEqual(list(stage_app.parent.iterdir()), [])

    def test_moves_staged_app_into_missing_target(self) -> None:
        replace_app = self._load_replacement()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target_app = root / "Switcher.app"
            stage_app = self._make_app(root / ".staged Switcher.app", "new bundle")
            staged_inode = stage_app.stat().st_ino
            with patch.object(os, "rename", wraps=os.rename) as rename:
                replace_app(stage_app, target_app)
            rename.assert_called_once_with(stage_app, str(target_app))
            self.assertEqual(target_app.stat().st_ino, staged_inode)
            self.assertEqual((target_app / "payload").read_text(), "new bundle")
            self.assertEqual(list(root.iterdir()), [target_app])

    def test_fallback_recovers_existing_app_after_failed_rename(self) -> None:
        replace_app = self._load_replacement()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target_app = self._make_app(root / "Switcher.app", "original bundle")
            stage_app = self._make_app(root / ".staged Switcher.app", "new bundle")
            previous_inode = target_app.stat().st_ino
            rename = os.rename

            def fail_promotion(source, destination):
                if source == stage_app:
                    raise OSError(errno.EIO, "simulated rename failure")
                rename(source, destination)

            libc = SimpleNamespace(renamex_np=Mock(return_value=-1))
            with patch.object(sys, "platform", "darwin"), \
                    patch.object(ctypes, "CDLL", return_value=libc), \
                    patch.object(ctypes, "get_errno", return_value=errno.ENOTSUP):
                with patch.object(os, "rename", side_effect=fail_promotion):
                    with self.assertRaisesRegex(OSError, "simulated rename failure"):
                        replace_app(stage_app, target_app)

                self.assertEqual(target_app.stat().st_ino, previous_inode)
                self.assertEqual((target_app / "payload").read_text(), "original bundle")
                self.assertEqual((stage_app / "payload").read_text(), "new bundle")
                self.assertCountEqual(root.iterdir(), [stage_app, target_app])

                replace_app(stage_app, target_app)
            self.assertEqual((target_app / "payload").read_text(), "new bundle")
            self.assertEqual(list(root.iterdir()), [target_app])


class TestGatewayAndSwitcherOffline(unittest.TestCase):
    def test_gateway_uses_shared_defaults(self) -> None:
        self.assertIs(gw.HARD_ALLOWED_COUNTRIES, defaults.ALLOWED_EXIT_COUNTRIES)
        self.assertIs(gw.VALID_MODES, defaults.GATEWAY_MODES)
        self.assertEqual(gw.LAUNCHD_LABEL, defaults.GATEWAY_LAUNCHD_LABEL)
        parser = gw.build_arg_parser()
        for command in ("serve", "ensure-running", "install-agent"):
            args = parser.parse_args([command])
            self.assertEqual(args.desktop_port, defaults.DEFAULT_DESKTOP_PORT)
            self.assertEqual(args.bridge_port, defaults.DEFAULT_BRIDGE_PORT)
        for command in ("probe", "ensure-running"):
            self.assertEqual(parser.parse_args([command]).budget_ms, defaults.DEFAULT_GATEWAY_PROBE_BUDGET_MS)
        for command in ("install-agent", "uninstall-agent"):
            self.assertEqual(parser.parse_args([command]).label, defaults.GATEWAY_LAUNCHD_LABEL)
        budget = inspect.signature(gw.ensure_running_and_ready).parameters["budget_ms"]
        self.assertEqual(budget.default, defaults.DEFAULT_GATEWAY_PROBE_BUDGET_MS)
        with tempfile.TemporaryDirectory() as tmp:
            gw_dir = Path(tmp)
            (gw_dir / "state.json").write_text('{"desktop_mode": "clash", "mode_revision": 3}')
            engine = gw.GatewayEngine(gw_dir)
            self.assertEqual(engine.allow_countries, defaults.ALLOWED_EXIT_COUNTRIES)
            self.assertEqual((engine.desktop_mode, engine.mode_revision), ("clash", 3))
            self.assertEqual((engine.req_desktop_port, engine.req_bridge_port),
                             (defaults.DEFAULT_DESKTOP_PORT, defaults.DEFAULT_BRIDGE_PORT))

    def test_isolated_entry_points(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app_scripts = Path(tmp) / "Switcher.app" / "Contents" / "Resources"
            app_scripts.mkdir(parents=True)
            switcher = shutil.copyfile(sw.__file__, app_scripts / "proxy_switcher.py")
            for script in (gw.__file__, triage.__file__, switcher):
                with self.subTest(script=Path(script).name):
                    result = subprocess.run([sys.executable, "-IB", script, "--help"],
                                            capture_output=True, text=True, timeout=10)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn("usage:", result.stdout)

    def test_switcher_uses_loaded_gateway_budget_with_legacy_fallback(self) -> None:
        gw_dir = Path("fake-gateway")
        module = SimpleNamespace(
            resolve_gateway_dir=lambda: gw_dir,
            ensure_running_and_ready=Mock(return_value={"instance_id": "fixture", "script_sha256": "fixture"}),
            control_rpc=Mock(return_value={}),
        )
        with patch.dict(sys.modules), patch.dict(os.environ, {"CODEX_NET_GATEWAY_PY": ""}):
            loaded = sw.load_gateway_module()
        self.assertIs(loaded.HARD_ALLOWED_COUNTRIES, defaults.ALLOWED_EXIT_COUNTRIES)
        self.assertEqual(loaded.DEFAULT_GATEWAY_PROBE_BUDGET_MS, defaults.DEFAULT_GATEWAY_PROBE_BUDGET_MS)

        module.DEFAULT_GATEWAY_PROBE_BUDGET_MS = 5250
        sw.ensure_verified_gateway_status(Path("fake-home"), module)
        module.ensure_running_and_ready.assert_called_with(gw_dir, budget_ms=module.DEFAULT_GATEWAY_PROBE_BUDGET_MS)
        module.control_rpc.assert_called_with(gw_dir, {"cmd": "probe", "budget_sec": 5.25}, timeout=6.25)
        sw.ensure_verified_gateway_status(Path("fake-home"), module, probe_now=False, budget_ms=4100)
        module.ensure_running_and_ready.assert_called_with(gw_dir, budget_ms=4100)
        del module.DEFAULT_GATEWAY_PROBE_BUDGET_MS
        sw.ensure_verified_gateway_status(Path("fake-home"), module, probe_now=False)
        module.ensure_running_and_ready.assert_called_with(gw_dir, budget_ms=5000)

    def test_triage_uses_shared_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = triage.load_env_file(triage.ensure_triage_env_template(tmp))
        self.assertEqual(config["TRIAGE_MODEL"], defaults.DEFAULT_TRIAGE_MODEL)
        self.assertEqual(int(config["ALERT_COOLDOWN_SEC"]), defaults.DEFAULT_ALERT_COOLDOWN_SEC)
        self.assertEqual(int(config["ALERT_MAX_RETRIES"]), defaults.DEFAULT_ALERT_MAX_RETRIES)
        self.assertEqual(int(config["TELEMETRY_RETENTION_DAYS"]), defaults.DEFAULT_TELEMETRY_RETENTION_DAYS)

        config = {"TRIAGE_API_BASE": "https://example.invalid/v1", "TRIAGE_API_KEY": "fixture", "TRIAGE_MODEL": ""}
        with patch.object(triage.urllib.request, "urlopen", side_effect=OSError) as request:
            triage.call_triage_api([], config)
        self.assertEqual(json.loads(request.call_args.args[0].data)["model"], defaults.DEFAULT_TRIAGE_MODEL)
        with patch.object(sys, "argv", ["triage_mailer.py", "--uninstall-timer"]), \
                patch.object(triage, "manage_launchd", return_value={}) as manage, patch("builtins.print"):
            triage.main()
        self.assertEqual(manage.call_args.args[:2], ("uninstall", defaults.TRIAGE_TIMER_LAUNCHD_LABEL))

    def test_hard_allowed_countries_immutable_subset(self) -> None:
        self.assertEqual(gw.normalize_allowed_countries("sg,au"), ("AU", "SG"))
        self.assertEqual(gw.normalize_allowed_countries(["SG"]), ("SG",))
        with self.assertRaises(gw.GatewayError):
            gw.normalize_allowed_countries("SG,US")
        with self.assertRaises(gw.GatewayError):
            gw.normalize_allowed_countries("*")
        with self.assertRaises(gw.GatewayError):
            gw.normalize_allowed_countries("")

    def test_loopback_normalization_and_self_loop_guard(self) -> None:
        for host in ("127.0.0.1", "127.0.1.25", "::1", "[::1]", "::ffff:127.0.0.1", "localhost", "LOCALHOST."):
            self.assertTrue(gw.is_loopback_host(host), f"Expected loopback for {host}")
        self.assertFalse(gw.is_loopback_host("chatgpt.com"))
        self.assertFalse(gw.is_loopback_host("198.18.0.29"))

        scutil_mock = """<dictionary> {
  HTTPSEnable : 1
  HTTPSPort : 27890
  HTTPSProxy : localhost
}"""
        cands = gw.discover_upstreams(
            excluded_loopback_ports={27890, 27891},
            home=Path("/nonexistent-home-for-unit-test"),
            scutil_raw=scutil_mock,
        )
        self.assertEqual(cands, [])

    def test_target_domain_validation_rejects_raw_ip_and_fake_ip(self) -> None:
        self.assertEqual(gw.validate_target_domain_port("chatgpt.com", 443), ("chatgpt.com", 443))
        self.assertEqual(gw.validate_target_domain_port("api.openai.com.", "443"), ("api.openai.com", 443))
        for bad_host in ("198.18.0.29", "198.19.255.1", "1.1.1.1", "[2606:4700::1]", "localhost", "my.local", "bad host"):
            with self.assertRaises(gw.ProtocolRejectError, msg=f"Should reject {bad_host}"):
                gw.validate_target_domain_port(bad_host, 443)
        for bad_port in (0, -1, 65536, True, "abc"):
            with self.assertRaises(gw.ProtocolRejectError):
                gw.validate_target_domain_port("chatgpt.com", bad_port)

    def test_epoch_commit_barrier_blocks_revoked_inflight_dial(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            engine = gw.GatewayEngine(gw_dir=Path(tmp), desktop_port=0, bridge_port=0)

            cand = gw.UpstreamCandidate("xingyun", "星云", gw.LOOPBACK_IPV4, 7897, "socks5h", "unit")
            engine.health_map["xingyun"] = gw.UpstreamHealth(
                candidate=cand,
                eligible=True,
                loc="SG",
                colo="SIN",
                latency_ms=42.0,
                wss_ok=True,
                reason="ok",
                verified_at=time.monotonic(),
            )
            dial = gw.InflightDial(dial_id=1, role="bridge", upstream_name="xingyun", snapshot_epoch=engine.epoch)
            up_writer = DummyWriter()
            client_writer = DummyWriter()
            dial.upstream_writer = up_writer  # type: ignore[assignment]
            engine.inflight_dials[1] = dial

            # Simulate concurrent probe flipping xingyun from SG -> US right before 200 commit!
            engine.health_map["xingyun"].eligible = False
            engine.health_map["xingyun"].loc = "US"
            engine.health_map["xingyun"].reason = "geo_blocked_loc_US"
            engine._bump_epoch_and_evict_locked()

            self.assertTrue(dial.cancelled)
            self.assertTrue(up_writer.closed)
            tid = engine.register_and_commit_tunnel_sync(
                dial_id=1,
                role="bridge",
                upstream_name="xingyun",
                client_writer=client_writer,  # type: ignore[arg-type]
                upstream_writer=up_writer,  # type: ignore[arg-type]
                reply_bytes=b"HTTP/1.1 200 Connection Established\r\n\r\n",
            )
            self.assertIsNone(tid)
            self.assertEqual(bytes(client_writer.buffer), b"")
            self.assertEqual(len(engine.active_tunnels), 0)

    def test_stale_active_long_connection_evicted_on_ttl_expiry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            engine = gw.GatewayEngine(gw_dir=Path(tmp), desktop_port=0, bridge_port=0)
            cand = gw.UpstreamCandidate("clash", "Clash", gw.LOOPBACK_IPV4, 7879, "socks5h", "unit")
            engine.health_map["clash"] = gw.UpstreamHealth(
                candidate=cand,
                eligible=True,
                loc="AU",
                colo="SYD",
                latency_ms=80.0,
                wss_ok=True,
                reason="ok",
                verified_at=time.monotonic(),
            )
            dial = gw.InflightDial(dial_id=2, role="desktop", upstream_name="clash", snapshot_epoch=engine.epoch)
            engine.inflight_dials[2] = dial
            c_writer = DummyWriter()
            u_writer = DummyWriter()
            tid = engine.register_and_commit_tunnel_sync(
                dial_id=2,
                role="desktop",
                upstream_name="clash",
                client_writer=c_writer,  # type: ignore[arg-type]
                upstream_writer=u_writer,  # type: ignore[arg-type]
                reply_bytes=b"OK",
            )
            self.assertIsNotNone(tid)
            self.assertEqual(bytes(c_writer.buffer), b"OK")

            # Age verified_at past HARD_TTL_SEC (simulating refresh timeout on a lone long-lived tunnel)
            engine.health_map["clash"].verified_at = time.monotonic() - (gw.HARD_TTL_SEC + 1.0)
            evicted = engine._bump_epoch_and_evict_locked()
            self.assertEqual(evicted, 1)
            self.assertTrue(c_writer.closed)
            self.assertTrue(u_writer.closed)
            self.assertEqual(len(engine.active_tunnels), 0)

    def test_switcher_strips_hostile_no_proxy_and_recovers_wal_with_cas(self) -> None:
        hostile_env = (
            b"OPENAI_CUSTOM=keep_me\n"
            b"NO_PROXY=*,chatgpt.com,.openai.com\n"
            b"no_proxy=*\n"
            b"HTTPS_PROXY=http://example.com\n"
        )
        vals = sw.gateway_proxy_values(gw.LOOPBACK_IPV4, gw.DEFAULT_DESKTOP_PORT)
        serialized = sw.serialize_env(hostile_env, vals)
        parsed = sw.env_entries(serialized)
        self.assertEqual(parsed["NO_PROXY"], [sw.LOCKED_LOOPBACK_BYPASS])
        self.assertEqual(parsed["no_proxy"], [sw.LOCKED_LOOPBACK_BYPASS])
        self.assertIn(b"OPENAI_CUSTOM=keep_me\n", serialized)

        # Test WAL recovery restores interrupted .env write iff SHA matches, without clobbering external edits
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp) / "home"
            (fake_home / ".codex").mkdir(mode=0o700, parents=True)
            env_file = fake_home / ".codex/.env"
            orig = b"CUSTOM_FLAG=1\n"
            sw.atomic_write(env_file, orig)
            bak = sw.backup_original(fake_home / ".codex/proxy-switcher-backups", orig)
            sw.atomic_write(env_file, serialized)

            sw.write_pending_tx(
                fake_home,
                {
                    "version": 1,
                    "requires_restart": True,
                    "gateway_instance_id": "dead-inst",
                    "prev_desktop_mode": "auto",
                    "target_revision_after_set": 2,
                    "original_existed": True,
                    "original_mode": 0o600,
                    "backup_path": bak,
                    "expected_updated_env_sha256": sw.bytes_sha256(serialized),
                },
            )

            class DummyGwMod:
                VALID_MODES = gw.VALID_MODES

                @staticmethod
                def resolve_gateway_dir() -> Path:
                    return fake_home / "gw"

                @staticmethod
                def control_rpc(*_a: object, **_kw: object) -> dict:
                    return {"ok": False, "error_code": "revision_conflict"}

            notes = sw.recover_pending_tx_if_any(fake_home, gw_mod=DummyGwMod)
            self.assertTrue(any(".env" in n for n in notes))
            self.assertEqual(env_file.read_bytes(), orig)
            self.assertFalse(sw.pending_tx_path(fake_home).exists())


if __name__ == "__main__":
    unittest.main()
