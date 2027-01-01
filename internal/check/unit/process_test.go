package unit

import (
	"bytes"
	"encoding/json"
	"os"
	"path/filepath"
	"runtime"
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
 if name==os.Getenv("UNIT_READER") {
  peer, err = os.Open(gate)
 } else if gate!="" {
  if claim := os.Mkdir(gate+".first",0700); claim == nil {
   peer, err = os.OpenFile(gate,os.O_WRONLY,0)
  } else if !os.IsExist(claim) {
   t.Fatal(claim)
  }
 }
 if err != nil { t.Fatal(err) }
 if peer!=nil { peer.Close() }
 if name=="daemon" { t.Fatal("daemon failure") }
}
`

type eventWindow struct {
	failed     bool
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
			span.failed = e.Action == "fail"
		}
	}
	if span.start.IsZero() || !span.start.Before(span.end) {
		t.Fatal("missing package events")
	}
	return span
}

func processFixture(t *testing.T, reader string) (string, []string, []inventory.Package) {
	t.Helper()
	root, env, _ := fixture(t, testSource, "")
	if err := os.WriteFile(filepath.Join(root, "go.mod"), []byte("module bbx-go\n\ngo 1.25.0\n"), 0600); err != nil {
		t.Fatal(err)
	}
	if reader != "" {
		gate := filepath.Join(t.TempDir(), "gate")
		if err := syscall.Mkfifo(gate, 0600); err != nil {
			t.Fatal(err)
		}
		env = append(env, "UNIT_RENDEZVOUS="+gate, "UNIT_READER="+reader)
	}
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
	return root, env, packages
}

func TestProcessPackageScheduling(t *testing.T) {
	// Give all three workers a slot even under a single-CPU outer test.
	previous := runtime.GOMAXPROCS(3)
	defer func() {
		runtime.GOMAXPROCS(previous)
		if runtime.GOMAXPROCS(0) != previous {
			t.Error("GOMAXPROCS not restored")
		}
	}()
	spans := runBatches(t, Run, "ordinary", []int{release, ordinary, daemon})
	checkSuiteWindows(t, spans)
}

func checkSuiteWindows(t *testing.T, spans [3]eventWindow) {
	t.Helper()
	if spans[release].overlaps(spans[daemon]) {
		t.Error("release and daemon overlapped")
	}
	if !spans[ordinary].overlaps(spans[release]) && !spans[ordinary].overlaps(spans[daemon]) {
		t.Error("ordinary package serialized")
	}
}
