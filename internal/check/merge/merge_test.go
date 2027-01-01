package merge

import (
	"errors"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"strings"
	"testing"
)

// Adapt the original serial assertions without sharing mutable test state
// between parallel visitors.
func serial(visit func(string) error) History {
	return History{Workers: 1, Output: io.Discard, Visit: func(rev Revision, w io.Writer) error {
		io.WriteString(w, rev.ID)
		return visit(rev.ID)
	}}
}

type fixture struct {
	t    *testing.T
	root string
	env  []string
}

func newRepo(t *testing.T) fixture {
	root := t.TempDir()
	r := fixture{t, root, []string{
		"HOME=" + root, "TMPDIR=" + os.TempDir(), "PATH=" + os.Getenv("PATH"),
		"GIT_CONFIG_NOSYSTEM=1", "GIT_AUTHOR_NAME=Test", "GIT_COMMITTER_NAME=Test",
		"GIT_AUTHOR_EMAIL=test@example.org", "GIT_COMMITTER_EMAIL=test@example.org",
	}}
	r.git("init", "-q", "-b", "main")
	return r
}

func (r fixture) command(args ...string) *exec.Cmd {
	cmd := exec.Command("git", args...)
	cmd.Dir, cmd.Env = r.root, r.env
	return cmd
}

func (r fixture) git(args ...string) string {
	r.t.Helper()
	out, err := r.command(args...).CombinedOutput()
	if err != nil {
		r.t.Fatalf("git %v: %v %s", args, err, out)
	}
	return strings.TrimSpace(string(out))
}

func (r fixture) write(path, text string) {
	r.t.Helper()
	if err := os.WriteFile(filepath.Join(r.root, path), []byte(text), 0600); err != nil {
		r.t.Fatal(err)
	}
}

func (r fixture) commit(text string) string {
	r.t.Helper()
	r.write("input", text)
	r.git("add", "input")
	r.git("commit", "-qm", text)
	return r.git("rev-parse", "HEAD")
}

func (r fixture) unexpected(rev string) error {
	r.t.Fatalf("unexpected callback on %s", rev)
	return nil
}

func (r fixture) reject(base, diagnostic string) {
	r.t.Helper()
	err := Check(r.root, r.env, base, serial(r.unexpected), r.unexpected)
	if err == nil || !strings.Contains(err.Error(), diagnostic) {
		r.t.Fatalf("want %q, got %v", diagnostic, err)
	}
}

func TestReplayMerge(t *testing.T) {
	r := newRepo(t)
	first := r.commit("first")
	r.git("switch", "-qc", "side")
	side := r.commit("second")
	r.git("switch", "-q", "main")
	r.git("commit", "--allow-empty", "-qm", "third")
	third := r.git("rev-parse", "HEAD")
	r.git("merge", "-qm", "merge", "side")
	last := r.git("rev-parse", "HEAD")

	for _, tc := range []struct {
		base string
		want []string
	}{
		{"", []string{first, side, third, last}},
		{"side", []string{third, last}},
		{last, nil},
	} {
		var got []string
		var final []string
		err := Check(r.root, r.env, tc.base, serial(func(rev string) error {
			if len(final) != 0 {
				t.Fatal("history after final")
			}
			got = append(got, rev)
			return nil
		}), func(rev string) error {
			final = append(final, rev)
			return nil
		})
		if err != nil || !slices.Equal(final, []string{last}) {
			t.Fatalf("base %q: final %v, err %v", tc.base, final, err)
		}
		// The two independent branches may be returned in either order.
		if tc.base == "" && len(got) == 4 && got[1] == third {
			got[1], got[2] = got[2], got[1]
		}
		if !slices.Equal(got, tc.want) {
			t.Fatalf("base %q: replayed %v, want %v", tc.base, got, tc.want)
		}
	}
}

func TestBrokenIntermediateCommit(t *testing.T) {
	r := newRepo(t)
	base := r.commit("good")
	bad := r.commit("bad")
	r.commit("fixed")
	problem := errors.New("invalid input")
	err := Check(r.root, r.env, base, serial(func(rev string) error {
		if r.git("show", rev+":input") == "bad" {
			return problem
		}
		return nil
	}), r.unexpected)
	if !errors.Is(err, problem) || !strings.Contains(err.Error(), bad) {
		t.Fatalf("lost failure or commit ID: %v", err)
	}
}

func TestRejectIncompleteHistory(t *testing.T) {
	r := newRepo(t)
	r.reject("", "HEAD")
	r.commit("first")
	r.reject("--help", "--help^{commit}")
	r.git("switch", "-qc", "other")
	r.commit("branch")
	r.git("switch", "-q", "main")
	r.commit("main")
	r.reject("other", "包含目标")
	if err := r.command("merge", "other").Run(); err == nil || r.git("ls-files", "-u") == "" {
		t.Fatal("expected merge conflict")
	}
	r.reject("", "合并尚未提交")
	r.git("merge", "--abort")

	shallow := t.TempDir()
	r.git("clone", "-q", "--depth=1", "--no-local", r.root, shallow)
	fixture{t, shallow, r.env}.reject("", "浅克隆")
	r.root = filepath.Join(r.root, "missing")
	r.reject("", "rev-parse")
}

func TestRejectInvalidRevision(t *testing.T) {
	r := newRepo(t)
	err := (repository{r.root, r.env}).replay(revisions{head: "missing"}, serial(r.unexpected))
	if err == nil || !strings.Contains(err.Error(), "rev-list") {
		t.Fatalf("expected failure listing history: %v", err)
	}
}

func TestFinalCandidate(t *testing.T) {
	denied := errors.New("final failed")
	for _, tc := range []struct {
		name   string
		action func(fixture) error
		want   string
	}{
		{"failure", func(fixture) error { return denied }, denied.Error()},
		{"head", func(r fixture) error { r.commit("another"); return nil }, "目标或候选变化"},
		{"base", func(r fixture) error { r.git("branch", "-f", "target", "HEAD"); return nil }, "目标或候选变化"},
		{"unstaged", func(r fixture) error { r.write("input", "edited"); return nil }, "不干净"},
		{"untracked", func(r fixture) error { r.write("extra", "new"); return nil }, "不干净"},
		{"staged", func(r fixture) error {
			r.write("input", "edited")
			r.git("add", "input")
			return nil
		}, "不干净"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			r := newRepo(t)
			r.commit("first")
			r.git("branch", "target")
			head := r.commit("last")
			err := Check(r.root, r.env, "target", serial(func(string) error { return nil }), func(rev string) error {
				if rev != head {
					t.Fatalf("got %s, want %s", rev, head)
				}
				return tc.action(r)
			})
			if err == nil || !strings.Contains(err.Error(), tc.want) {
				t.Fatalf("want %q, got %v", tc.want, err)
			}
			if tc.name == "failure" && !errors.Is(err, denied) {
				t.Fatalf("lost cause: %v", err)
			}
		})
	}
}
