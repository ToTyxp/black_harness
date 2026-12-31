package worktree_occ

import (
	"encoding/json"
	"errors"
	"io/fs"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"syscall"
	"testing"

	"bbx-go/contracts/primitives/atomicio"
	"bbx-go/contracts/primitives/runtimeenv"
	"bbx-go/vocab"
)

func cowOK(t *testing.T, err error) {
	t.Helper()
	if err != nil {
		t.Fatal(err)
	}
}

func cowGit(t *testing.T, repo string, args ...string) string {
	t.Helper()
	v, err := Output(repo, args...)
	cowOK(t, err)
	return strings.TrimSpace(string(v))
}

func cowCommit(t *testing.T, repo, text string) string {
	t.Helper()
	cowOK(t, os.WriteFile(filepath.Join(repo, "base.txt"), []byte(text), 0600))
	cowGit(t, repo, "add", "base.txt")
	cowGit(t, repo, "-c", "user.name=test", "-c", "user.email=x@example.invalid", "commit", "-q", "-m", "snapshot")
	return cowGit(t, repo, "rev-parse", "HEAD")
}

func cowRepo(t *testing.T, branch, initial string) (string, string) {
	t.Helper()
	t.Setenv("BBX_CACHE_DIR", t.TempDir())
	repo := t.TempDir()
	cowGit(t, repo, "init", "-q", "--template=", "-b", branch)
	return repo, cowCommit(t, repo, initial)
}

func cowExistence(t *testing.T, path string, want bool) {
	t.Helper()
	if _, err := os.Lstat(path); err != nil && !errors.Is(err, os.ErrNotExist) || (err == nil) != want {
		t.Fatalf("%s existence want=%v, stat=%v", path, want, err)
	}
}

func TestCowSandboxContract(t *testing.T) {
	data, err := os.ReadFile("../../tests/fixtures/occcow.json")
	cowOK(t, err)
	var frozen struct {
		Cases []struct {
			Committed, Worktree, Private string
			Checkout                     string `json:"expected_checkout"`
			Original                     string `json:"expected_original"`
			Links                        uint64 `json:"object_links"`
			Open                         bool   `json:"after_unconfirmed_close"`
			Stopped                      bool   `json:"after_stop"`
		}
	}
	cowOK(t, json.Unmarshal(data, &frozen))
	if len(frozen.Cases) == 0 {
		t.Fatal("missing frozen checkout")
	}
	for _, tc := range frozen.Cases {
		repo, head := cowRepo(t, "main", tc.Committed)
		original := filepath.Join(repo, "base.txt")
		cowOK(t, os.WriteFile(original, []byte(tc.Worktree), 0600))
		s, err := CowSandboxAt(repo, head, head, "", "")
		cowOK(t, err)
		root := filepath.Dir(s.Checkout)
		_, status, err := atomicio.TryLockExisting(filepath.Join(root, cowLock))
		if err != nil || status != "busy" {
			t.Fatalf("sandbox visible without lock: %q %v", status, err)
		}
		path := filepath.Join(s.Checkout, "base.txt")
		text, err := os.ReadFile(path)
		if err != nil || string(text) != tc.Checkout || cowGit(t, s.Checkout, "rev-parse", "HEAD") != head {
			t.Fatalf("checkout=%q %v", text, err)
		}
		if cowGit(t, s.Checkout, "remote") != "" || cowGit(t, s.Checkout, "branch", "--show-current") != "" {
			t.Fatal("attached or remote-backed checkout")
		}
		objects := 0
		cowOK(t, filepath.WalkDir(filepath.Join(s.Checkout, ".git", "objects"), func(path string, d fs.DirEntry, err error) error {
			if err != nil || d.IsDir() {
				return err
			}
			info, err := d.Info()
			cowOK(t, err)
			if info.Name() == "alternates" || uint64(info.Sys().(*syscall.Stat_t).Nlink) != tc.Links {
				t.Errorf("shared object: %s", path)
			}
			objects++
			return nil
		}))
		if objects == 0 {
			t.Fatal("no objects to validate")
		}
		cowOK(t, os.WriteFile(path, []byte(tc.Private), 0600))
		text, err = os.ReadFile(original)
		if err != nil || string(text) != tc.Original {
			t.Fatalf("source changed %q %v", text, err)
		}
		cowOK(t, s.Close())
		cowExistence(t, root, tc.Open)
		cowOK(t, s.MarkStopped())
		cowExistence(t, root, tc.Stopped)
		cowOK(t, s.MarkStopped())
		cowOK(t, s.Close())
	}
}

func TestCowFrozenRefs(t *testing.T) {
	repo, head := cowRepo(t, "main", "first")
	other := cowCommit(t, repo, "second")
	tip := cowCommit(t, repo, "third")
	config := t.TempDir()
	const branch = "refs/heads/feature"
	s, err := CowSandboxAt(repo, head, other, branch, config)
	cowOK(t, err)
	if !strings.HasPrefix(filepath.Base(s.root), runtimeenv.SandboxPrefix(cowCache, config)) {
		t.Fatal("pool namespace lost")
	}
	for ref, want := range map[string]string{"HEAD": head, branch: other, vocab.MainRef: tip} {
		if got := cowGit(t, s.Checkout, "rev-parse", ref); got != want {
			t.Errorf("%s=%s want %s", ref, got, want)
		}
	}
	cowOK(t, s.MarkStopped())
	cowExistence(t, s.root, true)
	cowOK(t, s.Close())
	cowExistence(t, s.root, false)
	repo, head = cowRepo(t, "dev", "first")
	s, err = CowSandboxAt(repo, head, "", branch, config)
	cowOK(t, err)
	if got := cowGit(t, s.Checkout, "for-each-ref", "refs/heads"); got != "" {
		t.Fatalf("unexpected branch %q", got)
	}
	cowOK(t, s.MarkStopped())
	cowOK(t, s.Close())
}

func TestCowFailures(t *testing.T) {
	repo, head := cowRepo(t, "main", "first")
	bad := strings.Repeat("f", len(head))
	blob := cowGit(t, repo, "rev-parse", "HEAD:base.txt")
	for _, tc := range [][3]string{{repo, bad, ""}, {repo, head, bad}, {repo, blob, ""}, {filepath.Join(t.TempDir(), "missing"), head, ""}} {
		if s, err := CowSandboxAt(tc[0], tc[1], tc[2], "", ""); err == nil || s != nil {
			t.Fatalf("unexpected checkout for %q", tc)
		}
	}
	root := filepath.Join(os.Getenv("BBX_CACHE_DIR"), cowCache)
	entries, err := os.ReadDir(root)
	if err != nil || len(entries) != 0 {
		t.Fatalf("leaked checkout %v %v", entries, err)
	}
	if _, err := stageCheckout("../cache", "p"); err == nil {
		t.Fatal("bad cache accepted")
	}
	if _, err := stageCheckout(cowCache, "bad/prefix"); err == nil {
		t.Fatal("bad prefix accepted")
	}
	if _, err := publishCow(filepath.Join(root, "missing")); err == nil {
		t.Fatal("published absent directory")
	}
	stage := filepath.Join(root, cowStaging+"-busy")
	cowOK(t, os.MkdirAll(filepath.Join(stage, cowLock), 0700))
	if _, err := publishCow(stage); err == nil {
		t.Fatal("published nonfile lock")
	}
	cowExistence(t, stage, false)
	cowOK(t, os.Mkdir(stage, 0700))
	existing := filepath.Join(root, cowCache+"-busy")
	cowOK(t, os.WriteFile(existing, []byte("foreign"), 0600))
	if _, err := publishCow(stage); err == nil {
		t.Fatal("overwrote another checkout")
	}
	cowExistence(t, existing, true)
	if err := checkoutAt(existing, repo, head, "", ""); err == nil {
		t.Fatal("git init at a file")
	}
	t.Setenv("BBX_CACHE_DIR", existing)
	if s, err := CowSandboxAt(repo, head, head, "", ""); err == nil || s != nil {
		t.Fatal("ignored cache failure")
	}
	t.Setenv("PATH", t.TempDir())
	if err := pinCowRef(repo, repo, vocab.MainRef, head, false); err == nil {
		t.Fatal("ignored Git launch failure")
	}
}

func TestCowOptionalMain(t *testing.T) {
	repo, head := cowRepo(t, "dev", "changed")
	missing := strings.Repeat("f", len(head))
	cowOK(t, pinCowRef(repo, repo, vocab.MainRef, missing, true))
	if got, err := RefOID(repo, vocab.MainRef); err != nil || got != "" {
		t.Fatalf("optional main must remain absent, got %q: %v", got, err)
	}
	if err := pinCowRef(repo, repo, "refs/heads/required", missing, false); err == nil {
		t.Fatal("missing comparison base accepted")
	}
}

func TestCowLateStopIdentity(t *testing.T) {
	for _, mode := range []string{"race", "replaced", "gone", "busy"} {
		t.Run(mode, func(t *testing.T) {
			t.Setenv("BBX_CACHE_DIR", t.TempDir())
			s, err := stageCheckout(cowCache, cowStaging+"-")
			cowOK(t, err)
			if mode == "race" {
				var wg sync.WaitGroup
				for _, op := range []func() error{s.Close, s.MarkStopped, s.Close, s.MarkStopped} {
					wg.Go(func() {
						if err := op(); err != nil {
							t.Error(err)
						}
					})
				}
				wg.Wait()
				cowExistence(t, s.root, false)
				return
			}
			cowOK(t, s.Close())
			switch mode {
			case "replaced":
				cowOK(t, os.Rename(s.root, s.root+"-old"))
				cowOK(t, os.Mkdir(s.root, 0700))
				cowOK(t, os.WriteFile(filepath.Join(s.root, cowLock), nil, 0600))
			case "gone":
				cowOK(t, os.RemoveAll(s.root))
			case "busy":
				guard, err := atomicio.FileLock(filepath.Join(s.root, cowLock), true)
				cowOK(t, err)
				defer guard.Close()
			}
			cowOK(t, s.MarkStopped())
			cowExistence(t, s.root, mode != "gone")
		})
	}
}
