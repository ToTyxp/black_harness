package worktree_occ

import (
	"os"
	"os/exec"
	"reflect"
	"slices"
	"strings"
	"testing"

	"bbx-go/contracts/ports/worktree"
)

func TestOCCDelegationPlan(t *testing.T) {
	fixture, err := ReadJSON("../../tests/fixtures/occdelegateplan.json")
	leaseOK(t, err)
	cases := leaseList(fixture["cases"])
	if len(cases) != 7 {
		t.Fatal("missing lock-value fixtures")
	}
	for _, raw := range cases {
		c := leaseObject(raw)
		got, err := lockValue(leaseText(c["raw"]))
		if c["error"] != nil {
			leaseCode(t, err, leaseText(c["error"]))
		} else if err != nil || got != c["value"] {
			t.Fatalf("%q => %q %v", c["raw"], got, err)
		}
	}
	patterns, err := delegationPatterns([]string{"src/**", "api", "src/**"}, "INVALID_SCOPE")
	if err != nil || !slices.Equal(patterns, []string{"src/**", "api"}) {
		t.Fatal(patterns, err)
	}
	_, err = delegationPatterns([]string{"../escape"}, "INVALID_SCOPE")
	leaseCode(t, err, "INVALID_SCOPE")
	if ref := DraftRef(worktree.DelegationLease{DelegationID: "key"}); ref != "refs/bbx/drafts/key" {
		t.Fatal(ref)
	}
}

func delegationRepo(t *testing.T) (string, func(...string) string) {
	t.Helper()
	dir := t.TempDir()
	cmd := func(args ...string) string {
		t.Helper()
		git := exec.Command("git", args...)
		git.Dir = dir
		git.Env = []string{"HOME=" + dir, "TMPDIR=" + dir, "GIT_CONFIG_NOSYSTEM=1", "PATH=" + os.Getenv("PATH"), "GIT_AUTHOR_NAME=Fixture", "GIT_AUTHOR_EMAIL=fixture@example.invalid", "GIT_COMMITTER_NAME=Fixture", "GIT_COMMITTER_EMAIL=fixture@example.invalid"}
		raw, err := git.CombinedOutput()
		if err != nil {
			t.Fatalf("git %v: %v %s", args, err, raw)
		}
		return strings.TrimSpace(string(raw))
	}
	cmd("init", "-q")
	cmd("commit", "-q", "--allow-empty", "-m", "base")
	return dir, cmd
}

func TestOCCTouchedHistory(t *testing.T) {
	root, cmd := delegationRepo(t)
	base := cmd("rev-parse", "HEAD")
	leaseOK(t, os.WriteFile(root+"/intermediate", []byte("draft"), 0600))
	cmd("add", "intermediate")
	cmd("commit", "-q", "-m", "create")
	cmd("rm", "-q", "intermediate")
	cmd("commit", "-q", "-m", "remove")
	tip := cmd("rev-parse", "HEAD")
	got, err := Touched(root, base, tip, []string{"current", "current"})
	if err != nil || !reflect.DeepEqual(got, []string{"current", "intermediate"}) {
		t.Fatal(got, err)
	}
	_, err = Touched(root, tip, base, nil)
	leaseCode(t, err, "BRANCH_CAS_FAILED")
	if _, err = Touched(root, "unknown", base, nil); err == nil {
		t.Fatal("unresolved base accepted")
	}
	if _, err = touchedHistory(root, base, "missing", nil); err == nil {
		t.Fatal("unreadable history accepted")
	}
}
