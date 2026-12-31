package securityguard

import (
	"encoding/json"
	"maps"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"

	"bbx-go/contracts/policies/guardpolicy"
	"bbx-go/contracts/primitives/runtimeenv"
	"bbx-go/vocab"
)

func TestWorkerRootsContract(t *testing.T) {
	t.Setenv("CODEX_HOME", "")
	data, err := os.ReadFile("../../tests/fixtures/guard_workerroots.json")
	if err != nil {
		t.Fatal(err)
	}
	var f struct {
		Cases []struct {
			Home, Config     string
			CodexHome        string `json:"codex_home"`
			Denied, Readonly []string
		}
	}
	if err = json.Unmarshal(data, &f); err != nil {
		t.Fatal(err)
	}
	for _, tc := range f.Cases {
		denied, err := workerDeniedPaths(tc.Config, tc.Home, tc.CodexHome, "", "", "")
		if err != nil || !slices.Equal(slices.Sorted(maps.Keys(denied)), tc.Denied) {
			t.Fatalf("denied %v, want %v, %v", denied, tc.Denied, err)
		}
		if tc.CodexHome != "" {
			t.Run("environment", func(t *testing.T) {
				t.Setenv("CODEX_HOME", tc.CodexHome)
				roots, err := workerDeniedPaths(tc.Config, tc.Home, "", "", "", "")
				if err != nil || !slices.Equal(slices.Sorted(maps.Keys(roots)), tc.Denied) {
					t.Fatalf("environment roots %v, want %v, %v", roots, tc.Denied, err)
				}
			})
		}
		readonly, err := WorkerReadonlyPaths(tc.Home)
		if err != nil || !slices.Equal(slices.Sorted(maps.Keys(readonly)), tc.Readonly) {
			t.Fatalf("readonly %v %v", readonly, err)
		}
	}
}

// The frozen fixtures describe default roots. An additional Codex home
// protects the policy's entries there without removing the defaults.
func additionalCodexRoots(t *testing.T) []string {
	t.Helper()
	dir, err := filepath.EvalSymlinks(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	t.Setenv("CODEX_HOME", dir)
	var roots []string
	for _, entry := range guardpolicy.GetGuardPolicy().Paths.CodexHomeSensitiveEntries {
		roots = append(roots, filepath.Join(dir, entry))
	}
	return roots
}

func TestApprovalPolicy(t *testing.T) {
	root := t.TempDir()
	settings := filepath.Join(root, vocab.ApprovalPolicyFilename)
	write := func(body string) {
		t.Helper()
		if err := os.WriteFile(settings, []byte(body), 0600); err != nil {
			t.Fatal(err)
		}
	}
	if _, err := WorkerSeatbeltDeniedPaths(nil, nil); err != nil {
		t.Fatal(err)
	}
	for _, sample := range []struct{ input, want string }{
		{strings.Repeat(" ", ApprovalPolicyMaxBytes+1), "too large"},
		{"{", "Invalid approval policy"},
		{`[]`, "deny_roots"}, {`{"deny_roots":[false]}`, "deny_roots"}, {`{"deny_roots":["  "]}`, "deny_roots"},
		{`{"deny_roots":["x\u0000"]}`, "NUL"}, {`{"deny_roots":[],"deny_roots":[]}`, "Invalid approval policy"},
	} {
		write(sample.input)
		if _, err := WorkerSeatbeltDeniedPaths(&root, nil); err == nil || !strings.Contains(err.Error(), sample.want) {
			t.Errorf("expected %s, got %v", sample.want, err)
		}
	}
	write("{}")
	if _, err := WorkerSeatbeltDeniedPaths(&root, nil); err != nil {
		t.Fatal(err)
	}
	write(`{"deny_roots":["~/private","relative"]}`)
	m, err := workerDeniedPaths(root, "/home", "", "/bin/ok", "/repo", "")
	if err != nil {
		t.Fatal(err)
	}
	for _, want := range []string{"/home/private", "/repo/relative", root, filepath.Dir(runtimeenv.ResolvePoolSocketPath(root, ""))} {
		if _, ok := m[want]; !ok {
			t.Errorf("missing denied root %s", want)
		}
	}
	if err := os.Remove(settings); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink("missing", settings); err != nil {
		t.Fatal(err)
	}
	if _, err := localDeniedPaths(root, "", ""); err == nil {
		t.Fatal("symlink policy")
	}
	if err := os.Remove(settings); err != nil {
		t.Fatal(err)
	}
	if err := os.Mkdir(settings, 0700); err != nil {
		t.Fatal(err)
	}
	if _, err := localDeniedPaths(root, "", ""); err == nil || err.Error() != "Approval policy must be a regular file" {
		t.Fatal(err)
	}
	dir, err := os.Open(settings)
	if err != nil {
		t.Fatal(err)
	}
	defer dir.Close()
	if _, err := readDeniedPaths(dir, "", ""); err == nil {
		t.Fatal("ignored I/O error")
	}
}

func TestWorkerCheckoutAndBinary(t *testing.T) {
	parent := t.TempDir()
	root := filepath.Join(parent, vocab.WorktreeRootPrefix+"a")
	sibling := filepath.Join(parent, vocab.WorktreeRootPrefix+"b")
	cwd := filepath.Join(root, vocab.WorkerCWDDir)
	repo := filepath.Join(parent, "repo")
	other := filepath.Join(root, "other")
	for _, path := range []string{cwd, repo, other, sibling} {
		if err := os.MkdirAll(path, 0700); err != nil {
			t.Fatal(err)
		}
	}
	m, err := workerDeniedPaths("", parent, "", "", cwd, repo)
	if err != nil {
		t.Fatal(err)
	}
	if _, ok := m[cwd]; ok {
		t.Error("isolated cwd was denied")
	}
	for _, path := range []string{repo, sibling, other, filepath.Join(root, vocab.ChildWorktreesDir)} {
		if _, ok := m[path]; !ok {
			t.Errorf("missing protected checkout %q", path)
		}
	}
	loop := filepath.Join(parent, "loop")
	if err = os.Symlink("loop", loop); err != nil {
		t.Fatal(err)
	}
	for _, test := range []struct {
		config, home, bin, worker string
		contains                  string
	}{
		{"a\x00", parent, "", "", "lstat: embedded null character in path"}, {"", "bad\x00", "", "", "lstat: embedded null character in path"}, {"", parent, "bad\x00", "", "lstat: embedded null character in path"},
		{parent, parent, filepath.Join(parent, "bin"), "", "pool socket directory"},
		{"", parent, filepath.Join(repo, "binary"), repo, "cannot override"},
		{"", parent, loop, "", "cyclic"}, {"", parent, "", filepath.Join(parent, "missing", "file"), "no such"},
	} {
		if _, err = workerDeniedPaths(test.config, test.home, "", test.bin, cwd, test.worker); err == nil || !strings.Contains(err.Error(), test.contains) {
			t.Errorf("%+v got %v", test, err)
		}
	}
	bad := filepath.Join(parent, vocab.WorktreeRootPrefix+"file")
	if err = os.WriteFile(bad, nil, 0600); err != nil {
		t.Fatal(err)
	}
	if _, err := workerCheckoutDenials(repo, filepath.Join(bad, vocab.WorkerCWDDir)); err == nil {
		t.Fatal("invalid worker directory")
	}
}
