package stops

import (
	"encoding/json"
	"os"
	"path/filepath"
	"reflect"
	"testing"

	"bbx-go/contracts/ports/runner"
)

func must(t *testing.T, err error) {
	t.Helper()
	if err != nil {
		t.Fatal(err)
	}
}
func rejected(t *testing.T, err error) {
	t.Helper()
	if err == nil {
		t.Fatal("expected failure")
	}
}
func unavailable(string) bool   { return false }
func released(pool string) bool { return pool == "pool" }

func TestStopContract(t *testing.T) {
	var data struct {
		Cases []struct {
			ID           runner.AttemptIdentity
			File, Before string
			Binding      runner.PoolBinding
			Proof        runner.StopConfirmation
		}
	}
	raw, err := os.ReadFile("../../../tests/fixtures/stops.json")
	must(t, err)
	must(t, json.Unmarshal(raw, &data))
	if len(data.Cases) != 2 {
		t.Fatal("missing reference proof")
	}
	config := t.TempDir()
	for _, c := range data.Cases {
		read := func() runner.StopConfirmation {
			return ReadStop(config, c.ID.RequestID, c.ID.AttemptID, c.Binding, unavailable)
		}
		if c.Proof.Unstarted == nil {
			must(t, RecordStart(config, c.ID.RequestID, c.ID.AttemptID, c.Binding, os.Getpid()))
			if got := read(); got.Confirmed || got.Reason != c.Before {
				t.Fatalf("premature proof: %+v", got)
			}
			must(t, RecordStop(config, c.ID.RequestID, c.ID.AttemptID, c.Binding))
		} else {
			for range 2 {
				got, err := RecordUnstarted(config, c.ID, c.Binding.PoolInstanceID)
				must(t, err)
				if !got.ProvesUnstarted(c.ID) {
					t.Fatalf("not an unstarted proof: %+v", got)
				}
			}
		}
		info, err := os.Stat(filepath.Join(config, "turn-stops", c.File))
		must(t, err)
		if info.Mode() != 0600 {
			t.Errorf("not private: %v", info.Mode())
		}
		if got := read(); !reflect.DeepEqual(got, c.Proof) {
			t.Fatalf("stop proof %+v want %+v", got, c.Proof)
		}
		recorded, err := HasRecord(config, c.ID)
		if err != nil || !recorded {
			t.Fatalf("missing durable evidence: %v %v", recorded, err)
		}
	}
}

func attempt() (runner.AttemptIdentity, runner.PoolBinding) {
	thread, turn := "thread", "turn"
	id := runner.AttemptIdentity{RequestID: "req", AttemptID: "a", LeaseID: "lease", Generation: 1}
	b := runner.PoolBinding{PoolInstanceID: "pool", LeaseID: id.LeaseID, Generation: id.Generation, ThreadID: &thread, TurnID: &turn}
	return id, b
}

func TestLeaseStopEvidence(t *testing.T) {
	root := t.TempDir()
	id, b := attempt()
	pair, err := paths(root, id)
	must(t, err)
	read := func() runner.StopConfirmation { return ReadStop(root, "req", "a", b, released) }
	if read().Confirmed {
		t.Fatal("absence is not a receipt")
	}
	must(t, RecordStart(root, "req", "a", b, os.Getpid()))
	rejected(t, RecordDetachingUnstarted(root, id, "pool", os.Getpid()))
	_, err = RecordUnstarted(root, id, "pool")
	rejected(t, err)
	if read().Confirmed {
		t.Fatal("live owner")
	}
	must(t, RecordStop(root, "req", "a", b))
	_, err = RecordUnstarted(root, id, "pool")
	rejected(t, err)
	wrong := "another"
	b.TurnID = &wrong
	if read().Confirmed {
		t.Fatal("wrong turn")
	}
	b.ThreadID, b.TurnID, b.PoolInstanceID = nil, nil, ""
	if !read().Confirmed {
		t.Fatal("expected durable stop")
	}
	for _, apply := range []bool{false, true} {
		list, err := CoveredStarts(root, apply)
		must(t, err)
		if !reflect.DeepEqual(list, []string{pair.start}) {
			t.Fatalf("wrong cleanup candidates: %v", list)
		}
		if found, err := present(pair.start); err != nil || found == apply {
			t.Fatalf("start after apply=%t: %v %v", apply, found, err)
		}
	}
	must(t, RemoveStart(root, id))
	if proof := read(); !proof.Confirmed || proof.Reason != "stopped" {
		t.Fatalf("stop lost: %+v", proof)
	}
}

func TestExitAndUnstarted(t *testing.T) {
	config := t.TempDir()
	id, b := attempt()
	pair, err := paths(config, id)
	must(t, err)
	const dead = 2147483647
	must(t, RecordStart(config, "req", "a", b, dead))
	data, err := ReadPrivate(pair.start)
	must(t, err)
	data["pool_pid"] = dead
	must(t, write(pair.start, data))
	if ReadStop(config, "req", "a", b, unavailable).Confirmed {
		t.Fatal("missing release")
	}
	if got := ReadStop(config, "req", "a", b, released); !got.Confirmed || got.Reason != "pool_exited" {
		t.Fatal(got)
	}
	must(t, RemoveStart(config, id))
	must(t, RecordDetachingUnstarted(config, id, "pool", dead))
	data, err = ReadPrivate(pair.start)
	must(t, err)
	data["pool_pid"] = dead
	must(t, write(pair.start, data))
	if ReadStop(config, "req", "a", b, released).Confirmed {
		t.Fatal("unstarted with thread")
	}
	b.ThreadID, b.TurnID = nil, nil
	if !ReadStop(config, "req", "a", b, released).ProvesUnstarted(id) {
		t.Fatal("missing exit proof")
	}
	b.PoolInstanceID = "other"
	if ReadStop(config, "req", "a", b, released).Confirmed {
		t.Fatal("wrong pool")
	}
	b.PoolInstanceID = "pool"
	_, err = RecordUnstarted(config, id, "pool")
	must(t, err)
	data["pool_pid"] = false
	must(t, write(pair.start, data))
	if ReadStop(config, "req", "a", b, released).Confirmed {
		t.Fatal("corrupt start")
	}
	must(t, RemoveStart(config, id))
	if !ReadStop(config, "req", "a", b, unavailable).Confirmed {
		t.Fatal("unstarted evidence lost")
	}
	must(t, os.WriteFile(pair.stop, []byte("{}"), 0600))
	if ReadStop(config, "req", "a", b, released).Confirmed {
		t.Fatal("corrupt evidence")
	}
}

func TestPrivateRead(t *testing.T) {
	root := t.TempDir()
	dir := filepath.Join(root, "private")
	path := filepath.Join(dir, "file")
	must(t, os.Mkdir(dir, 0755))
	must(t, os.WriteFile(path, []byte("{}"), 0644))
	// Pin both non-private modes even when the creator has a restrictive umask.
	must(t, os.Chmod(dir, 0755))
	must(t, os.Chmod(path, 0644))
	_, err := ReadPrivate(path)
	rejected(t, err)
	must(t, os.Chmod(dir, 0700))
	_, err = ReadPrivate(path)
	rejected(t, err)
	must(t, os.Chmod(path, 0600))
	must(t, os.WriteFile(path, []byte("[]"), 0600))
	_, err = ReadPrivate(path)
	rejected(t, err)
	must(t, os.Remove(path))
	must(t, os.Symlink("file", path))
	_, err = ReadPrivate(path)
	rejected(t, err)
}

func TestInvalidInputs(t *testing.T) {
	config := t.TempDir()
	id, b := attempt()
	invalid := runner.AttemptIdentity{}
	_, err := HasRecord(config, invalid)
	rejected(t, err)
	rejected(t, RecordStart(config, "", "a", b, 1))
	rejected(t, RecordDetachingUnstarted(config, invalid, "pool", 1))
	_, err = RecordUnstarted(config, invalid, "pool")
	rejected(t, err)
	rejected(t, RemoveStart(config, invalid))
	if ReadStop(config, "", "a", b, released).Confirmed {
		t.Fatal("empty id")
	}
	malformed := id
	malformed.RequestID = "\xff"
	_, err = paths(config, malformed)
	rejected(t, err)
	if list, err := CoveredStarts(config, false); err != nil || len(list) > 0 {
		t.Fatal(list, err)
	}
	pair, err := paths(config, id)
	must(t, err)
	must(t, os.WriteFile(filepath.Dir(pair.stop), []byte("file"), 0600))
	_, err = RecordUnstarted(config, id, "pool")
	rejected(t, err)
	rejected(t, RecordStop(config, "req", "a", b))
	bad := "\xff"
	b.TurnID = &bad
	rejected(t, RecordStart(config, "req", "a", b, 1))
}

func TestCleanupRetainsUnmatchedStarts(t *testing.T) {
	config := t.TempDir()
	id, b := attempt()
	key, err := paths(config, id)
	must(t, err)
	must(t, RecordStart(config, "req", "a", b, 2))
	data, err := ReadPrivate(key.start)
	must(t, err)
	must(t, write(key.start+".json", data))
	must(t, write(key.start+".extra", data))
	must(t, write(key.start+".bad.json", map[string]any{}))
	if list, err := CoveredStarts(config, true); err != nil || len(list) != 0 {
		t.Fatal(list, err)
	}
	must(t, os.Remove(key.start))
	must(t, os.Mkdir(key.start, 0700))
	must(t, os.WriteFile(filepath.Join(key.start, "keep"), nil, 0600))
	rejected(t, RemoveStart(config, id))
}

func TestReceiptErrors(t *testing.T) {
	config := t.TempDir()
	id, b := attempt()
	_, err := RecordUnstarted(config, id, "\xff")
	rejected(t, err)
	b.ThreadID = nil
	must(t, RecordStart(config, "req", "a", b, 2))
	if ReadStop(config, "req", "a", b, released).Confirmed {
		t.Fatal("partial binding")
	}
	pair, err := paths(config, id)
	must(t, err)
	dir := filepath.Dir(pair.start)
	f, err := os.Open(dir)
	must(t, err)
	defer f.Close()
	_, err = decodePrivate(f)
	rejected(t, err)
	must(t, os.Chmod(dir, 0))
	defer os.Chmod(dir, 0700)
	_, err = CoveredStarts(config, true)
	rejected(t, err)
	if done, err := removeCovered([]string{dir}); err == nil || len(done) != 0 {
		t.Fatal(done, err)
	}
}
