package securityguard

import (
	"encoding/json"
	"os"
	"path/filepath"
	"testing"
)

func TestGuardDirectoryContract(t *testing.T) {
	b, err := os.ReadFile("../../tests/fixtures/guard_directory.json")
	if err != nil {
		t.Fatal(err)
	}
	var f struct {
		Cases []struct {
			Source, Link, Destination, Denial string
			Reject                            bool
		}
	}
	if err = json.Unmarshal(b, &f); err != nil {
		t.Fatal(err)
	}
	p := ProtectedPaths{Home: "/home", Roots: map[string]struct{}{"/protected": {}}, ProtectSliceWorktrees: true}
	scope := BranchWriteScope{Protect: []string{"locked/**"}}
	for _, tc := range f.Cases {
		if got, err := p.LinkDenial(tc.Source, tc.Link, tc.Destination, "/repo", scope, tc.Reject); err != nil || got != tc.Denial {
			t.Fatalf("%+v: %q, %v", tc, got, err)
		}
	}
	if reason, err := p.LinkDenial("/protected/file", "", "", "", scope, false); err != nil || reason != branchGlobDeny {
		t.Fatal(reason, err)
	}
}

func TestRecursiveDirectoryDenial(t *testing.T) {
	dir := t.TempDir()
	p := ProtectedPaths{ProtectSliceWorktrees: true}
	scope := DefaultBranchWriteScope()
	inspect := func(raw, dest, want string) {
		t.Helper()
		if got, err := p.DirectoryDenial(dir+"/"+raw, "", scope, true, dest, false); err != nil || got != want {
			t.Errorf("%s: %q %v, want %q", raw, got, err, want)
		}
	}
	for _, path := range []string{"src/nested", "managed/.bbx-worktrees-a", "deep/a/b/.bbx-worktrees-b", "other", ".bbx-worktrees-top"} {
		if err := os.MkdirAll(filepath.Join(dir, path), 0700); err != nil {
			t.Fatal(err)
		}
	}
	for _, path := range []string{"src/nested/file", "other/.git"} {
		if err := os.WriteFile(filepath.Join(dir, path), nil, 0600); err != nil {
			t.Fatal(err)
		}
	}
	inspect("src", "dest", "")
	inspect("absent", "", "")
	inspect("other", "", directoryMetadataDeny)
	inspect("managed", "", SliceWorktreeWriteDeny)
	inspect("deep", "", "")
	inspect("oth*", "", directoryMetadataDeny)
	inspect(".bbx-*", "", SliceWorktreeWriteDeny)
	inspect("oth*/missing", "", "")
	if err := os.Symlink("src", dir+"/link"); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink("nested/file", dir+"/src/alias"); err != nil {
		t.Fatal(err)
	}
	inspect("link/", "", "Cannot verify directory mutation through a symbolic link.")
	inspect("link", "", "")
	inspect("link", dir+"/dst", "")
	inspect("src", dir+"/dst", "")
	scope.Protect = []string{"src/**"}
	if reason, err := p.DirectoryDenial(dir+"/sr*", dir, scope, true, "", false); err != nil || reason != branchGlobDeny {
		t.Fatal(reason, err)
	}
	p.Roots = map[string]struct{}{dir + "/src/nested": {}}
	inspect("sr*", "", "Directory mutation targets a protected path.")
	if !protectedEntry("AUTH.json") {
		t.Fatal("credential name ignored")
	}
}

func TestDirectoryErrors(t *testing.T) {
	dir := t.TempDir()
	other, err := os.Stat(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	check := directoryCheck{}
	if got, err := check.descend(nil, dir, "", 0, other); err == nil || err.Error() != "Directory changed during inspection." {
		t.Fatal(got, err)
	}
	if _, err := check.descend(nil, dir+"/gone", "", 0, other); err == nil {
		t.Fatal("missing directory")
	}
	if _, err := check.link(nil, dir+"/gone", ""); err == nil {
		t.Fatal("missing link")
	}
	if _, err := check.inspect("bad\x00", ""); err == nil {
		t.Fatal("invalid path")
	}
	handle, err := os.OpenRoot(dir)
	if err != nil {
		t.Fatal(err)
	}
	if err = handle.Close(); err != nil {
		t.Fatal(err)
	}
	if _, err := check.inspectEntries(handle, dir, "", 0); err == nil {
		t.Fatal("closed directory")
	}
	if _, err := check.member(handle, dir, "", "missing", 1); err == nil {
		t.Fatal("closed entry")
	}
}

func TestDirectorySpelling(t *testing.T) {
	if directoryName("//") != "/" || directoryName("/a//") != "/a" {
		t.Fatal("directory suffix")
	}
	if got := lexicalJoin("/from", "/to"); got != "/to" {
		t.Fatal(got)
	}
}
