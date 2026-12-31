package pysource_test

import (
	"fmt"
	"testing"

	"bbx-go/contracts/primitives/pysource"
)

// Frozen through check_python_syntax_batch at 34b70c13 with CPython 3.14.11.
func checkLexicalDiagnostic(t *testing.T, source string, line int, message string) {
	t.Helper()
	const filename = "src/edge.py"
	err := pysource.CheckPythonSyntaxBatch(map[string][]byte{filename: []byte(source)})
	diagnostic, ok := err.(*pysource.SyntaxError)
	if !ok || diagnostic.Filename != filename || diagnostic.Line != line || diagnostic.Message != message || err.Error() != fmt.Sprintf("%s (edge.py, line %d)", message, line) {
		t.Errorf("%q: got %#v; want %q at line %d", source, err, message, line)
	}
}

func TestLexicalCharacterDiagnostics(t *testing.T) {
	checkLexicalDiagnostic(t, "x = €", 1, "invalid character '€' (U+20AC)")
	checkLexicalDiagnostic(t, "x = 😀", 1, "invalid character '😀' (U+1F600)")
	checkLexicalDiagnostic(t, "a\u00a0=2", 1, "invalid non-printable character U+00A0")
	checkLexicalDiagnostic(t, "hello\u200b=3", 1, "invalid non-printable character U+200B")
	checkLexicalDiagnostic(t, "x = \x01", 1, "invalid non-printable character U+0001")
	checkLexicalDiagnostic(t, "x = $", 1, "invalid syntax")
	checkLexicalDiagnostic(t, "def (", 1, "invalid syntax")
	checkLexicalDiagnostic(t, "x = ]", 1, "unmatched ']'")
	checkLexicalDiagnostic(t, "a = (1]", 1, "closing parenthesis ']' does not match opening parenthesis '('")
	checkLexicalDiagnostic(t, "a = (\n1]", 2, "closing parenthesis ']' does not match opening parenthesis '(' on line 1")
	checkLexicalDiagnostic(t, "a = \\ 1", 1, "unexpected character after line continuation character")
	checkLexicalDiagnostic(t, "a = \\\n", 1, "unexpected EOF while parsing")
	const suffix = ", but no encoding declared; see https://peps.python.org/pep-0263/ for details"
	checkLexicalDiagnostic(t, "# a\r\n# \xff\n", 2, `Non-UTF-8 code starting with '\xff' on line 2`+suffix)
	checkLexicalDiagnostic(t, "# �\xff\n", 1, `Non-UTF-8 code starting with '\xff' on line 1`+suffix)
	checkLexicalDiagnostic(t, "x = \xf0\xa0\n", 1, `Non-UTF-8 code starting with '\xf0' on line 1`+suffix)
}
