package worktree_occ

import (
	"fmt"
	"os"
	"os/exec"
	"slices"
	"strings"
	"testing"

	"bbx-go/contracts/ports/worktree"
)

func TestOCCDelegateScope(t *testing.T) {
	fixture, err := ReadJSON("../../tests/fixtures/occdelegatescope.json")
	leaseOK(t, err)
	cases := leaseList(fixture["cases"])
	if len(cases) != 5 {
		t.Fatal("missing shape tests")
	}
	for _, raw := range cases {
		c := leaseObject(raw)
		got, err := delegationPatterns(leaseScope(c["patterns"]), "SCOPE_SHRINK_DENIED")
		if c["error"] != nil {
			if e := leaseCode(t, err, leaseText(c["error"])); e.Message != c["message"] {
				t.Fatal(e)
			}
		} else if err != nil || !slices.Equal(got, leaseScope(c["result"])) {
			t.Fatal(got, err)
		}
	}
	repo, git := delegationRepo(t)
	base := git("rev-parse", "HEAD")
	leaseOK(t, os.Mkdir(repo+"/src", 0700))
	leaseOK(t, os.WriteFile(repo+"/src/main", []byte("a"), 0600))
	git("add", "src/main")
	git("commit", "-qm", "subject")
	tip := git("rev-parse", "HEAD")
	git("update-index", "--assume-unchanged", "src/main")
	leaseOK(t, os.WriteFile(repo+"/src/private", nil, 0600))
	dirty, err := delegationDirty(repo, tip)
	if err != nil || !slices.Equal(dirty, []string{"src/main", "src/private"}) {
		t.Fatal(dirty, err)
	}
	lease := worktree.DelegationLease{BaseSHA: base}
	leaseOK(t, checkDelegatedFiles(repo, tip, lease, []string{"src/**"}, dirty))
	leaseCode(t, checkDelegatedFiles(repo, tip, lease, []string{"src/main"}, dirty), "SCOPE_SHRINK_DENIED")
	_, err = delegationDirty(repo, base)
	leaseCode(t, err, "BRANCH_CAS_FAILED")
	lease.BaseSHA = tip
	leaseCode(t, checkDelegatedFiles(repo, base, lease, []string{"src/**"}, nil), "BRANCH_CAS_FAILED")
	if err := checkDelegatedFiles(repo, "missing", lease, nil, nil); err == nil {
		t.Fatal("bad revision accepted")
	}
	leaseOK(t, os.Symlink("../outside", repo+"/src/link"))
	git("add", "src/link")
	git("commit", "-qm", "symlink")
	leaseCode(t, checkDelegatedFiles(repo, git("rev-parse", "HEAD"), lease, []string{"src/**"}, nil), "SCOPE_SHRINK_DENIED")
}

func TestOCCDelegateGitErrors(t *testing.T) {
	repo := t.TempDir()
	if _, err := delegationDirty(repo+"/missing", "missing"); err == nil {
		t.Fatal("invalid checkout")
	}
	if _, err := delegationStatus(repo, "missing", nil); err == nil {
		t.Fatal("invalid status")
	}
	init := exec.Command("git", "init", "-q", repo)
	init.Env = []string{"HOME=" + repo, "TMPDIR=" + repo, "GIT_CONFIG_NOSYSTEM=1", "PATH=" + os.Getenv("PATH")}
	leaseOK(t, init.Run())
	if _, err := delegationStatus(repo, "missing", nil); err == nil {
		t.Fatal("unborn HEAD")
	}
}

func TestOCCNarrowScope(t *testing.T) {
	valid := []string{"src/**"}
	narrow := []string{"src/item"}
	ok, err := narrowerScope(narrow, valid)
	if err != nil || !ok {
		t.Fatal(ok, err)
	}
	var large []string
	for i := range 12 {
		large = append(large, fmt.Sprintf("d/%d*%s", i, strings.Repeat("a", 200)))
	}
	for _, pair := range [][2][]string{{{"../x"}, valid}, {valid, {"../x"}}, {large, large}} {
		_, err := narrowerScope(pair[0], pair[1])
		leaseCode(t, err, "SCOPE_SHRINK_DENIED")
	}
	state := NewState(t.TempDir(), "workspace")
	cases := leaseIndexCases(t)
	run := leaseObject(leaseObject(cases[1])["run"])
	leaseOK(t, state.SaveRun(run))
	target := leaseText(run["target_ref"])
	leaseOK(t, requireWorkerCoverage(state, target, valid))
	leaseCode(t, requireWorkerCoverage(state, target, narrow), "SCOPE_SHRINK_DENIED")
	if err := requireWorkerCoverage(state, target, []string{"../x"}); err == nil {
		t.Fatal("invalid scope")
	}
	broken := NewState(t.TempDir(), "workspace")
	leaseOK(t, os.Symlink(broken.Common, broken.Root))
	leaseCode(t, requireWorkerCoverage(broken, target, nil), "BAD_STATE_PATH")
}
