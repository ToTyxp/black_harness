"""Host overrides, one-shot profile consumption and Git isolation."""

import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from contracts.primitives import runtime_env as runtime
from vocab import BbxError, TEMP_FAILURE_EXIT_CODE


class RuntimeEnvTests(unittest.TestCase):
    def test_toolchain_overrides_use_host_path_and_private_cache_root(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        env = {"HOME": "/host", "PATH": "/bin:/host/go/bin", "GOCACHE": "outside", "UNRELATED": "x"}
        overrides = runtime.toolchain_env(root / "turn", env)
        paths = overrides.pop("PATH").split(os.pathsep)
        self.assertEqual(paths[:2], ["/bin", "/host/go/bin"])
        self.assertEqual(paths.count("/host/go/bin"), 1)
        for entry in ("/opt/homebrew/bin", "/usr/local/bin", "/host/.local/bin", "/host/.cargo/bin",
                      "/host/.bun/bin", "/host/.moon/bin", "/host/Library/pnpm", "/host/.local/share/mise/shims"):
            self.assertIn(entry, paths)
        self.assertNotIn("UNRELATED", overrides)
        self.assertTrue({"GOCACHE", "GOMODCACHE", "XDG_CACHE_HOME", "UV_CACHE_DIR", "PIP_CACHE_DIR",
                         "npm_config_cache", "CARGO_TARGET_DIR"} <= overrides.keys())
        for value in overrides.values():
            self.assertEqual(Path(value).parent, root / "turn")
            self.assertNotIn("$TMPDIR", value)
        self.assertNotEqual(overrides["GOCACHE"], overrides["GOMODCACHE"])
        self.assertNotEqual(overrides["CARGO_TARGET_DIR"], runtime.toolchain_env(root, env)["CARGO_TARGET_DIR"])
        self.assertFalse((root / "turn").exists())

    def test_canonical_path_preserves_missing_tail_and_resolves_aliases(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        (root / "Code").mkdir()
        (root / "alias").symlink_to(root / "Code")
        with patch.dict(os.environ, {"HOME": str(root)}):
            expected = root / "Code/New/File"
            self.assertEqual(runtime.resolve_canonical_path("~/alias/New/File"), expected)
            if (root / "code").is_dir() and runtime.sys.platform == "darwin":
                self.assertEqual(runtime.resolve_canonical_path(root / "code/New/File"), expected)
            self.assertFalse(expected.parent.exists())

    def test_canonical_path_closes_descriptor_on_unsupported_filesystem(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        with patch.object(runtime.sys, "platform", "darwin"), \
                patch.object(runtime.fcntl, "F_GETPATH", 50, create=True), \
                patch.object(runtime.fcntl, "fcntl", side_effect=OSError), \
                patch.object(os, "open", return_value=123) as opened, patch.object(os, "close") as closed:
            self.assertEqual(runtime.resolve_canonical_path(root / "New/File"), root / "New/File")
            opened.assert_called_once_with(root, os.O_RDONLY | os.O_DIRECTORY)
            closed.assert_called_once_with(123)

    def test_home_keeps_symlink_until_a_managed_root_is_resolved(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            home = root / "home"
            home.mkdir()
            alias = root / "alias"
            alias.symlink_to(home, target_is_directory=True)
            env = {"HOME": str(alias)}
            self.assertEqual(runtime.resolve_host_home(env), alias)
            self.assertEqual(runtime.expand_host_path("~/plan", env), alias / "plan")
            self.assertEqual(runtime.resolve_config_dir(env), home / ".config/bbx-runtime")
            self.assertEqual(runtime.resolve_cache_dir("bbx-turn-tmp", env), home / ".cache/bbx-turn-tmp")

    def test_defaults_and_explicit_environment(self):
        with patch.dict(os.environ, {"BBX_CONFIG_DIR": "elsewhere", "CODEX_HOME": "other"}):
            self.assertEqual(runtime.resolve_config_dir({}), (Path.home() / ".config/bbx-runtime").resolve())
            self.assertEqual(runtime.resolve_log_dir({}), (Path.home() / ".gemini-codex-runs/logs").resolve())
            self.assertIsNone(runtime.resolve_runtime_bin_override({}))
            self.assertEqual(runtime.resolve_codex_bin({}), "codex")
            self.assertEqual(runtime.resolve_codex_home(env={}), (Path.home() / ".codex").resolve())
        env = {"BBX_CONFIG_DIR": " cfg ", "BBX_LOG_DIR": "logs", "BBX_RUNTIME_BIN": "bbx",
               "CODEX_HOME": "~/chosen", "CODEX_BIN": "~/bin/codex"}
        home = Path.cwd()
        self.assertEqual(runtime.resolve_config_dir(env), home / "cfg")
        self.assertEqual(runtime.resolve_log_dir(env), home / "logs")
        self.assertEqual(runtime.resolve_runtime_bin_override(env), "bbx")
        self.assertEqual(runtime.resolve_codex_home(home=home, env=env), home / "chosen")
        self.assertEqual(runtime.resolve_codex_home("~/explicit", home=home, env=env), home / "explicit")
        self.assertEqual(runtime.resolve_codex_bin(env), str(Path.home() / "bin/codex"))

    def test_managed_paths_respect_home_and_do_not_create_directories(self):
        with TemporaryDirectory() as tmp:
            home = Path(tmp).resolve() / "home"
            env = {"HOME": str(home)}
            self.assertEqual(runtime.resolve_host_home(env), home)
            self.assertEqual(runtime.resolve_config_dir(env), home / ".config/bbx-runtime")
            self.assertEqual(runtime.resolve_log_dir(env), home / ".gemini-codex-runs/logs")
            self.assertEqual(runtime.resolve_codex_home(env=env), home / ".codex")
            self.assertEqual(runtime.resolve_codex_bin({**env, "CODEX_BIN": "~/bin/codex"}), str(home / "bin/codex"))
            for name in ("bbx-turn-tmp", "bbx-verify", "bbx-reviews", "bbx-cow", "bbx-guard"):
                self.assertEqual(runtime.resolve_cache_dir(name, env), home / ".cache" / name)
            self.assertEqual(runtime.resolve_releases_dir(env), home / ".gemini-codex-runs/releases")
            self.assertEqual(runtime.resolve_plugins_dir(env), home / ".gemini/config/plugins")
            self.assertIsNone(runtime.resolve_smoke_tmpdir(env))
            self.assertFalse(home.exists())

    def test_managed_path_overrides_and_cache_precedence(self):
        home = Path.cwd()
        env = {"HOME": str(home), "BBX_CACHE_DIR": "~/cache", "XDG_CACHE_HOME": "~/xdg",
               "BBX_RELEASES_DIR": " releases ", "BBX_PLUGINS_DIR": "~/plugins", "BBX_SMOKE_TMPDIR": "~/smoke"}
        with patch.dict(os.environ, env):
            self.assertEqual(runtime.resolve_host_home(), home)
            self.assertEqual(runtime.resolve_cache_dir("bbx-cow"), home / "cache/bbx-cow")
            self.assertEqual(runtime.resolve_releases_dir(), home / "releases")
            self.assertEqual(runtime.resolve_plugins_dir(), home / "plugins")
            self.assertEqual(runtime.resolve_smoke_tmpdir(), home / "smoke")
            self.assertIsNone(runtime.resolve_smoke_tmpdir({}))
        env["BBX_CACHE_DIR"] = " "
        self.assertEqual(runtime.resolve_cache_dir("bbx-cow", env), home / "xdg/bbx-cow")

    def test_anchor_runtime_paths_only_binds_relative_overrides(self):
        env = {"BBX_RUNTIME_BIN": " bin/bbx ", "BBX_CONFIG_DIR": "../cfg", "BBX_LOG_DIR": "logs",
               "BBX_CACHE_DIR": "~/cache", "BBX_RELEASES_DIR": "/releases", "BBX_PLUGINS_DIR": " "}
        runtime.anchor_runtime_paths(env)
        self.assertEqual(env, {
            "BBX_RUNTIME_BIN": str(Path.cwd() / "bin/bbx"),
            "BBX_CONFIG_DIR": str(Path.cwd() / "../cfg"),
            "BBX_LOG_DIR": str(Path.cwd() / "logs"),
            "BBX_CACHE_DIR": "~/cache", "BBX_RELEASES_DIR": "/releases", "BBX_PLUGINS_DIR": " ",
        })

    def test_anchor_codex_paths_preserves_command_lookup_and_home_expansion(self):
        env = {"CODEX_HOME": "native home", "CODEX_BIN": "./codex"}
        runtime.anchor_runtime_paths(env)
        self.assertEqual(runtime.resolve_codex_home(env=env), Path.cwd() / "native home")
        self.assertEqual(Path(runtime.resolve_codex_bin(env)), Path.cwd() / "codex")
        for home, binary in (("", ""), ("~/native", "codex-dev"), ("/native", "~/bin/codex"),
                             ("/native", "/bin/codex")):
            with self.subTest(home=home, binary=binary):
                env = {"CODEX_HOME": home, "CODEX_BIN": binary}
                runtime.anchor_runtime_paths(env)
                self.assertEqual(env, {"CODEX_HOME": home, "CODEX_BIN": binary})

    def test_snapshot_check_uses_physical_root_and_local_release_tree(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "checkout"
            source.mkdir()
            alias = root / "bbx-runtime"
            alias.symlink_to(source)
            self.assertIsNone(runtime.verify_current_snapshot(alias))

            releases = root / "custom"
            installed = releases / "active" / "bbx-runtime"
            installed.mkdir(parents=True)
            (releases / "current").symlink_to("active")
            home = root / "home"
            home.symlink_to(root)
            with patch.dict(os.environ, {"HOME": str(home), "BBX_RELEASES_DIR": str(source)}):
                self.assertIsNone(runtime.verify_current_snapshot(home / "custom/current/bbx-runtime"))

    def test_snapshot_check_rejects_missing_broken_looping_or_switched_current(self):
        with TemporaryDirectory() as tmp:
            releases = Path(tmp)
            installed = releases / "old" / "bbx-runtime"
            installed.mkdir(parents=True)
            (releases / "new").mkdir()
            current = releases / "current"
            for target in (None, "missing", "current", "new"):
                with self.subTest(target=target):
                    if target is not None:
                        current.symlink_to(target)
                    with self.assertRaises(BbxError) as caught:
                        runtime.verify_current_snapshot(installed)
                    error = caught.exception
                    self.assertEqual((error.phase, error.code, error.message),
                                     ("release", "STALE_SNAPSHOT", "Retry through releases/current"))
                    if target is not None:
                        current.unlink()

    def test_cache_requires_one_directory_name(self):
        for name in ("", " ", ".", "..", "/absolute", "../escape", "a/b", "a\\b", "a\0b"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                runtime.resolve_cache_dir(name, {})

    def test_profile_consumed_once_even_on_error(self):
        with patch.dict(os.environ, {"BBX_OUTPUT_PROFILE": "mcp"}):
            self.assertEqual(runtime.consume_output_profile(), "mcp")
            self.assertNotIn("BBX_OUTPUT_PROFILE", os.environ)
            self.assertEqual(runtime.consume_output_profile(), "cli")
        env = {"BBX_OUTPUT_PROFILE": "unknown"}
        with self.assertRaises(ValueError):
            runtime.consume_output_profile(env)
        self.assertEqual(env, {})

    def test_proxy_is_literal_loopback_only(self):
        self.assertEqual(runtime.resolve_loopback_proxy({}), ("127.0.0.1", 18795))
        self.assertEqual(runtime.resolve_loopback_proxy({"BBX_PROXY_HOST": "[::1]", "BBX_PROXY_PORT": "65535"}),
                         ("::1", 65535))
        for host in ("localhost", "192.0.2.1", "::1%lo0", "[127.0.0.1]"):
            with self.subTest(host=host), self.assertRaises(BbxError) as caught:
                runtime.resolve_loopback_proxy({"BBX_PROXY_HOST": host})
            self.assertEqual(caught.exception.exit_code, TEMP_FAILURE_EXIT_CODE)
        for port in ("0", "65536", "bad"):
            with self.subTest(port=port), self.assertRaises(BbxError) as caught:
                runtime.resolve_loopback_proxy({"BBX_PROXY_PORT": port})
            self.assertEqual(caught.exception.exit_code, TEMP_FAILURE_EXIT_CODE)

    def test_git_environment_is_a_filtered_copy(self):
        base = {"GIT_DIR": "a", "GIT_CONFIG_COUNT": "1", "PATH": "b", "OTHER_GIT_DIR": "c"}
        self.assertEqual(runtime.clean_git_env(base), {"PATH": "b", "OTHER_GIT_DIR": "c"})
        self.assertEqual(len(base), 4)
        self.assertEqual(runtime.clean_git_env({}), {})
