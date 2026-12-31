package pysource_test

import (
	"testing"

	"bbx-go/contracts/primitives/pysource"
)

func TestNestedOperandBoundaries(t *testing.T) {
	for _, value := range []string{"outer(lambda x, /, y=0: x + y, end)", "[(a, b) for a, b in pairs]", "data[1:, ::2]", "f(1, g(2, 3),)"} {
		if err := pysource.CheckPythonSyntaxBatch(map[string][]byte{"src/value.py": []byte("v = " + value)}); err != nil {
			t.Errorf("unexpected rejection for %s: %v", value, err)
		}
	}
	for _, value := range []string{"outer(inner(a +, b), c)", "[value and, more]", "f([first, last /, more])"} {
		if err := pysource.CheckPythonSyntaxBatch(map[string][]byte{"src/value.py": []byte("v = " + value)}); err == nil {
			t.Errorf("incomplete operand accepted in %s", value)
		}
	}
}

func TestMissingOperandLine(t *testing.T) {
	for _, expr := range []string{"outer(a +\n , b)", "outer(a + # note\n , b)", "[1 -\n , two]"} {
		err := pysource.CheckPythonSyntaxBatch(map[string][]byte{"value.py": []byte("def build():\n    return " + expr + "\n")})
		if syntax, ok := err.(*pysource.SyntaxError); !ok || syntax.Line != 3 {
			t.Fatalf("want a missing operand at line 3, got %v", err)
		}
	}
}
func TestArgumentOrderInNestedCalls(t *testing.T) {
	for _, tc := range []struct {
		value string
		valid bool
	}{
		{"outer(inner(k=1), k=2, alt=other(k=3))", true},
		{"outer(key=1, inner(2, key=3))", false},
		{"outer(key=1, *items, **attrs)", true},
		{"outer(**attrs, *items)", false},
	} {
		src := "def build():\n    return " + tc.value + "\n"
		err := pysource.CheckPythonSyntaxBatch(map[string][]byte{"calls.py": []byte(src)})
		if (err == nil) != tc.valid {
			t.Errorf("%s valid=%t got %v", tc.value, tc.valid, err)
		}
	}
}

func TestArgumentOrderLine(t *testing.T) {
	for _, tc := range []struct {
		src  string
		line int
	}{
		{"outer(k=1,\n x\n , y=2\n )", 5},
		{"outer(**opts,\n *[\n   2\n ]\n )", 2},
		{"outer(\n   **build(\n     k=1),\n   *other)", 4},
	} {
		err := pysource.CheckPythonSyntaxBatch(map[string][]byte{"src.py": []byte("def build():\n    return " + tc.src + "\n")})
		if syntax, ok := err.(*pysource.SyntaxError); !ok || syntax.Line != tc.line {
			t.Fatalf("want line %d for %q, got %v", tc.line, tc.src, err)
		}
	}
}
func TestConditionalBoundaryInsideComprehensions(t *testing.T) {
	for _, item := range []struct {
		expr string
		cc   int
	}{
		{"[x if ok(x) else 0 for x in xs if accept(x)]", 2},
		{"[(x if a else y) for x in xs if x if valid(x)]", 2},
		{"outer(x if ready else y if backup else 0)", 3},
		{"[x if ok(x)]", 0},
		{"outer(inner(value if enabled), fallback)", 0},
	} {
		cc, fn := pysource.PeakFunctionCC("def build():\n    return " + item.expr + "\n")
		if cc != item.cc || (fn == "build") != (item.cc > 0) {
			t.Errorf("%s: got %s cc=%d, want cc=%d", item.expr, fn, cc, item.cc)
		}
	}
}

func TestConditionalPartsAndLines(t *testing.T) {
	for _, tc := range []struct {
		source string
		line   int
	}{
		{"outer(x else y if cond)", 2}, {"outer(x if else y)", 2},
		{"outer(x if cond else if cond2 else z)", 2}, {"outer(x if c if d else y else z)", 2},
		{"outer(\n x\n if cond,\n y)", 3}, {"[x if\n    pred(x)\n  ]", 2},
	} {
		err := pysource.CheckPythonSyntaxBatch(map[string][]byte{"nested.py": []byte("def build():\n    return " + tc.source + "\n")})
		if syntax, ok := err.(*pysource.SyntaxError); !ok || syntax.Line != tc.line {
			t.Fatalf("want line %d for %q, got %v", tc.line, tc.source, err)
		}
	}
}

func TestNestedConditionalDiagnosticAnchor(t *testing.T) {
	for _, tc := range []struct {
		expr string
		line int
	}{
		{"outer(k=\n x if c\n )", 3},
		{"{'x':\n x if c\n }", 3},
		{"outer(x if a else\n    y if b\n )", 3},
		{"outer(\n x\n else y if cond\n )", 4},
		{"outer(x if\n else y\n )", 3},
	} {
		err := pysource.CheckPythonSyntaxBatch(map[string][]byte{"nested.py": []byte("def build():\n    return " + tc.expr + "\n")})
		if syntax, ok := err.(*pysource.SyntaxError); !ok || syntax.Line != tc.line {
			t.Fatalf("want line %d for %q, got %v", tc.line, tc.expr, err)
		}
	}
}
func TestDictionaryMemberBoundaries(t *testing.T) {
	for _, value := range []string{"{'x':, 'y': 2}", "{ : 2}", "{'x':}", "{'x': one, 'y'}"} {
		if err := pysource.CheckPythonSyntaxBatch(map[string][]byte{"items.py": []byte("items = " + value)}); err == nil {
			t.Errorf("accepted %s", value)
		}
	}
	for _, value := range []string{"{**old, 'new': value, **more}", "{1,2,3}", "{'x': pick(a if ok else b), 'y': other()}"} {
		if err := pysource.CheckPythonSyntaxBatch(map[string][]byte{"items.py": []byte("items = " + value)}); err != nil {
			t.Errorf("rejected %s: %v", value, err)
		}
	}
}

func TestDictionaryColonOwnership(t *testing.T) {
	for _, expr := range []string{"{'x': 2: 3}", "{**old: 2}", "{*values: x}", "{'x': *values}", "{'x': **mapping}", "{'x' +: 2}", "{k: for k in items}"} {
		if err := pysource.CheckPythonSyntaxBatch(map[string][]byte{"source.py": []byte("value = " + expr)}); err == nil {
			t.Errorf("accepted %s", expr)
		}
	}
	for _, expr := range []string{"{lambda x: x : y}", "{'f': lambda x,y=1: x+y}", "{x[i:j]: y[z:] for x,y in pairs}"} {
		if err := pysource.CheckPythonSyntaxBatch(map[string][]byte{"source.py": []byte("value = " + expr)}); err != nil {
			t.Errorf("rejected %s: %v", expr, err)
		}
	}
}
