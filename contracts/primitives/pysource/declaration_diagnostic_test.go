package pysource_test

import (
	"fmt"
	"testing"

	"bbx-go/contracts/primitives/pysource"
)

func TestScopeDeclarationDiagnostics(t *testing.T) {
	const path = "src/orders.py"
	for _, tc := range []struct {
		name, source string
		line         int
		message      string
	}{
		{"future", "pass; from __future__ import annotations", 1, "from __future__ imports must occur at the beginning of the file"},
		{"assigned", "def load():\n    count=1\n    global count", 3, "name 'count' is assigned to before global declaration"},
		{"outer", "def outer(item):\n    def inner():\n        item=0\n        nonlocal item", 4, "name 'item' is assigned to before nonlocal declaration"},
		{"parameter", "def run(item):\n    item=2\n    global item", 3, "name 'item' is parameter and global"},
		{"keyword-only", "def outer():\n    def inner(*, name):\n        nonlocal name", 3, "name 'name' is parameter and nonlocal"},
		{"annotation", "counter: int\nglobal counter", 2, "annotated name 'counter' can't be global"},
		{"annotation-before-nonlocal", "def host(x):\n    def child():\n        x:int\n        nonlocal x", 4, "annotated name 'x' can't be nonlocal"},
		{"read-before-write", "def run():\n    print(value)\n    value=1\n    global value", 4, "name 'value' is used prior to global declaration"},
		{"parameter-before-read", "def run(item):\n    print(item)\n    global item", 3, "name 'item' is parameter and global"},
		{"read-in-initializer", "def run():\n    value:int = value\n    global value", 3, "name 'value' is used prior to global declaration"},
		{"unpack", "def run():\n    first,second=pair\n    global first", 3, "name 'first' is assigned to before global declaration"},
		{"augmented", "def work():\n    total+=1\n    global total", 3, "name 'total' is assigned to before global declaration"},
		{"loop", "def work():\n    for idx in seq: pass\n    global idx", 3, "name 'idx' is assigned to before global declaration"},
		{"normalized", "def work():\n    K=1\n    global K", 3, "name 'K' is assigned to before global declaration"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			err := pysource.CheckPythonSyntaxBatch(map[string][]byte{path: []byte(tc.source)})
			e, ok := err.(*pysource.SyntaxError)
			want := fmt.Sprintf("%s (orders.py, line %d)", tc.message, tc.line)
			if !ok || e.Filename != path || e.Line != tc.line || e.Message != tc.message || e.Error() != want {
				t.Fatalf("expected %s, got %v", want, err)
			}
		})
	}
}
