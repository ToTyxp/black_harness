package securityguard

import (
	"encoding/json"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"

	"bbx-go/contracts/ports/guard"
	"bbx-go/contracts/primitives/pathrules"
	"bbx-go/contracts/primitives/runtimeenv"
	"bbx-go/vocab"
)

func TestBranchGitContract(t *testing.T) {
	raw, err := os.ReadFile("../../tests/fixtures/guard_gitpolicy.json")
	if err != nil {
		t.Fatal(err)
	}
	var f struct {
		Cases []struct{ Command, Mode, Reason string }
	}
	if err = json.Unmarshal(raw, &f); err != nil {
		t.Fatal(err)
	}
	context := BranchCommand{Boundary: "/repo", Paths: ProtectedPaths{Home: "/home"}, BaseRef: vocab.MainRef, Scope: BranchWriteScope{Protect: []string{"keep/**"}}}
	for _, tc := range f.Cases {
		context.Mode = tc.Mode
		parsed := parsedMerge(t, tc.Command, context.Boundary)
		if got, err := BranchGitDenial(parsed, context); err != nil || got != tc.Reason {
			t.Errorf("%s: %q %v; want %q", tc.Command, got, err, tc.Reason)
		}
	}
	for _, command := range []string{"git -C .. log", "git add --bad", "git add ./bad\x00"} {
		parsed := parsedMerge(t, command, context.Boundary)
		if got, err := BranchGitDenial(parsed, context); err == nil {
			t.Errorf("%q got %q, want error", command, got)
		}
	}
	context.Boundary = "/"
	context.Scope.Role = guard.RoleDeputy
	if reason, err := inspectGitOperands(context, "add", "/", []string{"."}, true); reason != "" || err != nil {
		t.Fatal(reason, err)
	}
}

func TestGitMergeMetadata(t *testing.T) {
	for _, row := range [][]string{nil, {"other", "filter", "unset", "name", "merge", "text"}, {"name", "filter", "set", "name", "merge", "text"}, {"name", "filter", "unset", "name", "merge", "external"}} {
		if err := validateMergeAttributes([]string{"name"}, row); err == nil {
			t.Errorf("accepted %v", row)
		}
	}
	oid := strings.Repeat("1", 40)
	for _, out := range [][]string{nil, {"bad"}, {oid, "missing"}, {oid, "key\t"}} {
		if _, _, err := parseMergeTree(out); err == nil {
			t.Errorf("accepted %v", out)
		}
	}
	if got, conflicts, err := parseMergeTree([]string{oid, "key\tname\tfile"}); got != oid || err != nil || !slices.Equal(conflicts, []string{"name\tfile"}) {
		t.Fatal(got, conflicts, err)
	}
	dir := t.TempDir()
	if _, err := createMergeStore(dir, "x\n"); err == nil {
		t.Fatal("multiline object folder")
	}
	file := filepath.Join(dir, "f")
	if err := os.WriteFile(file, nil, 0600); err != nil {
		t.Fatal(err)
	}
	if _, err := createMergeStore(file, "x"); err == nil {
		t.Fatal("regular file as directory")
	}
	if err := populateMergeStore(file, "x"); err == nil {
		t.Fatal("unavailable store")
	}
	locked := t.TempDir()
	if err := os.Chmod(locked, 0500); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		if err := os.Chmod(locked, 0700); err != nil {
			t.Fatal(err)
		}
	})
	if _, err := createMergeStore(locked, "x"); err == nil {
		t.Fatal("read-only store")
	}
	m := mergeInspection{probe: gitProbe{dir: filepath.Join(dir, "missing")}}
	if err := m.checkAttributes(flagSet("x"), ""); err == nil {
		t.Fatal("missing checkout")
	}
	if _, err := m.simulate("x", nil, nil); err == nil {
		t.Fatal("missing Git directory")
	}
	if out := m.read("status"); out != nil {
		t.Fatal(out)
	}
	if _, err := gitMergeChangedPaths(dir, nil, vocab.MainRef, nil); err == nil {
		t.Fatal("missing .git")
	}
}

func newGitBranches(t *testing.T) string {
	t.Helper()
	dir := mergeFixture(t)
	t.Setenv("HOME", t.TempDir())
	t.Setenv("XDG_CACHE_HOME", t.TempDir())
	invokeFixtureGit(t, dir, "config", "user.name", "BBX")
	invokeFixtureGit(t, dir, "config", "user.email", "bbx@example.invalid")
	writeBranchFile(t, dir, "base", "common")
	invokeFixtureGit(t, dir, "switch", "-qc", "main")
	writeBranchFile(t, dir, "topic", "on main")
	invokeFixtureGit(t, dir, "switch", "-q", "feat/test")
	writeBranchFile(t, dir, "feature", "on feature")
	return dir
}

func writeBranchFile(t *testing.T, dir, name, value string) {
	t.Helper()
	if err := os.WriteFile(filepath.Join(dir, name), []byte(value), 0600); err != nil {
		t.Fatal(err)
	}
	invokeFixtureGit(t, dir, "add", "--", name)
	invokeFixtureGit(t, dir, "commit", "-qm", "fixture")
}

func TestMergeHistoryAndHooks(t *testing.T) {
	unborn := mergeFixture(t)
	if _, err := gitMergeChangedPaths(unborn, []string{"main"}, vocab.MainRef, nil); err == nil {
		t.Fatal("unborn HEAD")
	}
	dir := newGitBranches(t)
	m := mergeInspection{probe: gitProbe{dir: dir}}
	if line := m.text("ls-files", "-z"); line != "" || m.err == nil {
		t.Fatal(line, m.err)
	}
	m.err = nil
	if _, err := m.preview(nil, "refs/heads/absent"); err == nil {
		t.Fatal("missing base")
	}
	if _, err := gitMergeChangedPaths(dir, []string{"--continue"}, vocab.MainRef, nil); err == nil || err.Error() != mergeHeadFailure {
		t.Fatal(err)
	}
	for _, name := range []string{"bad", strings.TrimSpace(invokeFixtureGit(t, dir, "rev-parse", "HEAD"))} {
		if err := os.WriteFile(filepath.Join(dir, ".git", "MERGE_HEAD"), []byte(name), 0600); err != nil {
			t.Fatal(err)
		}
		if _, err := gitMergeChangedPaths(dir, []string{"--continue"}, vocab.MainRef, nil); err == nil || err.Error() != mergeHeadFailure {
			t.Fatal(name, err)
		}
	}
	if err := os.WriteFile(filepath.Join(dir, ".git", "MERGE_HEAD"), []byte(invokeFixtureGit(t, dir, "rev-parse", "main")), 0600); err != nil {
		t.Fatal(err)
	}
	if _, err := gitMergeChangedPaths(dir, []string{"--continue"}, vocab.MainRef, nil); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, ".git", "MERGE_AUTOSTASH"), nil, 0600); err != nil {
		t.Fatal(err)
	}
	if _, err := gitMergeChangedPaths(dir, []string{"--abort"}, vocab.MainRef, nil); err == nil || !strings.Contains(err.Error(), "autostash") {
		t.Fatal(err)
	}
	invokeFixtureGit(t, dir, "config", "merge.autoStash", "true")
	if _, err := gitMergeChangedPaths(dir, []string{"main"}, vocab.MainRef, nil); err == nil || !strings.Contains(err.Error(), "configuration") {
		t.Fatal(err)
	}
	invokeFixtureGit(t, dir, "config", "branch.feat/test.mergeOptions", "--no-edit")
	if _, err := gitMergeChangedPaths(dir, []string{"main"}, vocab.MainRef, nil); err == nil || !strings.Contains(err.Error(), "merge options") {
		t.Fatal(err)
	}
}

func TestMergeAttributesAndWritableStore(t *testing.T) {
	dir := newGitBranches(t)
	m := mergeInspection{probe: gitProbe{dir: dir}}
	if _, err := m.simulate("missing", flagSet("base"), []string{""}); err == nil {
		t.Fatal("invalid merge target")
	}
	if err := m.inspectResult("HEAD", []string{"generated"}, flagSet("base"), []string{""}); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, ".gitattributes"), []byte("* filter=external\n"), 0600); err != nil {
		t.Fatal(err)
	}
	if err := m.inspectResult("HEAD", []string{"generated"}, flagSet("base"), []string{""}); err == nil {
		t.Fatal("generated external path")
	}
	for _, args := range [][]string{{"main"}, {"--abort"}} {
		if _, err := gitMergeChangedPaths(dir, args, vocab.MainRef, nil); err == nil || !strings.Contains(err.Error(), "External Git") {
			t.Fatal(args, err)
		}
	}
}

func TestGitReservation(t *testing.T) {
	dir := newGitBranches(t)
	scope, err := pathrules.CompileScope([]string{"pending"}, true)
	if err != nil {
		t.Fatal(err)
	}
	ctx := BranchCommand{Boundary: dir, Mode: "child_wt", BaseRef: vocab.MainRef, Scope: BranchWriteScope{Reserved: []pathrules.Scope{scope}}}
	cmd := parsedMerge(t, "git commit -m message", dir)
	if reason, err := BranchGitDenial(cmd, ctx); reason != "" || err != nil {
		t.Fatal(reason, err)
	}
	if err := os.WriteFile(filepath.Join(dir, "pending"), nil, 0600); err != nil {
		t.Fatal(err)
	}
	invokeFixtureGit(t, dir, "add", "pending")
	if reason, err := BranchGitDenial(cmd, ctx); reason == "" || err != nil {
		t.Fatal(reason, err)
	}
}

func TestMergeProbeFailures(t *testing.T) {
	dir := newGitBranches(t)
	m := mergeInspection{probe: gitProbe{dir: dir}}
	cache, err := runtimeenv.ResolveCacheDir("bbx-guard", nil)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(filepath.Dir(cache), 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(cache, nil, 0600); err != nil {
		t.Fatal(err)
	}
	if _, err := m.simulate("main", nil, nil); err == nil {
		t.Fatal("non-directory cache accepted")
	}
	m.probe.objectDirectory = cache
	if _, err := m.runMergeTree("main", "objects", nil, nil); err == nil {
		t.Fatal("invalid object store accepted")
	}
	m.probe.objectDirectory = ""
	if _, err := m.inspectMergeTree([]string{strings.Repeat("0", 40)}, nil, nil); err == nil {
		t.Fatal("missing tree accepted")
	}
	fresh := mergeInspection{probe: gitProbe{dir: dir}}
	tree := strings.TrimSpace(invokeFixtureGit(t, dir, "rev-parse", "main^{tree}"))
	if _, err := fresh.inspectMergeTree([]string{tree}, flagSet("base"), []string{"--source=missing"}); err == nil {
		t.Fatal("unknown attribute source accepted")
	}
}

func TestConflictingMergePaths(t *testing.T) {
	dir := newGitBranches(t)
	writeBranchFile(t, dir, "topic", "conflicting addition")
	before := invokeFixtureGit(t, dir, "status", "--porcelain")
	paths, err := gitMergeChangedPaths(dir, []string{"main"}, vocab.MainRef, nil)
	if err != nil || !slices.Contains(paths, "topic") {
		t.Fatalf("merge conflict paths %v, %v", paths, err)
	}
	if after := invokeFixtureGit(t, dir, "status", "--porcelain"); before != after {
		t.Fatalf("inspection changed work tree %q -> %q", before, after)
	}
}
