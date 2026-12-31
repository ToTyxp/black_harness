package agyrelay

import (
	"fmt"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"

	"bbx-go/contracts/primitives/atomicio"
)

func writeFile(t *testing.T, path, body string) {
	t.Helper()
	if err := os.WriteFile(path, []byte(body), 0600); err != nil {
		t.Fatal(err)
	}
}

func freeze(t *testing.T, path, body string) {
	t.Helper()
	writeFile(t, path, body)
	cold := time.Unix(1, 0)
	if err := os.Chtimes(path, cold, cold); err != nil {
		t.Fatal(err)
	}
}

func mkdir(t *testing.T, path string) {
	t.Helper()
	if err := os.MkdirAll(path, 0700); err != nil {
		t.Fatal(err)
	}
}

func mustGC(t *testing.T, r *AgyRelay, apply bool, keys, primary, want []string) {
	t.Helper()
	output, err := r.GC(apply, keys, primary)
	got, ok := output["bindings"].([]string)
	if err != nil || !ok || output["applied"] != apply || !slices.Equal(got, want) {
		t.Fatalf("GC: %v,%v want %v", output, err, want)
	}
}

func TestBindingGC(t *testing.T) {
	r := New(t.TempDir())
	mustGC(t, r, false, nil, nil, nil)
	mkdir(t, r.directory)
	a, b := strings.Repeat("a", 64), strings.Repeat("b", 64)
	keys := []string{a}
	if _, err := r.GC(true, nil, keys); err == nil || err.Error() != "Unsealed primary binding key" {
		t.Fatalf("primary: %v", err)
	}
	if _, err := r.GC(true, []string{"x"}, nil); err == nil || err.Error() != "Invalid sealed binding key" {
		t.Fatalf("key: %v", err)
	}
	path := filepath.Join(r.directory, a)
	foreign := filepath.Join(r.directory, b)
	freeze(t, path, "{}")
	freeze(t, foreign, "{}")
	mustGC(t, r, false, nil, nil, nil)
	mustGC(t, r, false, keys, nil, keys)
	if _, err := os.Stat(path + ".lock"); !os.IsNotExist(err) {
		t.Fatalf("dry run created sidecar: %v", err)
	}
	writeFile(t, path+".lock", "")
	mustGC(t, r, true, keys, nil, nil)
	freeze(t, path+".lock", "")
	f, err := atomicio.FileLock(path+".lock", false)
	if err != nil {
		t.Fatal(err)
	}
	mustGC(t, r, true, keys, nil, nil)
	mustGC(t, r, false, keys, nil, nil)
	f.Close()
	mustGC(t, r, true, keys, nil, keys)
	if _, err := os.Stat(foreign); err != nil {
		t.Fatalf("foreign binding: %v", err)
	}
	freeze(t, path+".lock", "")
	mustGC(t, r, true, keys, nil, keys)
	freeze(t, path, "{}")
	mustGC(t, r, true, keys, nil, keys)
	if err := os.Symlink(foreign, path); err != nil {
		t.Fatal(err)
	}
	mustGC(t, r, true, keys, nil, nil)
}

func TestMirrorProof(t *testing.T) {
	r := New(t.TempDir())
	mkdir(t, r.directory)
	a, b := strings.Repeat("a", 64), strings.Repeat("b", 64)
	keys := []string{a}
	path := filepath.Join(r.directory, b)
	proof := map[string]bool{a: true}
	record := fmt.Sprintf(`{"primary_key":%q,"binding_keys":[%q,%q]}`, a, a, b)
	for _, invalid := range []string{"bad", "{}", fmt.Sprintf(`{"primary_key":%q,"binding_keys":[%q]}`, a, b), fmt.Sprintf(`{"primary_key":%q,"binding_keys":[%q,%q,0]}`, a, a, b)} {
		freeze(t, path, invalid)
		mustGC(t, r, true, keys, keys, nil)
	}
	freeze(t, path, record)
	mustGC(t, r, false, keys, keys, []string{b})
	cutoff := time.Now()
	replace := func(lock string) (*os.File, string, error) {
		freeze(t, path, "{}")
		return atomicio.TryLockExisting(lock)
	}
	if ok, err := collectBinding(path, cutoff, true, proof, replace); err != nil || ok {
		t.Fatalf("unowned mirror collected: %t,%v", ok, err)
	}
	freeze(t, path, record)
	freeze(t, path+".lock", "")
	refresh := func(lock string) (*os.File, string, error) {
		hot := cutoff.Add(time.Hour)
		if err := os.Chtimes(path, hot, hot); err != nil {
			t.Fatal(err)
		}
		return atomicio.TryLockExisting(lock)
	}
	if ok, err := collectBinding(path, cutoff, true, proof, refresh); err != nil || ok {
		t.Fatalf("hot mirror collected: %t,%v", ok, err)
	}
	freeze(t, path, record)
	mustGC(t, r, true, keys, keys, []string{b})
}

func TestGCSidecarOwnership(t *testing.T) {
	path := filepath.Join(t.TempDir(), "binding")
	cutoff := time.Now()
	freeze(t, path, "{}")
	replace := func(lock string) (*os.File, string, error) {
		if err := os.Remove(lock); err != nil {
			t.Fatal(err)
		}
		freeze(t, lock, "")
		return atomicio.TryLockExisting(lock)
	}
	if ok, err := collectBinding(path, cutoff, true, nil, replace); err != nil || ok {
		t.Fatalf("changed sidecar collected: %t,%v", ok, err)
	}
	// A concurrent dispatcher won the exclusive creation just after the scan.
	if ok, err := collectColdPair(path, coldPair{binding: true}, cutoff, true, nil, atomicio.TryLockExisting); err != nil || ok {
		t.Fatalf("fresh lock lost: %t,%v", ok, err)
	}
	if _, err := coldFiles(path+"/x", cutoff, true); err == nil {
		t.Fatal("invalid parent accepted")
	}
}

func chmod(t *testing.T, path string, mode os.FileMode) {
	t.Helper()
	if err := os.Chmod(path, mode); err != nil {
		t.Fatal(err)
	}
}

func TestGCFileErrors(t *testing.T) {
	r := New(t.TempDir())
	mkdir(t, r.directory)
	defer chmod(t, r.directory, 0700)
	key := strings.Repeat("a", 64)
	path := filepath.Join(r.directory, key)
	freeze(t, path, "{}")
	keys := []string{key}
	for _, mode := range []os.FileMode{0100, 0500} {
		chmod(t, r.directory, mode)
		if _, err := r.GC(true, keys, nil); err == nil {
			t.Fatalf("mode %o: missing filesystem error", mode)
		}
	}
	chmod(t, r.directory, 0700)
	freeze(t, path+".lock", "")
	chmod(t, r.directory, 0500)
	if _, err := r.GC(true, keys, nil); err == nil {
		t.Fatal("unlink failure ignored")
	}
}
