package suite

import (
	"bytes"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func fixture(t *testing.T, name, tests string) (string, []string) {
	t.Helper()
	root := t.TempDir()
	dir := filepath.Join(root, "tests", name)
	if err := os.MkdirAll(dir, 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(root, "go.mod"), []byte("module bbx-go\n\ngo 1.25.0\n"), 0600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "probe_test.go"), []byte("package probe\n"+tests), 0600); err != nil {
		t.Fatal(err)
	}
	scratch := t.TempDir()
	return root, []string{
		"PATH=" + os.Getenv("PATH"), "GOCACHE=" + os.Getenv("GOCACHE"), "TMPDIR=" + scratch, "HOME=" + scratch,
		"GOWORK=off", "GOTOOLCHAIN=local", "GOENV=off", "GOPROXY=off", "CGO_ENABLED=0",
	}
}

func evidence(t *testing.T, dir, name, action string) []byte {
	t.Helper()
	data, err := os.ReadFile(filepath.Join(dir, name+".jsonl"))
	if err != nil {
		t.Fatal(err)
	}
	var last struct{ Package, Action string }
	for _, line := range bytes.Split(bytes.TrimSpace(data), []byte("\n")) {
		if err := json.Unmarshal(line, &last); err != nil {
			t.Fatalf("corrupt event %q: %v", line, err)
		}
	}
	if last.Package != "bbx-go/tests/"+name || last.Action != action {
		t.Fatalf("unexpected final event %+v", last)
	}
	return data
}

func TestIntegrationEvidence(t *testing.T) {
	t.Parallel()
	root, env := fixture(t, "integration", `
import (
	"os"
	"testing"
)
func TestHandoff(t *testing.T) {
	if os.Getenv("CGO_ENABLED")!="0" { t.Fatal("unexpected CGO") }
}
`)
	var out bytes.Buffer
	dir := t.TempDir()
	if err := Integration(root, env, dir, &out); err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(out.String(), "bbx-go/tests/integration") {
		t.Errorf("missing package in summary: %q", out.String())
	}
	first := evidence(t, dir, "integration", "pass")
	if err := Integration(root, env, dir, &out); err == nil || !os.IsExist(err) {
		t.Fatalf("expected exclusive evidence, got %v", err)
	}
	if !bytes.Equal(first, evidence(t, dir, "integration", "pass")) {
		t.Fatal("prior evidence changed")
	}
}

func TestRejectIncomplete(t *testing.T) {
	for _, tc := range []struct{ name, tests, action string }{
		{"failed", `import "testing"
func TestFailed(t *testing.T) { t.Fatal("failure") }`, "fail"},
		{"skipped", `import "testing"
func TestSkipped(t *testing.T) { t.Skip("skip") }`, "pass"},
		{"empty", "", "pass"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			t.Parallel()
			root, env := fixture(t, "integration", tc.tests)
			dir := t.TempDir()
			var out bytes.Buffer
			if err := Integration(root, env, dir, &out); err == nil || !strings.Contains(err.Error(), "integration.jsonl") {
				t.Fatalf("missing rejection or diagnosis: %v", err)
			}
			evidence(t, dir, "integration", tc.action)
		})
	}
}
