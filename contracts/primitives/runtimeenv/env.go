// Package runtimeenv resolves host overrides without creating managed directories.
// A nil map looks up individual host keys. Clients pass an explicit map to avoid
// picking up host overrides in an isolated execution.
package runtimeenv

import (
	"errors"
	"os"
	"path/filepath"
	"slices"
	"strings"
)

const (
	RunsHomeSubdir     = ".gemini-codex-runs"
	DefaultPluginsDir  = "~/.gemini/config/plugins"
	DefaultConfigDir   = "~/.config/bbx-runtime"
	DefaultLogDir      = "~/" + RunsHomeSubdir + "/logs"
	defaultReleasesDir = "~/" + RunsHomeSubdir + "/releases"
	defaultSearchPath  = "/bin:/usr/bin"
	defaultCodexBin    = "codex"
	defaultCodexHome   = "~/.codex"
	defaultCacheDir    = "~/.cache"
	profileKey         = "BBX_OUTPUT_PROFILE"
)

func value(env map[string]string, key, fallback string) string {
	v, ok := env[key]
	if env == nil {
		v, ok = os.LookupEnv(key)
	}
	if !ok {
		return fallback
	}
	return v
}

func override(env map[string]string, key, fallback string) string {
	if v := strings.TrimSpace(value(env, key, "")); v != "" {
		return v
	}
	return fallback
}

// RuntimeDirs preserves "~" until a caller supplies its host home.
func RuntimeDirs(env map[string]string) (config, log string) {
	return override(env, "BBX_CONFIG_DIR", DefaultConfigDir), override(env, "BBX_LOG_DIR", DefaultLogDir)
}

func ResolveConfigDir(env map[string]string) string {
	config, _ := RuntimeDirs(env)
	return ResolvePath(ExpandHostPath(config, env, ""))
}

func ResolveLogDir(env map[string]string) string {
	_, log := RuntimeDirs(env)
	return ResolvePath(ExpandHostPath(log, env, ""))
}

func ResolveReleasesDir(env map[string]string) string {
	return ResolvePath(ExpandHostPath(override(env, "BBX_RELEASES_DIR", defaultReleasesDir), env, ""))
}

func ResolvePluginsDir(env map[string]string) string {
	return ResolvePath(ExpandHostPath(override(env, "BBX_PLUGINS_DIR", DefaultPluginsDir), env, ""))
}

func ResolveSmokeTmpdir(env map[string]string) string {
	raw := override(env, "BBX_SMOKE_TMPDIR", "")
	if raw == "" {
		return ""
	}
	return ResolvePath(ExpandHostPath(raw, env, ""))
}

func ResolveRuntimeBinOverride(env map[string]string) string {
	return override(env, "BBX_RUNTIME_BIN", "")
}

func isCacheName(s string) bool {
	return strings.TrimSpace(s) != "" && s != "." && s != ".." && !strings.ContainsAny(s, "/\\\x00")
}

func ResolveCacheDir(subdir string, env map[string]string) (string, error) {
	if !isCacheName(subdir) {
		return "", errors.New("Expected a single cache directory name")
	}
	base := override(env, "BBX_CACHE_DIR", override(env, "XDG_CACHE_HOME", defaultCacheDir))
	return filepath.Join(ResolvePath(ExpandHostPath(base, env, "")), subdir), nil
}

func ResolveCodexHome(explicit, home string, env map[string]string) string {
	if explicit == "" {
		explicit = value(env, "CODEX_HOME", "")
	}
	if explicit == "" {
		explicit = defaultCodexHome
	}
	return ResolvePath(ExpandHostPath(explicit, env, home))
}

func ResolveCodexBin(env map[string]string) string {
	bin := value(env, "CODEX_BIN", "")
	if bin == "" {
		return defaultCodexBin
	}
	if strings.HasPrefix(bin, "~") {
		return ExpandHostUser(bin, ResolveHostHome(env))
	}
	return bin
}

func relativeOverride(raw string) bool {
	return raw != "" && raw[0] != '/' && raw[0] != '~'
}

// AnchorRuntimePaths records the launch directory. Preserve ".." through
// symlink components and retain literal Codex operands including whitespace.
func AnchorRuntimePaths(env map[string]string) error {
	return anchorPaths(env, os.Getwd)
}

func anchorPaths(env map[string]string, launchDir func() (string, error)) error {
	cwd, err := launchDir()
	if err != nil {
		return err
	}
	for _, key := range []string{"BBX_RUNTIME_BIN", "BBX_CONFIG_DIR", "BBX_LOG_DIR", "BBX_RELEASES_DIR", "BBX_PLUGINS_DIR", "BBX_CACHE_DIR", "BBX_SMOKE_TMPDIR"} {
		if raw := strings.TrimSpace(env[key]); relativeOverride(raw) {
			env[key] = lexical(cwd + "/" + raw)
		}
	}
	for _, key := range []string{"CODEX_HOME", "CODEX_BIN"} {
		raw := env[key]
		if key == "CODEX_BIN" && !strings.Contains(raw, "/") {
			continue
		}
		if relativeOverride(raw) {
			env[key] = strings.TrimSuffix(cwd, "/") + "/" + raw
		}
	}
	return nil
}

func ConsumeOutputProfile(env map[string]string) (string, error) {
	profile := value(env, profileKey, "cli")
	if env == nil {
		os.Unsetenv(profileKey)
	} else {
		delete(env, profileKey)
	}
	if profile != "cli" && profile != "mcp" {
		return "", errors.New("Invalid BBX_OUTPUT_PROFILE")
	}
	return profile, nil
}

// CleanGitEnv only filters keys the caller has chosen to pass down.
func CleanGitEnv(base map[string]string) map[string]string {
	out := make(map[string]string)
	for k, v := range base {
		if !strings.HasPrefix(k, "GIT_") {
			out[k] = v
		}
	}
	return out
}

// ToolchainEnv returns just the search path and task-local cache locations.
func ToolchainEnv(writableRoot string, env map[string]string) map[string]string {
	home := ResolveHostHome(env)
	paths := strings.Split(value(env, "PATH", defaultSearchPath), ":")
	for _, extra := range []string{"/opt/homebrew/bin", "/usr/local/bin", "~/.local/bin", "~/.cargo/bin", "~/go/bin", "~/.bun/bin", "~/.moon/bin", "~/Library/pnpm", "~/.local/share/mise/shims"} {
		dir := ExpandHostUser(extra, home)
		if !slices.Contains(paths, dir) {
			paths = append(paths, dir)
		}
	}
	root := ResolvePath(writableRoot)
	out := map[string]string{"PATH": strings.Join(paths, ":")}
	for k, dir := range map[string]string{
		"CARGO_TARGET_DIR": "cargo-target", "GOCACHE": "go", "GOMODCACHE": "go-mod",
		"XDG_CACHE_HOME": "xdg", "UV_CACHE_DIR": "uv", "PIP_CACHE_DIR": "pip",
		"npm_config_cache": "npm", "pnpm_config_store_dir": "pnpm-store",
		"npm_config_store_dir": "pnpm-store", "YARN_CACHE_FOLDER": "yarn", "YARN_GLOBAL_FOLDER": "yarn-global",
	} {
		out[k] = filepath.Join(root, dir)
	}
	return out
}
