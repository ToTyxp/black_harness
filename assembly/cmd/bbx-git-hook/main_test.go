package main

import (
	"bytes"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func writeFile(t *testing.T, path, text string) {
	t.Helper()
	if err := os.MkdirAll(filepath.Dir(path), 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, []byte(text), 0600); err != nil {
		t.Fatal(err)
	}
}

func expectHook(t *testing.T, want string, args ...string) {
	t.Helper()
	var stderr bytes.Buffer
	code := 0
	run(args, &stderr, func(n int) { code = n })
	if want == "" {
		if code != 0 || stderr.Len() != 0 {
			t.Fatalf("%v: %d %s", args, code, stderr.String())
		}
	} else if code != 1 || !strings.Contains(stderr.String(), want) {
		t.Fatalf("%v: expected %q, got %d %s", args, want, code, stderr.String())
	}
}

func mustGit(t *testing.T, args ...string) {
	t.Helper()
	if _, err := hookGit(nil, args...); err != nil {
		t.Fatalf("git %v: %v", args, err)
	}
}

func TestOCCGitHookContract(t *testing.T) {
	var f struct {
		Baseline string
		Cases    []struct {
			Identity [3]string
			Paths    []struct {
				Path     string
				Reject   bool
				Expected any
			}
			Message, Stamped string
		}
	}
	data, err := os.ReadFile("../../../tests/fixtures/occ_git_hook.json")
	if err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal(data, &f); err != nil {
		t.Fatal(err)
	}
	if f.Baseline != "34b70c13aa33e8052f001f2d97695b91aea87f88" || len(f.Cases) == 0 {
		t.Fatal("missing hook card cases")
	}
	for _, c := range f.Cases {
		t.Chdir(t.TempDir())
		mustGit(t, "init", "-q", "-b", "main")
		expectHook(t, "BBX_COMMIT_MSG_REJECT", "commit-msg", "missing")
		for i, key := range []string{"bbx.runId", "bbx.sliceId", "bbx.roundId"} {
			mustGit(t, "config", "--local", key, c.Identity[i])
		}
		const msg = ".git/COMMIT_EDITMSG"
		expectHook(t, "BBX_COMMIT_MSG_REJECT", "commit-msg", msg)
		writeFile(t, msg, "invalid")
		expectHook(t, "Commit title", "commit-msg", msg)
		writeFile(t, msg, c.Message)
		expectHook(t, "", "commit-msg", msg)
		got, err := os.ReadFile(msg)
		if err != nil || string(got) != c.Stamped {
			t.Fatalf("card=%q err=%v", got, err)
		}
		expectHook(t, "BBX_PRECOMMIT_REJECT", "pre-commit")
		writeFile(t, ".task-tmp/scope.json", `{"allowed":["src/"],"protected":["src/private"]}`)
		expectHook(t, "No staged changes", "pre-commit")
		writeFile(t, "src/private", "secret")
		mustGit(t, "add", "src/private")
		expectHook(t, "Protected path", "pre-commit")
		t.Setenv("GIT_INDEX_FILE", ".git/alternate")
		for _, p := range c.Paths {
			if p.Reject || p.Expected != nil {
				t.Fatal("invalid reference path")
			}
			writeFile(t, p.Path, "demo")
			mustGit(t, "add", p.Path)
		}
		old := os.Args
		t.Cleanup(func() { os.Args = old })
		os.Args = []string{"hooks/pre-commit"}
		main()
		expectHook(t, "", "pre-commit")
	}
}

func TestHookFailures(t *testing.T) {
	expectHook(t, "Expected pre-commit", "unknown")
	expectHook(t, "Expected commit message path", "commit-msg")
	root := t.TempDir()
	file := filepath.Join(root, ".task-tmp", "scope.json")
	for _, value := range []string{"{", `{"allowed":[]}`, `{"allowed":[false]}`, `{"allowed":[".."]}`} {
		writeFile(t, file, value)
		if _, err := scopeFile(file); err == nil {
			t.Fatalf("accepted %q", value)
		}
	}
	writeFile(t, file, `{"allowed":["**"],"protected":[]}`)
	for _, fail := range []string{"rev-parse", "diff", "malformed"} {
		err := preCommit(func(_ []byte, args ...string) ([]byte, error) {
			if args[0] == fail {
				return nil, errors.New("git error")
			}
			if args[0] == "rev-parse" {
				return []byte(root + "\n"), nil
			}
			return []byte("bad raw change"), nil
		})
		if err == nil {
			t.Fatalf("ignored %s failure", fail)
		}
	}
}
