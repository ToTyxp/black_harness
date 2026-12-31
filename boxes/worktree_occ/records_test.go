package worktree_occ

import (
	"errors"
	"maps"
	"os"
	"os/exec"
	"path/filepath"
	"reflect"
	"slices"
	"testing"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/ports/worktree/snapshot"
	"bbx-go/vocab"
)

type recordsFixture struct {
	state                            *State
	fixture, instance, lease         map[string]any
	target, parent, id, path, record string
}

func recordExample(t *testing.T) recordsFixture {
	t.Helper()
	data, err := ReadJSON("../../tests/fixtures/occrecords.json")
	stateMust(t, err)
	s := NewState(t.TempDir(), "workspace")
	record, lease := data["instance"].(map[string]any), data["lease"].(map[string]any)
	target := record["target_ref"].(string)
	key := lease["delegation_id"].(string)
	path, err := DelegationPath(s, key, true)
	stateMust(t, err)
	stateMust(t, WriteJSON(path, lease))
	branch, err := InstancePath(s, target, true)
	stateMust(t, err)
	stateMust(t, WriteJSON(branch, record))
	return recordsFixture{s, data, record, lease, target, vocab.HeadsPrefix + lease["parent_branch"].(string), key, path, branch}
}

func TestOCCRecordsContract(t *testing.T) {
	f := recordExample(t)
	inst, err := ReadInstance(f.state, f.record, true)
	stateMust(t, err)
	if inst == nil || inst.Lease == nil {
		t.Fatal("missing branch binding")
	}
	expected := snapshot.DefaultBranchContract()
	stateMust(t, DecodeRecord(f.fixture["contract"].(map[string]any), &expected))
	if !reflect.DeepEqual(inst.Contract, expected) {
		t.Fatalf("contract %+v want %+v", inst.Contract, expected)
	}
	id, err := Instance(f.state, f.target)
	stateMust(t, err)
	if id != f.instance["instance_id"] {
		t.Fatal(id)
	}
	branch := snapshot.NewBranchInstanceSnapshot(vocab.BranchRef(f.target), id)
	_, err = ForChild(f.state, branch)
	stateRequireCode(t, err, "DELEGATION_NOT_FOUND")
	branch.Contract = inst.Contract
	child, err := ForChild(f.state, branch)
	stateMust(t, err)
	parent, err := ForParent(f.state, f.parent)
	stateMust(t, err)
	if len(parent) != 1 || !reflect.DeepEqual(parent[0], child) {
		t.Fatal(parent, child)
	}
	branch.Contract.DelegationDepth++
	_, err = ForChild(f.state, branch)
	stateRequireCode(t, err, "DELEGATION_MISMATCH")
	run := map[string]any{"instance_id": id, "delegation_generation": 1}
	for _, raw := range f.fixture["cases"].([]any) {
		row := raw.(map[string]any)
		scope := []string{row["scope"].([]any)[0].(string)}
		lease, err := RequireActiveBranch(f.state, f.target, run, scope)
		if row["covered"] == true {
			stateMust(t, err)
			if lease.DelegationID != f.id {
				t.Fatal(lease)
			}
		} else {
			stateRequireCode(t, err, "OUTSIDE_DELEGATION_SCOPE")
		}
	}
	_, err = RequireActiveBranch(f.state, f.target, run, []string{"../src"})
	stateRequireCode(t, err, "INVALID_SCOPE")
	run["delegation_generation"] = 2
	_, err = RequireActiveBranch(f.state, f.target, run, nil)
	stateRequireCode(t, err, "DELEGATION_REVOKED")
	lease, err := RequireActiveBranch(f.state, f.parent, nil, nil)
	if err != nil || lease != nil {
		t.Fatal(lease, err)
	}
	got, err := ActiveScopes(f.state, f.parent)
	stateMust(t, err)
	if len(got) != 1 || !slices.Equal(got[0], child.WriteScope) {
		t.Fatal(got)
	}
	got, err = ActiveScopes(f.state, f.target)
	if err != nil || len(got) != 0 {
		t.Fatal(got, err)
	}
}

func TestInvalidOCCDelegations(t *testing.T) {
	f := recordExample(t)
	for _, mutation := range []map[string]any{
		{"state": "broken"}, {"state": "ABORTED"}, {"generation": nil}, {"generation": 2}, {"write_scope": []string{"../x"}}, {"protect": []string{"../x"}}, {"protect": true}, {"extra": 1},
	} {
		lease := maps.Clone(f.lease)
		maps.Copy(lease, mutation)
		_, err := DecodeDelegation(lease)
		stateRequireCode(t, err, "BAD_DELEGATION")
	}
	_, err := ReadDelegation(f.state, "..")
	if err == nil {
		t.Fatal("unsafe key")
	}
	_, err = ReadDelegation(f.state, "missing")
	stateRequireCode(t, err, "DELEGATION_NOT_FOUND")
	_, err = InstanceLease(f.state, f.parent, "inst_dep_bad", worktree.BranchContract{})
	stateRequireCode(t, err, "DELEGATION_MISMATCH")
	_, err = InstanceLease(f.state, f.target, "inst_dep_unknown", worktree.BranchContract{})
	stateRequireCode(t, err, "DELEGATION_NOT_FOUND")
	_, err = InstanceLease(f.state, f.target, f.instance["instance_id"].(string), worktree.BranchContract{})
	stateRequireCode(t, err, "DELEGATION_MISMATCH")
	f.lease["delegation_id"] = "other"
	stateMust(t, WriteJSON(f.path, f.lease))
	_, err = ReadDelegation(f.state, f.id)
	stateRequireCode(t, err, "DELEGATION_MISMATCH")
	_, err = EffectiveDelegations(f.state)
	stateRequireCode(t, err, "DELEGATION_MISMATCH")
	_, err = ActiveScopes(f.state, f.parent)
	stateRequireCode(t, err, "DELEGATION_MISMATCH")
	_, err = Lookup(f.state, f.target)
	stateRequireCode(t, err, "BAD_BRANCH_SNAPSHOT")
	stateMust(t, os.WriteFile(f.path, []byte("[invalid"), 0600))
	_, err = ReadDelegation(f.state, f.id)
	stateRequireCode(t, err, "BAD_STATE_RECORD")
}

func TestBranchRecordValidation(t *testing.T) {
	f := recordExample(t)
	for _, patch := range []map[string]any{
		{"target_ref": "x"}, {"instance_id": ".."}, {"coordinator": "unknown"}, {"contract": nil},
		{"contract": map[string]any{"delegation_id": "wrong"}},
		{"contract": map[string]any{"extra": 1}},
		{"contract": map[string]any{"base_ref": "main"}},
		{"contract": map[string]any{"protect": []string{"../x"}}},
	} {
		row := maps.Clone(f.instance)
		maps.Copy(row, patch)
		stateMust(t, WriteJSON(f.record, row))
		_, err := ReadInstance(f.state, f.record, false)
		stateRequireCode(t, err, "BAD_BRANCH_SNAPSHOT")
	}
	stateMust(t, WriteJSON(f.record, map[string]any{"target_ref": f.parent, "instance_id": "parent"}))
	_, err := ReadInstance(f.state, f.record, false)
	stateRequireCode(t, err, "BAD_BRANCH_SNAPSHOT")
	row, err := ReadInstance(f.state, f.record+".missing", false)
	if err != nil || row != nil {
		t.Fatal(err, row)
	}
	_, err = RequireActiveBranch(f.state, "refs/heads/feat/missing--dep-x", nil, nil)
	stateRequireCode(t, err, "DELEGATION_NOT_FOUND")
}

func TestBranchStateErrors(t *testing.T) {
	s := NewState(t.TempDir(), "workspace")
	scopes, err := ActiveScopes(s, "refs/heads/feat/a")
	if err != nil || len(scopes) > 0 {
		t.Fatal(scopes, err)
	}
	stateMust(t, os.Mkdir(s.Root, 0700))
	stateMust(t, os.WriteFile(filepath.Join(s.Root, vocab.DelegationsSubdir), nil, 0600))
	_, err = ActiveScopes(s, "refs/heads/feat/a")
	stateRequireCode(t, err, "BAD_STATE_PATH")
	_, err = EffectiveDelegations(s)
	stateRequireCode(t, err, "BAD_STATE_PATH")
	s = NewState(t.TempDir(), "workspace")
	stateMust(t, os.WriteFile(s.Root, nil, 0600))
	_, err = ActiveScopes(s, "refs/heads/feat/a")
	stateRequireCode(t, err, "BAD_STATE_PATH")
	_, err = Instance(s, "refs/heads/feat/a")
	stateRequireCode(t, err, "BAD_STATE_PATH")
	_, err = loadDeputies(s, "", []string{"refs/heads/feat/a"})
	stateRequireCode(t, err, "BAD_STATE_PATH")
}

func TestArchivedBinding(t *testing.T) {
	f := recordExample(t)
	missing := f.record + ".missing"
	for _, test := range [][2]string{{f.record, missing}, {missing, f.record}, {f.record, f.state.Root}} {
		ok, err := ArchivedBinding(test[0], test[1])
		if err != nil || ok {
			t.Fatal(test, ok, err)
		}
	}
	_, err := loadDeputies(f.state, f.record, []string{f.target})
	var pathError *os.PathError
	if !errors.As(err, &pathError) {
		t.Fatal(err)
	}
	stateMust(t, os.WriteFile(f.record, []byte("bad"), 0600))
	_, err = loadDeputies(f.state, f.state.Root, []string{f.target})
	stateRequireCode(t, err, "BAD_STATE_RECORD")
}

func TestLiveDeputyBindings(t *testing.T) {
	f := recordExample(t)
	parent, err := InstancePath(f.state, f.parent, true)
	stateMust(t, err)
	stateMust(t, WriteJSON(parent, map[string]any{"target_ref": f.parent, "instance_id": "p", "contract": map[string]any{}}))
	archiveRoot := filepath.Join(f.state.Root, vocab.ArchiveSubdir)
	stateMust(t, os.WriteFile(archiveRoot, nil, 0600))
	_, err = ActiveScopes(f.state, f.parent)
	stateRequireCode(t, err, "BAD_STATE_PATH")
	stateMust(t, os.Remove(archiveRoot))
	f.state.Common = filepath.Join(f.state.Root, "missing")
	if _, err = ActiveScopes(f.state, f.parent); err == nil {
		t.Fatal("unavailable repository ignored")
	}
	f.state.Common = filepath.Dir(f.state.Root)
	for _, args := range [][]string{
		{"init", "-q", "-b", "main"},
		{"-c", "user.name=Branch", "-c", "user.email=branch@example.org", "commit", "--allow-empty", "-qm", "base"},
		{"update-ref", f.target, "HEAD"},
	} {
		cmd := exec.Command("git", args...)
		cmd.Dir = f.state.Common
		cmd.Env = []string{"HOME=" + f.state.Common, "PATH=" + os.Getenv("PATH"), "TMPDIR=" + os.TempDir(), "GIT_CONFIG_NOSYSTEM=1"}
		if out, err := cmd.CombinedOutput(); err != nil {
			t.Fatalf("%v %v %s", args, err, out)
		}
	}
	archive, err := f.state.Archive(vocab.DelegationsSubdir, true)
	stateMust(t, err)
	stateMust(t, os.Rename(f.path, filepath.Join(archive, filepath.Base(f.path))))
	current, err := ActiveScopes(f.state, f.parent)
	stateMust(t, err)
	if len(current) != 1 || current[0][0] != "src/**" {
		t.Fatalf("lost bound scope: %v", current)
	}
	archived, err := f.state.Archive(vocab.DelegationBranchesSubdir, true)
	stateMust(t, err)
	stateMust(t, os.Link(f.record, filepath.Join(archived, filepath.Base(f.record))))
	current, err = ActiveScopes(f.state, f.parent)
	stateMust(t, err)
	if len(current) != 0 {
		t.Fatal("archived link treated as live")
	}
}
