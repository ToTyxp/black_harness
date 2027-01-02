package release

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io/fs"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"

	"bbx-go/contracts/cli/mcp"
	"bbx-go/contracts/policies/guardpolicy"
	"bbx-go/contracts/policies/modelpolicy"
	"bbx-go/contracts/policies/reviewpolicy"
	"bbx-go/contracts/primitives/atomicio"
	"bbx-go/contracts/primitives/runtimeenv"
)

func check(t *testing.T, err error) {
	t.Helper()
	if err != nil {
		t.Fatal(err)
	}
}

func rejected(t *testing.T, err error, reason string) {
	t.Helper()
	if err == nil || !strings.Contains(err.Error(), reason) {
		t.Fatalf("wanted %q in error, got %v", reason, err)
	}
}

func workspace(t *testing.T) string {
	t.Helper()
	root := runtimeenv.ResolvePath(t.TempDir())
	t.Cleanup(func() { check(t, atomicio.RemoveTreeOwned(root)) })
	t.Setenv("BBX_CONFIG_DIR", root+"/cfg")
	t.Setenv("BBX_SMOKE_TMPDIR", root)
	return root
}

func write(t *testing.T, path, text string) {
	t.Helper()
	check(t, os.MkdirAll(filepath.Dir(path), 0755))
	check(t, os.WriteFile(path, []byte(text), 0644))
}

func fixtureGit(t *testing.T, dir string, args ...string) string {
	t.Helper()
	out, err := git(dir, args...)
	check(t, err)
	return strings.TrimSpace(string(out))
}

func commit(t *testing.T, repo string) string {
	t.Helper()
	fixtureGit(t, repo, "add", ".")
	fixtureGit(t, repo, "-c", "user.name=fixture", "-c", "user.email=test@example.invalid", "commit", "-qm", "fixture")
	return fixtureGit(t, repo, "rev-parse", "HEAD")
}

type releaseCase struct {
	Bundles, Tools           []string
	Version                  string
	HookTimeout, HostTimeout int
}

func frozen(t *testing.T) releaseCase {
	t.Helper()
	var fixture struct{ Cases []releaseCase }
	data, err := os.ReadFile("../../tests/fixtures/release.json")
	check(t, err)
	check(t, json.Unmarshal(data, &fixture))
	if len(fixture.Cases) != 1 {
		t.Fatal("missing frozen release")
	}
	return fixture.Cases[0]
}

// Build real Go executables in an isolated Git checkout. They have no network,
// model client or host plugin capability. Only the publisher exports policies.
func sourceFixture(t *testing.T, base string) (string, string) {
	t.Helper()
	repo := base + "/repo"
	write(t, repo+"/go.mod", "module example.org/fixture\n\ngo 1.25.0\n")
	check(t, os.CopyFS(repo+"/boxes/conductor", os.DirFS("../../boxes/conductor")))
	for _, name := range append(binaries(), "bbx-git-hook") {
		write(t, repo+"/assembly/cmd/"+name+"/main.go", "package main\nfunc main(){}\n")
	}
	write(t, repo+"/assembly/cmd/bbx-mcp/main.go", peerSource(t, frozen(t).HostTimeout))
	exporter := fmt.Sprintf("package main\nimport(\"os\";\"path/filepath\")\nfunc main(){\n"+
		"if len(os.Args)!=3 || os.Args[1]!=\"--write-policy-dir\"{os.Exit(1)}\n"+
		"for name,data:=range map[string]string{\"model-policy.json\":%q,\"review-policy.json\":%q,\"guard-policy.json\":%q}{"+
		"if err:=os.WriteFile(filepath.Join(os.Args[2],name),[]byte(data),0600);err!=nil{os.Exit(2)}}}\n",
		modelpolicy.DefaultJSON, reviewpolicy.DefaultJSON, guardpolicy.DefaultJSON)
	write(t, repo+"/assembly/cmd/bbx-release/main.go", exporter)
	fixtureGit(t, repo, "init", "-qb", "main")
	return repo, commit(t, repo)
}

func TestReleaseContract(t *testing.T) {
	f := frozen(t)
	got := []string{}
	for _, name := range mcp.ExposedSubcommands() {
		got = append(got, mcp.ToolName(name))
	}
	if !slices.Equal(got, f.Tools) || !slices.Equal([]string{runtimeBundle, conductorBundle}, f.Bundles) {
		t.Fatal(got, f)
	}
	base := workspace(t)
	repo, sha := sourceFixture(t, base)
	check(t, os.Remove(repo+"/boxes/conductor/agents/bbx-scout.md"))
	replacement := commit(t, repo)
	fixtureGit(t, repo, "replace", sha, replacement)
	releases := base + "/releases"
	dir, err := BuildReleaseSnapshot(repo, releases, sha, true)
	check(t, err)
	if dir != releases+"/"+sha {
		t.Fatal(dir)
	}
	check(t, ValidateReleaseSnapshot(dir))
	check(t, ValidateReleaseSnapshot(dir+"/"))
	rt := dir + "/bbx-runtime"
	plugin, err := readObject(rt + "/plugin.json")
	check(t, err)
	hooks, err := readObject(rt + "/hooks.json")
	check(t, err)
	stop := hooks["bbx-runtime-lifecycle"].(object)["Stop"].([]any)[0].(object)
	config, err := readObject(rt + "/mcp_config.json")
	check(t, err)
	server := config["mcpServers"].(object)["bbx"].(object)
	args, _ := server["args"].([]any)
	if plugin["version"] != f.Version || stop["timeout"] != f.HookTimeout || server["timeoutSeconds"] != f.HostTimeout ||
		server["command"] != "/usr/bin/env" || !slices.Equal(args, []any{"${PLUGIN_ROOT}/bin/bbx-mcp"}) {
		t.Fatal(plugin, stop, server)
	}
	if other, err := BuildReleaseSnapshot(repo, releases, sha, false); err != nil || other != dir {
		t.Fatal(other, err)
	}
	_, err = BuildReleaseSnapshot(repo, base+"/local", sha, false)
	rejected(t, err, "bbx-scout.md")
	if stages, _ := filepath.Glob(base + "/local/.staging-*"); len(stages) != 0 {
		t.Fatal("staging not cleaned", stages)
	}
	check(t, os.Chmod(rt+"/bin/bbx", 0444))
	_, err = BuildReleaseSnapshot(repo, releases, sha, true)
	rejected(t, err, "non-executable")
}

func TestBuildErrors(t *testing.T) {
	base := workspace(t)
	dir := base + "/releases"
	sha := strings.Repeat("a", 40)
	_, err := BuildReleaseSnapshot(base, dir, "HEAD", true)
	rejected(t, err, "")
	write(t, base+"/file", "block")
	_, err = BuildReleaseSnapshot(base, base+"/file", sha, true)
	rejected(t, err, "")
	check(t, os.Mkdir(dir, 0755))
	lock := dir + "/.build-" + sha + ".lock"
	check(t, os.Symlink(base+"/file", lock))
	_, err = BuildReleaseSnapshot(base, dir, sha, true)
	rejected(t, err, "")
	check(t, os.Remove(lock))
	_, err = BuildReleaseSnapshot(base, dir, sha, true)
	rejected(t, err, "does not exist")
	check(t, os.Chmod(dir, 0555))
	_, err = BuildReleaseSnapshot(base, dir, sha, false)
	rejected(t, err, ".staging-")
	check(t, os.Chmod(dir, 0755))
	rejected(t, extractArchive(base, sha, dir), "git")
	rejected(t, unpack(nil, dir), "zip")
	rejected(t, stageSnapshot(t.Context(), base, dir), "bbx-conductor")
	write(t, base+"/boxes/conductor/plugin.json", "{}")
	rejected(t, stageSnapshot(t.Context(), base, dir), "go")
	write(t, base+"/boxes/posthoc_steward/file", "retired")
	rejected(t, stageSnapshot(t.Context(), base, dir), "legacy")
	_, err = publishSnapshot(base+"/missing", base+"/target")
	rejected(t, err, "")
}

func TestFinishFailures(t *testing.T) {
	base := workspace(t)
	rejected(t, finishSnapshot(t.Context(), base, base+"/empty", base+"/missing"), "")
	write(t, base+"/not-directory", "x")
	rejected(t, installCommands(base, base+"/not-directory"), "")
	repo, _ := sourceFixture(t, base)
	out := base + "/out"
	check(t, compile(context.Background(), repo, out))
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	rejected(t, finishSnapshot(ctx, repo, base+"/cancel", out), "canceled")
	meta := base + "/meta"
	write(t, meta+"/bbx-runtime/contracts", "block")
	rejected(t, finishSnapshot(t.Context(), repo, meta, out), "contracts")
	bad := base + "/bad"
	rejected(t, finishSnapshot(t.Context(), repo, base+"/no-work", out), ".build")
	check(t, os.Mkdir(bad, 0700))
	check(t, os.Mkdir(bad+"/.build", 0700))
	check(t, os.Symlink(out, bad+"/alias"))
	rejected(t, finishSnapshot(t.Context(), repo, bad, out), "Non-regular")
	rejected(t, freeze(base)("", nil, fs.ErrPermission), "permission")
}

func TestPolicyAndMetadata(t *testing.T) {
	base := workspace(t)
	rejected(t, ExportPolicies(base+"/missing"), "model-policy")
	rejected(t, writeMetadata(base), "non-executable")
	installProbe(t, base)
	rejected(t, writeMetadata(base), "model-policy")
	write(t, base+"/model-policy.json", modelpolicy.DefaultJSON)
	_, _, err := targetPolicy(base)
	rejected(t, err, "review-policy")
	write(t, base+"/review-policy.json", reviewpolicy.DefaultJSON)
	_, _, err = targetPolicy(base)
	rejected(t, err, "guard-policy")
	check(t, ExportPolicies(base))
	check(t, os.Mkdir(base+"/plugin.json", 0700))
	rejected(t, writeMetadata(base), "plugin.json")
	check(t, os.Remove(base+"/plugin.json"))
	var policy map[string]any
	check(t, json.Unmarshal([]byte(reviewpolicy.DefaultJSON), &policy))
	gate := policy["preflight"].(object)["gate_execution"].(object)
	gate["queue_timeout_sec"] = frozen(t).HostTimeout + 1
	changed, err := json.Marshal(policy)
	check(t, err)
	write(t, base+"/review-policy.json", string(changed))
	timeout, err := localHostTimeout(base)
	check(t, err)
	if timeout <= frozen(t).HostTimeout {
		t.Fatal("lost target gate budget", timeout)
	}
	write(t, base+"/invalid", "{}")
	_, err = readObject(base + "/invalid")
	rejected(t, err, "non-empty")
	write(t, base+"/invalid", "{\"duplicate\":1,\"duplicate\":2}")
	_, err = readObject(base + "/invalid")
	rejected(t, err, "Duplicate")
}

func TestConductorManifest(t *testing.T) {
	root := workspace(t)
	rules := guardpolicy.Default().HostConfirmation.ReleaseRuleFiles
	for _, name := range conductorAssets() {
		write(t, root+"/"+name, "{}")
	}
	rejected(t, validateConductor(root, rules), "non-empty")
	write(t, root+"/plugin.json", "{\"name\":\"bbx-conductor\"}")
	rejected(t, validateConductor(root, rules), "rules")
	write(t, root+"/rules/wrong", "")
	rejected(t, validateConductor(root, rules), "exactly")
	write(t, root+"/rules/second", "")
	write(t, root+"/rules/third", "")
	rejected(t, validateConductor(root, rules), "Unexpected")
}

type missingEntry struct{ fs.DirEntry }

func (missingEntry) Info() (fs.FileInfo, error) { return nil, fs.ErrNotExist }

func TestSnapshotEntries(t *testing.T) {
	root := workspace(t)
	if !errors.Is(validateEntry("", missingEntry{}, nil), fs.ErrNotExist) {
		t.Fatal("ignored vanished file")
	}
	rejected(t, ValidateReleaseSnapshot(root+"/missing"), "")
	rejected(t, ValidateReleaseSnapshot(root), "Writable")
	write(t, root+"/wrong.py", "")
	check(t, os.Chmod(root+"/wrong.py", 0444))
	check(t, os.Chmod(root, 0555))
	rejected(t, ValidateReleaseSnapshot(root), "wrong.py")
	rejected(t, ValidateReleaseSnapshot(root+"/wrong.py"), "wrong.py")
	check(t, os.Chmod(root, 0755))
	check(t, os.Remove(root+"/wrong.py"))
	write(t, root+"/file", "")
	check(t, os.Chmod(root+"/file", 0444))
	rejected(t, ValidateReleaseSnapshot(root+"/file"), "")
	check(t, os.Symlink("file", root+"/link"))
	check(t, os.Chmod(root, 0555))
	rejected(t, ValidateReleaseSnapshot(root), "Non-regular")
	check(t, os.Chmod(root, 0755))
	check(t, os.Remove(root+"/link"))
	check(t, os.Chmod(root, 0555))
	rejected(t, ValidateReleaseSnapshot(root), "Expected only")
}

func TestMetadataMismatch(t *testing.T) {
	root := workspace(t)
	rt := root + "/" + runtimeBundle
	check(t, os.Mkdir(root+"/"+conductorBundle, 0700))
	for _, name := range binaries() {
		if name == "bbx-mcp" {
			installProbe(t, rt)
		} else {
			write(t, rt+"/bin/"+name, "fixture")
		}
	}
	for _, hook := range hookFiles() {
		write(t, rt+"/"+hook, "fixture")
	}
	check(t, filepath.WalkDir(root, freeze(root)))
	rejected(t, ValidateReleaseSnapshot(root), "model-policy")
	check(t, os.Chmod(rt, 0755))
	check(t, ExportPolicies(rt))
	check(t, os.Chmod(rt+"/model-policy.json", 0444))
	check(t, os.Chmod(rt+"/guard-policy.json", 0444))
	check(t, os.Chmod(rt+"/review-policy.json", 0444))
	check(t, os.Chmod(rt, 0555))
	rejected(t, ValidateReleaseSnapshot(root), "")
	check(t, os.Chmod(rt, 0755))
	check(t, writeMetadata(rt))
	write(t, rt+"/mcp_config.json", "{\"mcpServers\":{}}")
	check(t, filepath.WalkDir(root, freeze(root)))
	rejected(t, ValidateReleaseSnapshot(root), "mcp_config.json")
}

func TestRejectAdditionalReleaseFiles(t *testing.T) {
	root := workspace(t)
	check(t, os.CopyFS(root+"/"+conductorBundle, os.DirFS("../../boxes/conductor")))
	rt := root + "/" + runtimeBundle
	for _, name := range binaries() {
		if name == "bbx-mcp" {
			installProbe(t, rt)
		} else {
			write(t, rt+"/bin/"+name, "fixture")
		}
	}
	for _, hook := range hookFiles() {
		write(t, rt+"/"+hook, "fixture")
	}
	check(t, ExportPolicies(rt))
	check(t, writeMetadata(rt))
	write(t, rt+"/extra", "unlisted runtime file")
	check(t, filepath.WalkDir(root, freeze(root)))
	rejected(t, ValidateReleaseSnapshot(root), "Unexpected release entry: bbx-runtime/extra")
	check(t, os.Chmod(rt, 0755))
	check(t, os.Remove(rt+"/extra"))
	check(t, os.Chmod(rt, 0555))
	check(t, ValidateReleaseSnapshot(root))
	conductor := root + "/" + conductorBundle
	check(t, os.Chmod(conductor, 0755))
	check(t, os.Mkdir(conductor+"/other", 0555))
	check(t, os.Chmod(conductor, 0555))
	rejected(t, ValidateReleaseSnapshot(root), "bbx-conductor/other")
	check(t, os.Chmod(conductor, 0755))
	check(t, os.Remove(conductor+"/other"))
	check(t, os.Chmod(conductor+"/agents", 0755))
	check(t, os.Remove(conductor+"/agents/bbx-scout.md"))
	check(t, os.Chmod(conductor+"/agents", 0555))
	check(t, os.Chmod(conductor, 0555))
	rejected(t, ValidateReleaseSnapshot(root), "bbx-scout.md")
}
