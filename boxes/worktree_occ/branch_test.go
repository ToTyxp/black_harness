package worktree_occ

import (
	"crypto/sha256"
	"encoding/hex"
	"math"
	"os"
	"path/filepath"
	"testing"
	"time"

	"bbx-go/contracts/policies/modelpolicy"
	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/ports/worktree/snapshot"
	"bbx-go/vocab"
)

func TestOCCBranchContract(t *testing.T) {
	data, err := ReadJSON("../../tests/fixtures/occbranch.json")
	stateMust(t, err)
	s := NewState("common", "workspace")
	for _, raw := range data["cases"].([]any) {
		row := raw.(map[string]any)
		ref, err := ChildRef(row["branch"].(string))
		stateMust(t, err)
		path, err := InstancePath(s, ref, false)
		stateMust(t, err)
		base, err := NormalizeBaseRef("main")
		stateMust(t, err)
		if ref != row["target"] || path != row["path"] || base != row["base"] {
			t.Fatalf("%v: child %s path %s base %s", row, ref, path, base)
		}
	}
	path, err := DelegationPath(s, "alpha", false)
	stateMust(t, err)
	if path != data["delegation_path"] {
		t.Fatal(path)
	}
	for key, path := range map[string]string{"covered": "src/x", "outside": "docs/x"} {
		ok, err := CoversDelegationScope([]string{path}, []string{"src/**"})
		stateMust(t, err)
		if ok != data[key] {
			t.Fatal(key, path, ok)
		}
	}
}

func TestOCCBranchIdentity(t *testing.T) {
	if _, err := time.Parse(time.RFC3339Nano, UTCNow()); err != nil {
		t.Fatal(err)
	}
	id := childInstancePrefix + "123"
	sum := sha256.Sum256([]byte(id))
	if DelegationID(id) != hex.EncodeToString(sum[:16]) {
		t.Fatal("wrong lease identity")
	}
	_, err := ChildRef("main")
	stateRequireCode(t, err, "MAIN_BRANCH_DENY")
	_, err = ChildRef("bug/x")
	stateRequireCode(t, err, "BAD_CHILD_BRANCH")
	_, err = NormalizeBaseRef("bug/x")
	stateRequireCode(t, err, "BAD_BASE_BRANCH")
	if _, err = NormalizeBaseRef(".."); err == nil {
		t.Fatal("bad base accepted")
	}
	s := NewState(t.TempDir(), "ws")
	got, err := DelegationPath(s, "alpha", true)
	stateMust(t, err)
	if got != filepath.Join(s.Root, vocab.DelegationsSubdir, "alpha.json") {
		t.Fatal(got)
	}
	if _, err = DelegationPath(s, "..", false); err == nil {
		t.Fatal("bad delegation key accepted")
	}
	s = NewState(t.TempDir(), "ws")
	stateMust(t, os.WriteFile(s.Root, nil, 0600))
	_, err = DelegationPath(s, "alpha", true)
	stateRequireCode(t, err, "BAD_STATE_PATH")
	_, err = InstancePath(s, "refs/heads/feat/a", true)
	stateRequireCode(t, err, "BAD_STATE_PATH")
	ok, err := CoversDelegationScope(nil, nil)
	if err != nil || ok {
		t.Fatal(ok, err)
	}
	_, err = CoversDelegationScope([]string{"src"}, []string{"../x"})
	stateRequireCode(t, err, "INVALID_SCOPE")
	_, err = CoversDelegationScope([]string{"../x"}, []string{"src"})
	stateRequireCode(t, err, "INVALID_SCOPE")
}

func TestOCCContractLimits(t *testing.T) {
	c := snapshot.DefaultBranchContract()
	stateMust(t, ValidateContract(c))
	bad := " "
	zero := vocab.IntegerOf(0)
	nan := math.NaN()
	for _, invalid := range []worktree.BranchContract{
		{FrozenModel: &bad}, {MaxEffort: &bad}, {MaxAttempts: &zero}, {MaxParallel: &zero}, {DeadlineTS: &nan},
	} {
		if err := ValidateContract(invalid); err == nil {
			t.Errorf("accepted %+v", invalid)
		}
	}
	effort := modelpolicy.Default().Roles["worker"].AllowedEfforts[0]
	c.MaxEffort = &effort
	stateMust(t, ValidateContract(c))
}
