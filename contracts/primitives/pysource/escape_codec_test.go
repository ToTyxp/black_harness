package pysource_test

import (
	"testing"

	"bbx-go/contracts/primitives/pysource"
)

func TestSourceEscapeNUL(t *testing.T) {
	const literal = "unterminated string literal (detected at line 2)"
	for _, s := range []string{
		"# coding: unicode_escape\nx='\\x00'",
		"# coding: unicode-escape\nx='\\000'",
		"# coding: unicode_escape\nx='\\N{NULL}'",
		"# coding: raw_unicode_escape\nx='\\u0000'",
		"# coding: raw_unicode_escape\nx='\\U00000000'",
		"# coding: raw_unicode_escape\nx='\\\\\\u0000'",
	} {
		checkSourceDiagnostic(t, s, 2, literal)
	}
	checkSourceDiagnostic(t, "# first\r\n# coding: UNICODE_ESCAPE\r\nvalue = \"before\\x00after\"\r\n", 3, "unterminated string literal (detected at line 3)")
	// A decode error after a generated NUL still prevents tokenization.
	checkSourceDiagnostic(t, "# coding: unicode_escape\nx='\\x00'\n# \\xZZ", 0, "'unicodeescape' codec can't decode bytes in position 36-37: truncated \\xXX escape")
	checkSourceDiagnostic(t, "# coding: raw_unicode_escape\nx='\\u0000'\n# \\uXYZ", 0, "'rawunicodeescape' codec can't decode bytes in position 42-43: truncated \\uXXXX escape")
	checkSourceDiagnostic(t, "# coding: raw_unicode_escape\nx='\\u0000\\ud800'", 0, "'utf-8' codec can't encode character '\\ud800' in position 33: surrogates not allowed")
}

func TestSourceEscapeForms(t *testing.T) {
	for _, s := range []string{
		"# coding: unicode_escape\nx=1\\u0000\nif :\n",
		"# coding: raw_unicode_escape\nx=1\\u0000 @",
		"# coding: raw_unicode_escape\nx='\\x00'",
		"# coding: raw_unicode_escape\nx='\\\\u0000'",
		"# coding: unicode_escape\nx='\\\\x00'",
		"# coding: unicode_escape\nx=1\\\n+2",
		"# coding: unicode_escape\nx='a\\tb'",
		"# coding: unicode_escape\nx='\\q'",
		"# coding: unicode_escape\nx='\\777'",
		"# coding: unicode_escape\nx='\xff'",
		"# coding: raw_unicode_escape\n\\u03b1=1",
		"# coding: unicode_escape\n\\N{LATIN SMALL LETTER A}=1",
		"# coding: unicode_escape\n\\N{CJK UNIFIED IDEOGRAPH-4E00}=1",
		"# coding: unicode_escape\n\\N{HANGUL SYLLABLE GA}=2",
	} {
		if err := pysource.CheckPythonSyntaxBatch(map[string][]byte{"src/name.py": []byte(s)}); err != nil {
			t.Errorf("%q: %v", s, err)
		}
	}
	checkSourceDiagnostic(t, "# coding: unicode_escape\nx='\\U00110000'", 0, "'unicodeescape' codec can't decode bytes in position 28-37: illegal Unicode character")
	checkSourceDiagnostic(t, "# coding: raw_unicode_escape\nx='\\U00110000'", 0, "'rawunicodeescape' codec can't decode bytes in position 32-41: \\Uxxxxxxxx out of range")
	checkSourceDiagnostic(t, "# coding: unicode_escape\nx='\\N{BAD NAME}'", 0, "'unicodeescape' codec can't decode bytes in position 28-39: unknown Unicode character name")
	checkSourceDiagnostic(t, "# coding: unicode_escape\nx='\\N{}'", 0, "'unicodeescape' codec can't decode bytes in position 28-30: malformed \\N character escape")
	checkSourceDiagnostic(t, "# coding: unicode_escape\nx='\\''", 2, "unterminated triple-quoted string literal (detected at line 2)")
	checkSourceDiagnostic(t, "# coding: unicode.escape\nx='abc'", 0, "unknown encoding: unicode.escape")
}
