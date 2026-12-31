package pysource_test

import (
	"testing"

	"bbx-go/contracts/primitives/pysource"
)

func TestLexicalUnterminatedMessages(t *testing.T) {
	for _, tc := range []struct{ source, reason string }{
		{"x='open\n", "unterminated string literal (detected at line 1)"},
		{"x='abc\\\nxyz", "unterminated string literal (detected at line 2)"},
		{"x='''a\ntext\n", "unterminated triple-quoted string literal (detected at line 2)"},
		{"x=f\"open", "unterminated f-string literal (detected at line 1)"},
		{"x=t\"\"\"open\n", "unterminated triple-quoted t-string literal (detected at line 1)"},
		{`f"{'bad}"`, "unterminated string literal (detected at line 1)"},
		{`f"{x`, "'{' was never closed"},
		{`f"{x!`, "'{' was never closed"},
		{`f"{x!r`, "'{' was never closed"},
		{`f"{x:`, "f-string: newlines are not allowed in format specifiers for single quoted f-strings"},
		{`f"""{x:>4`, "unterminated triple-quoted f-string literal (detected at line 1)"},
	} {
		checkLexicalDiagnostic(t, tc.source, 1, tc.reason)
	}
}
func TestLexicalReplacementDiagnostics(t *testing.T) {
	for _, tc := range []struct{ source, reason string }{
		{`f"{x"`, "f-string: expecting '}'"},
		{`t"}"`, "t-string: single '}' is not allowed"},
		{`t"{}"`, "t-string: valid expression required before '}'"},
		{`f"{!}"`, "f-string: valid expression required before '!'"},
		{`f"{:>8}"`, "f-string: valid expression required before ':'"},
		{`f"{=}"`, "f-string: valid expression required before '='"},
		{`f"{x+}"`, "f-string: expecting '=', or '!', or ':', or '}'"},
		{`f"{x!}"`, "f-string: missing conversion character"},
		{`f"{x!?}"`, "f-string: invalid conversion character"},
		{`f"{x! r}"`, "f-string: conversion type must come right after the exclamation mark"},
		{`f"{x!zz}"`, "f-string: invalid conversion character 'zz': expected 's', 'r', or 'a'"},
		{`t"{x!p}"`, "t-string: invalid conversion character 'p': expected 's', 'r', or 'a'"},
		{`f"{x!r!s}"`, "f-string: expecting ':' or '}'"},
		{`f"{x!r"`, "f-string: expecting '}'"},
		{`f"{x!"`, "f-string: expecting '}'"},
		{`f"{x!r:abc"`, "f-string: expecting '}', or format specs"},
		{`f"{x:>{width!q}}"`, "f-string: invalid conversion character 'q': expected 's', 'r', or 'a'"},
	} {
		checkLexicalDiagnostic(t, tc.source, 1, tc.reason)
	}
	checkLexicalDiagnostic(t, "f'''{x\n!r!s}'''", 2, "f-string: expecting ':' or '}'")
	if err := pysource.CheckPythonSyntaxBatch(map[string][]byte{"src/edge.py": []byte(`f"{x!r  }"`)}); err != nil {
		t.Fatal(err)
	}
}
func TestLexicalNamedEscapeQuotes(t *testing.T) {
	const prefix = `(unicode error) 'unicodeescape' codec can't decode bytes in position 0-`
	checkLexicalDiagnostic(t, `v = "\N{abc\"def}"`, 1, prefix+"11: unknown Unicode character name")
	checkLexicalDiagnostic(t, `v = """\N{abc"def}"""`, 1, prefix+"10: unknown Unicode character name")
	checkLexicalDiagnostic(t, `v = """\N{abc"""`, 1, prefix+`5: malformed \N character escape`)
	checkLexicalDiagnostic(t, "v = \"\"\"\\N{abc\ndef}\"\"\"", 1, prefix+"10: unknown Unicode character name")
}
