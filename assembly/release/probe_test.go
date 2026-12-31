package release

import (
	"context"
	"encoding/json"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"

	"bbx-go/assembly/defaults"
	"bbx-go/contracts/cli/mcp"
)

func installProbe(t *testing.T, runtime string) string {
	t.Helper()
	bin := filepath.Join(runtime, "bin")
	check(t, os.MkdirAll(bin, 0755))
	entry := filepath.Join(bin, "bbx-mcp")
	check(t, os.Link(peer(t, t.TempDir()), entry))
	return entry
}

func TestStrictProbeTimeout(t *testing.T) {
	for _, raw := range []string{"", "0", "-20", "+20", "001", " 10", "11 ", "12\n13", "1\n\n", "655.1", "1e4", "null", "[60]", "{}", strings.Repeat("9", 50)} {
		if _, err := positiveTimeout([]byte(raw)); err == nil {
			t.Fatalf("accepted %q", raw)
		}
	}
	for _, raw := range []string{"123", "123\n"} {
		if got, err := positiveTimeout([]byte(raw)); err != nil || got != 123 {
			t.Fatal(got, err)
		}
	}
}

func TestTargetPolicySource(t *testing.T) {
	base := workspace(t)
	rt := filepath.Join(base, runtimeBundle)
	check(t, os.MkdirAll(filepath.Join(rt, "bin"), 0700))
	_, err := ReleaseHostTimeout(filepath.Join(rt, "bin", "bbx-mcp"))
	rejected(t, err, "bbx-mcp")
	write(t, base+"/other", "")
	_, err = ReleaseHostTimeout(base + "/other")
	rejected(t, err, "expected bbx-runtime")
	entry := installProbe(t, rt)
	_, err = probeTimeout(t.Context(), rt)
	rejected(t, err, "read-only")
	check(t, sealProbe(rt))
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	_, err = probeTimeout(ctx, rt)
	rejected(t, err, "canceled")
	_, err = ReleaseHostTimeout(entry)
	rejected(t, err, "model-policy")
	check(t, ExportPolicies(rt))
	n, err := ReleaseHostTimeout(entry)
	check(t, err)
	if n != frozen(t).HostTimeout {
		t.Fatal(n)
	}
	check(t, os.Remove(entry))
	check(t, os.Symlink(base+"/other", entry))
	_, err = probeTimeout(t.Context(), rt)
	rejected(t, err, "read-only")
}

// A target whose verification budget rose by one second owns a host budget
// of 6561 seconds even though its three policy files are byte-identical to
// the old publisher's. The baseline contract probe established that value.
func TestPinnedTimeoutCrossesCommit(t *testing.T) {
	base := workspace(t)
	repo, _ := sourceFixture(t, base)
	const target = 6561
	for _, name := range []string{"bbx", "bbx-mcp", "bbx-runtime-hook"} {
		write(t, repo+"/assembly/cmd/"+name+"/main.go", peerSource(t, target))
	}
	o := options(base)
	o.TargetSHA = commit(t, repo)
	write(t, repo+"/assembly/cmd/bbx-mcp/main.go", peerSource(t, frozen(t).HostTimeout))
	root, err := BuildReleaseSnapshot(repo, o.ReleasesDir, o.TargetSHA, true)
	check(t, err)
	rt := root + "/" + runtimeBundle
	config, err := readObject(rt + "/mcp_config.json")
	check(t, err)
	if got := config["mcpServers"].(object)["bbx"].(object)["timeoutSeconds"]; got != target {
		t.Fatal("used the publisher timeout", got)
	}
	hooks, err := readObject(rt + "/hooks.json")
	check(t, err)
	if got := hooks["bbx-runtime-lifecycle"].(object)["Stop"].([]any)[0].(object)["timeout"]; got != defaults.HookTimeoutSec {
		t.Fatal(got)
	}
	_, err = Publish(t.Context(), o, immediateDrain)
	check(t, err)
	// A different, positive number in an otherwise read-only cached snapshot
	// must fail before any launch lock or host pointer changes.
	path := rt + "/mcp_config.json"
	check(t, os.Chmod(path, 0644))
	wire := strings.Replace(contentsOf(t, path), fmt.Sprint(target), fmt.Sprint(target+1), 1)
	write(t, path, wire)
	check(t, os.Chmod(path, 0444))
	_, err = Publish(t.Context(), o, func(string, func() error, int) error { t.Fatal("drained for damaged cache"); return nil })
	rejected(t, err, "mcp_config.json")
	if contentsOf(t, path) != wire {
		t.Fatal("repaired the snapshot")
	}
}

func contentsOf(t *testing.T, path string) string {
	t.Helper()
	data, err := os.ReadFile(path)
	check(t, err)
	return string(data)
}

func TestInvalidProbeNeverSwitches(t *testing.T) {
	base := workspace(t)
	repo, _ := sourceFixture(t, base)
	o := options(base)
	paths := o.links()
	check(t, os.MkdirAll(o.PluginsDir, 0700))
	check(t, os.MkdirAll(o.ReleasesDir, 0700))
	before := pair{"previous", "original-runtime", "original-conductor"}
	check(t, paths.apply(before))
	for _, body := range []string{"fmt.Print(\"1 2\")", "fmt.Print(\"0\")", "fmt.Print(1);panic(\"rejected\")"} {
		write(t, repo+"/assembly/cmd/bbx-mcp/main.go", "package main\nimport \"fmt\"\nfunc main(){"+body+"}\n")
		o.TargetSHA = commit(t, repo)
		_, err := Publish(t.Context(), o, func(string, func() error, int) error { t.Fatal("invalid target drained"); return nil })
		rejected(t, err, "bbx-mcp")
		check(t, paths.verify(before))
		if _, err := os.Lstat(o.ReleasesDir + "/" + o.TargetSHA); !os.IsNotExist(err) {
			t.Fatal("published malformed probe", err)
		}
	}
}

// Verify the real bridge reads target policy data relative to its own
// executable, without inheriting a host override or opening an RPC session.
func TestReleaseBridgeReadsTargetFiles(t *testing.T) {
	base := workspace(t)
	rt := filepath.Join(base, runtimeBundle)
	dir := filepath.Join(rt, "bin")
	check(t, os.MkdirAll(dir, 0700))
	entry := filepath.Join(dir, "bbx-mcp")
	build := exec.CommandContext(t.Context(), "go", "build", "-o", entry, "../cmd/bbx-mcp")
	build.Env = buildEnv()
	_, err := output(build)
	check(t, err)
	check(t, ExportPolicies(rt))
	check(t, sealProbe(rt))
	t.Setenv("BBX_RUNTIME_BIN", filepath.Join(base, "unrelated"))
	t.Setenv("CODEX_HOME", filepath.Join(base, "empty"))
	normal, err := probeTimeout(t.Context(), rt)
	check(t, err)
	if normal != mcp.DefaultTimeouts().HostSec {
		t.Fatalf("base timeout %d", normal)
	}
	// Raising the gate budget must affect the response without rebuilding.
	policy := filepath.Join(rt, "review-policy.json")
	original := contentsOf(t, policy)
	var data object
	check(t, json.Unmarshal([]byte(original), &data))
	gate := data["preflight"].(object)["gate_execution"].(object)
	gate["queue_timeout_sec"] = normal + 1
	changed, err := json.Marshal(data)
	check(t, err)
	write(t, policy, string(changed))
	adjusted, err := probeTimeout(t.Context(), rt)
	check(t, err)
	if adjusted <= normal {
		t.Fatalf("ignored gate budget: %d to %d", normal, adjusted)
	}
	write(t, policy, original)
	for _, name := range []string{"model-policy.json", "review-policy.json", "guard-policy.json"} {
		path := filepath.Join(rt, name)
		saved := contentsOf(t, path)
		write(t, path, "{}")
		_, err = probeTimeout(t.Context(), rt)
		rejected(t, err, "target MCP timeout")
		_, _, err = targetPolicy(rt)
		rejected(t, err, "policy")
		write(t, path, saved)
	}
	check(t, os.Rename(policy, base+"/external"))
	check(t, os.Symlink(base+"/external", policy))
	_, err = probeTimeout(t.Context(), rt)
	rejected(t, err, "regular release policy")
	check(t, os.Rename(dir, base+"/external-bin"))
	check(t, os.Symlink(base+"/external-bin", dir))
	_, err = probeTimeout(t.Context(), rt)
	rejected(t, err, "read-only")
}
