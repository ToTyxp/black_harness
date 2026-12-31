package pysource_test

import (
	"fmt"
	"testing"

	"bbx-go/contracts/primitives/pysource"
)

// Frozen from 34b70c13's check_python_syntax_batch. Use a common filename:
// the diagnostic depends on grammar and physical lines, not fixture identity.
func TestNestedExpressionDiagnostics(t *testing.T) {
	for _, tc := range []struct {
		expr    string
		line    int
		message string
	}{
		{"wrap(operand +\n , other)", 3, "invalid syntax"},
		{"f(mode=1, value, **opts)", 2, "positional argument follows keyword argument"},
		{"f(**opts, mode=1,\n value\n)", 4, "positional argument follows keyword argument unpacking"},
		{"f(k=1, x, **kw,\n *tail\n )", 3, "positional argument follows keyword argument"},
		{"f(k=1, x,\n **kw, y,\n *tail\n )", 3, "positional argument follows keyword argument"},
		{"f(**opts, x,\n *tail\n )", 4, "positional argument follows keyword argument unpacking"},
		{"f(**opts, x,\n **kw, *tail\n )", 3, "positional argument follows keyword argument unpacking"},
		{"f(**options,\n name=value,\n *rest)", 3, "iterable argument unpacking follows keyword argument unpacking"},
		{"f(a + if c else b)", 2, "invalid syntax"},
		{"f(x else y)", 2, "invalid syntax"},
		{"f(x if c else\n if d else 0)", 3, "expected expression after 'else', but statement is given"},
		{"f(\n a if x\n if y else z\n)", 3, "expected 'else' after 'if' expression"},
		{"f(value if test else\n other if test2)", 3, "expected 'else' after 'if' expression"},
		{"{'a'\n :\n }", 3, "expression expected after dictionary key and ':'"},
		{"{**opts,\n item}", 3, "':' expected after dictionary key"},
		{"{one,\n two\n : 3}", 4, "invalid syntax"},
		{"{one,\n **opts}", 3, "invalid syntax"},
		{"{**opts,\n *items}", 3, "invalid syntax"},
		{"{key:1\n :2\n :3}", 3, "invalid syntax"},
		{"{key:\n *items}", 3, "cannot use a starred expression in a dictionary value"},
		{"{key:\n **items}", 3, "invalid syntax"},
		{"{*values\n : value}", 3, "invalid syntax"},
	} {
		const filename = "nested/诊断.py"
		src := "def build():\n    return " + tc.expr + "\n"
		err := pysource.CheckPythonSyntaxBatch(map[string][]byte{filename: []byte(src)})
		want := fmt.Sprintf("%s (诊断.py, line %d)", tc.message, tc.line)
		if e, ok := err.(*pysource.SyntaxError); !ok || e.Filename != filename || e.Line != tc.line || e.Message != tc.message || e.Error() != want {
			t.Errorf("%q: got %v, want %q", tc.expr, err, want)
		}
		if cc, fn := pysource.PeakFunctionCC(src); cc != 0 || fn != "" {
			t.Errorf("%q: unexpected peak %d in %q", tc.expr, cc, fn)
		}
	}
}

func TestNestedExpressionPreservesValidAlternatives(t *testing.T) {
	for _, tc := range []struct {
		expr string
		cc   int
	}{
		{"f(mode=1, *args, **opts)", 1},
		{"{**base, key: value, **more}", 1},
		{"{lambda a,b: a+b: key}", 1},
		{"{x[low:high]: y[start:] for x,y in pairs}", 1},
		{"outer(x if a else y if b else z)", 3},
		{"[x if ok(x) else 0 for x in xs if keep(x)]", 2},
	} {
		src := "def build():\n    return " + tc.expr + "\n"
		if err := pysource.CheckPythonSyntaxBatch(map[string][]byte{"nested/good.py": []byte(src)}); err != nil {
			t.Errorf("%q: %v", tc.expr, err)
		}
		if cc, fn := pysource.PeakFunctionCC(src); cc != tc.cc || fn != "build" {
			t.Errorf("%q: peak %d in %q, want %d in build", tc.expr, cc, fn, tc.cc)
		}
	}
}
