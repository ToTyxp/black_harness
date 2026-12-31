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
