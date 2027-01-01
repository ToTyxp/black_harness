package system_test

import (
	"bufio"
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"strings"
	"testing"
)

const replayPackage = "bbx-go/internal/check/sample"

// Every revision changes the tested value. A printed commit header alone
// cannot prove the checker ran that revision's test in its own checkout.
func checkReplayReport(t *testing.T, dir string, value int) {
	t.Helper()
	pkg := filepath.Join(dir, url.PathEscape(replayPackage))
	f, err := os.Open(filepath.Join(pkg, "events.jsonl"))
	if err != nil {
		t.Fatal(err)
	}
	defer f.Close()
	var actions []string
	var output strings.Builder
	lines := bufio.NewScanner(f)
	for lines.Scan() {
		var event struct{ Package, Test, Action, Output string }
		if err := json.Unmarshal(lines.Bytes(), &event); err != nil || event.Package != replayPackage {
			t.Fatalf("bad event in %s: %s (%v)", dir, lines.Text(), err)
		}
		if event.Action != "output" {
			actions = append(actions, event.Test+"."+event.Action)
		}
		if event.Test == "TestReplay" {
			output.WriteString(event.Output)
		}
	}
	if err := lines.Err(); err != nil {
		t.Fatal(err)
	}
	end := "pass"
	if value == 4 {
		end = "fail"
	}
	marker := fmt.Sprintf("replay-value=%d\n", value)
	if !slices.Equal(actions, []string{".start", "TestReplay.run", "TestReplay." + end, "." + end}) ||
		strings.Count(output.String(), marker) != 1 || strings.Contains(output.String(), "checker settings leaked") ||
		(value == 4 && !strings.Contains(output.String(), "fixture mismatch: got 4, want 5")) {
		t.Fatalf("wrong revision %d report in %s: %v\n%s", value, dir, actions, &output)
	}
	profile, err := os.ReadFile(filepath.Join(pkg, "unit.cover"))
	if err != nil {
		t.Fatal(err)
	}
	if !bytes.HasPrefix(profile, []byte("mode: set\n")) || !bytes.Contains(profile, []byte(" 1 1\n")) || bytes.Contains(profile, []byte(" 1 0\n")) != (value == 2) {
		t.Fatalf("wrong revision %d profile: %s", value, profile)
	}
}

func checkReplayOrder(t *testing.T, output, reports string, headers []string, skip int, seen map[string]bool) {
	t.Helper()
	next := skip
	pending := false
	for _, raw := range strings.Split(output, "\n") {
		line := strings.TrimSpace(raw)
		if strings.HasPrefix(line, "commit ") {
			if pending || next >= len(headers) || line != strings.TrimSpace(headers[next]) {
				t.Fatalf("unexpected commit at %d:\n%s", next, output)
			}
			pending = true
		}
		if dir, ok := strings.CutPrefix(line, "unit "); ok {
			if !pending || filepath.Dir(dir) != reports || !strings.HasPrefix(filepath.Base(dir), "unit-") || seen[dir] {
				t.Fatalf("unbound or reused unit report %q:\n%s", dir, output)
			}
			seen[dir] = true
			checkReplayReport(t, dir, next+1)
			next++
			pending = false
		}
	}
	if pending || next != len(headers) {
		t.Fatalf("only %d of %d revisions completed:\n%s", next-skip, len(headers)-skip, output)
	}
	first := "提交 " + strings.Fields(headers[1])[1] + " 复验失败:"
	second := "提交 " + strings.Fields(headers[3])[1] + " 复验失败:"
	_, rest, ok := strings.Cut(output, first)
	uncovered, failed, ordered := strings.Cut(rest, second)
	if !ok || !ordered || strings.Count(output, "复验失败:") != 2 || !strings.Contains(uncovered, "uncovered statements") || !strings.Contains(failed, "go test: exit status 1") {
		t.Fatalf("missing or unordered failure diagnostics:\n%s", output)
	}
}

func TestParallelHistory(t *testing.T) {
	work, err := filepath.EvalSymlinks(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	repo := filepath.Join(work, "repo")
	checker := filepath.Join(work, "bbx-check")
	compileBBX(t, checker, "./cmd/bbx-check")
	env := []string{
		"HOME=" + work, "TMPDIR=" + work, "PATH=" + os.Getenv("PATH"),
		"GOCACHE=" + os.Getenv("GOCACHE"), "GOMODCACHE=" + os.Getenv("GOMODCACHE"),
		"GOENV=off", "GOTOOLCHAIN=local", "GOWORK=off", "GOPROXY=off", "CGO_ENABLED=0", "GOFLAGS=-mod=readonly -buildvcs=false",
		"GIT_CONFIG_GLOBAL=/dev/null", "GIT_CONFIG_NOSYSTEM=1", "GIT_AUTHOR_NAME=BBX", "GIT_COMMITTER_NAME=BBX",
		"GIT_AUTHOR_EMAIL=fixture@example.invalid", "GIT_COMMITTER_EMAIL=fixture@example.invalid",
		"GIT_AUTHOR_DATE=2026-01-01T00:00:00Z", "GIT_COMMITTER_DATE=2026-01-01T00:00:00Z",
	}
	write := func(path, body string) {
		t.Helper()
		path = filepath.Join(repo, path)
		if err := os.MkdirAll(filepath.Dir(path), 0755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(path, []byte(body), 0644); err != nil {
			t.Fatal(err)
		}
	}
	for _, file := range []string{"go.mod", "check-policy.json", "tests/suites.json", "docs/architecture.md", "docs/migration.md"} {
		data, err := os.ReadFile(filepath.Join("../..", file))
		if err != nil {
			t.Fatal(err)
		}
		write(file, string(data))
	}
	git := func(t *testing.T, args ...string) string {
		t.Helper()
		cmd := exec.CommandContext(t.Context(), "git", append([]string{"--no-optional-locks"}, args...)...)
		cmd.Dir, cmd.Env = repo, env
		data, err := cmd.CombinedOutput()
		if err != nil {
			t.Fatalf("git %v: %v\n%s", args, err, data)
		}
		return strings.TrimSpace(string(data))
	}
	git(t, "init", "-qb", "main")
	for i := 1; i <= 5; i++ {
		body := fmt.Sprintf("package sample\nfunc Value() int { return %d }\n", i)
		if i == 2 {
			body += "func Uncovered() int { return 12 }\n"
		}
		write("internal/check/sample/sample.go", body)
		want := i
		if i == 4 {
			want++
		}
		write("internal/check/sample/sample_test.go", fmt.Sprintf(`package sample
import ("os"; "testing")
func TestReplay(t *testing.T) {
 if _, inherited := os.LookupEnv("BBX_CHECK_REPLAY"); inherited { t.Fatal("checker settings leaked") }
 t.Logf("replay-value=%%d",Value())
 if Value() != %d { t.Fatalf("fixture mismatch: got %%d, want %%d", Value(), %d) }
}
`, want, want))
		git(t, "add", "--all")
		git(t, "commit", "-qm", fmt.Sprintf("test(replay):构造提交%d", i))
	}
	git(t, "branch", "accepted", "HEAD~4")
	headers := strings.Split(git(t, "log", "--reverse", "--format=commit %H tree %T parent %P"), "\n")
	if len(headers) != 5 {
		t.Fatal(headers)
	}
	t.Logf("frozen history:\n%s", strings.Join(headers, "\n"))
	refs := git(t, "show-ref")
	worktrees := git(t, "worktree", "list", "--porcelain")
	index := filepath.Join(repo, ".git", "index")
	original, err := os.ReadFile(index)
	if err != nil {
		t.Fatal(err)
	}
	seen := map[string]bool{}
	reports := filepath.Join(repo, ".git", "bbx")
	for _, tc := range []struct {
		plan string
		base []string
	}{
		{"1x4", nil},
		{"2x3", nil}, {"4x2", []string{"accepted"}}, {"3x3", nil},
	} {
		t.Run(tc.plan, func(t *testing.T) {
			cmd := exec.CommandContext(t.Context(), checker, append([]string{"merge"}, tc.base...)...)
			cmd.Dir, cmd.Env = repo, append(slices.Clone(env), "BBX_CHECK_REPLAY="+tc.plan)
			raw, err := cmd.CombinedOutput()
			var exit *exec.ExitError
			if !errors.As(err, &exit) || exit.ExitCode() != 1 {
				t.Fatalf("expected rejection: %v\n%s", err, raw)
			}
			data, err := os.ReadFile(index)
			if err != nil || !bytes.Equal(data, original) {
				t.Fatalf("index changed: %v", err)
			}
			if git(t, "show-ref") != refs || git(t, "worktree", "list", "--porcelain") != worktrees || git(t, "status", "--porcelain", "--ignored") != "" {
				t.Fatal("merge changed refs or checkouts")
			}
			out := string(raw)
			if strings.Contains("\n"+out, "\nfinal ") {
				t.Fatalf("failed history reached final:\n%s", out)
			}
			entries, err := os.ReadDir(reports)
			if err != nil && !os.IsNotExist(err) {
				t.Fatal(err)
			}
			count := 0
			for _, entry := range entries {
				if entry.IsDir() && strings.HasPrefix(entry.Name(), "unit-") {
					count++
				}
			}
			if tc.plan == "3x3" {
				if count != len(seen) || !strings.Contains(out, "BBX_CHECK_REPLAY") || strings.Contains(out, "commit ") || strings.Contains(out, "unit ") {
					t.Fatalf("excess slots not rejected before replay:\n%s", out)
				}
				return
			}
			checkReplayOrder(t, out, reports, headers, len(tc.base), seen)
			if len(seen) != count {
				t.Fatalf("unreported unit runs: %d reports for %d printed paths", count, len(seen))
			}
		})
	}
}
