package worktree_occ

import (
	"reflect"
	"testing"

	"bbx-go/contracts/policies/reviewpolicy"
)

func TestOCCVerifyPortContract(t *testing.T) {
	e, repo := engineRepo(t)
	data, err := ReadJSON("../../tests/fixtures/occverifyport.json")
	stateMust(t, err)
	commands := []string{"git status --porcelain", "git diff --exit-code HEAD HEAD"}
	cases := data["cases"].([]any)
	if len(cases) != len(commands) {
		t.Fatal("missing frozen verification")
	}
	for i, command := range commands {
		got, err := e.VerifyCheckout(repo, command, nil)
		stateMust(t, err)
		stateMust(t, got.Validate())
		r, err := RecordMap(got)
		stateMust(t, err)
		for _, key := range []string{"setup_ms", "exec_ms", "postcheck_ms", "queue_wait_ms"} {
			delete(r, key)
		}
		if !reflect.DeepEqual(r, cases[i]) {
			t.Fatalf("gate %v want %v", r, cases[i])
		}
	}
	if result, err := e.VerifyCheckout(repo, commands[0], &reviewpolicy.GateExecutionPolicy{}); err == nil && result.OK {
		t.Fatal("invalid gate accepted")
	}
}
