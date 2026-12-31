package worktree_occ

import (
	"encoding/json"
	"errors"
	"io"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"testing/iotest"

	"bbx-go/contracts/ports/worktree"
)

func logCheckout(t *testing.T) string {
	t.Helper()
	root := t.TempDir()
	for _, name := range []string{"base.txt", "src/report", "src/report(1).py", "src/two words.py", "src/[route].py", ".git/HEAD", ".jj/HEAD", "src/消息.go"} {
		p := filepath.Join(root, name)
		if err := os.MkdirAll(filepath.Dir(p), 0700); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(p, nil, 0600); err != nil {
			t.Fatal(err)
		}
	}
	return root
}

func TestVerifyLogContract(t *testing.T) {
	root := logCheckout(t)
	data, err := os.ReadFile("../../tests/fixtures/occlog.json")
	if err != nil {
		t.Fatal(err)
	}
	var fixture struct {
		Cases []struct {
			Padding, NextPadding, Lines int
			Line, Next                  string
			Paths                       []string
			Empty                       bool
		}
	}
	if err := json.Unmarshal(data, &fixture); err != nil || len(fixture.Cases) == 0 {
		t.Fatalf("fixture: %v", err)
	}
	for i, tc := range fixture.Cases {
		text := strings.Repeat(" ", tc.Padding) + tc.Line + strings.Repeat(" ", tc.NextPadding) + tc.Next
		got, err := collectLog(strings.NewReader(text), root, worktree.VerifyOutputTailBytes)
		if err != nil || got.empty != tc.Empty || got.paths == nil || !slices.Equal(got.paths, tc.Paths) || got.preview.Lines() != tc.Lines || got.preview.Size() != len(text) {
			t.Fatalf("case %d: empty %t paths %v lines %d err %v", i, got.empty, got.paths, got.preview.Lines(), err)
		}
		if n := len(got.preview.Text()); n > worktree.VerifyOutputTailBytes {
			t.Fatalf("preview: %d bytes", n)
		}
	}
}

func TestVerifyLogPaths(t *testing.T) {
	root := logCheckout(t)
	outside := filepath.Join(t.TempDir(), "outside")
	if err := os.WriteFile(outside, nil, 0600); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(outside, filepath.Join(root, "src", "escape")); err != nil {
		t.Fatal(err)
	}
	// The checker can put TMPDIR below a URL-escaped package name. Quote
	// absolute log operands so that '%' and spaces remain inside the path.
	quoted := func(path string) string {
		if strings.Contains(path, "\"") {
			return "'" + path + "'"
		}
		return "\"" + path + "\""
	}
	line := strings.Join([]string{
		"src/escape", quoted(root + "/base.txt"), quoted(outside), "src/../base.txt", quoted(root + "/.git/HEAD"),
		"'src/two words.py'", "\"src/report(1).py\"", "'src/report(2).py'", "src/[route].py.",
		"./src/消息.go", "\"", "", "src", ".git/HEAD", ".jj/HEAD", "nonexistent",
	}, " ")
	got, err := collectLog(strings.NewReader(line), root, worktree.VerifyOutputTailBytes)
	want := []string{"base.txt", "src/[route].py", "src/report(1).py", "src/two words.py", "src/消息.go"}
	if err != nil || !slices.Equal(got.paths, want) {
		t.Fatalf("paths %v want %v (%v)", got.paths, want, err)
	}
	for _, q := range []string{`"`, "'"} {
		text := strings.Repeat(" ", logChunk-len("src/report(")-1) + q + "src/report(1).py" + q
		got, err := collectLog(strings.NewReader(text), root, worktree.VerifyOutputTailBytes)
		if err != nil || !slices.Equal(got.paths, []string{"src/report(1).py"}) {
			t.Fatalf("split quote: %v %v", got.paths, err)
		}
	}
}

func TestVerifyLogManagedPaths(t *testing.T) {
	// A bare ordinary absolute name must still be one token. The reference
	// accepts punctuation outside that grammar only inside quotes.
	const bare = "/checkout/base.txt"
	if token := logPath.FindString(bare); token != bare {
		t.Fatalf("split absolute path: %q", token)
	}
	root := filepath.Join(t.TempDir(), "bbx-go%2Fboxes%2Fworktree_occ", "local checkout")
	if err := os.MkdirAll(root, 0700); err != nil {
		t.Fatal(err)
	}
	file := filepath.Join(root, "base.txt")
	if err := os.WriteFile(file, nil, 0600); err != nil {
		t.Fatal(err)
	}
	for _, q := range []string{"\"", "'"} {
		got, err := collectLog(strings.NewReader(q+file+q), root, worktree.VerifyOutputTailBytes)
		if err != nil || !slices.Equal(got.paths, []string{"base.txt"}) {
			t.Fatalf("managed path %q: %v %v", file, got.paths, err)
		}
	}
}

func TestVerifyLogSummaries(t *testing.T) {
	for _, tc := range []struct {
		text  string
		empty bool
	}{
		{"\x1b[32mRan 0 tests\x1b[0m", true}, {"Ran 0 tests\n3 passed", false},
		{"collected 0 items", true}, {"running 0 tests\nrunning 1 test", false}, {"No test files found", true},
		{"ok pkg [no tests to run]", true}, {"cargo check", false}, {"no tests ran\nRan 1 test in 0.5s", false},
		{"'quoted' " + strings.Repeat(" ", logChunk) + "no tests ran", true},
		{strings.Repeat(" ", logChunk-12) + "no tests ranx", false},
		{strings.Repeat(" ", logChunk-12) + "no tests ran", true},
		{strings.Repeat("x", logChunk-logOverlap) + "no tests ran" + strings.Repeat(" ", logChunk), false},
	} {
		got, err := collectLog(strings.NewReader(tc.text), "", worktree.VerifyOutputTailBytes)
		if err != nil || got.empty != tc.empty {
			t.Errorf("%q: empty=%v, err=%v", strings.TrimSpace(tc.text), got.empty, err)
		}
	}
	if _, err := collectLog(strings.NewReader(""), "", -1); err == nil {
		t.Error("negative preview size accepted")
	}
	if _, err := collectLog(iotest.ErrReader(io.ErrUnexpectedEOF), "", worktree.VerifyOutputTailBytes); !errors.Is(err, io.ErrUnexpectedEOF) {
		t.Errorf("log read failure lost: %v", err)
	}
}
