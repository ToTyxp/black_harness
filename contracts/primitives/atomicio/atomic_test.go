package atomicio

import (
	"bytes"
	"encoding/json"
	"errors"
	"io"
	"io/fs"
	"math"
	"os"
	"slices"
	"strings"
	"syscall"
	"testing"
)

func check(t *testing.T, err error) {
	t.Helper()
	if err != nil {
		t.Fatal(err)
	}
}

func requireContent(t *testing.T, path, want string, mode fs.FileMode) {
	t.Helper()
	data, err := os.ReadFile(path)
	check(t, err)
	info, err := os.Stat(path)
	check(t, err)
	if string(data) != want || info.Mode().Perm() != mode {
		t.Errorf("%s: got %q (%o), want %q (%o)", path, data, info.Mode().Perm(), want, mode)
	}
}

func TestAtomicIOContract(t *testing.T) {
	data, err := os.ReadFile("../../../tests/fixtures/atomicio.json")
	check(t, err)
	var fixture struct {
		Cases []struct {
			Input                                   map[string]any
			Data, Previous, Missing, Busy, Acquired string
			Mode, InitialMode                       fs.FileMode
			Indent                                  *string
		}
	}
	decoder := json.NewDecoder(bytes.NewReader(data))
	decoder.UseNumber()
	check(t, decoder.Decode(&fixture))
	if len(fixture.Cases) != 2 {
		t.Fatal("missing atomic examples")
	}
	a, b := fixture.Cases[0], fixture.Cases[1]
	dir := t.TempDir()
	path, lock := dir+"/state", dir+"/state.lock"
	for _, probe := range []string{lock, path + "/lock"} {
		f, state, err := TryLockExisting(probe)
		check(t, err)
		if f != nil || state != a.Missing {
			t.Fatal(f, state)
		}
	}
	entries, err := os.ReadDir(dir)
	check(t, err)
	if len(entries) != 0 {
		t.Fatal("probe created a file")
	}
	check(t, WriteBytesAtomic(path, []byte("before"), 0640))
	requireContent(t, path, a.Previous, a.InitialMode)
	old, err := os.Open(path)
	check(t, err)
	defer old.Close()
	f, err := FileLock(lock, true)
	check(t, err)
	info, err := f.Stat()
	check(t, err)
	check(t, WriteJSONAtomic(path, a.Input, nil))
	requireContent(t, path, a.Data, a.Mode)
	if got, err := io.ReadAll(old); err != nil || string(got) != a.Previous {
		t.Fatal(string(got), err)
	}
	if other, state, err := TryLockExisting(lock); err != nil || other != nil || state != a.Busy {
		t.Fatal(other, state, err)
	}
	check(t, WriteJSONAtomic(path, b.Input, &JSONOptions{Mode: 0640, Indent: b.Indent}))
	requireContent(t, path, b.Data, b.Mode)
	if other, err := FileLock(lock, false); other != nil || !errors.Is(err, syscall.EWOULDBLOCK) {
		t.Fatal("lost lock", err)
	}
	check(t, f.Close())
	held, state, err := TryLockExisting(lock)
	check(t, err)
	if held == nil || state != a.Acquired {
		t.Fatal(held, state)
	}
	current, err := held.Stat()
	check(t, err)
	if !os.SameFile(info, current) {
		t.Fatal("sidecar replaced")
	}
	if other, err := FileLock(lock, false); other != nil || !errors.Is(err, syscall.EWOULDBLOCK) {
		t.Fatal("probe did not hold lock", err)
	}
	check(t, held.Close())
}

type probeFile struct {
	events []string
	fail   string
}

func (p *probeFile) record(event string) error {
	p.events = append(p.events, event)
	if p.fail == event {
		return fs.ErrPermission
	}
	return nil
}
func (p *probeFile) Write(b []byte) (int, error) { return len(b), p.record("write") }
func (p *probeFile) Chmod(fs.FileMode) error     { return p.record("chmod") }
func (p *probeFile) Sync() error                 { return p.record("sync") }

func TestStageStopsAtFirstFailure(t *testing.T) {
	steps := []string{"write", "chmod", "sync"}
	for i, step := range steps {
		p := &probeFile{fail: step}
		if err := stage(p, []byte("new"), 0600); !errors.Is(err, fs.ErrPermission) || !slices.Equal(p.events, steps[:i+1]) {
			t.Fatal(step, p.events, err)
		}
	}
}

func TestReplacementFailure(t *testing.T) {
	dir := t.TempDir()
	path := dir + "/data"
	check(t, WriteBytesAtomic(path, []byte("old"), 0600))
	if err := WriteJSONAtomic(path, math.Inf(1), nil); err == nil {
		t.Fatal("non-finite value accepted")
	}
	if err := WriteBytesAtomic(path+"/missing", nil, 0600); err == nil {
		t.Fatal("missing parent accepted")
	}
	if err := WriteBytesAtomic(dir+"/.", nil, 0600); err == nil {
		t.Fatal("overwrote directory")
	}
	if err := SyncDirectory(path); err == nil {
		t.Fatal("synced plain file as directory")
	}
	requireContent(t, path, "old", 0600)
	entries, err := os.ReadDir(dir)
	check(t, err)
	if len(entries) != 1 || entries[0].Name() != "data" {
		t.Fatal("temporary file left", entries)
	}
}

func TestLockFileIdentity(t *testing.T) {
	dir := t.TempDir()
	path := dir + "/lock"
	link := dir + "/link"
	check(t, os.Symlink(path, link))
	if f, err := FileLock(link, true); err == nil || f != nil {
		t.Fatal("created through link")
	}
	if f, _, err := TryLockExisting(link); err == nil || f != nil {
		t.Fatal("probed through link")
	}
	check(t, syscall.Mkfifo(path, 0600))
	if _, _, err := TryLockExisting(path); err == nil || !strings.Contains(err.Error(), "regular") {
		t.Fatal("FIFO accepted", err)
	}
	check(t, os.Remove(path))
	old, err := os.Create(path)
	check(t, err)
	check(t, os.Remove(path))
	if err := lockRegular(old, false); !errors.Is(err, os.ErrNotExist) {
		t.Fatal("missing path", err)
	}
	check(t, os.WriteFile(path, nil, 0600))
	if err := lockRegular(old, true); err == nil || !strings.Contains(err.Error(), "replaced") {
		t.Fatal("replaced file accepted", err)
	}
	check(t, old.Close())
	if err := lockRegular(old, true); !errors.Is(err, os.ErrClosed) {
		t.Fatal("closed file accepted", err)
	}
}
