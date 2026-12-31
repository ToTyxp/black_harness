package unit

import (
	"bytes"
	"errors"
	"io"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"bbx-go/internal/check/inventory"
)

const (
	testPath   = "bbx-go/sample"
	testSource = "package sample\nconst Name = \"sample\"\nfunc Value() int { return 1 }\n"
)

func fixture(t *testing.T, source, tests string) (string, []string, inventory.Package) {
	t.Helper()
	root := t.TempDir()
	write := func(name, contents string) {
		t.Helper()
		if err := os.WriteFile(filepath.Join(root, name), []byte(contents), 0600); err != nil {
			t.Fatal(err)
		}
	}
	write("go.mod", "module "+testPath+"\n\ngo 1.25.0\n")
	write("sample.go", source)
	p := inventory.Package{Path: testPath}
	if strings.Contains(source, "func ") {
		p.Files = []string{testPath + "/sample.go"}
	} else {
		p.Declarations = []string{testPath + "/sample.go"}
	}
	if tests != "" {
		write("sample_test.go", "package sample\nimport \"testing\"\n"+tests)
		p.Tests = []string{testPath + "/sample_test.go"}
	}
	env := []string{
		"PATH=" + os.Getenv("PATH"), "HOME=" + t.TempDir(), "TMPDIR=" + t.TempDir(),
		"GOENV=off", "GOWORK=off", "GOTOOLCHAIN=local", "GOPROXY=off", "CGO_ENABLED=0",
	}
	if cache := os.Getenv("GOCACHE"); cache != "" {
		env = append(env, "GOCACHE="+cache)
	}
	return root, env, p
}

func evidence(t *testing.T, dir, name string) []byte {
	t.Helper()
	data, err := os.ReadFile(filepath.Join(dir, "bbx-go%2Fsample", name))
	if err != nil {
		t.Fatal(err)
	}
	return data
}

func TestFreshProfile(t *testing.T) {
	root, env, pkg := fixture(t, testSource, `func TestValue(t *testing.T) {
		if Value() != 1 { t.Fatal("value") }
	}`)
	dir := t.TempDir()
	var output bytes.Buffer
	if err := Run(root, env, dir, []inventory.Package{pkg}, &output); err != nil {
		t.Fatalf("%v\n%s", err, &output)
	}
	events := evidence(t, dir, "events.jsonl")
	if !bytes.Equal(events, output.Bytes()) || !bytes.Contains(events, []byte(`"Test":"TestValue"`)) {
		t.Fatalf("bad test evidence: %s", events)
	}
	profile := evidence(t, dir, "unit.cover")
	if !bytes.Contains(profile, []byte(pkg.Files[0]+":")) {
		t.Fatalf("bad profile: %s", profile)
	}
	if err := Run(root, env, dir, []inventory.Package{pkg}, io.Discard); !errors.Is(err, os.ErrExist) {
		t.Fatalf("reused evidence directory: %v", err)
	}
	if !bytes.Equal(profile, evidence(t, dir, "unit.cover")) {
		t.Fatal("previous profile changed")
	}
}

func TestUnacceptableRun(t *testing.T) {
	for _, tc := range []struct{ name, tests, event, reason string }{
		{"uncovered", `func TestName(t *testing.T) { if Name != "sample" { t.Fatal(Name) } }`, "pass", "sample.go"},
		{"failed", `func TestValue(t *testing.T) { t.Fatalf("got %d", Value()) }`, "fail", "go test"},
		{"skipped", `func TestValue(t *testing.T) { Value(); t.Skip("skip") }`, "skip", "skip"},
		{"no cases", `func helper(t *testing.T) { t.Log(Value()) }`, "pass", "未执行用例"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			root, env, pkg := fixture(t, testSource, tc.tests)
			dir := t.TempDir()
			var output bytes.Buffer
			err := Run(root, env, dir, []inventory.Package{pkg}, &output)
			if err == nil || !strings.Contains(err.Error(), testPath) || !strings.Contains(err.Error(), tc.reason) {
				t.Fatalf("expected rejection for %s: %v\n%s", tc.name, err, &output)
			}
			if !bytes.Contains(output.Bytes(), []byte(`"Action":"`+tc.event+`"`)) ||
				!bytes.Equal(evidence(t, dir, "events.jsonl"), output.Bytes()) {
				t.Errorf("missing %s evidence: %s", tc.event, &output)
			}
		})
	}
}

func TestDeclarations(t *testing.T) {
	root, env, pkg := fixture(t, "package sample\nconst Value = 1\n", "")
	dir := t.TempDir()
	var output bytes.Buffer
	if err := Run(root, env, dir, []inventory.Package{pkg}, &output); err != nil {
		t.Fatal(err)
	}
	note := string(evidence(t, dir, "declarations.txt"))
	if output.Len() != 0 || !strings.Contains(note, "N/A") || !strings.Contains(note, pkg.Declarations[0]) {
		t.Fatalf("expected N/A with no test events: %s, %s", note, &output)
	}
	if err := runPackage(root, env, filepath.Join(dir, "absent"), pkg, io.Discard); !errors.Is(err, os.ErrNotExist) {
		t.Errorf("declaration evidence error lost: %v", err)
	}
	root, env, pkg = fixture(t, "package sample\nconst Value = missing\n", "")
	if err := Run(root, env, t.TempDir(), []inventory.Package{pkg}, io.Discard); err == nil || !strings.Contains(err.Error(), "missing") {
		t.Errorf("bad declaration accepted: %v", err)
	}
	root, env, pkg = fixture(t, "package sample\nconst Value = 1\n", `func TestConst(t *testing.T) {
		if Value != 1 { t.Fatal("constant changed") }
	}`)
	if err := Run(root, env, t.TempDir(), []inventory.Package{pkg}, &output); err != nil || !strings.Contains(output.String(), "TestConst") {
		t.Fatalf("test of declaration missing: %v\n%s", err, &output)
	}
}

func TestMissingEvidence(t *testing.T) {
	root, env, pkg := fixture(t, testSource, "")
	if err := Run(root, env, t.TempDir(), nil, io.Discard); err == nil {
		t.Fatal("empty package selection accepted")
	}
	if err := Run(root, env, t.TempDir(), []inventory.Package{pkg}, io.Discard); err == nil || !strings.Contains(err.Error(), "no unit test files") {
		t.Errorf("untested package accepted: %v", err)
	}
	if err := checkProfile(filepath.Join(t.TempDir(), "missing"), pkg.Files); !errors.Is(err, os.ErrNotExist) {
		t.Errorf("missing profile accepted: %v", err)
	}
}

func TestEveryPackageChecked(t *testing.T) {
	root, env, pkg := fixture(t, testSource, "")
	second := inventory.Package{Path: "bbx-go/another", Files: []string{"bbx-go/another/missing.go"}}
	err := Run(root, env, t.TempDir(), []inventory.Package{pkg, second}, io.Discard)
	if err == nil || !strings.Contains(err.Error(), pkg.Path) || !strings.Contains(err.Error(), second.Path) {
		t.Errorf("expected both missing test suites: %v", err)
	}
}

func TestPackageIsolationAndFailureOrder(t *testing.T) {
	// Both packages fail after exercising the same function. Each must retain
	// its own events and coverage, independent of which process finishes first.
	root, env, first := fixture(t, testSource, `import "os"
 func TestPrivatePaths(t *testing.T) {
  t.Fatalf("home=%s tmp=%s value=%d", os.Getenv("HOME"), os.TempDir(), Value())
 }`)
	before := strings.Join(env, "\n")
	dir := t.TempDir()
	if err := os.Mkdir(filepath.Join(root, "second"), 0700); err != nil {
		t.Fatal(err)
	}
	for _, name := range []string{"sample.go", "sample_test.go"} {
		data, err := os.ReadFile(filepath.Join(root, name))
		if err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(root, "second", name), data, 0600); err != nil {
			t.Fatal(err)
		}
	}
	second := inventory.Package{
		Path:  testPath + "/second",
		Files: []string{testPath + "/second/sample.go"},
		Tests: []string{testPath + "/second/sample_test.go"},
	}
	var output, expected bytes.Buffer
	err := Run(root, env, dir, []inventory.Package{second, first}, &output)
	if err == nil || !strings.HasPrefix(err.Error(), "unit "+second.Path+":") || !strings.Contains(err.Error(), "\nunit "+first.Path+":") {
		t.Fatalf("out-of-order or missing failures: %v", err)
	}
	if strings.Join(env, "\n") != before {
		t.Errorf("mutated caller environment: %q", env)
	}
	for _, sub := range []string{"bbx-go%2Fsample%2Fsecond", "bbx-go%2Fsample"} {
		dest := filepath.Join(dir, sub)
		events, err := os.ReadFile(filepath.Join(dest, "events.jsonl"))
		if err != nil {
			t.Fatal(err)
		}
		expected.Write(events)
		for _, field := range []string{"home=", "tmp="} {
			if !bytes.Contains(events, []byte(field+dest+"/work-")) {
				t.Errorf("missing private %s in %s", field, events)
			}
		}
		if !bytes.Contains(events, []byte(`"Action":"fail"`)) {
			t.Errorf("missing failure in %s", events)
		}
		if info, err := os.Stat(filepath.Join(dest, "unit.cover")); err != nil || info.Size() == 0 {
			t.Errorf("missing profile for %s: %v", sub, err)
		}
		matches, err := filepath.Glob(filepath.Join(dest, "work-*"))
		if err != nil || len(matches) != 0 {
			t.Errorf("leftover work tree: %v %v", matches, err)
		}
	}
	if !bytes.Equal(output.Bytes(), expected.Bytes()) {
		t.Error("output was interleaved or omitted")
	}
}

func TestDeclarationNoteFailure(t *testing.T) {
	dest := t.TempDir()
	if err := os.Mkdir(filepath.Join(dest, "declarations.txt"), 0700); err != nil {
		t.Fatal(err)
	}
	pkg := inventory.Package{Path: testPath, Declarations: []string{testPath + "/sample.go"}}
	if err := runPackage(t.TempDir(), nil, dest, pkg, io.Discard); err == nil || !strings.Contains(err.Error(), "declarations.txt") {
		t.Errorf("lost declaration write failure: %v", err)
	}
}
