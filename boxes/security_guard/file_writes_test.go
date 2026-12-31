package securityguard

import (
	"encoding/json"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
)

func TestFileWritesContract(t *testing.T) {
	b, err := os.ReadFile("../../tests/fixtures/guard_filewrites.json")
	if err != nil {
		t.Fatal(err)
	}
	var fixture struct {
		Cases []struct{ Command, Reason string }
	}
	if err = json.Unmarshal(b, &fixture); err != nil {
		t.Fatal(err)
	}
	ctx := BranchCommand{Boundary: "/repo", Paths: ProtectedPaths{Home: "/home"}, Mode: "child_wt", Scope: BranchWriteScope{Protect: []string{"keep/**"}}}
	for _, tc := range fixture.Cases {
		segment := SplitCommands(tc.Command, ctx.Paths.Home)[0]
		words, _ := VisibleExecution(segment)
		parsed, err := ParseSegment(segment, words, ctx.Boundary, ctx.Paths)
		if err != nil {
			t.Fatal(err)
		}
		if reason, err := BranchFileDenial(parsed, ctx); err != nil || reason != tc.Reason {
			t.Errorf("%s: %s, %v, want %s", tc.Command, reason, err, tc.Reason)
		}
	}
	ctx.Mode = "repo_readonly"
	if reason, err := BranchFileDenial(ParsedSegment{}, ctx); err != nil || reason != "Shell program is outside the branch policy." {
		t.Fatal(reason, err)
	}
}

func TestWriteTargetSyntax(t *testing.T) {
	p := ProtectedPaths{Home: "/home", ProtectSliceWorktrees: true}
	if reason, err := branchWriteDenial("/r/.bbx-worktrees-a/other", "/r", p, DefaultBranchWriteScope(), false); err != nil || reason != SliceWorktreeWriteDeny {
		t.Fatal(reason, err)
	}
	root := t.TempDir()
	loop := filepath.Join(root, "loop")
	if err := os.Symlink("loop", loop); err != nil {
		t.Fatal(err)
	}
	for _, tc := range []struct {
		program string
		args    []string
	}{
		{"cp", []string{"a"}}, {"cp", []string{"../a", "b"}}, {"cp", []string{"-r", "missing", "b"}},
		{"cp", []string{loop, "b"}}, {"touch", nil}, {"touch", []string{""}}, {"touch", []string{"a\x00"}},
		{"rm", []string{"--unknown", "a"}}, {"rm", []string{"-rfQ", "a"}}, {"rm", []string{"-r", loop}},
	} {
		parsed := ParsedSegment{Program: tc.program, Args: tc.args, CommandCWD: "/repo"}
		if _, err := BranchFileDenial(parsed, BranchCommand{Boundary: "/repo", Mode: "child_wt", Paths: p}); err == nil {
			t.Errorf("accepted %s %v", tc.program, tc.args)
		}
	}
	if got := transferTargets("file", "dir", true, true); !slices.Equal(got, []string{"dir/file"}) {
		t.Fatal(got)
	}
	if got := transferTargets("src/.", "dir", true, true); !slices.Equal(got, []string{"dir/src", "dir"}) {
		t.Fatal(got)
	}
}
func TestCopyTraversal(t *testing.T) {
	base := t.TempDir()
	src, target := base+"/src", base+"/target"
	if err := os.MkdirAll(src+"/nested", 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(src+"/nested/file", nil, 0600); err != nil {
		t.Fatal(err)
	}
	want := []writeTarget{{target, true}, {target + "/nested", true}, {target + "/nested/file", false}}
	if got, err := transferWrites(src, target, false, true, nil); err != nil || !slices.Equal(got, want) {
		t.Fatal(got, err)
	}
	if _, err := transferWrites(src, target, false, false, nil); err == nil || !strings.Contains(err.Error(), "recursive option") {
		t.Fatal(err)
	}
	if err := os.Symlink("target", target); err != nil {
		t.Fatal(err)
	}
	if _, err := transferWrites(src, target, false, true, nil); err == nil {
		t.Fatal("cyclic destination")
	}
	if err := os.Remove(target); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink("src", target); err != nil {
		t.Fatal(err)
	}
	if _, err := copyDescendants(src, target, nil); err == nil {
		t.Fatal("destination symlink")
	}
	if _, err := recursiveCopyDirectory(target); err == nil {
		t.Fatal("source symlink")
	}
	if _, err := copyDescendants(src+"/absent", base+"/missing", nil); err == nil {
		t.Fatal("source missing")
	}
	if err := os.Remove(target); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink("nested/file", src+"/link"); err != nil {
		t.Fatal(err)
	}
	if _, err := transferWrites(src, target, false, true, nil); err == nil || err.Error() != recursiveLinkError {
		t.Fatal(err)
	}
	if _, err := copyDescendants(src, target, &BranchCommand{Boundary: base, Scope: BranchWriteScope{Protect: []string{"src/link"}}}); err == nil || err.Error() != branchGlobDeny {
		t.Fatal(err)
	}
	if err := os.Symlink("cycle", src+"/cycle"); err != nil {
		t.Fatal(err)
	}
	if _, err := copyDescendants(src, target, &BranchCommand{Boundary: base}); err == nil || !strings.Contains(err.Error(), "cyclic") {
		t.Fatal(err)
	}
	handle, err := os.OpenRoot(src)
	if err != nil {
		t.Fatal(err)
	}
	if err := handle.Close(); err != nil {
		t.Fatal(err)
	}
	if _, err := mapCopyEntries(handle, src, target, nil); err == nil {
		t.Fatal("closed directory")
	}
	if _, err := mapCopyEntry(handle, src, target, nil); err == nil {
		t.Fatal("closed entry")
	}
}
