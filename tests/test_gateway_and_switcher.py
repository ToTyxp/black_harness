#!/usr/bin/env python3
"""Offline Seatbelt-compatible unit tests for codex_net_gateway, proxy_switcher, and codex-bridge.sh.

Runs 100% deterministically under `run-readonly-check.sh` (`deny network*` + default-deny $HOME).
"""

from __future__ import annotations

import asyncio
import ctypes
import errno
import hashlib
import inspect
import io
import json
import os
from pathlib import Path
import shutil
import stat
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
        self.transport = Mock()

    def write(self, data: bytes) -> None:
        self.buffer.extend(data)

    def close(self) -> None:
        self.closed = True


class SpliceWriter(DummyWriter):
    def __init__(self) -> None:
        super().__init__()
        self.eof = asyncio.Event()

    async def drain(self) -> None:
        pass

    def can_write_eof(self) -> bool:
        return True

    def write_eof(self) -> None:
        self.eof.set()


class TestDesktopSwitcherInstaller(unittest.TestCase):
    script = REPO_ROOT / "scripts" / "install-desktop-switcher.sh"

    def test_applescript_uses_stable_profile_id_for_both_commands(self) -> None:
        source = (REPO_ROOT / "plugin/switcher/main.applescript").read_text(encoding="utf-8")
        self.assertIn('inspect --ui --with-ids', source)
        self.assertIn("text item delimiters to tab", source)
        self.assertIn("set end of profileIds to item 1 of profileFields", source)
        self.assertIn("set end of profileLabels to item 2 of profileFields", source)
        self.assertIn("choose from list profileLabels", source)
        self.assertIn("if item profileIndex of profileLabels is pickedText then", source)
        self.assertIn("set profileName to item profileIndex of profileIds", source)
        self.assertIn("if profileName is missing value then error", source)
        for command in ("check", "dispatch"):
            self.assertIn(f'" {command} --profile " & quoted form of profileName', source)
        self.assertNotIn("starts with", source)
        self.assertNotIn('"gateway_auto"', source)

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

    def test_fresh_install_and_upgrade_build_clean_bundle_from_pinned_source(self) -> None:
        # Exercise the installer in Seatbelt with local substitutes for the macOS tools.
        tools = """
osacompile() {
    case "$2" in
        *.app)
            mkdir -p "$2/Contents/Resources/Scripts"
            cp "$3" "$2/Contents/Resources/Scripts/main.scpt"
            ;;
        *.scpt) cp "$3" "$2" ;;
        *) return 1 ;;
    esac
}
plutil() { printf '%s\\n' "$4" > "$5"; }
ditto() { cp -R "$1" "$2"; }
codesign() { :; }
osadecompile() { cat "$1"; }
"""

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            installer_path = self.script.relative_to(REPO_ROOT)
            apple_source = Path("plugin/switcher/main.applescript")
            python_source = Path("plugin/switcher/proxy_switcher.py")
            paths = (installer_path, apple_source, python_source)
            for path in paths:
                destination = repo / path
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(REPO_ROOT / path, destination)

            # The verification checkout may contain only the files from git archive.
            env = {
                "PATH": os.environ.get("PATH", os.defpath),
                "HOME": tmp,
                "TMPDIR": tmp,
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": "/dev/null",
            }
            git = [
                "git", "-C", repo,
                "-c", "user.name=Test",
                "-c", "user.email=test@example.com",
                "-c", "commit.gpgsign=false",
                "-c", "core.hooksPath=/dev/null",
            ]
            subprocess.run([*git, "init", "-q"], env=env, check=True, timeout=10)
            subprocess.run([*git, "add", "--", *paths], env=env, check=True, timeout=10)
            subprocess.run([*git, "commit", "-qm", "Pin switcher sources"], env=env, check=True, timeout=10)
            sha = subprocess.check_output([*git, "rev-parse", "HEAD"], env=env, text=True, timeout=10).strip()
            pinned_script = (repo / apple_source).read_bytes()
            pinned_python = (repo / python_source).read_bytes()
            pinned_python_sha = hashlib.sha256(pinned_python).hexdigest()

            installer = repo / installer_path
            script = installer.read_text(encoding="utf-8")
            for tool in ("osacompile", "plutil", "ditto", "codesign", "osadecompile", "python3"):
                script = script.replace(f"/usr/bin/{tool} ", f"{tool} ")
            installer.write_text(tools + script, encoding="utf-8")
            target_app = root / "Switcher.app"
            resources = target_app / "Contents" / "Resources"
            info = target_app / "Contents" / "Info.plist"
            stale_path = Path("Contents/Resources/stale-resource")
            backup_dir = root / "backups"

            for upgrading in (False, True):
                with self.subTest(upgrading=upgrading):
                    if upgrading:
                        (target_app / stale_path).write_text("old resource")
                        info.write_text("old bundle identifier")
                    result = subprocess.run(
                        ["sh", installer, "--target-app", target_app, "--backup-dir", backup_dir, sha],
                        env=env, capture_output=True, text=True, timeout=10,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn(f"VERIFIED_SOURCE_SHA={sha}", result.stdout)
                    self.assertIn(f"PROXY_SWITCHER_PY_SHA256={pinned_python_sha}", result.stdout)
                    self.assertFalse((target_app / stale_path).exists())
                    self.assertEqual(info.read_text().strip(), "local.yxp.codex-proxy-switcher")
                    self.assertEqual((resources / "Scripts/main.scpt").read_bytes(), pinned_script)
                    self.assertEqual((resources / "proxy_switcher.py").read_bytes(), pinned_python)
                    backups = list(backup_dir.iterdir())
                    self.assertEqual(len(backups), int(upgrading))
                    if upgrading:
                        self.assertEqual((backups[0] / stale_path).read_text(), "old resource")

    def _load_replacement(self):
        # Exercise the installer implementation without compiling or signing an app.
        script = self.script.read_text(encoding="utf-8")
        _, opening, body = script.partition("\n# PY_REPLACE_APP_BEGIN\n")
        source, closing, _ = body.partition("\n# PY_REPLACE_APP_END\n")
        self.assertTrue(opening and closing)
        self.assertNotIn("'", source)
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
        help_text = parser.format_help()
        for limit in (gw.ACTIVE_REFRESH_INTERVAL_SEC, gw.SOFT_TTL_SEC, gw.HARD_TTL_SEC):
            self.assertIn(f"{limit:g}s", help_text)
        self.assertIn("unauthenticated HTTPS reachability", help_text)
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

    def test_gateway_state_initializes_only_when_file_is_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            state_path = directory / "state.json"
            engine = gw.GatewayEngine(directory)
            self.addCleanup(engine._executor.shutdown)
            self.assertEqual(json.loads(state_path.read_bytes())["allow_countries"], sorted(gw.HARD_ALLOWED_COUNTRIES))

            state_path.write_bytes(b"{}\n")
            engine = gw.GatewayEngine(directory)
            self.addCleanup(engine._executor.shutdown)
            self.assertEqual((engine.desktop_mode, engine.mode_revision), ("auto", 1))
            self.assertEqual(engine.allow_countries, gw.HARD_ALLOWED_COUNTRIES)
            self.assertEqual(state_path.read_bytes(), b"{}\n")

    def test_gateway_preserves_invalid_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            state_path = directory / "state.json"
            for content in (b"{", b"[]", b'{"allow_countries":["US"]}', b'{"allow_countries":null}', b"\xff"):
                with self.subTest(content=content):
                    state_path.write_bytes(content)
                    before = state_path.stat()
                    with self.assertRaises(gw.GatewayError) as raised:
                        gw.GatewayEngine(directory)
                    self.assertEqual(raised.exception.code, "invalid_gateway_state")
                    self.assertEqual(state_path.read_bytes(), content)
                    self.assertEqual(state_path.stat().st_ino, before.st_ino)

    def test_gateway_directory_rejects_worktree_and_runs_before_mutating(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"HOME": tmp}):
            home = Path(tmp)
            worktree = home / "worktree"
            worktree.mkdir()
            (worktree / ".git").write_text("gitdir: fixture\n", encoding="utf-8")
            runs = home / ".gemini-codex-runs"
            runs.mkdir()
            for root in (worktree, runs):
                existing = root / "existing"
                existing.mkdir()
                existing.chmod(0o755)
                for base in (existing, root / "missing-parent" / "missing"):
                    with self.subTest(base=base):
                        with self.assertRaises(gw.GatewayError) as raised:
                            gw.resolve_gateway_dir(str(base))
                        self.assertEqual(raised.exception.code, "unsafe_config_dir")
                        self.assertFalse((base / "gateway").exists())
                self.assertEqual(stat.S_IMODE(existing.stat().st_mode), 0o755)
                self.assertFalse((root / "missing-parent").exists())

    def test_gateway_directory_validates_child_before_mutating_base(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "config"
            base.mkdir()
            base.chmod(0o755)
            gateway = base / "gateway"
            gateway.symlink_to(base / "missing")
            with self.assertRaises(gw.GatewayError) as raised:
                gw.resolve_gateway_dir(str(base))
            self.assertEqual(raised.exception.code, "unsafe_config_dir")
            self.assertTrue(gateway.is_symlink())
            self.assertFalse((base / "missing").exists())
            self.assertEqual(stat.S_IMODE(base.stat().st_mode), 0o755)

            gateway.unlink()
            gateway.mkdir()
            gateway.chmod(0o755)
            (gateway / ".git").mkdir()
            with self.assertRaises(gw.GatewayError) as raised:
                gw.resolve_gateway_dir(str(base))
            self.assertEqual(raised.exception.code, "unsafe_config_dir")
            for directory in (base, gateway):
                self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o755)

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

    def test_switcher_uses_loaded_desktop_gateway_budget(self) -> None:
        gw_dir = Path("fake-gateway")
        verified = {"instance_id": "fixture", "script_sha256": "fixture"}
        probed = {"ok": True, **verified}
        with patch.dict(sys.modules), patch.dict(os.environ, {"CODEX_NET_GATEWAY_PY": ""}):
            gw_mod = sw.load_gateway_module()
        self.assertIs(gw_mod.HARD_ALLOWED_COUNTRIES, defaults.ALLOWED_EXIT_COUNTRIES)
        self.assertEqual(gw_mod.DEFAULT_DESKTOP_GATEWAY_BUDGET_MS, defaults.DEFAULT_DESKTOP_GATEWAY_BUDGET_MS)

        with patch.object(gw_mod, "DEFAULT_DESKTOP_GATEWAY_BUDGET_MS", 5250), \
                patch.object(gw_mod, "resolve_gateway_dir", return_value=gw_dir), \
                patch.object(gw_mod, "ensure_running_and_ready", return_value=verified) as ensure, \
                patch.object(gw_mod, "control_rpc", return_value=probed) as rpc:
            self.assertEqual(sw.ensure_verified_gateway_status(gw_mod), (gw_dir, probed))
            ensure.assert_called_once_with(gw_dir, budget_ms=5250)
            rpc.assert_called_once_with(gw_dir, {"cmd": "probe", "budget_sec": 5.25}, timeout=6.25)

            ensure.reset_mock()
            rpc.reset_mock()
            self.assertEqual(sw.ensure_verified_gateway_status(gw_mod, budget_ms=4100), (gw_dir, probed))
            ensure.assert_called_once_with(gw_dir, budget_ms=4100)
            rpc.assert_called_once_with(gw_dir, {"cmd": "probe", "budget_sec": 4.1}, timeout=5.1)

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

    def test_gateway_status_eligibility_agrees_with_routing_after_geo_narrowing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            engine = gw.GatewayEngine(Path(tmp))
            self.addCleanup(engine._executor.shutdown)
            now = time.monotonic()
            for name, country in (("xingyun", "AU"), ("clash", "SG")):
                candidate = gw.UpstreamCandidate(name, name, gw.LOOPBACK_IPV4, 7000, "http", "unit")
                engine.health_map[name] = gw.UpstreamHealth(
                    candidate, eligible=True, loc=country, verified_at=now, checked_at=now,
                )
            self.assertTrue(engine.is_upstream_currently_valid("bridge", "xingyun", now))

            status = engine.set_policy(allow_countries=["SG"])
            self.assertEqual(status["selected_bridge"], "clash")
            self.assertEqual(status["selected_desktop"], "clash")
            for upstream in status["upstreams"]:
                name = upstream["name"]
                self.assertEqual(upstream["eligible"], name == "clash")
                self.assertEqual(upstream["eligible"], engine.is_upstream_currently_valid("bridge", name, now))

    def test_offline_check_is_soft_fresh_without_verification(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            engine = gw.GatewayEngine(Path(tmp))
            self.addCleanup(engine._executor.shutdown)
            candidate = gw.UpstreamCandidate("clash", "Clash", gw.LOOPBACK_IPV4, 7000, "http", "unit")
            with patch.object(gw.socket, "create_connection", side_effect=ConnectionRefusedError), \
                    patch.object(gw.time, "monotonic", side_effect=[100.0, 101.0]):
                health = gw.probe_single_upstream_sync(candidate, engine.allow_countries, 105.0)

            self.assertEqual(health.reason, "proxy_port_unreachable")
            self.assertEqual(health.checked_at, 101.0)
            self.assertEqual(health.verified_at, 0.0)
            engine.health_map[candidate.name] = health
            fresh_until = health.checked_at + gw.SOFT_TTL_SEC
            self.assertFalse(engine.needs_soft_refresh(fresh_until))
            self.assertTrue(engine.needs_soft_refresh(fresh_until + 0.01))
            self.assertFalse(health.to_public_dict(fresh_until)["eligible"])

    def test_unauthenticated_endpoint_response_still_verifies_reachability(self) -> None:
        candidate = gw.UpstreamCandidate("clash", "Clash", gw.LOOPBACK_IPV4, 7000, "http", "unit")

        def start_curl(argv, **_kwargs):
            if argv[-1] == gw.TRACE_URL:
                output = "loc=SG\ncolo=SIN\n__CURL_META__=200:0"
            else:
                self.assertEqual(argv[-1], gw.WS_PROBE_URL)
                output = "401:0"
            return Mock(returncode=0, communicate=Mock(return_value=(output, "")))

        started = time.monotonic()
        with patch.object(gw.socket, "create_connection"), patch.object(gw.subprocess, "Popen", side_effect=start_curl):
            health = gw.probe_single_upstream_sync(candidate, gw.HARD_ALLOWED_COUNTRIES, started + 10)

        self.assertGreaterEqual(health.checked_at, started)
        self.assertEqual(health.checked_at, health.verified_at)
        self.assertTrue(health.to_public_dict(time.monotonic())["eligible"])
        self.assertTrue(health.wss_ok)

    def test_transient_check_updates_soft_freshness_without_extending_verification(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            engine = gw.GatewayEngine(Path(tmp))
            self.addCleanup(engine._executor.shutdown)
            candidate = gw.UpstreamCandidate("clash", "Clash", gw.LOOPBACK_IPV4, 7000, "http", "unit")
            now = time.monotonic()
            verified_at = now - gw.SOFT_TTL_SEC - 1
            engine.health_map[candidate.name] = gw.UpstreamHealth(
                candidate, eligible=True, loc="SG", verified_at=verified_at, checked_at=verified_at,
            )
            timeout = gw.UpstreamHealth(candidate, reason="trace_curl_rc_28", checked_at=now)

            async def refresh():
                engine._probe_lock = asyncio.Lock()
                return await engine.refresh_probes()

            self.assertTrue(engine.needs_soft_refresh(now))
            with patch.object(gw, "discover_upstreams", return_value=[candidate]), \
                    patch.object(gw, "probe_single_upstream_sync", return_value=timeout):
                health = asyncio.run(refresh())[candidate.name]
            self.assertFalse(engine.needs_soft_refresh(now))
            self.assertEqual(health.checked_at, now)
            self.assertEqual(health.verified_at, verified_at)
            self.assertTrue(health.to_public_dict(now)["eligible"])
            expired = verified_at + gw.HARD_TTL_SEC + 0.01
            self.assertFalse(health.to_public_dict(expired)["eligible"])
            self.assertFalse(engine.is_upstream_currently_valid("bridge", candidate.name, expired))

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
            c_writer.transport.abort.assert_called_once_with()
            u_writer.transport.abort.assert_called_once_with()
            self.assertEqual(len(engine.active_tunnels), 0)

    def test_switcher_strips_hostile_no_proxy_and_recovers_legacy_env(self) -> None:
        hostile_env = (
            b"OPENAI_CUSTOM=keep_me\n"
            b"NO_PROXY=*,chatgpt.com,.openai.com\n"
            b"no_proxy=*\n"
            b"HTTPS_PROXY=http://example.com\n"
        )
        vals = gw.clean_gateway_proxy_env(gw.LOOPBACK_IPV4, gw.DEFAULT_DESKTOP_PORT)
        serialized = sw.serialize_env(hostile_env, vals)
        parsed = sw.env_entries(serialized)
        self.assertEqual(parsed["NO_PROXY"], ["localhost,127.0.0.1,::1"])
        self.assertEqual(parsed["no_proxy"], ["localhost,127.0.0.1,::1"])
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

                control_rpc = Mock(side_effect=AssertionError("legacy WAL has no gateway ownership"))

            notes = sw.recover_pending_tx_if_any(fake_home, gw_mod=DummyGwMod)
            self.assertTrue(any(".env" in n for n in notes))
            self.assertEqual(env_file.read_bytes(), orig)
            self.assertFalse(sw.pending_tx_path(fake_home).exists())
            DummyGwMod.control_rpc.assert_not_called()

    def test_mac_runtime_keeps_process_and_env_loader_verification(self) -> None:
        runtime = sw.MacRuntime.__new__(sw.MacRuntime)
        runtime.desktop_native = "desktop"
        runtime.standalone_native = "daemon"
        values = gw.clean_gateway_proxy_env(gw.LOOPBACK_IPV4, gw.DEFAULT_DESKTOP_PORT)
        before = {"desktop": None, "daemon": None}
        runtime.snapshot = Mock(return_value={
            "desktop": sw.Process(11, 1, "new-desktop", "desktop"),
            "daemon": sw.Process(12, 1, "new-daemon", "daemon"),
            "desktop_env": values,
            "daemon_env": values,
            "daemon_status": "running",
            "daemon_native": "daemon",
        })
        with patch.object(sw, "processes", return_value=[]):
            verified = runtime.verify_replacements(before, values)
        self.assertEqual(verified["process_replacements"], "verified")
        self.assertEqual(verified["desktop_pid"], 11)
        self.assertEqual(verified["daemon_pid"], 12)
        for kind in ("desktop", "daemon"):
            self.assertEqual(verified["startup_env_observations"][kind]["status"], "observed")

        with tempfile.TemporaryDirectory() as tmp, patch.object(sw, "run") as loader:
            env_path = Path(tmp) / ".env"
            env_path.write_bytes(sw.serialize_env(b"", values))
            loader.return_value = "PROXY_SWITCHER_PROBE=" + json.dumps(values)
            self.assertEqual(runtime.verify_env_loaders(values, env_path, verified["daemon_native"]), ["desktop", "daemon"])
            loader.return_value = "PROXY_SWITCHER_PROBE={}"
            with self.assertRaisesRegex(sw.SwitchError, "未正确加载全部八个"):
                runtime.verify_env_loaders(values, env_path, verified["daemon_native"])


class TestGatewaySplice(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.engine = gw.GatewayEngine(Path(directory.name))
        self.addCleanup(self.engine._executor.shutdown)

    async def asyncSetUp(self) -> None:
        self.client_reader = asyncio.StreamReader()
        self.upstream_reader = asyncio.StreamReader()
        self.client_writer = SpliceWriter()
        self.upstream_writer = SpliceWriter()

    async def splice(self) -> None:
        await self.engine._bidirectional_splice(
            self.client_reader, self.client_writer, self.upstream_reader, self.upstream_writer,
        )

    async def test_client_half_close_allows_delayed_upstream_response(self) -> None:
        self.client_reader.feed_data(b"request")
        self.client_reader.feed_eof()

        async def respond_after_request_eof():
            await self.upstream_writer.eof.wait()
            self.assertEqual(self.upstream_writer.buffer, b"request")
            self.assertFalse(self.upstream_writer.closed)
            self.upstream_reader.feed_data(b"delayed response")
            self.upstream_reader.feed_eof()

        await asyncio.wait_for(asyncio.gather(self.splice(), respond_after_request_eof()), timeout=2)
        self.assertEqual(self.client_writer.buffer, b"delayed response")
        self.assertTrue(self.client_writer.eof.is_set())
        for writer in (self.client_writer, self.upstream_writer):
            self.assertTrue(writer.closed)
            writer.transport.abort.assert_not_called()

    async def test_transport_error_aborts_both_sides(self) -> None:
        self.upstream_reader.set_exception(ConnectionResetError("reset"))
        with self.assertRaises(ConnectionResetError):
            await asyncio.wait_for(self.splice(), timeout=2)
        for writer in (self.client_writer, self.upstream_writer):
            self.assertTrue(writer.closed)
            writer.transport.abort.assert_called_once_with()

    async def test_splice_cancellation_aborts_both_sides(self) -> None:
        self.client_reader.feed_eof()
        splice = asyncio.create_task(self.splice())
        try:
            await asyncio.wait_for(self.upstream_writer.eof.wait(), timeout=2)
            splice.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await splice
        finally:
            splice.cancel()
            await asyncio.gather(splice, return_exceptions=True)
        for writer in (self.client_writer, self.upstream_writer):
            self.assertTrue(writer.closed)
            writer.transport.abort.assert_called_once_with()


class WorkerCrash(BaseException):
    """Interrupt apply without running its exception recovery."""


class TestSwitcherTransactions(unittest.TestCase):
    profile = "gateway_xingyun"

    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name)
        self.env = self.home / ".codex/.env"
        self.env.parent.mkdir()
        self.original = b"CUSTOM_FLAG=1\n"
        self.env.write_bytes(self.original)
        self.env.chmod(0o640)
        self.pending = sw.pending_tx_path(self.home)

        self.gateway_status = {
            "ok": True,
            "instance_id": "original-instance",
            "script_sha256": "gateway-release",
            "mode_revision": 7,
            "last_tx_id": None,
            "desktop_mode": "auto",
            "bind_host": gw.LOOPBACK_IPV4,
            "desktop_port": defaults.DEFAULT_DESKTOP_PORT,
            "bridge_port": defaults.DEFAULT_BRIDGE_PORT,
            "allow_countries": sorted(defaults.ALLOWED_EXIT_COUNTRIES),
        }
        self.online = {"xingyun", "clash"}
        self.latencies = {"xingyun": 30.0, "clash": 20.0}
        self.gateway = SimpleNamespace(
            GatewayError=gw.GatewayError,
            VALID_MODES=gw.VALID_MODES,
            DEFAULT_DESKTOP_GATEWAY_BUDGET_MS=gw.DEFAULT_DESKTOP_GATEWAY_BUDGET_MS,
            clean_gateway_proxy_env=Mock(wraps=gw.clean_gateway_proxy_env),
            resolve_gateway_dir=lambda: self.home / "gateway",
            ensure_running_and_ready=Mock(side_effect=self._gateway_status),
            verify_live_gateway=Mock(side_effect=self._gateway_status),
            control_rpc=Mock(side_effect=self._rpc),
        )

        self.desktop = sw.Process(11, 1, "desktop-before", "desktop")
        self.daemon = sw.Process(12, 1, "daemon-before", "daemon")
        self.runtime_state = {"desktop": self.desktop, "daemon": self.daemon}
        self.old_desktop_values = {"HTTP_PROXY": "http://127.0.0.1:8001"}
        self.old_daemon_values = {"HTTPS_PROXY": "http://127.0.0.1:8002"}
        self.runtime = Mock(spec=sw.MacRuntime)
        self.runtime.desktop_exe = self.desktop.executable
        self.runtime.cli = "codex"
        self.runtime.snapshot.side_effect = lambda: {
            **self.runtime_state,
            "desktop_env": self.old_desktop_values,
            "daemon_env": self.old_daemon_values,
            "startup_observation_status": {"desktop": "observed", "daemon": "observed"},
        }
        self.runtime.quit_desktop.side_effect = lambda _: self.runtime_state.update(desktop=None)
        self.runtime.restart_daemon.side_effect = lambda _: self.runtime_state.update(
            daemon=sw.Process(22, 1, "daemon-replaced", self.daemon.executable)
        )
        self.runtime.launch_desktop.side_effect = lambda _: self.runtime_state.update(
            desktop=sw.Process(21, 1, "desktop-replaced", self.desktop.executable)
        )
        self.runtime.verify_replacements.return_value = {"daemon_native": self.daemon.executable}
        self.runtime.verify_env_loaders.return_value = [self.daemon.executable]
        recover_runtime = sw.MacRuntime.recover
        self.runtime.recover.side_effect = lambda *args, **kwargs: recover_runtime(
            self.runtime, *args, **kwargs
        )
        for name, fake in (
            ("processes", lambda: [p for p in self.runtime_state.values() if p]),
            ("run", self._stop_daemon),
            ("MacRuntime", Mock(return_value=self.runtime)),
        ):
            replacement = patch.object(sw, name, fake)
            replacement.start()
            self.addCleanup(replacement.stop)

    def _stop_daemon(self, argv, **kwargs):
        self.assertEqual(argv, ["codex", "app-server", "daemon", "stop"])
        self.runtime_state["daemon"] = None

    def _gateway_status(self, *_args, **_kwargs):
        mode = self.gateway_status["desktop_mode"]
        bridge_candidates = sorted(self.online)
        desktop_candidates = bridge_candidates if mode == "auto" else [mode] if mode in self.online else []
        return {
            **self.gateway_status,
            "selected_bridge": bridge_candidates[0] if bridge_candidates else None,
            "selected_desktop": desktop_candidates[0] if desktop_candidates else None,
            "upstreams": [
                {"name": name, "label": label, "eligible": name in self.online,
                 "loc": "SG", "latency_ms": self.latencies[name]}
                for name, label in (("xingyun", "星云"), ("clash", "Clash"))
            ],
        }

    def _rpc(self, _directory, payload, *, timeout):
        if payload["cmd"] in ("status", "probe"):
            return self._gateway_status()
        self.assertEqual(payload["cmd"], "set_mode")
        if payload["expected_instance_id"] != self.gateway_status["instance_id"]:
            return {"ok": False, "error_code": "instance_mismatch"}
        if payload["expected_revision"] != self.gateway_status["mode_revision"]:
            return {"ok": False, "error_code": "revision_conflict"}
        self.assertTrue(payload["tx_id"])
        self.gateway_status.update(desktop_mode=payload["desktop_mode"], last_tx_id=payload["tx_id"])
        self.gateway_status["mode_revision"] += 1
        return self._gateway_status()

    def _check(self):
        return sw.check_profile(self.profile, home=self.home, runtime=self.runtime, gw_mod=self.gateway)

    def _apply(self, checked):
        return sw.apply_profile(
            self.profile, sw.encode_snapshot(checked), "ui-v1", home=self.home,
            runtime=self.runtime, gw_mod=self.gateway,
        )

    def _inspect(self):
        return sw.inspect_profiles(home=self.home, gw_mod=self.gateway)

    def _set_requests(self):
        return [
            call.args[1] for call in self.gateway.control_rpc.call_args_list
            if call.args[1]["cmd"] == "set_mode"
        ]

    def _mark_bound(self):
        vals = gw.clean_gateway_proxy_env(gw.LOOPBACK_IPV4, defaults.DEFAULT_DESKTOP_PORT)
        self.old_daemon_values = self.old_desktop_values = vals
        self.env.write_bytes(sw.serialize_env(self.original, vals))

    def test_auto_preview_and_check_follow_bridge_selection(self):
        self.gateway_status["desktop_mode"] = "xingyun"
        info = self._inspect()
        self.assertEqual(info["gateway"]["selected_bridge"], "clash")
        self.assertEqual(info["upstreams"][0]["name"], "xingyun")
        items = sw.ui_profile_items(home=self.home, gw_mod=self.gateway)
        self.assertEqual([profile_id for profile_id, _ in items], list(sw.UI_PROFILES))
        labels = dict(items)
        self.assertIn("→ Clash SG 20ms", labels["gateway_auto"])
        self.assertIn("【当前】· 出口 SG · 30ms", labels["gateway_xingyun"])
        self.assertIn("· 出口 SG · 20ms", labels["gateway_clash"])
        auto = sw.check_profile("gateway_auto", home=self.home, runtime=self.runtime, gw_mod=self.gateway)
        self.assertEqual(auto["chosen_upstream"]["name"], "clash")
        self.assertEqual(self._check()["chosen_upstream"]["name"], "xingyun")

    def test_auto_does_not_fall_back_when_bridge_selection_is_unusable(self):
        self.online = {"xingyun"}
        for selected in (None, "unknown", "clash"):
            with self.subTest(selected=selected):
                self.gateway.control_rpc.side_effect = lambda *args, **kwargs: {
                    **self._rpc(*args, **kwargs), "selected_bridge": selected,
                }
                labels = dict(sw.ui_profile_items(home=self.home, gw_mod=self.gateway))
                self.assertIn("当前无自动选中的可用通道", labels["gateway_auto"])
                with self.assertRaisesRegex(sw.SwitchError, "未认证端点可达检测"):
                    sw.check_profile("gateway_auto", home=self.home, runtime=self.runtime, gw_mod=self.gateway)

    def test_ui_check_describes_reachability_and_restart_free_switch(self):
        self._mark_bound()
        checked = self._check()
        with patch.object(sw, "check_profile", return_value=checked), patch("sys.stdout", new_callable=io.StringIO) as output:
            self.assertEqual(sw.main(["check", "--profile", self.profile, "--ui"]), 0)
        _, button, details = output.getvalue().split("\n", 2)
        self.assertEqual(button, "免重启热切")
        self.assertIn("未认证端点可达检测", details)
        self.assertIn("确认后将免重启热切网关策略", details)
        self.assertNotIn("0.1 秒", details)
        self.assertNotIn("WebSocket 握手", details)

        self.online.remove("xingyun")
        with self.assertRaisesRegex(sw.SwitchError, "无法锁定.*未认证端点可达检测"):
            self._check()

    def test_inspect_cli_adds_tab_separated_ids_only_when_requested(self):
        items = sw.ui_profile_items(home=self.home, gw_mod=self.gateway)
        labels = [label for _, label in items]
        self.assertEqual(sw.ui_list_lines(home=self.home, gw_mod=self.gateway), labels)
        expected_rows = [f"{profile_id}\t{label}" for profile_id, label in items]
        with patch.object(sw, "inspect_profiles", return_value=self._inspect()):
            for extra_args, expected in (([], labels), (["--with-ids"], expected_rows)):
                with self.subTest(extra_args=extra_args), patch("sys.stdout", new_callable=io.StringIO) as output:
                    self.assertEqual(sw.main(["inspect", "--ui", *extra_args]), 0)
                    self.assertEqual(output.getvalue().splitlines(), expected)

    def test_eligible_upstreams_show_connected_without_numeric_latency(self):
        for latency in (None, True):
            with self.subTest(latency=latency):
                self.latencies.update(xingyun=latency, clash=latency)
                items = sw.ui_profile_items(home=self.home, gw_mod=self.gateway)
                labels = dict(items)
                self.assertIn("可用 → Clash SG 已连通", labels["gateway_auto"])
                self.assertIn("出口 SG · 已连通", labels["gateway_xingyun"])
                self.assertIn("出口 SG · 已连通", labels["gateway_clash"])

                details = sw.profile_text(self._check())
                self.assertRegex(details, r"(?m)^当前命中：星云 .+ · 已连通$")
                self.assertRegex(details, r"(?m)^  ✓ 星云 .+ · 已连通$")

                with (
                    patch.object(sw, "inspect_profiles", return_value=self._inspect()),
                    patch("sys.stdout", new_callable=io.StringIO) as output,
                ):
                    self.assertEqual(sw.main(["inspect", "--ui", "--with-ids"]), 0)
                self.assertEqual(output.getvalue().splitlines(), [f"{p}\t{label}" for p, label in items])

    def test_check_and_apply_share_gateway_proxy_values(self):
        port = self.gateway_status["desktop_port"]
        builder = self.gateway.clean_gateway_proxy_env
        for host, authority in (
            (gw.LOOPBACK_IPV4, gw.LOOPBACK_IPV4),
            (gw.LOOPBACK_IPV6, "[::1]"),
            ("[::1]", "[::1]"),
        ):
            with self.subTest(host=host):
                self.gateway_status["bind_host"] = host
                self.env.write_bytes(self.original)
                expected = gw.clean_gateway_proxy_env(authority, port)
                self.assertCountEqual(expected, sw.KEYS)
                self.assertEqual(expected["HTTP_PROXY"], f"http://{authority}:{port}")
                self.assertEqual(expected["ALL_PROXY"], f"socks5h://{authority}:{port}")

                builder.reset_mock()
                checked = self._check()
                builder.assert_called_once_with(host, port)
                self.assertEqual(checked["expected_values"], expected)

                builder.reset_mock()
                result = self._apply(checked)
                builder.assert_called_once_with(host, port)
                self.assertTrue(result["ok"], result)
                self.assertEqual(result["values"], expected)
                self.assertEqual(
                    sw.env_entries(self.env.read_bytes()), {key: [value] for key, value in expected.items()}
                )

    def test_first_bind_and_subsequent_hot_switch(self):
        checked = self._check()
        self.assertTrue(checked["requires_restart"])
        result = self._apply(checked)
        self.assertTrue(result["ok"])
        self.assertFalse(result["hot_switched"])
        self.assertFalse(self.pending.exists())
        self.assertEqual(Path(result["backup"]).read_bytes(), self.original)
        self.assertEqual(self.env.read_bytes(), sw.serialize_env(self.original, result["values"]))
        self.runtime.quit_desktop.assert_called_once()
        self.runtime.verify_env_loaders.assert_called_once()

        self._mark_bound()
        original_stat = self.env.stat()
        self.runtime.reset_mock()
        checked = self._check()
        self.assertFalse(checked["requires_restart"])
        result = self._apply(checked)
        self.assertTrue(result["hot_switched"])
        self.assertFalse(self.pending.exists())
        self.assertEqual(self.env.stat().st_ino, original_stat.st_ino)
        self.runtime.quit_desktop.assert_not_called()
        self.runtime.restart_daemon.assert_not_called()
        self.runtime.launch_desktop.assert_not_called()
        first, second = self._set_requests()
        self.assertNotEqual(first["tx_id"], second["tx_id"])

    def test_stale_snapshot_never_creates_wal_or_sends_set_mode(self):
        checked = self._check()
        self.gateway_status["mode_revision"] += 1
        with self.assertRaisesRegex(sw.SwitchError, "重新检查"):
            self._apply(checked)
        self.assertFalse(self.pending.exists())
        self.assertEqual(self._set_requests(), [])
        self.runtime.quit_desktop.assert_not_called()

    def test_apply_requires_gateway_ownership_protocol_before_mutating(self):
        checked = self._check()
        del self.gateway_status["last_tx_id"]
        with self.assertRaisesRegex(sw.SwitchError, "所有权"):
            self._apply(checked)
        self.assertEqual(self._set_requests(), [])
        self.assertFalse(self.pending.exists())

    def test_recovery_entry_points_cannot_touch_an_active_wal(self):
        checked = self._check()

        def attempt_concurrent_recovery(directory, payload, *, timeout):
            if payload["cmd"] == "set_mode":
                data = self.pending.read_bytes()
                self.assertEqual(json.loads(data)["tx_id"], payload["tx_id"])
                with self.assertRaisesRegex(sw.SwitchError, "另一个代理切换正在进行"):
                    self._inspect()
                with self.assertRaisesRegex(sw.SwitchError, "另一个代理切换正在进行"):
                    self._check()
                self.assertEqual(self.pending.read_bytes(), data)
            return self._rpc(directory, payload, timeout=timeout)

        self.gateway.control_rpc.side_effect = attempt_concurrent_recovery
        self.assertTrue(self._apply(checked)["ok"])
        self.assertEqual(len(self._set_requests()), 1)

    def test_verify_and_probe_identity_must_match_in_check_and_inspect(self):
        for key in ("instance_id", "script_sha256"):
            for operation in (self._check, self._inspect):
                with self.subTest(field=key, operation=operation.__name__):
                    self.gateway.control_rpc.side_effect = lambda *a, **k: {
                        **self._rpc(*a, **k), key: "unexpected"
                    }
                    with self.assertRaises(sw.IdentityError):
                        operation()
        self.runtime.snapshot.assert_not_called()
        self.assertEqual(self._set_requests(), [])

    def test_unavailable_target_after_cas_does_not_quit_desktop(self):
        checked = self._check()
        self.online.remove("xingyun")
        result = self._apply(checked)
        self.assertFalse(result["ok"])
        self.assertEqual(self.gateway_status["desktop_mode"], "auto")
        self.assertEqual(self.env.read_bytes(), self.original)
        self.assertFalse(self.pending.exists())
        self.runtime.quit_desktop.assert_not_called()
        self.runtime.recover.assert_not_called()

    def test_first_bind_leaves_desktop_running_if_env_changes_during_probe(self):
        checked = self._check()
        external = b"EXTERNALLY_MODIFIED=1\n"

        def concurrent_env_edit(directory, payload, *, timeout):
            result = self._rpc(directory, payload, timeout=timeout)
            if payload["cmd"] == "probe":
                self.env.write_bytes(external)
            return result

        self.gateway.control_rpc.side_effect = concurrent_env_edit
        result = self._apply(checked)
        self.assertEqual(result["configuration_status"], "external_change")
        self.assertEqual(self.env.read_bytes(), external)
        self.assertEqual(self.gateway_status["desktop_mode"], "auto")
        self.runtime.quit_desktop.assert_not_called()
        self.assertFalse(self.pending.exists())

    def test_lost_first_bind_reply_is_recovered_by_owned_id_after_restart(self):
        checked = self._check()

        def lose_reply(directory, payload, *, timeout):
            self._rpc(directory, payload, timeout=timeout)
            raise gw.GatewayError("control_eof", "reply lost")

        self.gateway.control_rpc.side_effect = lose_reply
        self.assertFalse(self._apply(checked)["ok"])
        self.runtime.quit_desktop.assert_not_called()
        saved = json.loads(self.pending.read_bytes())
        self.assertEqual(saved["version"], 2)
        self.assertEqual(saved["tx_id"], self.gateway_status["last_tx_id"])
        self.gateway_status.update(instance_id="restarted-instance", mode_revision=19)
        self.gateway.control_rpc.side_effect = self._rpc
        recovered = self._inspect()
        self.assertEqual(recovered["gateway"]["desktop_mode"], "auto")
        self.assertFalse(self.pending.exists())
        _, rollback = self._set_requests()
        self.assertEqual((rollback["expected_instance_id"], rollback["expected_revision"]),
                         ("restarted-instance", 19))
        self.assertNotEqual(rollback["tx_id"], saved["tx_id"])

    def test_recovery_can_start_gateway_when_control_socket_is_missing(self):
        checked = self._check()

        def lose_reply_and_stop(directory, payload, *, timeout):
            self._rpc(directory, payload, timeout=timeout)
            raise gw.GatewayError("control_eof", "reply lost")

        self.gateway.control_rpc.side_effect = lose_reply_and_stop
        self.assertFalse(self._apply(checked)["ok"])
        self.gateway_status["instance_id"] = "restarted-instance"

        def missing_socket(directory, payload, *, timeout):
            if payload["cmd"] == "status":
                raise gw.GatewayError("not_running", "socket missing")
            return self._rpc(directory, payload, timeout=timeout)

        self.gateway.ensure_running_and_ready.reset_mock()
        self.gateway.control_rpc.side_effect = missing_socket
        self._inspect()
        self.assertTrue(any(not call.kwargs for call in self.gateway.ensure_running_and_ready.call_args_list))
        self.assertEqual(self.gateway_status["desktop_mode"], "auto")
        self.assertFalse(self.pending.exists())

    def test_lost_hot_reply_cannot_roll_back_a_different_owner_at_next_revision(self):
        self._mark_bound()
        checked = self._check()
        self.gateway.control_rpc.side_effect = gw.GatewayError("control_io_error", "no reply")
        with self.assertRaisesRegex(sw.SwitchError, "预写日志"):
            self._apply(checked)
        self.assertTrue(self.pending.exists())
        self.gateway_status.update(desktop_mode="clash", mode_revision=8, last_tx_id="another-owner")
        self.gateway.control_rpc.side_effect = self._rpc
        self._check()
        self.assertEqual(self.gateway_status["desktop_mode"], "clash")
        self.assertEqual(len(self._set_requests()), 1)
        self.assertFalse(self.pending.exists())

    def test_uncertain_rollback_preserves_wal_until_status_confirms_outcome(self):
        self._mark_bound()
        checked = self._check()
        self.online.remove("xingyun")

        def lose_rollback_reply(directory, payload, *, timeout):
            result = self._rpc(directory, payload, timeout=timeout)
            if payload["cmd"] == "set_mode" and payload["desktop_mode"] == "auto":
                raise gw.GatewayError("control_eof", "rollback reply lost")
            return result

        self.gateway.control_rpc.side_effect = lose_rollback_reply
        with self.assertRaisesRegex(sw.SwitchError, "恢复待确认"):
            self._apply(checked)
        self.assertTrue(self.pending.exists())
        self.gateway.control_rpc.side_effect = gw.GatewayError("control_io_error", "status inaccessible")
        with self.assertRaisesRegex(sw.SwitchError, "待恢复"):
            self._check()
        self.assertTrue(self.pending.exists())
        self.gateway.control_rpc.side_effect = self._rpc
        self._inspect()
        self.assertFalse(self.pending.exists())
        self.assertEqual(self.gateway_status["desktop_mode"], "auto")
        self.assertEqual(len(self._set_requests()), 2)

    def test_transient_rejected_rollback_is_retried_while_still_owned(self):
        checked = self._check()
        self.online.remove("xingyun")

        def reject_rollback(directory, payload, *, timeout):
            if payload["cmd"] == "set_mode" and payload["desktop_mode"] == "auto":
                return {"ok": False, "error_code": "internal_error"}
            return self._rpc(directory, payload, timeout=timeout)

        self.gateway.control_rpc.side_effect = reject_rollback
        result = self._apply(checked)
        self.assertFalse(result["ok"])
        self.assertTrue(result["recovery_problems"])
        self.assertTrue(self.pending.exists())
        self.assertEqual(self.gateway_status["desktop_mode"], "xingyun")
        self.gateway.control_rpc.side_effect = self._rpc
        self._inspect()
        self.assertEqual(self.gateway_status["desktop_mode"], "auto")
        self.assertFalse(self.pending.exists())

    def test_rollback_cas_cannot_overwrite_a_concurrent_gateway_write(self):
        checked = self._check()
        self.online.remove("xingyun")

        def supersede_before_rollback(directory, payload, *, timeout):
            if payload["cmd"] == "set_mode" and payload["desktop_mode"] == "auto":
                self.gateway_status.update(desktop_mode="clash", mode_revision=9, last_tx_id="another-owner")
            return self._rpc(directory, payload, timeout=timeout)

        self.gateway.control_rpc.side_effect = supersede_before_rollback
        self.assertFalse(self._apply(checked)["ok"])
        self.assertTrue(self.pending.exists())
        self.gateway.control_rpc.side_effect = self._rpc
        self._inspect()
        self.assertEqual(self.gateway_status["desktop_mode"], "clash")
        self.assertEqual(len(self._set_requests()), 2)
        self.assertFalse(self.pending.exists())

    def test_recovery_reopens_desktop_after_crash_during_quit(self):
        checked = self._check()

        def quit_then_crash(_):
            self.runtime_state["desktop"] = None
            raise WorkerCrash()

        self.runtime.quit_desktop.side_effect = quit_then_crash
        with self.assertRaises(WorkerCrash):
            self._apply(checked)
        self.assertEqual(self.env.read_bytes(), self.original)
        self.assertTrue(self.pending.exists())
        self.runtime.quit_desktop.side_effect = lambda _: self.runtime_state.update(desktop=None)
        self._inspect()
        self.runtime.launch_desktop.assert_called_once_with(self.old_desktop_values)
        self.runtime.restart_daemon.assert_not_called()
        self.assertFalse(self.pending.exists())

    def test_recovery_restores_env_and_stops_processes_that_were_initially_stopped(self):
        self.runtime_state.update(desktop=None, daemon=None)
        checked = self._check()
        self.runtime.verify_env_loaders.side_effect = WorkerCrash()
        with self.assertRaises(WorkerCrash):
            self._apply(checked)
        self.assertNotEqual(self.env.read_bytes(), self.original)
        self.assertTrue(all(self.runtime_state.values()))
        self._inspect()
        self.assertEqual(self.env.read_bytes(), self.original)
        self.assertEqual(stat.S_IMODE(self.env.stat().st_mode), 0o640)
        self.assertEqual(self.runtime_state, {"desktop": None, "daemon": None})
        self.assertFalse(self.pending.exists())

    def test_recovery_preserves_external_env_edit_and_restarts_original_runtime(self):
        checked = self._check()
        self.runtime.verify_env_loaders.side_effect = WorkerCrash()
        with self.assertRaises(WorkerCrash):
            self._apply(checked)
        external = b"EXTERNALLY_MODIFIED=1\n"
        self.env.write_bytes(external)
        self._inspect()
        self.assertEqual(self.env.read_bytes(), external)
        self.runtime.restart_daemon.assert_called_with(self.old_daemon_values)
        self.runtime.launch_desktop.assert_called_with(self.old_desktop_values)
        self.assertFalse(self.pending.exists())

    def test_real_gateway_engine_and_switcher_share_tx_ownership_contract(self):
        gw_dir = self.home / "real-gw"
        gw_dir.mkdir()
        engine = gw.GatewayEngine(gw_dir=gw_dir, desktop_port=17890, bridge_port=17891)
        self.addCleanup(engine._executor.shutdown)
        now = time.monotonic()
        for name, label, port in (("xingyun", "星云", 7897), ("clash", "Clash", 7879)):
            cand = gw.UpstreamCandidate(name, label, gw.LOOPBACK_IPV4, port, "socks5h", "unit")
            engine.health_map[name] = gw.UpstreamHealth(
                candidate=cand, eligible=True, loc="SG", colo="SIN", latency_ms=20.0, wss_ok=True,
                reason="ok", verified_at=now,
            )

        def real_rpc(_dir, payload, *, timeout=2.0):
            cmd = payload["cmd"]
            if cmd in ("status", "probe"):
                return engine.status_dict()
            if cmd == "set_mode":
                try:
                    kwargs = {
                        "desktop_mode": payload.get("desktop_mode"),
                        "expected_instance_id": payload.get("expected_instance_id"),
                        "expected_revision": payload.get("expected_revision"),
                        "tx_id": payload.get("tx_id"),
                    }
                    if "expected_tx_id" in payload:
                        kwargs["expected_tx_id"] = payload["expected_tx_id"]
                    return engine.set_policy(**kwargs)
                except gw.GatewayError as exc:
                    return {"ok": False, "error_code": exc.code, "error": exc.message}
            raise AssertionError(cmd)

        live_mod = SimpleNamespace(
            VALID_MODES=gw.VALID_MODES,
            GatewayError=gw.GatewayError,
            DEFAULT_DESKTOP_GATEWAY_BUDGET_MS=gw.DEFAULT_DESKTOP_GATEWAY_BUDGET_MS,
            clean_gateway_proxy_env=gw.clean_gateway_proxy_env,
            resolve_gateway_dir=lambda: gw_dir,
            ensure_running_and_ready=lambda *_a, **_kw: engine.status_dict(),
            verify_live_gateway=lambda *_a, **_kw: engine.status_dict(),
            control_rpc=real_rpc,
        )
        checked = sw.check_profile("gateway_xingyun", home=self.home, runtime=self.runtime, gw_mod=live_mod)
        result = sw.apply_profile(
            "gateway_xingyun", sw.encode_snapshot(checked), "ui-v1",
            home=self.home, runtime=self.runtime, gw_mod=live_mod,
        )
        self.assertTrue(result["ok"], result)
        self.assertEqual(engine.desktop_mode, "xingyun")
        self.assertIsNotNone(engine.tx_id)
        self.assertEqual(engine.status_dict()["last_tx_id"], engine.tx_id)

        # Simulate crash right after forward set_mode; recovery must roll back using expected_tx_id.
        hot_checked = sw.check_profile("gateway_clash", home=self.home, runtime=self.runtime, gw_mod=live_mod)
        self.runtime.quit_desktop.side_effect = None
        engine.health_map["clash"].eligible = False
        failed = sw.apply_profile(
            "gateway_clash", sw.encode_snapshot(hot_checked), "ui-v1",
            home=self.home, runtime=self.runtime, gw_mod=live_mod,
        )
        self.assertFalse(failed["ok"])
        self.assertEqual(engine.desktop_mode, "xingyun")
        self.assertFalse(self.pending.exists())


if __name__ == "__main__":
    unittest.main()
