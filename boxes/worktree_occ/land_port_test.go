package worktree_occ

import (
	"encoding/json"
	"path/filepath"
	"strings"
	"testing"
)

func TestOCCLandPortContract(t *testing.T) {
	f, err := ReadJSON("../../tests/fixtures/occlandport.json")
	stateMust(t, err)
	e, repo, id, _, staged := inlineRound(t)
	head := staged["head_sha"].(string)
	base, err := Head(repo)
	stateMust(t, err)
	for _, sample := range f["cases"].([]any) {
		receipt, err := e.LandBatch(repo, id, false)
		stateMust(t, err)
		got, err := json.Marshal(receipt)
		stateMust(t, err)
		raw, err := json.Marshal(rowMap(sample)["expected"])
		stateMust(t, err)
		want := strings.NewReplacer("$BASE", base, "$HEAD", head).Replace(string(raw))
		if string(got) != want {
			t.Fatalf("land %s want %s", got, want)
		}
		child, err := RefOID(repo, "refs/heads/feat/task")
		stateMust(t, err)
		if child != head {
			t.Fatalf("child tip %s want %s", child, head)
		}
	}
	for _, tc := range []struct{ root, run string }{{repo, ".."}, {repo, "missing"}, {filepath.Join(repo, "missing"), "r"}} {
		if _, err := e.LandBatch(tc.root, tc.run, false); err == nil {
			t.Fatal(tc)
		}
	}
}
