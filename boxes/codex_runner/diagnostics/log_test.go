package diagnostics

import (
	"bytes"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func check(t *testing.T, err error) {
	t.Helper()
	if err != nil {
		t.Fatal(err)
	}
}

func TestRunnerDiagnostics(t *testing.T) {
	raw, err := os.ReadFile("../../../tests/fixtures/runnerdiagnostics.json")
	check(t, err)
	var f struct {
		Cases []struct {
			Name, Head, Tail, Middle string
			Length, Limit            int
			Mode                     os.FileMode
		}
	}
	check(t, json.Unmarshal(raw, &f))
	tc := f.Cases[0]
	path := filepath.Join(t.TempDir(), DaemonLog)
	stream, err := OpenLog(path, nil)
	check(t, err)
	defer stream.Close()
	log := NewRollingLog(stream, path)
	input := []byte("head" + strings.Repeat("x", tc.Limit) + "tail")
	n, err := log.Write(input)
	check(t, err)
	data, err := os.ReadFile(path)
	check(t, err)
	info, err := stream.Stat()
	check(t, err)
	if DaemonLog != tc.Name || LogLimit != tc.Limit || n != len(input) || len(data) != tc.Length || info.Mode().Perm() != tc.Mode ||
		!bytes.HasPrefix(data, []byte(tc.Head)) || !bytes.HasSuffix(data, []byte(tc.Tail)) || string(data[tc.Limit/4-32:tc.Limit/4+32]) != tc.Middle {
		t.Fatalf("rotation diverged: %d bytes, %s", len(data), info.Mode())
	}
	_, err = stream.WriteString("inherited")
	check(t, err)
	written, err := os.ReadFile(path)
	check(t, err)
	if !bytes.HasSuffix(written, []byte("tailinherited")) {
		t.Fatal("inherited stderr detached")
	}
}

func TestUnsafeDestinations(t *testing.T) {
	root := t.TempDir()
	path := filepath.Join(root, "log")
	link := filepath.Join(root, "other")
	if _, err := openPublished(path); err == nil {
		t.Fatal("missing file")
	}
	check(t, os.WriteFile(path, []byte("keep"), 0600))
	check(t, os.Chmod(path, 0644))
	if _, err := openPublished(path); err == nil {
		t.Fatal("wrong mode")
	}
	check(t, os.Link(path, link))
	if _, err := OpenLog(path, nil); err == nil {
		t.Fatal("hardlink")
	}
	check(t, os.Remove(link))
	check(t, os.Symlink(path, link))
	if _, err := OpenLog(link, nil); err == nil {
		t.Fatal("symlink")
	}
	if _, err := OpenLog(filepath.Join(root, strings.Repeat("x", 1024)), nil); err == nil {
		t.Fatal("name too long")
	}
	before, err := os.ReadFile(path)
	check(t, err)
	if string(before) != "keep" {
		t.Fatal("clobbered log")
	}
	reader := strings.NewReader("drain on failure")
	if err := DrainStderr(reader, link); err == nil || reader.Len() != 0 {
		t.Fatal("undrained input", err)
	}
	check(t, DrainStderr(strings.NewReader("OK"), path))
	data, err := os.ReadFile(path)
	check(t, err)
	if string(data) != "OK" {
		t.Fatal(string(data))
	}
}

func TestRotationFailure(t *testing.T) {
	root := t.TempDir()
	path := filepath.Join(root, "log")
	missing := filepath.Join(root, "absent", "log")
	if _, err := OpenLog(missing, nil); err == nil {
		t.Fatal("missing parent")
	}
	stream, err := OpenLog(path, nil)
	check(t, err)
	closed, err := OpenLog(filepath.Join(root, "old"), nil)
	check(t, err)
	check(t, closed.Close())
	if err := replaceFile(stream, closed); err == nil {
		t.Fatal("closed replacement")
	}
	input := bytes.Repeat([]byte("x"), LogLimit+1)
	if _, err := NewRollingLog(stream, missing).Write(input); err == nil {
		t.Fatal("missing rotation directory")
	}
	check(t, stream.Close())
	if _, err := NewRollingLog(stream, path).Write(input); err == nil {
		t.Fatal("closed original")
	}
}
