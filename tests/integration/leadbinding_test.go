package integration

import (
	"encoding/json"
	"os"
	"path/filepath"
	"reflect"
	"testing"
	"time"

	"bbx-go/assembly/lead"
)

func TestRelayBoundCollection(t *testing.T) {
	raw, err := os.ReadFile("../fixtures/leadbinding.json")
	if err != nil {
		t.Fatal(err)
	}
	var f struct {
		Key   string
		Cases []struct {
			Apply, Exists bool
			Bindings      []string
		}
	}
	if err := json.Unmarshal(raw, &f); err != nil || len(f.Cases) == 0 {
		t.Fatalf("binding fixture: %v", err)
	}
	dir := t.TempDir()
	path := filepath.Join(dir, "leads", f.Key)
	if err := os.Mkdir(filepath.Dir(path), 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, []byte("{}"), 0600); err != nil {
		t.Fatal(err)
	}
	cold := time.Unix(1, 0)
	if err := os.Chtimes(path, cold, cold); err != nil {
		t.Fatal(err)
	}
	port := lead.New(dir)
	for _, c := range f.Cases {
		out, err := port.GC(c.Apply, []string{f.Key}, nil)
		if err != nil || !reflect.DeepEqual(out, map[string]any{"applied": c.Apply, "bindings": c.Bindings}) {
			t.Fatalf("GC: %#v, %v, want %#v", out, err, c)
		}
		if _, err := os.Stat(path); (c.Exists && err != nil) || (!c.Exists && !os.IsNotExist(err)) {
			t.Fatalf("binding expected %t: %v", c.Exists, err)
		}
		if _, err := os.Stat(path + ".lock"); !os.IsNotExist(err) {
			t.Fatalf("sidecar retained: %v", err)
		}
	}
}
