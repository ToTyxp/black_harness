package worktree_occ

import (
	"bufio"
	"bytes"
	"io"
	"os"
	"path/filepath"
	"strings"
	"syscall"
	"testing"
)

func TestVerifyCandidateIsolation(t *testing.T) {
	repo := gitTestRepo(t)
	base := gitTestCommit(t, repo, "README", "old\n")
	if err := os.Mkdir(filepath.Join(repo, "bin"), 0755); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink("README", filepath.Join(repo, "alias")); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(repo, "bin", "tool"), []byte("data\n"), 0755); err != nil {
		t.Fatal(err)
	}
	gitTestLine(t, repo, "add", ".")
	head := gitTestCommit(t, repo, "README", "candidate\n")
	root := t.TempDir()
	if err := materializeVerifyTree(repo, head, root); err != nil {
		t.Fatal(err)
	}
	private := filepath.Join(t.TempDir(), "private")
	if err := copyVerifyTree(root, private); err != nil {
		t.Fatal(err)
	}
	for _, path := range []string{root, private} {
		if gitTestLine(t, path, "rev-parse", "HEAD") != head || gitTestLine(t, path, "remote") != "" || gitTestLine(t, path, "status", "--porcelain") != "" {
			t.Fatal("checkout differs from HEAD")
		}
		if exists, err := CommitExists(path, base); err != nil || exists {
			t.Fatalf("parent exposed: %v %v", exists, err)
		}
		if gitTestLine(t, path, "rev-list", "--count", "--all") != "1" {
			t.Fatal("unexpected commit history")
		}
		if _, err := os.Stat(filepath.Join(path, ".git", "objects", "info", "alternates")); !os.IsNotExist(err) {
			t.Fatal("unexpected alternates")
		}
		if got, err := os.Readlink(filepath.Join(path, "alias")); err != nil || got != "README" {
			t.Errorf("alias %v %v", got, err)
		}
		if info, err := os.Stat(filepath.Join(path, "bin", "tool")); err != nil || info.Mode().Perm() != 0755 {
			t.Errorf("lost executable mode: %v %v", info, err)
		}
	}
	if err := os.WriteFile(filepath.Join(private, "README"), []byte("changed"), 0600); err != nil {
		t.Fatal(err)
	}
	if data, err := os.ReadFile(filepath.Join(root, "README")); err != nil || string(data) != "candidate\n" {
		t.Fatalf("template mutation: %q %v", data, err)
	}
	if err := os.Symlink("../outside", filepath.Join(repo, "escape")); err != nil {
		t.Fatal(err)
	}
	gitTestLine(t, repo, "add", "escape")
	escaped := gitTestCommit(t, repo, "README", "unsafe")
	if err := materializeVerifyTree(repo, escaped, t.TempDir()); err == nil || !strings.Contains(err.Error(), "symlink escapes") {
		t.Fatalf("escape accepted: %v", err)
	}
}

func TestVerifyObjectFailures(t *testing.T) {
	repo := gitTestRepo(t)
	head := gitTestCommit(t, repo, "base", "base")
	missing := filepath.Join(t.TempDir(), "missing")
	if err := materializeVerifyTree(repo, "missing", t.TempDir()); err == nil {
		t.Fatal("invalid tree")
	}
	if err := installVerifyTree(missing, head, t.TempDir()); err == nil {
		t.Fatal("missing repository")
	}
	if err := materializeVerifyTree(repo, head, missing); err == nil {
		t.Fatal("missing destination")
	}
	if err := pinVerification(repo, t.TempDir(), head, "sha1", "missing\n"); err == nil {
		t.Fatal("missing object")
	}
	if err := pinVerifyIndex(missing, head); err == nil {
		t.Fatal("missing metadata")
	}
	if err := pinVerifyIndex(gitTestRepo(t), head); err == nil {
		t.Fatal("ref accepted unknown object")
	}
	occupied := t.TempDir()
	if err := os.Mkdir(filepath.Join(occupied, "base"), 0700); err != nil {
		t.Fatal(err)
	}
	if err := materializeVerifyTree(repo, head, occupied); err == nil {
		t.Fatal("overwrote existing directory")
	}
	if err := copyVerifyTree(missing, t.TempDir()); err == nil {
		t.Fatal("missing clone source")
	}
	if err := copyVerifyFile(missing, occupied); err == nil {
		t.Fatal("missing file")
	}
	if err := copyVerifyLink(occupied, missing); err == nil {
		t.Fatal("copied directory as symlink")
	}
	if err := syscall.Mkfifo(filepath.Join(occupied, "fifo"), 0600); err != nil {
		t.Fatal(err)
	}
	if err := copyVerifyTree(occupied, missing); err == nil || !strings.Contains(err.Error(), "Unsupported") {
		t.Fatalf("copied FIFO: %v", err)
	}
}

func TestVerifyBlobProtocol(t *testing.T) {
	root := t.TempDir()
	if err := os.Mkdir(filepath.Join(root, "invalid"), 0700); err != nil {
		t.Fatal(err)
	}
	var sent bytes.Buffer
	for _, tc := range []struct{ mode, name, reply string }{
		{"100644", "absent", "missing\n"}, {"100644", "bad", "id blob -1\n"}, {"100644", "short", "id blob 2\na"},
		{"120000", "incomplete", "id blob 1\n"}, {"120000", "invalid", "id blob 1\nx\n"},
		{"100644", "separator", "id blob 1\nx!"},
	} {
		e := verifyEntry{tc.mode, "id", tc.name}
		if err := e.write(root, &sent, bufio.NewReader(strings.NewReader(tc.reply))); err == nil {
			t.Errorf("%s accepted", tc.name)
		}
	}
	reader, writer := io.Pipe()
	reader.Close()
	defer writer.Close()
	if err := (verifyEntry{"100644", "id", "file"}).write(root, writer, nil); err == nil {
		t.Error("write failure ignored")
	}
}
