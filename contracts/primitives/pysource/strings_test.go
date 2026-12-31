package pysource_test

import (
	"testing"

	"bbx-go/contracts/primitives/pysource"
)

// Python 3.14.11, bbx 34b70c13: compile the edited file without executing it.
// The malformed format spec raises UnicodeDecodeError without a source line.
func TestPythonFormatEscapes(t *testing.T) {
	for _, c := range []struct {
		literal string
		valid   bool
		cc      int
	}{
		{`"\U"`, false, 0},
		{`f"{x:\xg2}"`, false, 0},
		{`f"{x:\\xg2}"`, true, 2},
		{`f"{r'\xg2'}"`, true, 2},
		{`f"\{x}"`, true, 2},
		{`rf"\{x}"`, true, 2},
		{`f"\N{LATIN SMALL LETTER A}: {x}"`, true, 2},
		{`f"{x:\N{SPACE}>3}"`, true, 2},
		{`"\N{BAD" "}"`, false, 0},
		{`"\N{TANGUT IDEOGRAPH-17000}"`, true, 2},
		{`f"\N{UNKNOWN LETTER}"`, false, 0},
	} {
		body := "def render(x, width=8):\n    if x is None: return None\n    return " + c.literal + "\n"
		err := pysource.CheckPythonSyntaxBatch(map[string][]byte{"src/format.py": []byte(body)})
		cc, _ := pysource.PeakFunctionCC(body)
		if (err == nil) != c.valid || cc != c.cc {
			t.Errorf("%s: got %v CC %d, want valid=%t CC %d", c.literal, err, cc, c.valid, c.cc)
		}
	}
}
