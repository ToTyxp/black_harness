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
