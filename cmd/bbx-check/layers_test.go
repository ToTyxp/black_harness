package main

import (
	"strings"
	"testing"
)

func TestLayers(t *testing.T) {
	w, out := testWorkspace(t)
	for _, name := range []string{"integration", "system"} {
		if err := w.command([]string{name}); err == nil || !strings.Contains(out.String(), name) {
			t.Fatal(name, "empty suite accepted", out)
		}
	}
	w.home = w.root + "/missing"
	if err := w.command([]string{"integration"}); err == nil || !strings.Contains(err.Error(), "missing") {
		t.Fatal(err)
	}
}

func TestMissingRaceTool(t *testing.T) {
	w, out := testWorkspace(t)
	t.Setenv("PATH", t.TempDir())
	if err := w.command([]string{"race"}); err == nil || !strings.Contains(out.String(), "race") {
		t.Fatal(err, out)
	}
}
