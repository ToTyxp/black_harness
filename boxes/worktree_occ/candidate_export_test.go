package worktree_occ

import (
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"

	"bbx-go/boxes/worktree_occ/hooks"
	"bbx-go/contracts/primitives/batchedits"
)

func candidateInputs(t *testing.T, repo string, edits []batchedits.BatchEdit) (candidateRecord, candidateRecord, candidateRecord) {
	t.Helper()
	base := candidateGit(t, repo, "rev-parse", "HEAD")
	run := candidateRecord{"run_id": "batch", "goal": "batch goal", "base_sha": base}
	spec := candidateRecord{"scope": candidateScope()}
	turn := candidateRecord{"ok": true, "worker_state": "completed", "deliverables": Manifest(edits)}
	row := candidateRecord{"spec": spec, "base_sha": base, "round_id": "r1", "dispatch_kind": "worker", "candidate_round_id": "r1", "turn": turn, "expected_head_sha": base, "head_sha": base, "dynamic_read_pins": []any{}}
	item := candidateRecord{"slice_id": "one", "spec": spec, "rounds": []any{row}, "head_sha": base}
	return run, item, row
}

func candidateCreate(path, text string) []batchedits.BatchEdit {
	return []batchedits.BatchEdit{{Op: "create", Path: path, New: &text}}
}

func TestCandidateExportContract(t *testing.T) {
	repo := candidateRepo(t)
	edits := candidateCreate("src/one", "one\n")
	run, item, row := candidateInputs(t, repo, edits)
	spec := item["spec"].(candidateRecord)
	base := run["base_sha"].(string)
	for _, sample := range candidateFixture(t, "occexport")["cases"].([]any) {
		c := sample.(candidateRecord)
		spec["intent"], spec["goal"] = c["intent"], c["goal"]
		oid, err := Export(repo, run, item, row, edits, "")
		if err != nil {
			t.Fatal(err)
		}
		if got := candidateGit(t, repo, "show", "-s", "--format=%B", oid); strings.TrimRight(got, "\n") != strings.ReplaceAll(c["message"].(string), "$BASE", base) {
			t.Fatalf("wrong intent: %q", got)
		}
		if got := candidateGit(t, repo, "show", "-s", "--format=%an <%ae>", oid); got != c["author"] {
			t.Fatalf("wrong author: %s", got)
		}
		if !reflect.DeepEqual(row["candidate_delta"], c["delta"]) {
			t.Fatalf("wrong delta: %v", row["candidate_delta"])
		}
		if got := candidateGit(t, repo, "rev-list", "-1", "--parents", oid); got != oid+" "+base {
			t.Fatalf("wrong parent: %s", got)
		}
	}
	run["goal"] = " "
	message, err := candidateMessage(candidateRecord{}, run, [3]string{"batch", "one", "r1"}, 1, base)
	if err != nil || !strings.HasPrefix(string(message), "feat(one): one\n") {
		t.Fatalf("fallback title %q %v", message, err)
	}
}

func TestCandidateExportIsolation(t *testing.T) {
	repo := candidateRepo(t)
	from := "src/before"
	edits := []batchedits.BatchEdit{{Op: "rename", FromPath: &from, Path: "src/after"}}
	run, item, row := candidateInputs(t, repo, edits)
	candidateFile(t, repo, "src/staged", "local change")
	candidateGit(t, repo, "add", "src/staged")
	candidateFile(t, repo, from, "dirty")
	before := candidateGit(t, repo, "write-tree")
	row["conflict_tree"] = run["base_sha"]
	oid, err := Export(repo, run, item, row, edits, "")
	if err != nil {
		t.Fatal(err)
	}
	if got := candidateGit(t, repo, "show", oid+":src/after"); got != "old" {
		t.Fatalf("read dirty blob %q", got)
	}
	if got := candidateGit(t, repo, "ls-tree", "--name-only", oid, "src/staged", from); got != "" {
		t.Fatalf("unexpected paths %s", got)
	}
	if candidateGit(t, repo, "write-tree") != before || candidateGit(t, repo, "rev-parse", "HEAD") != run["base_sha"] {
		t.Fatal("index or HEAD changed")
	}
	tree := candidateGit(t, repo, "rev-parse", oid+"^{tree}")
	if _, err := Export(repo, run, item, row, nil, tree); err != nil {
		t.Fatal(err)
	}
	row["spec"].(candidateRecord)["intent"] = "Conflict\nBBX-Run: not ours"
	item["slice_id"] = "x\ny"
	if _, err := Export(repo, run, item, row, nil, tree); err == nil {
		t.Fatal("malformed title accepted")
	}
}

func TestExportRejectsBeforeObjectWrite(t *testing.T) {
	repo := candidateRepo(t)
	for _, tc := range []struct{ path, text, code string }{
		{"src/bad.py", "def broken\n", "INVALID_EDITS"},
		{"src/big", strings.Repeat("b", hooks.MaxBlobBytes()+1), "GIT_FENCE_DENY"},
		{"src/private", "protected material", "PROTECTED_PATH"},
	} {
		edits := candidateCreate(tc.path, tc.text)
		run, item, row := candidateInputs(t, repo, edits)
		blob, err := candidateLine(repo, GitOptions{Input: []byte(tc.text)}, "hash-object", "--stdin")
		if err != nil {
			t.Fatal(err)
		}
		_, err = Export(repo, run, item, row, edits, "")
		candidateError(t, err, "audit", tc.code)
		if _, err := Git(repo, "cat-file", "-e", blob); err == nil {
			t.Errorf("wrote rejected blob %s", tc.path)
		}
	}
	run, item, row := candidateInputs(t, repo, nil)
	_, err := Export(repo, run, item, row, nil, "")
	candidateError(t, err, "audit", "DELIVERABLES_MISSING")
	edits := candidateCreate("src/one", "ok")
	run, item, row = candidateInputs(t, repo, edits)
	_, err = Export(repo, run, item, row, nil, candidateGit(t, repo, "rev-parse", "HEAD^{tree}"))
	candidateError(t, err, "audit", "GIT_FENCE_DENY")
}

func TestExportGitFailures(t *testing.T) {
	repo := candidateRepo(t)
	edits := candidateCreate("src/one", "made")
	run, item, row := candidateInputs(t, repo, edits)
	base := row["base_sha"].(string)
	if _, err := buildCandidateIndex(filepath.Join(repo, "missing"), base, nil, nil, map[string]FileUpdate{"p": {Data: []byte("a")}}); err == nil {
		t.Fatal("hash object succeeded outside repo")
	}
	if _, err := buildCandidateIndex(repo, base, map[string]string{"GIT_INDEX_FILE": filepath.Join(repo, "src", "before")}, []string{"src/change"}, nil); err == nil {
		t.Fatal("invalid index")
	}
	tree, err := buildCandidateTree(repo, base, base, edits, candidateScope())
	if err != nil {
		t.Fatal(err)
	}
	// A tree can be diffed as a base but cannot be a commit parent.
	row["base_sha"] = candidateGit(t, repo, "rev-parse", "HEAD^{tree}")
	if _, err := Export(repo, run, item, row, nil, tree); err == nil {
		t.Fatal("tree parent accepted")
	}
	if _, err := os.Stat(filepath.Join(repo, "src/one")); !os.IsNotExist(err) {
		t.Fatal("wrote scratch file")
	}
}
