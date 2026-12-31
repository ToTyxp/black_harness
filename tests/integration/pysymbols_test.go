package integration

import (
	"encoding/json"
	"testing"

	"bbx-go/contracts/primitives/pysource"
)

func TestPythonOutlineJSON(t *testing.T) {
	const source = "class C:\n    @staticmethod\n    def answer(): return 42\n"
	symbols, ok := pysource.PythonSymbols(source)
	if !ok {
		t.Fatal("cannot parse class")
	}
	payload, err := json.Marshal(symbols)
	if err != nil {
		t.Fatal(err)
	}
	const want = `[{"name":"C","start_line":1,"end_line":3},{"name":"answer","start_line":3,"end_line":3}]`
	if string(payload) != want {
		t.Fatalf("outline %s, want %s", payload, want)
	}
}
