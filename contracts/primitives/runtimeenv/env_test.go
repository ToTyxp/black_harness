package runtimeenv

import (
	"encoding/json"
	"maps"
	"os"
	"path/filepath"
	"testing"

	"bbx-go/vocab"
)

func TestRuntimeEnvContract(t *testing.T) {
	data, err := os.ReadFile("../../../tests/fixtures/runtimeenv.json")
	if err != nil {
		t.Fatal(err)
	}
	var fixture struct {
		Cases []struct {
			Env, Git, Tools                                                                                       map[string]string
			Dirs                                                                                                  [2]string
			Config, Log, Cache, Plugins, Releases, Runtime, Codex, Binary, Smoke, Host, Profile, Sandbox, Binding string
			Port                                                                                                  int
		}
	}
	if err := json.Unmarshal(data, &fixture); err != nil || len(fixture.Cases) != 3 {
		t.Fatal("invalid frozen examples", err)
	}
	for _, c := range fixture.Cases {
		env := c.Env
		cfg, log := RuntimeDirs(env)
		if [2]string{cfg, log} != c.Dirs {
			t.Errorf("raw dirs %q %q", cfg, log)
		}
		cache, err := ResolveCacheDir("turn", env)
		if err != nil {
			t.Fatal(err)
		}
		for _, v := range []struct{ got, want string }{
			{ResolveConfigDir(env), c.Config}, {ResolveLogDir(env), c.Log}, {cache, c.Cache},
			{ResolvePluginsDir(env), c.Plugins}, {ResolveReleasesDir(env), c.Releases},
			{ResolveSmokeTmpdir(env), c.Smoke}, {ResolveRuntimeBinOverride(env), c.Runtime},
			{ResolveCodexHome("", "", env), c.Codex}, {ResolveCodexBin(env), c.Binary},
			{SandboxPrefix("turn", c.Config), c.Sandbox}, {LeadBindingKey(c.Config, "one"), c.Binding},
		} {
			if v.got != v.want {
				t.Errorf("got %q, want %q", v.got, v.want)
			}
		}
		base := maps.Clone(env)
		if got := CleanGitEnv(base); !maps.Equal(got, c.Git) || !maps.Equal(base, env) {
			t.Errorf("filter %v", got)
		}
		if got := ToolchainEnv(c.Config, env); !maps.Equal(got, c.Tools) {
			t.Errorf("tool overrides %v", got)
		}
		host, port, err := ResolveLoopbackProxy(env)
		if err != nil || host != c.Host || port != c.Port {
			t.Errorf("proxy %q:%d %v", host, port, err)
		}
		if got, err := ConsumeOutputProfile(base); err != nil || got != c.Profile {
			t.Errorf("profile %q %v", got, err)
		}
		if got, err := ConsumeOutputProfile(base); err != nil || got != "cli" {
			t.Errorf("repeated profile %q %v", got, err)
		}
	}
}

func TestExplicitOverrides(t *testing.T) {
	root := t.TempDir()
	t.Setenv("HOME", root)
	t.Setenv("BBX_CONFIG_DIR", "~/custom")
	t.Setenv("BBX_OUTPUT_PROFILE", "mcp")
	if ResolveConfigDir(nil) != root+"/custom" || ResolveConfigDir(map[string]string{}) != root+"/.config/bbx-runtime" {
		t.Fatal("environment leaked into explicit map")
	}
	if ResolveCodexHome("~/explicit", root, map[string]string{"CODEX_HOME": "~/other"}) != root+"/explicit" {
		t.Fatal("explicit home ignored")
	}
	if ResolveCodexBin(map[string]string{"CODEX_BIN": "native command"}) != "native command" {
		t.Fatal("bare binary changed")
	}
	profile, err := ConsumeOutputProfile(nil)
	if profile != "mcp" || err != nil || os.Getenv("BBX_OUTPUT_PROFILE") != "" {
		t.Fatal(profile, err)
	}
	env := map[string]string{"BBX_OUTPUT_PROFILE": "unknown"}
	if _, err := ConsumeOutputProfile(env); err == nil || len(env) != 0 {
		t.Fatal("bad profile was not consumed")
	}
	for _, name := range []string{"", " ", ".", "..", "/absolute", "../escape", "a/b", "a\\b", "a\x00b"} {
		if _, err := ResolveCacheDir(name, env); err == nil {
			t.Errorf("accepted %q", name)
		}
	}
}

func TestAnchorOverrides(t *testing.T) {
	root := t.TempDir()
	t.Chdir(root)
	env := map[string]string{"BBX_RUNTIME_BIN": " bin/bbx ", "BBX_CONFIG_DIR": "../cfg", "BBX_LOG_DIR": "logs", "BBX_CACHE_DIR": "~/cache", "BBX_RELEASES_DIR": "/releases", "BBX_PLUGINS_DIR": " ", "CODEX_BIN": "./codex", "CODEX_HOME": " native home "}
	want := map[string]string{"BBX_RUNTIME_BIN": root + "/bin/bbx", "BBX_CONFIG_DIR": root + "/../cfg", "BBX_LOG_DIR": root + "/logs", "BBX_CACHE_DIR": "~/cache", "BBX_RELEASES_DIR": "/releases", "BBX_PLUGINS_DIR": " ", "CODEX_BIN": root + "/./codex", "CODEX_HOME": root + "/ native home "}
	if err := AnchorRuntimePaths(env); err != nil || !maps.Equal(env, want) {
		t.Fatal(env, err)
	}
	env = map[string]string{"CODEX_BIN": "native"}
	if err := AnchorRuntimePaths(env); err != nil || env["CODEX_BIN"] != "native" {
		t.Fatal(env, err)
	}
	if err := anchorPaths(env, func() (string, error) { return "", os.ErrNotExist }); err != os.ErrNotExist {
		t.Fatal("missing launch directory accepted")
	}
}

func TestProxy(t *testing.T) {
	for _, port := range []string{"1000", "１_０００", "  +1000 ", "1_000"} {
		host, p, err := ResolveLoopbackProxy(map[string]string{"BBX_PROXY_HOST": "::ffff:127.0.0.1", "BBX_PROXY_PORT": port})
		if err != nil || host != "::ffff:127.0.0.1" || p != 1000 {
			t.Errorf("mapped address: %q:%d %v", host, p, err)
		}
	}
	const badHost = "BBX_PROXY_HOST must be a literal loopback IP address without a scope ID"
	const badPort = "BBX_PROXY_PORT must be between 1 and 65535"
	for _, tc := range []struct{ key, raw, message string }{
		{"BBX_PROXY_HOST", "localhost", "'localhost' does not appear to be an IPv4 or IPv6 address"},
		{"BBX_PROXY_HOST", "192.0.2.1", badHost}, {"BBX_PROXY_HOST", "::1%lo0", badHost},
		{"BBX_PROXY_HOST", "[127.0.0.1]", "'[127.0.0.1]' does not appear to be an IPv4 or IPv6 address"},
		{"BBX_PROXY_PORT", "0", badPort}, {"BBX_PROXY_PORT", "-1", badPort}, {"BBX_PROXY_PORT", "65536", badPort},
		{"BBX_PROXY_PORT", "888888888888888888888888888888", badPort},
		{"BBX_PROXY_PORT", "bad", "invalid literal for int() with base 10: 'bad'"},
		{"BBX_PROXY_PORT", "1_", "invalid literal for int() with base 10: '1_'"},
		{"BBX_PROXY_PORT", "'", "invalid literal for int() with base 10: \"'\""},
	} {
		_, _, err := ResolveLoopbackProxy(map[string]string{tc.key: tc.raw})
		e, ok := err.(*vocab.BbxError)
		if !ok || e.Phase != "preflight" || e.Code != "invalid_proxy_config" || e.ExitCode != 75 || e.Message != tc.message {
			t.Errorf("%q: %+v", tc.raw, err)
		}
	}
}

func TestNoCreation(t *testing.T) {
	home := filepath.Join(t.TempDir(), "private")
	env := map[string]string{"HOME": home}
	ToolchainEnv(home, env)
	if _, err := os.Stat(home); !os.IsNotExist(err) {
		t.Fatalf("created cache: %v", err)
	}
}
