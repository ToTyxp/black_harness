package pysource_test

import (
	"testing"

	"bbx-go/contracts/primitives/pysource"
)

// A bare annotation establishes a local binding. A parenthesized name
// establishes one only when the annotated assignment supplies a value.
func TestParenthesizedAnnotationBinding(t *testing.T) {
	const path = "src/records.py"
	for _, tc := range []struct {
		name, source string
		line         int
		message      string
	}{
		{"global", "def f():\n    (x): int\n    global x", 0, ""},
		{"nested-parentheses", "def f():\n    ((x)): int\n    global x", 0, ""},
		{"initialized", "def f():\n    (x): int = 1\n    global x", 3, "name 'x' is assigned to before global declaration"},
		{"bare", "def f():\n    x: int\n    global x", 3, "annotated name 'x' can't be global"},
		{"existing-local", "def f():\n    x = 0\n    (x): int\n    global x", 4, "name 'x' is assigned to before global declaration"},
		{"nonlocal", "def outer(x):\n    def f():\n        (x): int\n        nonlocal x", 0, ""},
		{"nonlocal-initialized", "def outer(x):\n    def f():\n        (x): int = 1\n        nonlocal x", 4, "name 'x' is assigned to before nonlocal declaration"},
		{"no-enclosing-binding", "def outer():\n    (x): int\n    def inner():\n        nonlocal x", 4, "no binding for nonlocal 'x' found"},
		{"enclosing-bare", "def outer():\n    x: int\n    def inner():\n        nonlocal x", 0, ""},
		{"enclosing-initialized", "def outer():\n    (x): int = 1\n    def inner():\n        nonlocal x", 0, ""},
		{"attribute-receiver", "def f():\n    (obj.x): int\n    global obj", 3, "name 'obj' is used prior to global declaration"},
		{"subscript", "def f():\n    (xs[i]): int\n    global i", 3, "name 'i' is used prior to global declaration"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			err := pysource.CheckPythonSyntaxBatch(map[string][]byte{path: []byte(tc.source)})
			if tc.line == 0 {
				if err != nil {
					t.Fatal(err)
				}
				return
			}
			e, ok := err.(*pysource.SyntaxError)
			if !ok || e.Line != tc.line || e.Message != tc.message || e.Filename != path {
				t.Fatalf("want line %d %q, got %v", tc.line, tc.message, err)
			}
		})
	}
}
