package integration

import (
	"errors"
	"os"
	"syscall"
	"testing"

	"bbx-go/contracts/primitives/atomicio"
	"bbx-go/contracts/primitives/jsonstrict"
)

// A separate descriptor using the native lock API observes the sidecar
// across snapshot replacement, then acquires it after the writer releases it.
func TestAtomicIOHandoff(t *testing.T) {
	dir := t.TempDir()
	path := dir + "/snapshot.json"
	lock := path + ".lock"
	owner, err := atomicio.FileLock(lock, true)
	if err != nil {
		t.Fatal(err)
	}
	defer owner.Close()
	observer, err := os.OpenFile(lock, os.O_RDWR, 0)
	if err != nil {
		t.Fatal(err)
	}
	defer observer.Close()
	for _, id := range []string{"first", "second"} {
		if err := atomicio.WriteJSONAtomic(path, map[string]any{"id": id}, nil); err != nil {
			t.Fatal(err)
		}
		if err := syscall.Flock(int(observer.Fd()), syscall.LOCK_EX|syscall.LOCK_NB); !errors.Is(err, syscall.EWOULDBLOCK) {
			t.Fatal("sidecar lost", err)
		}
		data, err := os.ReadFile(path)
		if err != nil {
			t.Fatal(err)
		}
		value, err := jsonstrict.Decode(data)
		record, ok := value.(map[string]any)
		if err != nil || !ok || record["id"] != id {
			t.Fatalf("bad record %v %v", value, err)
		}
	}
	if err := owner.Close(); err != nil {
		t.Fatal(err)
	}
	if err := syscall.Flock(int(observer.Fd()), syscall.LOCK_EX|syscall.LOCK_NB); err != nil {
		t.Fatal("sidecar not released", err)
	}
}
