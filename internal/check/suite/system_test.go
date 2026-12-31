package suite

import (
	"bytes"
	"os"
	"testing"
)

func TestSystemEvidence(t *testing.T) {
	t.Parallel()
	root, env := fixture(t, "system", `
import (
	"os"
	"testing"
)
func TestSystem(t *testing.T) {
	if os.Getenv("CGO_ENABLED")!="0" { t.Fatal("unexpected CGO") }
}
`)
	var out bytes.Buffer
	dir := t.TempDir()
	if err := System(root, env, dir, &out); err != nil {
		t.Fatal(err)
	}
	evidence(t, dir, "system", "pass")
	if !bytes.Contains(out.Bytes(), []byte("bbx-go/tests/system")) {
		t.Fatalf("missing system summary: %s", &out)
	}
	files, err := os.ReadDir(dir)
	if err != nil || len(files) != 1 {
		t.Fatalf("unexpected system evidence: %v %v", files, err)
	}
}
