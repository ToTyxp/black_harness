package integration

import (
	"bbx-go/contracts/primitives/pysource"
	"testing"
)

// Two valid edits can collide when replayed against a different tree. The
// compilation check rejects the replay even when the parser can report CC.
func TestPythonReplayAndAdvisory(t *testing.T) {
	const name = "src/function.py"
	files := map[string][]byte{name: []byte("def f(shared,\n    # separate hunks\n    shared):\n    pass\n"), "notes": {0xff}}
	err := pysource.CheckPythonSyntaxBatch(files)
	if e, ok := err.(*pysource.SyntaxError); !ok || e.Filename != name || e.Line != 3 {
		t.Fatalf("want duplicate argument at %s:3, got %v", name, err)
	}
	if cc, fn := pysource.PeakFunctionCC(string(files[name])); cc != 1 || fn != "f" {
		t.Fatalf("expected f with CC=1, got %q %d", fn, cc)
	}
	files[name] = []byte("def f(shared,\n    # separate hunks\n    other):\n    pass\n")
	if err := pysource.CheckPythonSyntaxBatch(files); err != nil {
		t.Fatal(err)
	}
}
