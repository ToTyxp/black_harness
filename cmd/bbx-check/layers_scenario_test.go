package main

import (
	"errors"
	"io"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
)

func TestLayerScenarioIsolation(t *testing.T) {
	w, _ := testWorkspace(t)
	candidate := filepath.Join(w.home, "candidate")
	if err := os.Mkdir(candidate, 0700); err != nil {
		t.Fatal(err)
	}
	w.env = []string{"PATH=/bin", "TMPDIR=old", "CGO_ENABLED=0", "TMPDIR=stale"}
	original := slices.Clone(w.env)
	failed := errors.New("test process failed")
	var outer, inner string
	check := func(gotRoot string, env []string, evidence string) string {
		t.Helper()
		if gotRoot != candidate || filepath.Dir(evidence) != w.home || len(env) != 3 {
			t.Fatalf("root=%q evidence=%q env=%q", gotRoot, evidence, env)
		}
		var tmp string
		for _, entry := range env {
			if value, ok := strings.CutPrefix(entry, "TMPDIR="); ok {
				tmp = value
			}
		}
		if filepath.Dir(tmp) != w.root || !strings.HasPrefix(filepath.Base(tmp), "scenario-") ||
			!slices.Contains(env, "PATH=/bin") || !slices.Contains(env, "CGO_ENABLED=0") {
			t.Fatalf("expected a scenario under checkout %q: %q", w.root, env)
		}
		if err := os.Mkdir(filepath.Join(tmp, "repository"), 0700); err != nil {
			t.Fatal(err)
		}
		env[0] = "changed-by-layer"
		return tmp
	}
	err := w.layer("system", candidate, func(root string, env []string, dir string, _ io.Writer) error {
		outer = check(root, env, dir)
		err := w.layer("race", candidate, func(root string, env []string, dir string, _ io.Writer) error {
			inner = check(root, env, dir)
			if inner == outer {
				t.Fatal("overlapping layers share a temporary root")
			}
			return failed
		})
		if !errors.Is(err, failed) {
			t.Fatalf("lost failing layer: %v", err)
		}
		if _, err = os.Stat(inner); !os.IsNotExist(err) {
			t.Fatalf("failed layer left a temporary root: %v", err)
		}
		if _, err = os.Stat(outer); err != nil {
			t.Fatalf("inner layer removed outer root: %v", err)
		}
		return nil
	})
	if err != nil {
		t.Fatal(err)
	}
	if _, err = os.Stat(outer); !os.IsNotExist(err) {
		t.Fatalf("system did not release its root: %v", err)
	}
	if !slices.Equal(w.env, original) {
		t.Fatalf("mutated workspace env: %q", w.env)
	}
	if err := w.layer("integration", candidate, func(root string, env []string, _ string, _ io.Writer) error {
		if root != candidate || !slices.Equal(env, original) {
			t.Fatalf("integration changed: %s %q", root, env)
		}
		return nil
	}); err != nil {
		t.Fatal(err)
	}
}

func TestLayerScenarioLifecycleErrors(t *testing.T) {
	w, _ := testWorkspace(t)
	root := filepath.Join(t.TempDir(), "checkout")
	w.root = root
	if err := w.layer("system", w.home, func(string, []string, string, io.Writer) error {
		t.Fatal("ran a layer without a scenario root")
		return nil
	}); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("missing checkout: %v", err)
	}
	if err := os.Mkdir(root, 0700); err != nil {
		t.Fatal(err)
	}
	failed := errors.New("scenario failed")
	err := w.layer("race", w.home, func(string, []string, string, io.Writer) error {
		// Simulate loss of the checkout path during the run. A self-referencing
		// symlink makes the original location inaccessible even as root.
		if err := os.Rename(root, root+"-moved"); err != nil {
			t.Fatal(err)
		}
		if err := os.Symlink(root, root); err != nil {
			t.Fatal(err)
		}
		return failed
	})
	var pathErr *os.PathError
	if !errors.Is(err, failed) || !errors.As(err, &pathErr) || !strings.Contains(pathErr.Path, root) {
		t.Fatalf("must report both the run and cleanup failures: %v", err)
	}
}
