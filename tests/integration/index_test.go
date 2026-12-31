package integration_test

import (
	"bytes"
	"encoding/json"
	"io"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"

	"bbx-go/internal/check/candidate"
	"bbx-go/internal/check/inventory"
	"bbx-go/internal/check/unit"
)

const (
	sample = "bbx-go/internal/check/sample"
	code   = "package sample\nfunc Value(n int) int { return n }\n"
	test   = `package sample
import "testing"
func TestValue(t *testing.T) {
	if Value(1) != 1 { t.Fatal("wrong value") }
}
`
)

type repo struct {
	root string
	env  []string
}

func newRepo(t *testing.T) repo {
	t.Helper()
	r := repo{t.TempDir(), []string{
		"PATH=" + os.Getenv("PATH"), "HOME=" + t.TempDir(), "TMPDIR=" + t.TempDir(),
		"CGO_ENABLED=0", "GOWORK=off", "GOENV=off", "GOPROXY=off", "GOTOOLCHAIN=local",
		"GOFLAGS=-mod=readonly -buildvcs=false", "GIT_CONFIG_NOSYSTEM=1",
	}}
	if cache := os.Getenv("GOCACHE"); cache != "" {
		r.env = append(r.env, "GOCACHE="+cache)
	}
	r.git(t, "init", "-q")
	r.write(t, "go.mod", "module bbx-go\n")
	r.write(t, "internal/check/sample/value.go", code)
	r.write(t, "internal/check/sample/value_test.go", test)
	r.git(t, "add", ".")
	return r
}

func (r repo) git(t *testing.T, args ...string) string {
	t.Helper()
	cmd := exec.Command("git", args...)
	cmd.Dir, cmd.Env = r.root, r.env
	out, err := cmd.CombinedOutput()
	if err != nil {
		t.Fatalf("git %v: %v\n%s", args, err, out)
	}
	return strings.TrimSpace(string(out))
}

func (r repo) write(t *testing.T, name, contents string) {
	t.Helper()
	path := filepath.Join(r.root, name)
	if err := os.MkdirAll(filepath.Dir(path), 0755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, []byte(contents), 0644); err != nil {
		t.Fatal(err)
	}
}

// Exercise the same handoff for successful runs, missing tests, coverage
// failures and nonzero test exits. A package-level pass alone is insufficient.
func (r repo) check(t *testing.T, reports, wantError string, count int) map[string]string {
	t.Helper()
	wantTree := r.git(t, "write-tree")
	var snapshot string
	var events bytes.Buffer
	err := candidate.Check(r.root, r.env, "", func(dir, tree, parent string) error {
		snapshot = dir
		if dir == r.root || tree != wantTree || parent != "" {
			t.Fatalf("unexpected candidate %s %s %s, want isolated initial tree %s", dir, tree, parent, wantTree)
		}
		packages, err := inventory.List(dir, r.env)
		if err != nil || len(packages) != count {
			t.Fatalf("inventory: %+v, %v; want %d packages", packages, err, count)
		}
		return unit.Run(dir, r.env, reports, packages, &events)
	})
	if snapshot == "" {
		t.Fatalf("no candidate inspected: %v", err)
	}
	if wantError == "" && err != nil {
		t.Fatalf("candidate: %v\n%s", err, &events)
	}
	if wantError != "" && (err == nil || !strings.Contains(err.Error(), wantError)) {
		t.Fatalf("candidate: %v, want diagnostic %q\n%s", err, wantError, &events)
	}
	if got := r.git(t, "write-tree"); got != wantTree {
		t.Fatalf("index tree changed from %s to %s", wantTree, got)
	}
	if _, err := os.Stat(snapshot); !os.IsNotExist(err) {
		t.Fatalf("snapshot %s was not cleaned up: %v", snapshot, err)
	}
	result := make(map[string]string)
	d := json.NewDecoder(&events)
	for {
		var event struct{ Action, Package, Test string }
		if err := d.Decode(&event); err == io.EOF {
			return result
		} else if err != nil {
			t.Fatal(err)
		}
		if event.Test == "TestValue" {
			result[event.Package] = event.Action
		}
	}
}

func TestUnstagedRepairAndStaleReports(t *testing.T) {
	r := newRepo(t)
	reports := t.TempDir()
	if got := r.check(t, reports, "", 1); got[sample] != "pass" {
		t.Fatalf("missing initial test pass: %v", got)
	}
	profile := filepath.Join(reports, url.PathEscape(sample), "unit.cover")
	before, err := os.ReadFile(profile)
	if err != nil || !bytes.Contains(before, []byte(sample+"/value.go:")) {
		t.Fatalf("missing initial coverage: %s, %v", before, err)
	}

	const name = "internal/check/sample/value.go"
	r.write(t, name, "package sample\nfunc Value(n int) int { if n < 0 { return -n }; return n }\n")
	r.git(t, "add", name)
	r.write(t, name, code)
	if got := r.check(t, reports, sample, 1); len(got) != 0 {
		t.Fatalf("reused reports directory: %v", got)
	}
	after, err := os.ReadFile(profile)
	if err != nil || !bytes.Equal(before, after) {
		t.Fatalf("previous evidence changed: %v", err)
	}
	if got := r.check(t, t.TempDir(), "value.go:", 1); got[sample] != "pass" {
		t.Fatalf("the test should pass while coverage fails: %v", got)
	}
	if out := r.git(t, "diff", "--name-only"); out != name {
		t.Fatalf("unstaged repair not preserved: %s", out)
	}

	r.write(t, name, "package sample\nfunc Value(n int) int { return n + 1 }\n")
	r.git(t, "add", name)
	if got := r.check(t, t.TempDir(), sample, 1); got[sample] != "fail" {
		t.Fatalf("missing subprocess test failure: %v", got)
	}
}

func TestPackageWithUnstagedTests(t *testing.T) {
	r := newRepo(t)
	const second = "internal/check/second"
	r.write(t, second+"/value.go", code)
	r.git(t, "add", second)
	r.write(t, second+"/value_test.go", test)
	r.check(t, t.TempDir(), "bbx-go/"+second, 2)
	r.git(t, "add", second)
	got := r.check(t, t.TempDir(), "", 2)
	if got[sample] != "pass" || got["bbx-go/"+second] != "pass" {
		t.Fatalf("want independent passes for both packages, got %v", got)
	}
}
