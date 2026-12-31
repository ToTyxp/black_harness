package securityguard

import (
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"

	"bbx-go/vocab"
)

func gitFenceFile(t *testing.T, dir, name, value string) string {
	t.Helper()
	path := filepath.Join(dir, name)
	if err := os.MkdirAll(filepath.Dir(path), 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, []byte(value), 0600); err != nil {
		t.Fatal(err)
	}
	return path
}

func localAdmin(t *testing.T) string {
	t.Helper()
	dir := t.TempDir()
	for _, f := range []string{"HEAD", "config", "objects/ab/1234", "objects/info/commit-graphs/commit-graph-chain", "objects/pack/multi-pack-index.d/chain"} {
		gitFenceFile(t, dir, f, "")
	}
	return dir
}

func TestGitFenceContract(t *testing.T) {
	data, err := os.ReadFile("../../tests/fixtures/guard_gitfence.json")
	if err != nil {
		t.Fatal(err)
	}
	var f struct {
		Cases []struct {
			Directory, Member string
			Error             map[string]any
		}
	}
	if err = json.Unmarshal(data, &f); err != nil {
		t.Fatal(err)
	}
	base := t.TempDir()
	if err = os.Rename(localAdmin(t), filepath.Join(base, ".git")); err != nil {
		t.Fatal(err)
	}
	if err = os.Mkdir(filepath.Join(base, "contracts"), 0700); err != nil {
		t.Fatal(err)
	}
	t.Chdir(base)
	for _, tc := range f.Cases {
		if tc.Member != "" {
			if err = os.Rename(localAdmin(t), filepath.Join(base, tc.Directory)); err != nil {
				t.Fatal(err)
			}
			gitFenceFile(t, tc.Directory, filepath.Join("objects", "info", tc.Member), "")
		}
		err := CheckGitFence(tc.Directory)
		if tc.Error == nil {
			if err != nil {
				t.Fatal(err)
			}
			continue
		}
		var domain *vocab.BbxError
		if !errors.As(err, &domain) || !reflect.DeepEqual(domain.Payload(), tc.Error) {
			t.Fatalf("got %v, want %v", err, tc.Error)
		}
	}
}
func requireGitDenial(t *testing.T, dir, reason string) {
	t.Helper()
	var domain *vocab.BbxError
	err := CheckGitFence(dir)
	if !errors.As(err, &domain) || domain.Phase != "git_fence" || domain.Code != "GIT_DIRECTORY_DENY" || !strings.Contains(domain.Message, reason) {
		t.Fatalf("%s: %v, want %s", dir, err, reason)
	}
}
func TestAdminAndObjectRules(t *testing.T) {
	dir := localAdmin(t)
	for _, text := range []string{".", ".\n", ".\r\n"} {
		gitFenceFile(t, dir, "commondir", text)
		if err := CheckGitFence(dir); err != nil {
			t.Fatal(err)
		}
	}
	gitFenceFile(t, dir, "commondir", "../")
	requireGitDenial(t, dir, "Git common directory")
	for _, name := range []string{"objects/info/alternates", "objects/pack/sub/HTTP-ALTERNATES", "objects/ab/Alternates"} {
		d := localAdmin(t)
		gitFenceFile(t, d, name, "")
		requireGitDenial(t, d, "Git object alternates are forbidden")
	}
	for _, name := range []string{"objects/ab/nested", "objects/info/one/two/three"} {
		d := localAdmin(t)
		if err := os.MkdirAll(filepath.Join(d, name), 0700); err != nil {
			t.Fatal(err)
		}
		requireGitDenial(t, d, "Git object entries must be local regular files")
	}
	for _, name := range []string{"HEAD", "config", "commondir", "objects", "objects/linked", "objects/info/linked", "objects/pack/dangling"} {
		d := localAdmin(t)
		path := filepath.Join(d, name)
		if err := os.Rename(path, path+"-back"); err != nil && !os.IsNotExist(err) {
			t.Fatal(err)
		}
		if err := os.Symlink(path+"-back", path); err != nil {
			t.Fatal(err)
		}
		requireGitDenial(t, d, "Git ")
	}
	link := filepath.Join(t.TempDir(), "linked")
	if err := os.Symlink(dir, link); err != nil {
		t.Fatal(err)
	}
	requireGitDenial(t, link+"/", "local directories")
}
func TestGitOverrides(t *testing.T) {
	dir := localAdmin(t)
	for _, key := range []string{"GIT_DIR", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_QUARANTINE_PATH"} {
		t.Run(key, func(t *testing.T) {
			t.Setenv(key, "")
			var domain *vocab.BbxError
			if err := CheckGitFence(dir); !errors.As(err, &domain) || domain.Code != "ALTERNATES_DENY" {
				t.Fatalf("override %s: %v", key, err)
			}
		})
	}
}
func TestGitDirectoryErrors(t *testing.T) {
	dir := localAdmin(t)
	requireGitDenial(t, filepath.Join(dir, "missing"), "no such")
	other := localAdmin(t)
	info, err := os.Lstat(other)
	if err != nil {
		t.Fatal(err)
	}
	root, err := os.OpenRoot(dir)
	if err != nil {
		t.Fatal(err)
	}
	if handle, err := verifyGitDirectory(root, info); err == nil || handle != nil {
		t.Fatal("replaced directory accepted")
	}
	if err := checkObjectEntries(root, 0); err == nil {
		t.Fatal("closed directory accepted")
	}
	if err := checkObjectEntry(root, "unreadable", 0); err == nil {
		t.Fatal("missing object entry accepted")
	}
	file, err := os.Open(gitFenceFile(t, dir, "test-entry", "."))
	if err != nil {
		t.Fatal(err)
	}
	defer file.Close()
	if err := checkCommonFile(file, info); err == nil {
		t.Fatal("swapped commondir accepted")
	}
}
func TestGitUnreadable(t *testing.T) {
	for _, name := range []string{"objects", "commondir"} {
		dir := localAdmin(t)
		gitFenceFile(t, dir, "commondir", ".")
		path := filepath.Join(dir, name)
		if err := os.Chmod(path, 0); err != nil {
			t.Fatal(err)
		}
		t.Cleanup(func() {
			if err := os.Chmod(path, 0700); err != nil {
				t.Error(err)
			}
		})
		requireGitDenial(t, dir, "permission denied")
	}
}
