package securityguard

import (
	"encoding/json"
	"os"
	"testing"

	"bbx-go/contracts/ports/guard"
)

func parseTurnSegment(t *testing.T, src, cwd string) ParsedSegment {
	t.Helper()
	paths := ProtectedPaths{Home: "/example/home"}
	cmd := SplitCommands(src, paths.Home)[0]
	words, _ := VisibleExecution(cmd)
	p, err := ParseSegment(cmd, words, cwd, paths)
	if err != nil {
		t.Fatal(err)
	}
	return p
}

func TestGuardTurnContract(t *testing.T) {
	data, err := os.ReadFile("../../tests/fixtures/guard_turn.json")
	if err != nil {
		t.Fatal(err)
	}
	var sample struct {
		CWD   string
		Cases []struct{ Command, Denied, Rule string }
	}
	if err := json.Unmarshal(data, &sample); err != nil || len(sample.Cases) == 0 {
		t.Fatal(err)
	}
	policy := guard.TurnSandboxPolicy{Role: "exec", Sandbox: "readonly", CWD: sample.CWD, Repo: sample.CWD, GitDirAccess: "read"}
	for _, tc := range sample.Cases {
		p := parseTurnSegment(t, tc.Command, sample.CWD)
		check := rpcCommandDenial(p, &policy)
		if check.Denied != tc.Denied || check.Rule != tc.Rule {
			t.Errorf("%q got %+v want %+v", tc.Command, check, tc)
		}
	}
}

func TestGuardTurnHandoff(t *testing.T) {
	cwd := t.TempDir()
	policy := guard.TurnSandboxPolicy{Role: "exec", Sandbox: "cow", CWD: cwd, Repo: cwd, WritableRoots: []string{cwd}, GitDirAccess: "write", AllowGitWrite: true}
	for _, tc := range []struct{ cmd, want string }{
		{"git bisect run check", rpcEscalation},
		{"git add file", ""},
		{"git --namespace name status", "guard:rpc.git_write_denied"},
		{"git push", "guard:rpc.git_write_denied"},
		{"cat < ''", rpcEscalation},
		{"cat < file", ""},
		{"sh -c 'echo ok'", ""},
	} {
		p := parseTurnSegment(t, tc.cmd, cwd)
		if got := rpcCommandDenial(p, &policy); got.Rule != tc.want || (got.Denied == "") != (tc.want == "") {
			t.Errorf("%s: %+v", tc.cmd, got)
		}
	}
	paths := ProtectedPaths{Checkout: cwd}
	for _, tc := range []struct {
		cmd                             string
		readonly, writes, confirm, deny bool
	}{
		{"git push", false, false, true, true},
		{"bbx status", false, false, false, true},
		{"echo sample", true, false, false, false},
		{"echo sample", true, true, false, true},
		{"rm -r child", false, true, false, false},
		{"rm -- .", false, true, false, true},
		{"rmdir -- ../sibling", false, true, false, true},
		{"rg --pre helper", true, false, false, true},
	} {
		p := parseTurnSegment(t, tc.cmd, cwd)
		for _, turn := range []*guard.TurnSandboxPolicy{nil, &policy} {
			paths.Turn = turn
			got := workerDenial(p, paths, "", tc.readonly, tc.writes, tc.confirm)
			if (got != "") != tc.deny {
				t.Errorf("%s: %s", tc.cmd, got)
			}
		}
	}
}
