package pysource_test

import (
	"testing"

	"bbx-go/contracts/primitives/pysource"
)

// Frozen CPython 3.14.11 diagnostics for groups, including nested fields.
func TestPythonLiteralGroups(t *testing.T) {
	const mixedBytes = "cannot mix bytes and nonbytes literals"
	const mixedTemplate = "cannot mix t-string literals with string or bytes literals"
	for _, tc := range []struct {
		literal string
		line    int
		message string
	}{
		{"(b'hi'\n 'there'\n 'last')", 5, mixedBytes},
		{"('hi'\n b'''middle\n end''')", 5, mixedBytes},
		{"f'''{b'a'\n 's'}'''", 4, mixedBytes},
		{"(t'x' b'a')", 3, mixedTemplate},
		{"(t'x' 'a')", 3, mixedTemplate},
		{"(t'x'\n 'a')", 3, mixedTemplate},
		{"('x'\n 'x'\n t'a')", 4, mixedTemplate},
		{"(t\"\"\"start\nend\"\"\"\n 'a')", 3, mixedTemplate},
		{"(b'x'\n 'x'\n t'a')", 5, mixedBytes},
		{"(t'{x}'\n t'hello')", 0, ""},
		{"(br'hi'\n b'foo'\n B'bar')", 0, ""},
		{"b'hello' + 'there'", 0, ""},
	} {
		body := "def render(x, width=8):\n    if x is None: return None\n    return " + tc.literal + "\n"
		err := pysource.CheckPythonSyntaxBatch(map[string][]byte{"src/group.py": []byte(body)})
		if tc.line == 0 {
			if err != nil {
				t.Errorf("%s: %v", tc.literal, err)
			}
			continue
		}
		if e, ok := err.(*pysource.SyntaxError); !ok || e.Line != tc.line || e.Message != tc.message {
			t.Errorf("%s: got %v, want line %d %s", tc.literal, err, tc.line, tc.message)
		}
	}
}
