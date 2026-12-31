package mcp

import (
	"context"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"bbx-go/contracts/cli/grammar"
)

func put(t *testing.T, name, text string) {
	t.Helper()
	if err := os.MkdirAll(filepath.Dir(name), 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(name, []byte(text), 0600); err != nil {
		t.Fatal(err)
	}
}

func manifestPath(binary string) string {
	return filepath.Join(filepath.Dir(filepath.Dir(binary)), "contracts", "cli", "contract.json")
}
func manifest(version string) string {
	return fmt.Sprintf(`{"contract_version":%q,"bridge_handover":true}`, version)
}

func TestInstalledBridgeUsesCurrent(t *testing.T) {
	root := t.TempDir()
	releases := filepath.Join(root, "releases")
	first := filepath.Join(releases, "a", "bbx-runtime", "bin", "bbx-mcp")
	b := newBridge(Config{Entry: first, Env: map[string]string{"HOME": root}}, io.Discard, io.Discard)
	b.workers = 1
	b.handover()
	b.workers = 0
	b.handover()
	target := currentBin(releases)
	put(t, target, "CLI placeholder")
	b.handover()
	if got, err := b.runtimeBin(); err != nil || got != target {
		t.Fatalf("target %s: %v", got, err)
	}
	replacement := filepath.Join(filepath.Dir(target), "bbx-mcp")
	// A non-executable file models a release removed during exec. The
	// old bridge must remain available even after a failed handover.
	put(t, replacement, "not executable")
	put(t, manifestPath(target), manifest("old"))
	b.handover()
	put(t, manifestPath(target), manifest(grammar.ContractVersion))
	b.out = broken{}
	b.handover()
	b.out = io.Discard
	b.handover()
	if b.stopped.Load() {
		t.Fatal("handover failure stopped bridge")
	}
	b.config.Env["BBX_RUNTIME_BIN"] = root
	if _, err := b.runtimeBin(); err == nil || !strings.Contains(err.Error(), "not a file") {
		t.Fatal(err)
	}
	bin := filepath.Join(root, "bin", "bbx")
	put(t, bin, "CLI")
	b.config = Config{Entry: bin + "-mcp", Env: map[string]string{"HOME": root, "BBX_RELEASES_DIR": filepath.Join(root, "missing")}}
	if got, err := b.runtimeBin(); err != nil || got != bin {
		t.Fatalf("sibling %s: %v", got, err)
	}
}

func TestSnapshotWorkspace(t *testing.T) {
	releases := filepath.Join(t.TempDir(), "releases")
	snapshot := filepath.Join(releases, "stable")
	entry := filepath.Join(snapshot, "bbx-runtime", "bin", "bbx-mcp")
	put(t, entry, "bridge")
	env := map[string]string{"BBX_CONFIG_DIR": "cfg", "HOME": snapshot}
	t.Chdir(snapshot)
	cfg := Config{Entry: entry, Workspace: snapshot, Env: env}
	if err := Serve(cfg, inputFile(t, ping), io.Discard, io.Discard); err != nil {
		t.Fatal(err)
	}
	if cwd, err := os.Getwd(); err != nil || cwd != releases || env["BBX_CONFIG_DIR"] != "cfg" {
		t.Fatalf("workspace %q %v %v", cwd, env, err)
	}
	missing := filepath.Join(releases, "deleted", "snapshot")
	cfg.Entry = filepath.Join(missing, "bbx-runtime", "bin", "bbx-mcp")
	cfg.Workspace = missing
	if err := Serve(cfg, inputFile(t, ping), io.Discard, io.Discard); !os.IsNotExist(err) {
		t.Fatalf("missing releases: %v", err)
	}
	if err := cfg.detachSnapshot(func(map[string]string) error { return io.ErrUnexpectedEOF }); err != io.ErrUnexpectedEOF {
		t.Fatalf("lost anchor error: %v", err)
	}
}

func TestContractResolution(t *testing.T) {
	target := filepath.Join(t.TempDir(), "bin", "bbx")
	b := newBridge(Config{Env: map[string]string{"BBX_RUNTIME_BIN": target}}, io.Discard, io.Discard)
	ctx := context.Background()
	if _, err := b.runtimeVersion(ctx, target); err == nil {
		t.Fatal("absent probe")
	}
	put(t, target, "CLI placeholder")
	path := manifestPath(target)
	if err := os.MkdirAll(path, 0700); err != nil {
		t.Fatal(err)
	}
	if _, _, err := contractInfo(target); err == nil {
		t.Fatal("manifest directory accepted")
	}
	if err := os.Remove(path); err != nil {
		t.Fatal(err)
	}
	put(t, path, "{")
	if _, err := b.runtimeVersion(ctx, target); err == nil {
		t.Fatal("invalid manifest")
	}
	assertTool(t, b.call(ctx, object{"name": "bbx_status"}), true, "error")
	put(t, path, manifest(" "))
	assertTool(t, b.call(ctx, object{"name": "bbx_status"}), true, "runtime unknown")
	put(t, path, manifest("old"))
	assertTool(t, b.call(ctx, object{"name": "bbx_status"}), true, "MCP_CONTRACT_MISMATCH")
	put(t, path, manifest("new"))
	if got, err := b.runtimeVersion(ctx, target); err != nil || got != "old" {
		t.Fatalf("nonempty cached version %q, %v", got, err)
	}
}

func TestRelativeOverrideUsesLaunchDirectory(t *testing.T) {
	dir := t.TempDir()
	t.Chdir(dir)
	binary := filepath.Join(dir, "bbx")
	put(t, binary, "CLI")
	b := newBridge(Config{Env: map[string]string{"BBX_RUNTIME_BIN": "bbx", "HOME": dir}}, io.Discard, io.Discard)
	got, err := b.runtimeBin()
	if err != nil || got != binary {
		t.Fatalf("runtime %q, want %q: %v", got, binary, err)
	}
}
