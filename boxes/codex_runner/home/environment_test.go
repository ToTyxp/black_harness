package home

import (
	"encoding/json"
	"errors"
	"net"
	"os"
	"path/filepath"
	"slices"
	"strconv"
	"testing"
	"time"

	"bbx-go/boxes/codex_runner/defaults"
	"bbx-go/contracts/primitives/runtimeenv"
	"bbx-go/vocab"
)

func check(t *testing.T, err error) {
	t.Helper()
	if err != nil {
		t.Fatal(err)
	}
}

func sandbox(t *testing.T) (root, source, config string) {
	t.Helper()
	root = runtimeenv.ResolvePath(t.TempDir())
	source = root + "/source"
	config = root + "/config"
	check(t, os.Mkdir(source, 0700))
	t.Setenv("HOME", root)
	t.Setenv("CODEX_HOME", source)
	t.Setenv("CODEX_BIN", root+"/bin/codex")
	return
}

func fixtureFile(t *testing.T, path, data string) {
	t.Helper()
	check(t, os.MkdirAll(filepath.Dir(path), 0700))
	check(t, os.WriteFile(path, []byte(data), 0600))
}

func contents(t *testing.T, path string) string {
	t.Helper()
	data, err := os.ReadFile(path)
	check(t, err)
	return string(data)
}

func TestRunnerHomeContract(t *testing.T) {
	var fixture struct {
		Cases []struct {
			Proxy            map[string]string
			Settings, Digest string
		}
	}
	check(t, json.Unmarshal([]byte(contents(t, "../../../tests/fixtures/runnerhome.json")), &fixture))
	if len(fixture.Cases) == 0 {
		t.Fatal("empty fixture")
	}
	for _, test := range fixture.Cases {
		if got := ProxySettings(test.Proxy); string(got) != test.Settings || ProxyDigest(test.Proxy) != test.Digest {
			t.Errorf("got %q, %q", got, ProxyDigest(test.Proxy))
		}
	}
}

func TestPrivateDirectory(t *testing.T) {
	root, source, config := sandbox(t)
	check(t, PrivateDirectory(config))
	check(t, PrivateDirectory(config))
	check(t, os.Chmod(config, 0755))
	check(t, PrivateDirectory(config))
	info, err := os.Stat(config)
	check(t, err)
	if info.Mode().Perm() != 0700 {
		t.Fatal(info.Mode())
	}
	link := root + "/link"
	check(t, os.Symlink(source, link))
	if err := PrivateDirectory(link); err == nil {
		t.Fatal("directory alias accepted")
	}
	if err := checkOwned(root + "/missing"); err == nil {
		t.Fatal("missing path accepted")
	}
	fixtureFile(t, config+"/file", "data")
	if err := PrivateDirectory(config + "/file"); err == nil {
		t.Fatal("file accepted")
	}
}

func TestBinPaths(t *testing.T) {
	root, _, config := sandbox(t)
	var failure *vocab.BbxError
	if _, err := Executable(); !errors.As(err, &failure) || failure.Code != "codex_cli_unavailable" || failure.ExitCode != 77 {
		t.Fatal(err)
	}
	external := root + "/bin/codex"
	fixtureFile(t, external, "not executed")
	check(t, os.Chmod(external, 0700))
	if got, err := Executable(); err != nil || got != external {
		t.Fatalf("%q %v", got, err)
	}
	check(t, PrivateDirectory(config))
	internal := config + "/binary"
	fixtureFile(t, internal, "not executed")
	check(t, os.Symlink(internal, root+"/link"))
	check(t, os.Symlink(external, config+"/launcher"))
	check(t, os.Symlink(config, root+"/alias"))
	for _, bin := range []string{internal, root + "/link", config + "/launcher", root + "/alias/launcher"} {
		if _, err := PrepareHome(config, nil, nil, &bin); err == nil {
			t.Fatalf("accepted %s", bin)
		}
	}
	if _, err := os.Stat(config + "/codex-home"); !errors.Is(err, os.ErrNotExist) {
		t.Fatal(err)
	}
	paths, err := CheckedBinPaths(config, &external)
	check(t, err)
	if !slices.Contains(paths, external) || !filepath.IsAbs(absolute("relative")) {
		t.Fatal(paths)
	}
}

func TestProxyAndChildEnvironment(t *testing.T) {
	root, _, _ := sandbox(t)
	t.Setenv("BBX_PROXY_HOST", "localhost")
	t.Setenv("BBX_PROXY_PORT", "8080")
	never := func(host string, port int, timeout time.Duration) error { t.Fatal("unchecked endpoint"); return nil }
	if _, err := ProxyPreflight(never); err == nil {
		t.Fatal("hostname accepted")
	}
	t.Setenv("BBX_PROXY_HOST", "[::1]")
	var failure *vocab.BbxError
	_, err := ProxyPreflight(func(host string, port int, timeout time.Duration) error { return errors.New("refused") })
	if !errors.As(err, &failure) || failure.Code != "proxy_port_unreachable" || failure.ExitCode != vocab.TempFailureExitCode {
		t.Fatal(err)
	}
	proxy, err := ProxyPreflight(func(host string, port int, timeout time.Duration) error {
		if host != "::1" || port != 8080 || timeout != defaults.ProxyConnectTimeout {
			t.Fatal(host, port, timeout)
		}
		return nil
	})
	check(t, err)
	t.Setenv("HTTP_PROXY", "ignored")
	t.Setenv("GIT_DIR", "ignored")
	t.Setenv("BBX_CONFIG_DIR", root)
	t.Setenv("BBX_LOG_DIR", root)
	t.Setenv("UNRELATED", "ignored")
	child := ChildEnvironment(root+"/private", proxy)
	if len(proxy) != 8 || proxy["HTTP_PROXY"] != "http://[::1]:8080" || child["HTTP_PROXY"] != proxy["http_proxy"] || child["CODEX_HOME"] != root+"/private" || child["HOME"] != root {
		t.Fatal("wrong home or loopback")
	}
	for _, key := range []string{"GIT_DIR", "BBX_CONFIG_DIR", "BBX_LOG_DIR", "UNRELATED"} {
		if _, ok := child[key]; ok {
			t.Fatalf("inherited %s", key)
		}
	}
	if os.Getenv("HTTP_PROXY") != "ignored" {
		t.Fatal("changed host environment")
	}
}

func TestLoopbackProbe(t *testing.T) {
	sandbox(t)
	listener, err := net.Listen("tcp4", "127.0.0.1:0")
	check(t, err)
	defer listener.Close()
	port := listener.Addr().(*net.TCPAddr).Port
	t.Setenv("BBX_PROXY_HOST", "127.0.0.1")
	t.Setenv("BBX_PROXY_PORT", strconv.Itoa(port))
	values, err := ProxyPreflight(nil)
	check(t, err)
	if values["ALL_PROXY"] != "socks5h://"+listener.Addr().String() {
		t.Fatal(values)
	}
	if err := checkProxy("127.0.0.1", -1, defaults.ProxyConnectTimeout); err == nil {
		t.Fatal("negative port accepted")
	}
}
