package main

import (
	"bytes"
	"io"
	"os"
	"strings"
	"testing"
)

// The fixture is a real, isolated module; share only the build cache of the test process.
func testWorkspace(t *testing.T) (workspace, *bytes.Buffer) {
	t.Helper()
	var log bytes.Buffer
	w, err := open(fixture(t), &log)
	if err != nil {
		t.Fatal(err)
	}
	if cache := os.Getenv("GOCACHE"); cache != "" {
		w.env = append(w.env, "GOCACHE="+cache)
	}
	return w, &log
}

func TestUnit(t *testing.T) {
	w, out := testWorkspace(t)
	if err := w.command([]string{"unit"}); err != nil || !strings.Contains(out.String(), "bbx-go/internal/check/sample") {
		t.Fatal(out, err)
	}
	if err := w.command([]string{"unit", "bbx-go/internal/check/sample"}); err != nil {
		t.Fatal(err)
	}
	if err := w.command([]string{"unit", "ghost"}); err == nil {
		t.Fatal("unknown package accepted")
	}
	if err := w.measure(w.root, nil); err == nil {
		t.Fatal("empty packages accepted")
	}
	w.home = w.root + "/missing"
	if err := w.measure(w.root, nil); !os.IsNotExist(err) {
		t.Fatal("missing evidence dir", err)
	}
	if err := invoke(t.TempDir(), io.Discard, "unit", "wrong", "extra"); err == nil {
		t.Fatal("extra argument accepted")
	}
	write(t, w.root, "sub/go.mod", "module sub")
	if err := w.units(""); err == nil || !strings.Contains(err.Error(), "go.mod") {
		t.Fatal(err)
	}
}
