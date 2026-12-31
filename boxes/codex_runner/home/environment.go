// Package home prepares a private Codex profile for a pool.
package home

import (
	"crypto/sha256"
	"fmt"
	"maps"
	"net"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
	"syscall"
	"time"

	"bbx-go/boxes/codex_runner/defaults"
	"bbx-go/contracts/policies/guardpolicy"
	"bbx-go/contracts/primitives/atomicio"
	"bbx-go/contracts/primitives/runtimeenv"
	"bbx-go/vocab"
)

type ProxyCheck func(host string, port int, timeout time.Duration) error

const ModelsCacheFile = "models_cache.json"

func PrivateDirectory(path string) error {
	if err := os.MkdirAll(path, 0700); err != nil {
		return err
	}
	return checkOwned(path)
}

func checkOwned(path string) error {
	info, err := os.Lstat(path)
	if err != nil {
		return err
	}
	if !info.IsDir() || info.Sys().(*syscall.Stat_t).Uid != uint32(os.Getuid()) {
		return fmt.Errorf("Expected an owned directory at %s", path)
	}
	if info.Mode()&(os.ModePerm|os.ModeSetuid|os.ModeSetgid|os.ModeSticky) != 0700 {
		return os.Chmod(path, 0700)
	}
	return nil
}

func WritePrivate(path string, data []byte) error { return atomicio.WriteBytesAtomic(path, data, 0600) }

func preflightError(code, message string, status int) error {
	err := vocab.NewError("preflight", code, message)
	err.ExitCode = status
	return err
}

func absolute(path string) string {
	if filepath.IsAbs(path) {
		return filepath.Clean(path)
	}
	return filepath.Join(runtimeenv.ResolvePath("."), path)
}

func Executable() (string, error) {
	name := runtimeenv.ResolveCodexBin(nil)
	path, err := exec.LookPath(name)
	if err != nil {
		return "", preflightError("codex_cli_unavailable", "Codex executable not found: "+name, 77)
	}
	return absolute(path), nil
}

func checkProxy(host string, port int, timeout time.Duration) error {
	conn, err := net.DialTimeout("tcp", net.JoinHostPort(host, strconv.Itoa(port)), timeout)
	if err != nil {
		return err
	}
	return conn.Close()
}

func ProxyPreflight(check ProxyCheck) (map[string]string, error) {
	host, port, err := runtimeenv.ResolveLoopbackProxy(nil)
	if err != nil {
		return nil, err
	}
	if check == nil {
		check = checkProxy
	}
	if err := check(host, port, defaults.ProxyConnectTimeout); err != nil {
		return nil, preflightError("proxy_port_unreachable", err.Error(), vocab.TempFailureExitCode)
	}
	endpoint := net.JoinHostPort(host, strconv.Itoa(port))
	proxy := map[string]string{
		"http_proxy": "http://" + endpoint, "https_proxy": "http://" + endpoint,
		"all_proxy": "socks5h://" + endpoint, "no_proxy": "localhost,127.0.0.1,::1",
	}
	for key, value := range proxy {
		proxy[strings.ToUpper(key)] = value
	}
	return proxy, nil
}

func ProxySettings(proxy map[string]string) []byte {
	var lines strings.Builder
	for _, k := range slices.Sorted(maps.Keys(proxy)) {
		fmt.Fprintf(&lines, "%s=%s\n", k, proxy[k])
	}
	return []byte(lines.String())
}

func ProxyDigest(proxy map[string]string) string {
	return fmt.Sprintf("%x", sha256.Sum256(ProxySettings(proxy)))
}

// Only forward host capabilities required by the child. The runner supplies
// its own proxy, repository policy and Codex home.
func ChildEnvironment(home string, proxy map[string]string) map[string]string {
	allowed := []string{"HOME", "PATH", "TMPDIR", "USER", "LOGNAME", "LANG", "LC_ALL", "LC_CTYPE", "LC_MESSAGES", "TERM", "TZ"}
	base := make(map[string]string)
	for _, key := range allowed {
		if value, ok := os.LookupEnv(key); ok {
			base[key] = value
		}
	}
	env := runtimeenv.CleanGitEnv(base)
	maps.Copy(env, proxy)
	env["CODEX_HOME"] = home
	return env
}

func addForms(paths map[string]struct{}, path string) {
	paths[absolute(path)] = struct{}{}
	paths[runtimeenv.ResolvePath(path)] = struct{}{}
}

func PoolDeniedPaths(config string, hostPaths map[string]struct{}) []string {
	source := runtimeenv.ResolveCodexHome("", "", nil)
	paths := make(map[string]struct{})
	maps.Copy(paths, hostPaths)
	addForms(paths, config)
	for _, name := range guardpolicy.GetGuardPolicy().Paths.CodexHomeSensitiveEntries {
		addForms(paths, filepath.Join(source, name))
	}
	return slices.Sorted(maps.Keys(paths))
}

func coversAny(path string, targets []string) bool {
	for _, form := range []string{absolute(path), runtimeenv.ResolvePath(path)} {
		for _, target := range targets {
			if rel, err := filepath.Rel(form, target); err == nil && (rel == "." || filepath.IsLocal(rel)) {
				return true
			}
		}
	}
	return false
}

// Check both the launcher name and its final target, even when its parent
// directory is itself an alias into the configuration directory.
func CheckedBinPaths(config string, codexBin *string) ([]string, error) {
	if codexBin == nil || *codexBin == "" {
		return []string{}, nil
	}
	raw := runtimeenv.ExpandHostPath(*codexBin, nil, "")
	parent, name := filepath.Split(raw)
	paths := []string{absolute(raw), filepath.Join(runtimeenv.ResolvePath(parent), name), runtimeenv.ResolvePath(raw)}
	if coversAny(config, paths) {
		return nil, fmt.Errorf("Codex executable must be outside config_dir")
	}
	return paths, nil
}
