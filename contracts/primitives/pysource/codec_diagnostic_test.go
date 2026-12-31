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

func TestChineseCodecDiagnostics(t *testing.T) {
	checkSourceDiagnostic(t, "# coding: CP936\r\n# \x81", 0, "'gbk' codec can't decode byte 0x81 in position 18: illegal multibyte sequence")
	checkSourceDiagnostic(t, "# coding: GBK\n# \x81\x81\x81", 0, "'gbk' codec can't decode byte 0x81 in position 18: illegal multibyte sequence")
	checkSourceDiagnostic(t, "# coding: GB2312\n# \x80", 0, "'gb2312' codec can't decode byte 0x80 in position 19: illegal multibyte sequence")
	checkSourceDiagnostic(t, "# coding: BIG5\n# \xff", 0, "'big5' codec can't decode byte 0xff in position 17: illegal multibyte sequence")
	checkSourceDiagnostic(t, "# coding: cp950\n# \xff", 0, "'cp950' codec can't decode byte 0xff in position 18: illegal multibyte sequence")
	checkSourceDiagnostic(t, "# coding: gb18030_2000\r\n# \x810\r\n", 0, "'gb18030' codec can't decode bytes in position 25-27: incomplete multibyte sequence")
	checkSourceDiagnostic(t, "# coding: gb18030\n# \xff0", 0, "'gb18030' codec can't decode bytes in position 20-22: incomplete multibyte sequence")
	checkSourceDiagnostic(t, "# coding: gb18030\n# \x810\x80", 0, "'gb18030' codec can't decode byte 0x81 in position 20: illegal multibyte sequence")
}
