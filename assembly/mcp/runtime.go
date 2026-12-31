package mcp

import (
	"context"
	"fmt"
	"maps"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"syscall"

	"bbx-go/assembly/egress"
	"bbx-go/contracts/cli/grammar"
	"bbx-go/contracts/primitives/jsonstrict"
	"bbx-go/contracts/primitives/runtimeenv"
	"bbx-go/vocab"
)

func installed(root string) bool {
	if filepath.Base(root) != "bbx-runtime" {
		return false
	}
	snapshot := filepath.Dir(root)
	releases := filepath.Dir(snapshot)
	current, err := os.Lstat(filepath.Join(releases, "current"))
	return filepath.Base(releases) == "releases" || vocab.CommitOIDRE.MatchString(filepath.Base(snapshot)) || err == nil && current.Mode()&os.ModeSymlink != 0
}

func currentBin(releases string) string {
	return filepath.Join(releases, "current", "bbx-runtime", "bin", "bbx")
}

func (b *bridge) runtimeBin() (string, error) {
	env := b.config.Env
	candidate := runtimeenv.ResolveRuntimeBinOverride(env)
	root := filepath.Dir(filepath.Dir(b.config.Entry))
	switch {
	case candidate != "":
		candidate = runtimeenv.ExpandHostPath(candidate, env, runtimeenv.ResolveHostHome(env))
	case installed(root):
		candidate = currentBin(filepath.Dir(filepath.Dir(root)))
	default:
		candidate = currentBin(runtimeenv.ResolveReleasesDir(env))
		if info, err := os.Stat(candidate); err != nil || !info.Mode().IsRegular() {
			candidate = filepath.Join(filepath.Dir(b.config.Entry), "bbx")
		}
	}
	target, err := filepath.EvalSymlinks(candidate)
	if err != nil {
		return "", err
	}
	info, err := os.Stat(target)
	if err != nil || !info.Mode().IsRegular() {
		return "", fmt.Errorf("BBX runtime entry is not a file: %s", target)
	}
	return runtimeenv.ResolvePath(target), nil
}

// A Go release publishes the same contract literal and protocol-handover
// capability previously read from Python syntax. Never launch a probing
// subprocess when deciding whether to replace an idle bridge.
func contractInfo(target string) (string, bool, error) {
	path := filepath.Join(filepath.Dir(filepath.Dir(target)), "contracts", "cli", "contract.json")
	data, err := os.ReadFile(path)
	if os.IsNotExist(err) {
		return "", false, nil
	}
	if err != nil {
		return "", false, err
	}
	value, err := jsonstrict.Decode(data)
	if err != nil {
		return "", false, err
	}
	manifest, _ := value.(object)
	version, _ := manifest["contract_version"].(string)
	return version, manifest["bridge_handover"] == true, nil
}

func (b *bridge) runtimeVersion(ctx context.Context, target string) (string, error) {
	b.mu.Lock()
	version := b.versions[target]
	b.mu.Unlock()
	if version != "" {
		return version, nil
	}
	version, _, err := contractInfo(target)
	if err != nil {
		return "", err
	}
	if version == "" {
		_, body, err := b.capture(ctx, target, []string{"status", "--probe"}, nil)
		if err != nil {
			return "", err
		}
		value, _ := jsonstrict.Decode([]byte(body))
		status, _ := value.(object)
		version, _ = status["contract_version"].(string)
	}
	if strings.TrimSpace(version) == "" {
		return "", nil
	}
	b.mu.Lock()
	defer b.mu.Unlock()
	if b.versions[target] == "" {
		b.versions[target] = version
	}
	return b.versions[target], nil
}

func (b *bridge) environment() []string {
	var result []string
	for _, key := range slices.Sorted(maps.Keys(b.config.Env)) {
		result = append(result, key+"="+b.config.Env[key])
	}
	return result
}

func (b *bridge) handover() {
	root := filepath.Dir(filepath.Dir(b.config.Entry))
	if !installed(root) || runtimeenv.ResolveRuntimeBinOverride(b.config.Env) != "" {
		return
	}
	b.mu.Lock()
	defer b.mu.Unlock()
	if b.workers != 0 {
		return
	}
	target, err := b.runtimeBin()
	if err != nil {
		return
	}
	entry, err := filepath.EvalSymlinks(filepath.Join(filepath.Dir(target), "bbx-mcp"))
	if err != nil || entry == b.config.Entry {
		return
	}
	version, supported, err := contractInfo(target)
	if err != nil || !supported || version != grammar.ContractVersion {
		return
	}
	if egress.FlushStdio(b.out, b.diagnostics) != nil {
		return
	}
	// If cutover races release collection, keep serving on the original pipes.
	_ = syscall.Exec(entry, []string{entry, "--protocol-version=" + b.config.Protocol}, b.environment())
}
