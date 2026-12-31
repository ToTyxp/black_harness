package home

import (
	"crypto/sha256"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"maps"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"syscall"

	"bbx-go/contracts/policies/guardpolicy"
	"bbx-go/contracts/policies/modelpolicy"
	"bbx-go/contracts/primitives/jsonstrict"
	"bbx-go/contracts/primitives/runtimeenv"
	"bbx-go/vocab"
)

func skillPaths(home string) []string {
	result := []string{}
	for _, dir := range []string{runtimeenv.ExpandHostPath("~/.agents/skills", nil, ""), filepath.Join(home, "skills")} {
		filepath.WalkDir(dir, func(path string, entry fs.DirEntry, err error) error {
			if err == nil && entry.Name() == "SKILL.md" {
				if info, err := os.Stat(path); err == nil && info.Mode().IsRegular() {
					result = append(result, path)
				}
			}
			return nil
		})
	}
	slices.Sort(result)
	return result
}

func approvalDigest(path string) (any, error) {
	file, err := os.OpenFile(path, os.O_RDONLY|syscall.O_NONBLOCK|syscall.O_NOFOLLOW, 0)
	if errors.Is(err, fs.ErrNotExist) {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	defer file.Close()
	return regularDigest(file)
}

func regularDigest(file *os.File) (string, error) {
	info, err := file.Stat()
	if err != nil {
		return "", err
	}
	if !info.Mode().IsRegular() {
		return "", errors.New("Expected a regular approval policy file")
	}
	h := sha256.New()
	_, err = io.Copy(h, file)
	return fmt.Sprintf("%x", h.Sum(nil)), err
}

// The pool rotates on changes to inherited settings, denied paths, the
// approval policy, agent limits or disabled skill paths.
func NativeConfigDigest(config string, deniedPaths []string) (string, error) {
	source := runtimeenv.ResolveCodexHome("", "", nil)
	home := filepath.Join(config, "codex-home")
	native := nativeSource(source, home)
	approval, err := approvalDigest(filepath.Join(config, vocab.ApprovalPolicyFilename))
	if err != nil {
		return "", err
	}
	pool := modelpolicy.GetPoolPolicy()
	wire, err := wireValue(native)
	if err != nil {
		return "", err
	}
	payload := []any{source, wire, append([]string{}, deniedPaths...), approval,
		[]int{pool.MaxThreads, pool.MaxDepth}, skillPaths(home)}
	data, err := jsonstrict.MarshalWith(payload, jsonstrict.Options{SortKeys: true, EnsureASCII: true})
	if err != nil {
		return "", err
	}
	return fmt.Sprintf("%x", sha256.Sum256(data)), nil
}

func pruneInvalidCache(home string) error {
	path := filepath.Join(home, ModelsCacheFile)
	raw, err := os.ReadFile(path)
	if errors.Is(err, fs.ErrNotExist) {
		return nil
	}
	if err != nil {
		return err
	}
	value, _ := jsonstrict.Decode(raw)
	if _, ok := value.(map[string]any); ok {
		return nil
	}
	return removeIfPresent(path)
}

func removeIfPresent(path string) error {
	err := os.Remove(path)
	if errors.Is(err, fs.ErrNotExist) {
		return nil
	}
	return err
}

func deniedRoots(config, home string, denied, protected []string) []string {
	paths := make(map[string]struct{})
	for _, raw := range denied {
		p := runtimeenv.ExpandHostPath(raw, nil, "")
		if p != home && !coversAny(p, protected) {
			paths[p] = struct{}{}
		}
	}
	addForms(paths, config)
	return slices.Sorted(maps.Keys(paths))
}

func configBytes(native *table, denied, skills []string) ([]byte, error) {
	var lines strings.Builder
	lines.WriteString("default_permissions = \"bbx_readonly\"\ncli_auth_credentials_store = \"file\"\nweb_search = \"disabled\"\ncheck_for_update_on_startup = false\n")
	if err := emitTable(&lines, nil, native); err != nil {
		return nil, err
	}
	pool := modelpolicy.GetPoolPolicy()
	fmt.Fprintf(&lines, "[agents]\nmax_threads = %d\nmax_depth = %d\n", pool.MaxThreads, pool.MaxDepth)
	lines.WriteString("[analytics]\nenabled = false\n[feedback]\nenabled = false\n[features]\n")
	for _, key := range []string{"hooks", "unbounded_connection_retries", "daemon_updates", "in_app_updates",
		"external_agent_memory_import", "system_proxy_fallback", "plugins", "remote_plugin", "apps"} {
		fmt.Fprintf(&lines, "%s = false\n", key)
	}
	lines.WriteString("[skills.bundled]\nenabled = false\n[shell_environment_policy]\ninherit = \"core\"\n[shell_environment_policy.set]\n")
	env := guardpolicy.GetGuardPolicy().Sandboxes["readonly"].EnvSet
	for _, key := range slices.Sorted(maps.Keys(env)) {
		fmt.Fprintf(&lines, "%s = %s\n", tomlKey(key), quoted(env[key]))
	}
	lines.WriteString("[permissions.bbx_readonly.network]\nenabled = false\n[permissions.bbx_readonly.filesystem]\n\":root\" = \"read\"\n")
	for _, path := range denied {
		fmt.Fprintf(&lines, "%s = \"none\"\n", quoted(path))
	}
	for _, skill := range skills {
		fmt.Fprintf(&lines, "[[skills.config]]\npath = %s\nenabled = false\n", quoted(skill))
	}
	return []byte(lines.String()), nil
}

func PrepareHome(config string, proxy map[string]string, deniedPaths []string, codexBin *string) (string, error) {
	protected, err := CheckedBinPaths(config, codexBin)
	if err != nil {
		return "", err
	}
	home := filepath.Join(config, "codex-home")
	if err := PrivateDirectory(home); err != nil {
		return "", err
	}
	source := runtimeenv.ResolveCodexHome("", "", nil)
	native := nativeSource(source, home)
	if source != home {
		err = syncPrivateFile(filepath.Join(source, "auth.json"), filepath.Join(home, "auth.json"))
		if err != nil && !errors.Is(err, fs.ErrNotExist) && !errors.Is(err, fs.ErrPermission) {
			return "", err
		}
	}
	if err := WritePrivate(filepath.Join(home, ".env"), ProxySettings(proxy)); err != nil {
		return "", err
	}
	data, err := configBytes(native, deniedRoots(config, home, deniedPaths, protected), skillPaths(home))
	if err != nil {
		return "", err
	}
	if err := WritePrivate(filepath.Join(home, "config.toml"), data); err != nil {
		return "", err
	}
	if err := pruneInvalidCache(home); err != nil {
		return "", err
	}
	return home, nil
}

// Keep a newer private copy when the runner has already refreshed it.
func syncPrivateFile(source, target string) error {
	file, err := os.Open(source)
	if err != nil {
		return err
	}
	defer file.Close()
	return copyNewer(file, target)
}

func copyNewer(file *os.File, target string) error {
	info, err := file.Stat()
	if err != nil {
		return err
	}
	if current, err := os.Stat(target); err == nil {
		if !current.ModTime().Before(info.ModTime()) {
			return nil
		}
	} else if !errors.Is(err, fs.ErrNotExist) {
		return err
	}
	data, err := io.ReadAll(file)
	if err != nil {
		return err
	}
	return WritePrivate(target, data)
}
