#!/usr/bin/env python3
"""Offline Seatbelt-compatible unit tests for codex_net_gateway, proxy_switcher, and codex-bridge.sh.

Runs 100% deterministically under `run-readonly-check.sh` (`deny network*` + default-deny $HOME).
"""

from __future__ import annotations

from pathlib import Path
import re
import sys
import tempfile
import time
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "plugin" / "scripts"))
sys.path.insert(0, str(REPO_ROOT / "plugin" / "switcher"))

import codex_net_gateway as gw  # noqa: E402
import proxy_switcher as sw  # noqa: E402


class DummyWriter:
    def __init__(self) -> None:
        self.buffer = bytearray()
        self.closed = False

    def write(self, data: bytes) -> None:
        self.buffer.extend(data)

    def close(self) -> None:
        self.closed = True


class TestGatewayAndSwitcherOffline(unittest.TestCase):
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
            cfg_dir = Path(tmp) / "cfg"
            gw_dir = gw.resolve_gateway_dir(str(cfg_dir))
            engine = gw.GatewayEngine(gw_dir=gw_dir, desktop_port=0, bridge_port=0)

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
            gw_dir = gw.resolve_gateway_dir(str(Path(tmp) / "cfg"))
            engine = gw.GatewayEngine(gw_dir=gw_dir, desktop_port=0, bridge_port=0)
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

    def test_codex_bridge_places_no_daemon_before_exec_and_resume(self) -> None:
        runtime = REPO_ROOT / "plugin/runtime"
        bridge_sources = [runtime / "codex-bridge.sh", *sorted((runtime / "prompts").glob("bridge-*.sh"))]
        bridge_txt = "\n".join(path.read_text(encoding="utf-8") for path in bridge_sources)
        exec_sets = re.findall(r"set -- [^\n]+exec[^\n]*", bridge_txt)
        self.assertGreaterEqual(len(exec_sets), 5)
        for line in exec_sets:
            self.assertIn("--no-daemon -a never exec", line, f"Missing top-level --no-daemon before exec in: {line}")


if __name__ == "__main__":
    unittest.main()
