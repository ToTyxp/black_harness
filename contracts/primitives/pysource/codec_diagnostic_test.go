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

func TestUTFCodecDiagnostics(t *testing.T) {
	checkSourceDiagnostic(t, "# coding: cp65001\n# \x80", 0, "'utf-8' codec can't decode byte 0x80 in position 20: invalid start byte")
	checkSourceDiagnostic(t, "# coding: utf8\n# \xed\xa0", 0, "'utf-8' codec can't decode byte 0xed in position 17: invalid continuation byte")
	checkSourceDiagnostic(t, "# coding: utf8\n# \xf0\x91\x82", 0, "'utf-8' codec can't decode bytes in position 17-19: invalid continuation byte")
	checkSourceDiagnostic(t, "# coding: utf8\n# \xef\xbf\xbd\xff", 0, "'utf-8' codec can't decode byte 0xff in position 20: invalid start byte")
	if err := pysource.CheckPythonSyntaxBatch(map[string][]byte{"src/name.py": []byte("# coding: utf8\n# \xef\xbf\xbd")}); err != nil {
		t.Errorf("encoded replacement character: %v", err)
	}
	checkSourceDiagnostic(t, "# coding: utf-16-le\r\n# \x81\xd8", 0, "'utf-16-le' codec can't decode bytes in position 22-24: unexpected end of data")
	checkSourceDiagnostic(t, "# coding: utf-16-be\n# \xd8\x81\x81\x81", 0, "'utf-16-be' codec can't decode bytes in position 22-23: illegal UTF-16 surrogate")
	checkSourceDiagnostic(t, "# coding: utf-16-be\n# \xdc\x81", 0, "'utf-16-be' codec can't decode bytes in position 22-23: illegal encoding")
	checkSourceDiagnostic(t, "# coding: utf-16-le\n# \x81\xd8\x81\xdc\n", 0, "'utf-16-le' codec can't decode byte 0x0a in position 26: truncated data")
	for _, name := range []string{"utf-32", "u32", "utf32", "utf-32le"} {
		checkSourceDiagnostic(t, "# coding: "+name+"\npass\n", 0, "'utf-32-le' codec can't decode bytes in position 0-3: code point not in range(0x110000)")
	}
	checkSourceDiagnostic(t, "# coding: utf.32be\npass\n", 0, "'utf-32-be' codec can't decode bytes in position 0-3: code point not in range(0x110000)")
}
