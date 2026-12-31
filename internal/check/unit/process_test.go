package unit

import (
	"bytes"
	"encoding/json"
	"net/url"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"syscall"
	"testing"
	"time"

	"bbx-go/internal/check/inventory"
)

// The ordinary package and the first of the two process packages rendezvous
// through a private FIFO. Their tests must overlap, regardless of build speed.
const processTests = `package sample

import (
 "os"
 "path/filepath"
 "testing"
)

func TestProcess(t *testing.T) {
 if Value()!=1 { t.Fatal("value") }
 cwd, err := os.Getwd()
 if err != nil { t.Fatal(err) }
 name := filepath.Base(cwd)
 gate := os.Getenv("UNIT_RENDEZVOUS")
 var peer *os.File
 if name=="ordinary" {
  peer, err = os.Open(gate)
 } else if claim := os.Mkdir(gate+".first",0700); claim == nil {
  peer, err = os.OpenFile(gate,os.O_WRONLY,0)
 } else if !os.IsExist(claim) {
  t.Fatal(claim)
 }
 if err != nil { t.Fatal(err) }
 if peer!=nil { peer.Close() }
 if name=="daemon" { t.Fatal("daemon failure") }
}
`

type eventWindow struct {
	start, end time.Time
}

func (a eventWindow) overlaps(b eventWindow) bool {
	return a.start.Before(b.end) && b.start.Before(a.end)
}

func packageWindow(t *testing.T, data []byte) eventWindow {
	t.Helper()
	var span eventWindow
	dec := json.NewDecoder(bytes.NewReader(data))
	for dec.More() {
		var e struct {
			Time         time.Time
			Action, Test string
		}
		if err := dec.Decode(&e); err != nil {
			t.Fatal(err)
		}
		if e.Test != "" {
			continue
		}
		switch e.Action {
		case "start":
			span.start = e.Time
		case "pass", "fail":
			span.end = e.Time
		}
	}
	if span.start.IsZero() || !span.start.Before(span.end) {
		t.Fatal("missing package events")
	}
	return span
}

func TestProcessPackageScheduling(t *testing.T) {
	root, env, _ := fixture(t, testSource, "")
	if err := os.WriteFile(filepath.Join(root, "go.mod"), []byte("module bbx-go\n\ngo 1.25.0\n"), 0600); err != nil {
		t.Fatal(err)
	}
	gate := filepath.Join(t.TempDir(), "gate")
	if err := syscall.Mkfifo(gate, 0600); err != nil {
		t.Fatal(err)
	}
	env = append(env, "UNIT_RENDEZVOUS="+gate)
	var packages []inventory.Package
	for _, name := range []string{"assembly/release", "assembly/release/ordinary", "boxes/codex_runner/daemon"} {
		dir := filepath.Join(root, name)
		if err := os.MkdirAll(dir, 0700); err != nil {
			t.Fatal(err)
		}
		for file, body := range map[string]string{"sample.go": testSource, "sample_test.go": processTests} {
			if err := os.WriteFile(filepath.Join(dir, file), []byte(body), 0600); err != nil {
				t.Fatal(err)
			}
		}
		path := "bbx-go/" + name
		packages = append(packages, inventory.Package{Path: path, Files: []string{path + "/sample.go"}, Tests: []string{path + "/sample_test.go"}})
	}
	dir := t.TempDir()
	var output, expected bytes.Buffer
	// Give all three workers a slot even under a single-CPU outer test.
	previous := runtime.GOMAXPROCS(3)
	defer func() {
		runtime.GOMAXPROCS(previous)
		if runtime.GOMAXPROCS(0) != previous {
			t.Error("GOMAXPROCS not restored")
		}
	}()
	err := Run(root, env, dir, packages, &output)
	if err == nil || !strings.HasPrefix(err.Error(), "unit "+packages[2].Path+":") || !strings.Contains(err.Error(), "daemon failure") {
		t.Fatalf("lost failure: %v", err)
	}
	var spans [3]eventWindow
	for i, pkg := range packages {
		dest := filepath.Join(dir, url.PathEscape(pkg.Path))
		data, err := os.ReadFile(filepath.Join(dest, "events.jsonl"))
		if err != nil {
			t.Fatal(err)
		}
		expected.Write(data)
		if info, err := os.Stat(filepath.Join(dest, "unit.cover")); err != nil || info.Size() == 0 {
			t.Fatalf("%s coverage: %v", pkg.Path, err)
		}
		spans[i] = packageWindow(t, data)
		t.Logf("%s %s %s", pkg.Path, spans[i].start.Format(time.RFC3339Nano), spans[i].end.Format(time.RFC3339Nano))
	}
	if !bytes.Equal(output.Bytes(), expected.Bytes()) {
		t.Error("events out of order")
	}
	if spans[0].overlaps(spans[2]) {
		t.Error("release and daemon overlapped")
	}
	if !spans[1].overlaps(spans[0]) && !spans[1].overlaps(spans[2]) {
		t.Error("ordinary package serialized")
	}
}
