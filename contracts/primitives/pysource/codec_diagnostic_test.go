package pysource_test

import (
	"testing"

	"bbx-go/contracts/primitives/pysource"
)

func checkSourceDiagnostic(t *testing.T, raw string, line int, message string) {
	t.Helper()
	err := pysource.CheckPythonSyntaxBatch(map[string][]byte{"src/name.py": []byte(raw)})
	e, ok := err.(*pysource.SyntaxError)
	if !ok || e.Filename != "src/name.py" || e.Line != line || e.Message != message {
		t.Errorf("%q: got %v, want %q at line %d", raw, err, message, line)
	}
}

func TestDeclarationDiagnostics(t *testing.T) {
	checkSourceDiagnostic(t, "# coding: U_T_F\nx=1\n", 0, "unknown encoding: U_T_F")
	checkSourceDiagnostic(t, "\uFEFF# coding: UTF8\nx=1\n", 1, "encoding problem: UTF8 with BOM")
	checkSourceDiagnostic(t, "\uFEFF# test\r\n# coding: CP1252\nx=1", 2, "encoding problem: CP1252 with BOM")
	checkSourceDiagnostic(t, "\uFEFF\n# coding: Latin_1\nx=1", 2, "encoding problem: iso-8859-1 with BOM")
	checkSourceDiagnostic(t, "# coding: US-ASCII\r\n# \x80", 0, "'ascii' codec can't decode byte 0x80 in position 21: ordinal not in range(128)")
	checkSourceDiagnostic(t, "# coding: WINDOWS-1252\r\n# \x81\r\n", 0, "'charmap' codec can't decode byte 0x81 in position 25: character maps to <undefined>")
	checkSourceDiagnostic(t, "# coding: cp424\nx=1", 0, "'charmap' codec can't decode byte 0x70 in position 11: character maps to <undefined>")
}
