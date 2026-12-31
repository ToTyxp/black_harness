package pysource_test

import (
	"testing"

	"bbx-go/contracts/primitives/pysource"
)

func TestLexicalEscapeDiagnostics(t *testing.T) {
	if err := pysource.CheckPythonSyntaxBatch(map[string][]byte{"src/edge.py": []byte(`z = """a"b"""`)}); err != nil {
		t.Fatal(err)
	}
	if err := pysource.CheckPythonSyntaxBatch(map[string][]byte{"src/edge.py": []byte(`z="\N{BAD`)}); err == nil {
		t.Fatal("accepted unterminated name and string")
	}
	checkLexicalDiagnostic(t, `b"abc\x"`, 1, `(value error) invalid \x escape at position 3`)
	checkLexicalDiagnostic(t, `b"中\xGG"`, 1, `bytes can only contain ASCII literal characters`)
	const reason = `(unicode error) 'unicodeescape' codec can't decode bytes in position `
	for _, c := range []struct{ expr, suffix string }{
		{`"aé\xg0"`, `11-12: truncated \xXX escape`},
		{`"\é\x1Z"`, `16-18: truncated \xXX escape`},
		{`"\\é\x1"`, `12-14: truncated \xXX escape`},
		{`"\x19\u4"`, `4-6: truncated \uXXXX escape`},
		{`"\U12xz"`, `0-3: truncated \UXXXXXXXX escape`},
		{`"x🙂\U11111111"`, `11-20: illegal Unicode character`},
		{`"\Nfoo"`, `0-1: malformed \N character escape`},
		{`"\N{}"`, `0-2: malformed \N character escape`},
		{`f"\N{}"`, `0-2: malformed \N character escape`},
		{`"ab\N{ABC"`, `2-7: malformed \N character escape`},
		{`"a\N{漢字}"`, `1-24: unknown Unicode character name`},
		{`f"{{x}}\xg"`, `0-1: truncated \xXX escape`},
		{`f"{x}abc\xg"`, `3-4: truncated \xXX escape`},
		{`f"{x}\N{UNKNOWN}"`, `0-10: unknown Unicode character name`},
	} {
		checkLexicalDiagnostic(t, "z = "+c.expr, 1, reason+c.suffix)
	}
	checkLexicalDiagnostic(t, "z = f\"\"\"abc\n{x}x\\xq\"\"\"", 2, reason+`1-2: truncated \xXX escape`)
	for _, c := range []struct{ expr, span string }{
		{`f"{x!r:X\xG}"`, "1-2"},
		{`f"{x:>{w}2\xG}"`, "1-2"},
	} {
		err := pysource.CheckPythonSyntaxBatch(map[string][]byte{"src/edge.py": []byte("z = " + c.expr)})
		want := `'unicodeescape' codec can't decode bytes in position ` + c.span + `: truncated \xXX escape`
		if err == nil || err.Error() != want {
			t.Fatalf("format spec: got %v, want %q", err, want)
		}
	}
}
