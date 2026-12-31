package pysource_test

import (
	"fmt"
	"testing"

	"bbx-go/contracts/primitives/pysource"
)

// Expected messages and locations come from check_python_syntax_batch
// at 34b70c13. A zero line here denotes a valid source.
type syntaxExample struct {
	source  string
	line    int
	message string
}

func checkSyntaxExamples(t *testing.T, cases []syntaxExample) {
	t.Helper()
	const path = "lib/module.py"
	for _, tc := range cases {
		err := pysource.CheckPythonSyntaxBatch(map[string][]byte{path: []byte(tc.source)})
		if tc.line == 0 {
			if err != nil {
				t.Errorf("rejected %q: %v", tc.source, err)
			}
			continue
		}
		want := fmt.Sprintf("%s (module.py, line %d)", tc.message, tc.line)
		e, ok := err.(*pysource.SyntaxError)
		if !ok || e.Filename != path || e.Line != tc.line || e.Message != tc.message || e.Error() != want {
			t.Errorf("%q: got %#v (%v), want %q", tc.source, err, err, want)
		}
	}
}

func TestPythonSignatureDiagnostics(t *testing.T) {
	checkSyntaxExamples(t, []syntaxExample{
		{"def draw", 1, "expected '('"},
		{"def draw:\n    pass", 1, "expected '('"},
		{"def 1(): pass", 1, "invalid syntax"},
		{"def f(,): pass", 1, "invalid syntax"},
		{"def f(1): pass", 1, "invalid syntax"},
		{"def f(a=1,b): pass", 1, "parameter without a default follows parameter with a default"},
		{"def f(a=): pass", 1, "expected default value expression"},
		{"def f(a:int=): pass", 1, "expected default value expression"},
		{"def f(x:): pass", 1, "invalid syntax"},
		{"def f(x y): pass", 1, "invalid syntax"},
		{"def f(*): pass", 1, "named arguments must follow bare *"},
		{"def f(**): pass", 1, "invalid syntax"},
		{"def f(/, x): pass", 1, "at least one argument must precede /"},
		{"def f(x, /, /, y): pass", 1, "/ may appear only once"},
		{"def f(*x, /): pass", 1, "/ must be ahead of *"},
		{"def f(x, /y): pass", 1, "invalid syntax"},
		{"def f(*a, *b): pass", 1, "* argument may appear only once"},
		{"def f(*args = 1): pass", 1, "var-positional argument cannot have default value"},
		{"def f(**kwargs=0): pass", 1, "var-keyword argument cannot have default value"},
		{"def f(**extras, x): pass", 1, "arguments cannot follow var-keyword argument"},
		{"def f(Å, Å): pass", 1, "duplicate argument 'Å' in function definition"},
		{"def f(x,\n x): return x", 2, "duplicate argument 'x' in function definition"},
		{"def f() ->: pass", 1, "expected ':'"},
		{"def f(a, /, b:int=1, *, c, **kw) -> int: return a + b", 0, ""},
		{"def f(x=lambda a,b: a + b): return x()", 0, ""},
		{"def f(x=1, /, a=2, b): pass", 1, "invalid syntax"},
		{"def f(x=1,x): pass", 1, "parameter without a default follows parameter with a default"},
		{"def f(x, /, y=2, z): pass", 1, "parameter without a default follows parameter with a default"},
		{"def f(x=1, /, b): pass", 1, "parameter without a default follows parameter with a default"},
		{"def f(x=1, /, y=2, *, z): pass", 0, ""},
	})
}
