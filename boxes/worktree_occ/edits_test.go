package worktree_occ

import (
	"encoding/json"
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"reflect"
	"testing"

	"bbx-go/contracts/primitives/batchedits"
	"bbx-go/vocab"
)

func frozenEditRepo(t *testing.T) string {
	t.Helper()
	repo := t.TempDir()
	git := func(args ...string) {
		t.Helper()
		cmd := exec.Command("git", args...)
		cmd.Dir = repo
		cmd.Env = []string{"HOME=" + repo, "PATH=" + os.Getenv("PATH"), "TMPDIR=" + repo}
		if out, err := cmd.CombinedOutput(); err != nil {
			t.Fatalf("git %v: %v: %s", args, err, out)
		}
	}
	git("init", "-q")
	dir := filepath.Join(repo, "src")
	if err := os.Mkdir(dir, 0755); err != nil {
		t.Fatal(err)
	}
	for name, text := range map[string]string{"code": "a\r\nb\n", "raw": "\xff", "delete": "clear", "odd\tname\n": "x"} {
		if err := os.WriteFile(filepath.Join(dir, name), []byte(text), 0644); err != nil {
			t.Fatal(err)
		}
	}
	if err := os.Symlink("code", filepath.Join(dir, "link")); err != nil {
		t.Fatal(err)
	}
	git("add", "src")
	git("update-index", "--chmod=+x", "src/raw")
	git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.org", "commit", "-qm", "fixture")
	if err := os.WriteFile(filepath.Join(dir, "code"), []byte("drift"), 0644); err != nil {
		t.Fatal(err)
	}
	return repo
}

func TestOCCEditsContract(t *testing.T) {
	data, err := os.ReadFile("../../tests/fixtures/occ_edits.json")
	if err != nil {
		t.Fatal(err)
	}
	var fixture struct {
		Baseline string
		Cases    []struct {
			Edits   []batchedits.BatchEdit
			Removed []string
			Writes  map[string]FileUpdate
		}
	}
	if err = json.Unmarshal(data, &fixture); err != nil {
		t.Fatal(err)
	}
	if fixture.Baseline != "34b70c13aa33e8052f001f2d97695b91aea87f88" || len(fixture.Cases) != 1 {
		t.Fatal("missing frozen edit case")
	}
	repo := frozenEditRepo(t)
	all, err := Entries(repo, "HEAD", nil)
	if err != nil || len(all) != 5 || all["src/odd\tname\n"].Size != 1 || all["src/link"].Mode != "120000" {
		t.Fatalf("tree: %+v %v", all, err)
	}
	if dirs, err := Entries(repo, "HEAD", []string{"src"}); err != nil || len(dirs) != 0 {
		t.Fatalf("directory must not be an entry: %+v, %v", dirs, err)
	}
	selected, err := Entries(repo, "HEAD", []string{"src/*", "src/code"})
	if err != nil || len(selected) != 1 || selected["src/code"] != all["src/code"] {
		t.Fatalf("literal tree: %+v %v", selected, err)
	}
	if empty, err := Entries(repo, "missing", []string{}); err != nil || len(empty) != 0 {
		t.Fatalf("empty filter %+v, %v", empty, err)
	}
	scope := map[string]any{"allowed": []string{"src/**"}, "protected": []string{}}
	for _, tc := range fixture.Cases {
		removed, writes, err := Apply(repo, "HEAD", tc.Edits, scope)
		if err != nil || !reflect.DeepEqual(removed, tc.Removed) || !reflect.DeepEqual(writes, tc.Writes) {
			t.Fatalf("delta: %v %+v, %v", removed, writes, err)
		}
		got := Manifest(tc.Edits)
		want := []map[string]any{
			{"path": "src/code", "op": "modify", "from_path": nil},
			{"path": "src/new", "op": "rename", "from_path": "src/raw"},
			{"path": "src/delete", "op": "delete", "from_path": nil},
			{"path": "src/create", "op": "add", "from_path": nil},
		}
		if !reflect.DeepEqual(got, want) {
			t.Errorf("manifest %+v, want %+v", got, want)
		}
	}
	if data, err := os.ReadFile(filepath.Join(repo, "src/code")); err != nil || string(data) != "drift" {
		t.Fatalf("worktree changed: %q %v", data, err)
	}
}

func TestOCCRejectsInvalidEditSources(t *testing.T) {
	repo := frozenEditRepo(t)
	scope := map[string]any{"allowed": []string{"src/**"}, "protected": []string{"src/code"}}
	for _, tc := range []struct{ op, path, from, code string }{
		{"delete", "src/code", "", "PROTECTED_PATH"},
		{"rename", "src/new", "src/code", "PROTECTED_PATH"},
		{"rename", "src/code", "src/raw", "PROTECTED_PATH"},
		{"delete", "elsewhere", "", "GIT_FENCE_DENY"},
		{"delete", "src/link", "", "GIT_FENCE_DENY"},
		{"delete", "src/missing", "", "INVALID_EDITS"},
	} {
		edit := batchedits.BatchEdit{Op: tc.op, Path: tc.path}
		if tc.from != "" {
			edit.FromPath = &tc.from
		}
		removed, writes, err := Apply(repo, "HEAD", []batchedits.BatchEdit{edit}, scope)
		var e *vocab.BbxError
		if !errors.As(err, &e) || e.Code != tc.code || e.Phase != "audit" || removed != nil || writes != nil {
			t.Fatalf("%+v: %v", tc, err)
		}
	}
	edits := []batchedits.BatchEdit{{Path: "src/raw", Op: "delete"}}
	if _, _, err := Apply(repo, "missing", edits, scope); err == nil {
		t.Fatal("missing base")
	}
	if _, _, err := applyFrozenEntries(repo, map[string]Entry{"src/raw": {Mode: "100755", OID: "missing"}}, edits, scope); err == nil {
		t.Fatal("missing blob")
	}
	for _, record := range []string{"bad metadata", "100644 blob missing BAD\tfile"} {
		if _, err := parseTreeEntries([]byte(record)); err == nil {
			t.Fatalf("accepted %q", record)
		}
	}
	entries, err := parseTreeEntries([]byte("160000 commit a -\tref\x00"))
	if err != nil || entries["ref"] != (Entry{Mode: "160000", OID: "a"}) {
		t.Fatalf("unexpected gitlink %+v %v", entries, err)
	}
}
