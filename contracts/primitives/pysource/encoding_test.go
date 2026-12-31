package pysource

import (
	"encoding/binary"
	"testing"
)

func TestCodePageScalars(t *testing.T) {
	for _, c := range []struct {
		charset string
		code    byte
		decoded string
	}{
		{"windows-1252", 0x80, "€"},
		{"CP1251", 0xc0, "А"},
		{"iso_8859_15", 0xa4, "€"},
		{"koi8-r", 0xc0, "ю"},
		{"macintosh", 0x80, "Ä"},
	} {
		start := "# coding: " + c.charset + "\nx='"
		got, err := decodeSource(append([]byte(start), c.code, '\''))
		if err != nil || got != start+c.decoded+"'" {
			t.Errorf("%s: %q %v", c.charset, got, err)
		}
	}
}

func TestFullBytePages(t *testing.T) {
	for _, tc := range []struct {
		name        string
		code        byte
		first, last rune
	}{
		{"ebcdic.cp.us", 0x4a, '\u0083', '¢'},
		{"ibm1026", 0x5a, '\u0083', 'Ğ'},
		{"cp01140", 0x9f, '\u0083', '€'},
		{"273", 0x4a, '\u0083', 'Ä'},
		{"424", 0x41, '\u0083', 'א'},
		{"ebcdic_cp_be", 0x4a, '\u0083', '['},
		{"ibm864", 0x25, '#', '٪'},
		{"cp875", 0x80, '\u0083', '΅'},
	} {
		raw := append([]byte("# coding: "+tc.name+"\n"), tc.code)
		text, err := decodeSource(raw)
		got := []rune(text)
		if err != nil || len(got) != len(raw) || got[0] != tc.first || got[len(got)-1] != tc.last {
			t.Errorf("%s: got %q %v, want %U ... %U", tc.name, text, err, tc.first, tc.last)
		}
	}
	// Even the 'p' in the declaration is undefined in this EBCDIC page.
	if _, err := decodeSource([]byte("# coding: cp424\nx=1\n")); err == nil || err.Line != 0 {
		t.Errorf("expected an unlocated decode error, got %v", err)
	}
	for _, nl := range []string{"\r", "\r\n", "\n"} {
		text, err := decodeSource([]byte(nl + "# coding: 424" + nl + "x=1" + nl))
		got := []rune(text)
		if err != nil || len(got) < 2 || got[0] != '\u008e' || got[1] != '\u0083' {
			t.Errorf("line break %q before EBCDIC declaration: got %q %v", nl, text, err)
		}
	}
}

func TestUTF16Pairs(t *testing.T) {
	got, err := decodeWide([]byte{0xd8, 0x3d, 0xde, 0x03}, binary.BigEndian)
	if err != nil || got != "😃" {
		t.Fatalf("UTF-16 pair: %q %v", got, err)
	}
	if _, err := decodeWide([]byte{0xd8, 0x3d}, binary.BigEndian); err == nil {
		t.Fatal("truncated pair accepted")
	}
}

func TestCodecNamesAndBytes(t *testing.T) {
	for _, tc := range []struct{ name, encoded, decoded string }{
		{"utf", "é", "é"},
		{"_latin1--", "\xe9", "é"},
		{"windows.1252", "\x80", "€"},
		{"windows-1250", "\x8a", "Š"},
		{"windows-1251", "\xc0", "А"},
		{"windows-1253", "\xc1", "Α"},
		{"windows-1254", "\xd0", "Ğ"},
		{"windows-1255", "\xe0", "א"},
		{"windows-1256", "\xc7", "ا"},
		{"windows-1257", "\xc0", "Ą"},
		{"windows-1258", "\xd5", "Ơ"},
		{"ibm437", "\x80", "Ç"},
		{"ibm850", "\x9b", "ø"},
		{"ibm866", "\x80", "А"},
		{"cskoi8r", "\xc0", "ю"},
		{"Windows__874", "\xa1", "ก"},
		{"iso.8859.1", "\xe9", "é"},
		{"csisolatin2", "\xa1", "Ą"},
		{"euc.cn", "\xd6\xd0", "中"},
		{"big5---tw", "\xa4\xa4", "中"},
	} {
		prefix := "# coding: " + tc.name + "\ns='"
		got, err := decodeSource([]byte(prefix + tc.encoded + "'"))
		if err != nil || got != prefix+tc.decoded+"'" {
			t.Errorf("%s: %q %v", tc.name, got, err)
		}
	}
	for name, want := range map[string]string{"utf_16le": "utf-16-le", "unicodebigunmarked": "utf-16-be"} {
		if got := registeredCodec(sourceCodec(name)); got != want {
			t.Errorf("%s: resolved to %s, want %s", name, got, want)
		}
	}
	for _, name := range []string{"UTF.8", "latin.1", "iso8859.2", "windows..1252", "cp-1252", "ANSI_X3_4_1986", "EUC._CN"} {
		if _, err := decodeSource([]byte("# coding: " + name + "\npass\n")); err == nil {
			t.Errorf("unsupported spelling %q accepted", name)
		}
	}
}

func TestNULPrecedesSourceDecoding(t *testing.T) {
	for _, raw := range []string{"\x00", "if :\n# \x00", "# coding: unknown\nx=\x00", "\xff\x00"} {
		err := CheckPythonSyntaxBatch(map[string][]byte{"src/edit.py": []byte(raw)})
		e, ok := err.(*SyntaxError)
		if !ok || e.Filename != "" || e.Line != 0 || e.Message != "source code string cannot contain null bytes" || e.Error() != e.Message {
			t.Errorf("raw NUL in %q: %#v", raw, err)
		}
	}
	if err := CheckPythonSyntaxBatch(map[string][]byte{"binary": {0}, "src/edit.py": []byte("x='\\x00'")}); err != nil {
		t.Errorf("escaped NUL: %v", err)
	}
	err := CheckPythonSyntaxBatch(map[string][]byte{"src/edit.py": []byte("# coding: unknown\nx=1")})
	e, ok := err.(*SyntaxError)
	if !ok || e.Filename != "src/edit.py" || e.Line != 0 || e.Error() != e.Message+" (edit.py, line 0)" {
		t.Errorf("codec error lost its location: %#v", err)
	}
}

func TestSyntaxErrorPosition(t *testing.T) {
	missing := SyntaxError{"", 0, "no position"}
	located := SyntaxError{"src/edit.py", 0, "source code string cannot contain null bytes"}
	if missing.Error() != missing.Message || located.Error() != located.Message+" (edit.py, line 0)" {
		t.Fatalf("location must depend on fields, not the message: %q / %q", missing.Error(), located.Error())
	}
}

func TestUTF8SourceErrorOrigin(t *testing.T) {
	for _, tc := range []struct {
		name string
		line int
	}{
		{"utf-8", 2}, {"utf_8", 2}, {"utf-8-sig", 2}, {"utf8", 0}, {"u8", 0}, {"cp65001", 0}, {"__UTF--8__", 0},
	} {
		raw := []byte("# coding: " + tc.name + "\nx='\x80'\n")
		err := CheckPythonSyntaxBatch(map[string][]byte{"x.py": raw})
		if e, ok := err.(*SyntaxError); !ok || e.Line != tc.line {
			t.Errorf("%s: want line %d, got %v", tc.name, tc.line, err)
		}
	}
}

// Freeze one public CPython scalar per additional ASCII-compatible page.
func TestAdditionalSourceScalars(t *testing.T) {
	for _, sample := range []struct {
		name string
		high byte
		want rune
	}{
		{"1125", 0x80, '\u0410'},
		{"775", 0x80, '\u0106'},
		{"852", 0x80, '\u00c7'},
		{"855", 0x80, '\u0452'},
		{"857", 0x80, '\u00c7'},
		{"858", 0x80, '\u00c7'},
		{"860", 0x80, '\u00c7'},
		{"861", 0x80, '\u00c7'},
		{"862", 0x80, '\u05d0'},
		{"863", 0x80, '\u00c7'},
		{"865", 0x80, '\u00c7'},
		{"869", 0x86, '\u0386'},
		{"cp1051", 0xa1, '\u00c0'},
		{"kz_1048", 0x80, '\u0402'},
		{"maccyrillic", 0x80, '\u0410'},
		{"macgreek", 0x80, '\u00c4'},
		{"maciceland", 0x80, '\u00c4'},
		{"mac_centeuro", 0x80, '\u00c4'},
		{"macturkish", 0x80, '\u00c4'},
		{"cp154", 0x80, '\u0496'},
		{"iso_ir_166", 0xa1, '\u0e01'},
		{"cp720", 0x82, '\u00e9'},
		{"cp737", 0x80, '\u0391'},
		{"cp856", 0x80, '\u05d0'},
		{"cp1006", 0xaf, '\ufe81'},
		{"koi8_t", 0x80, '\u049b'},
		{"mac_croatian", 0x80, '\u00c4'},
		{"mac_farsi", 0x80, '\u00c4'},
		{"mac_romanian", 0x80, '\u00c4'},
		{"palmos", 0x83, '\u0192'},
	} {
		prefix := "# coding: " + sample.name + "\ns='"
		decoded, err := decodeSource(append([]byte(prefix), sample.high, '\''))
		if err != nil || decoded != prefix+string(sample.want)+"'" {
			t.Errorf("%s 0x%x: got %q %v, want %U", sample.name, sample.high, decoded, err, sample.want)
		}
	}
}
