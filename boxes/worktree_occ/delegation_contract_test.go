package worktree_occ

import (
	"errors"
	"reflect"
	"strings"
	"testing"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/ports/worktree/snapshot"
)

func TestOCCDelegationContract(t *testing.T) {
	f, err := ReadJSON("../../tests/fixtures/occdelegatecontract.json")
	leaseOK(t, err)
	cases := leaseList(f["cases"])
	if len(cases) != 5 {
		t.Fatal("missing delegation contracts")
	}
	parent := snapshot.NewBranchInstanceSnapshot("refs/heads/feat/task", "P")
	attempts, parallel := 3, 2
	parent.Contract.Goal = "parent"
	parent.Contract.Protect = []string{"secret"}
	parent.Contract.MaxAttempts, parent.Contract.MaxParallel = &attempts, &parallel
	for _, example := range cases {
		row := leaseObject(example)
		opts := worktree.OpenDelegationOptions{Goal: "child", Gate: "go test ./..."}
		if attempts, ok := row["attempts"].(int); ok {
			opts.MaxAttempts = &attempts
		}
		if limit, ok := row["parallel"].(int); ok {
			opts.MaxParallel = &limit
		}
		contract, err := delegationContract(parent, strings.Repeat("a", 32), []string{"src/**"}, leaseScope(row["protect"]), opts)
		if code := leaseText(row["error"]); code != "" {
			if e := leaseCode(t, err, code); e.Message != row["message"] {
				t.Errorf("unexpected error %+v", e)
			}
			continue
		}
		leaseOK(t, err)
		got, err := RecordMap(contract)
		leaseOK(t, err)
		if !reflect.DeepEqual(got, row["result"]) {
			t.Errorf("got %+v want %+v", got, row["result"])
		}
	}
	invalid := 0
	if _, err := delegationContract(parent, "key", []string{"x"}, nil, worktree.OpenDelegationOptions{MaxAttempts: &invalid}); err == nil {
		t.Fatal("invalid contract accepted")
	}
}

func TestDeputyHeader(t *testing.T) {
	got, err := deputyRef("refs/heads/feat/task", "X")
	if err != nil || got != "refs/heads/feat/task--dep-X" {
		t.Fatal(got, err)
	}
	_, err = deputyRef(got, "Y")
	leaseCode(t, err, "DELEGATION_DEPTH_EXCEEDED")
	_, err = deputyRef("refs/heads/feat/task", "bad space")
	leaseCode(t, err, "BAD_DEPUTY_ID")
	line, err := deputyHeader("my repo", "feat/task--dep-X", "feat/task", "abc", []string{"x", "a b"})
	if err != nil || line != "[SUBAGENT_LOCK role=deputy branch=feat/task--dep-X parent=feat/task delegation=abc gen=1 repo=\"my repo\" protect=\"x,a b\"]" {
		t.Fatal(line, err)
	}
	for _, pair := range [][2]string{{"a\n", "safe"}, {"safe", "b\n"}} {
		_, err := deputyHeader(pair[0], "child", "parent", "key", []string{pair[1]})
		leaseCode(t, err, "INVALID_LOCK_VALUE")
	}
}

func TestDeputyAdmission(t *testing.T) {
	e := &WorktreeOccEngine{ConfigDir: t.TempDir()}
	_, err := e.ListDelegations(t.TempDir()+"/missing", "topic")
	if err == nil {
		t.Fatal("invalid repository")
	}
	repo, _ := delegationRepo(t)
	if _, err := e.ListDelegations(repo, "../bad"); err == nil {
		t.Fatal("invalid branch")
	}
	if rows, err := e.ListDelegations(repo, "topic"); err != nil || len(rows) != 0 {
		t.Fatal(rows, err)
	}
	for _, tc := range []struct{ path, goal, gate, code string }{{"../x", "ok", "gate", "INVALID_SCOPE"}, {"a/*/x", "ok", "gate", "INVALID_SCOPE"}, {"a", " ", "gate", "INVALID_DELEGATION"}, {"a", "ok", "a\x00b", "VERIFY_CMD_DISALLOWED"}} {
		_, err := e.delegationScope(repo, worktree.OpenDelegationOptions{Allow: []string{tc.path}, Goal: tc.goal, Gate: tc.gate})
		leaseCode(t, err, tc.code)
	}
	opts := worktree.OpenDelegationOptions{Allow: []string{"src/**"}, Goal: "goal", Gate: "go test ./..."}
	e.ValidateVerifyCommand = func(gate, dir string) (*string, error) {
		if gate != opts.Gate || dir != repo {
			t.Fatal(gate, dir)
		}
		reason := "denied"
		return &reason, nil
	}
	_, err = e.delegationScope(repo, opts)
	leaseCode(t, err, "VERIFY_CMD_DISALLOWED")
	e.ValidateVerifyCommand = func(string, string) (*string, error) { return nil, errors.New("unavailable") }
	if _, err := e.delegationScope(repo, opts); err == nil || err.Error() != "unavailable" {
		t.Fatal(err)
	}
	e.ValidateVerifyCommand = nil
	if got, err := e.delegationScope(repo, opts); err != nil || !reflect.DeepEqual(got, opts.Allow) {
		t.Fatal(got, err)
	}
}

func TestOCCDelegationASCIIWhitespace(t *testing.T) {
	e := &WorktreeOccEngine{}
	for r := rune(0x1c); r <= 0x1f; r++ {
		blank := " \t" + string(r) + "\u3000"
		opts := worktree.OpenDelegationOptions{Allow: []string{"src/**"}, Goal: blank, Gate: "true"}
		_, err := e.delegationScope("repo", opts)
		leaseCode(t, err, "INVALID_DELEGATION")
		opts.Goal, opts.Gate = "valid", blank
		_, err = e.delegationScope("repo", opts)
		leaseCode(t, err, "VERIFY_CMD_DISALLOWED")
	}
}
