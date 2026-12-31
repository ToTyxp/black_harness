package lead_test

import (
	"os"
	"path/filepath"
	"reflect"
	"testing"

	"bbx-go/assembly/lead"
)

func TestLeadBindingContract(t *testing.T) {
	dir := t.TempDir()
	port := lead.New(dir)
	out, err := port.GC(false, nil, nil)
	if err != nil || !reflect.DeepEqual(out, map[string]any{"applied": false, "bindings": []string{}}) {
		t.Fatalf("missing workspace: %v %v", out, err)
	}
	if err := os.Mkdir(filepath.Join(dir, "leads"), 0700); err != nil {
		t.Fatal(err)
	}
	if _, err := port.GC(true, []string{"x"}, nil); err == nil || err.Error() != "Invalid sealed binding key" {
		t.Fatalf("wrong configuration directory: %v", err)
	}
}
