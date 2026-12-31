package pysource

import "testing"

// CPython 3.14.11, BBX 34b70c13: check_python_syntax_batch receives byte
// strings. The original regression has no trailing newline.
func TestUTF7Source(t *testing.T) {
	const prefix = "# coding: utf-7\n"
	const path = "src/diag.py"
	const nul = "source code string cannot contain null bytes"
	for _, tc := range []struct {
		raw     string
		line    int
		message string
	}{
		{prefix + "x='+AAA-'", 2, "unterminated string literal (detected at line 2)"},
		{prefix + "x='+AAA'", 2, "unterminated string literal (detected at line 2)"},
		{"# header\r# coding: utf-7\rx='+AAA-'\r", 3, "unterminated string literal (detected at line 3)"},
		{"# header\r\n# coding: utf-7\r\nx='+AAA-'\r\n", 3, "unterminated string literal (detected at line 3)"},
		{prefix + "s='+AAo-'", 2, "unterminated string literal (detected at line 2)"},
		{prefix + "x=+AAE-", 2, "invalid non-printable character U+0001"},
		{prefix + "x='+AAA-'\ny='\xff'", 0, "'utf7' codec can't decode byte 0xff in position 29: unexpected special character"},
		{prefix + "x='+AAA-'\ny='+A-'", 0, "'utf7' codec can't decode bytes in position 29-31: partial character in shift sequence"},
		{"# header\r\n# coding: utf-7\r\nvalue='+A-'\r\n", 0, "'utf7' codec can't decode bytes in position 32-34: partial character in shift sequence"},
		{prefix + "s=+", 0, "'utf7' codec can't decode bytes in position 18-19: ill-formed sequence"},
		{prefix + "s='+AAB-'", 0, "'utf7' codec can't decode bytes in position 19-23: non-zero padding bits in shift sequence"},
		{prefix + "s='+AAAA-'", 0, "'utf7' codec can't decode bytes in position 19-24: partial character in shift sequence"},
		{prefix + "s='+2AA-'", 0, `'utf-8' codec can't encode character '\ud800' in position 19: surrogates not allowed`},
		{prefix + "s='+3AA-'", 0, `'utf-8' codec can't encode character '\udc00' in position 19: surrogates not allowed`},
		{prefix + "x='+2AA-+3AA-'", 0, "'utf-8' codec can't encode characters in position 19-20: surrogates not allowed"},
		{"# coding: cp65000\n+AGE-=1", 0, "unknown encoding: cp65000"},
		{"# coding: utf.7\n+AGE-=1", 0, "unknown encoding: utf.7"},
	} {
		err := CheckPythonSyntaxBatch(map[string][]byte{path: []byte(tc.raw)})
		e, ok := err.(*SyntaxError)
		if !ok || e.Filename != path || e.Line != tc.line || e.Message != tc.message {
			t.Errorf("UTF-7 %q: got %#v, want %s:%d %s", tc.raw, err, path, tc.line, tc.message)
		}
	}
	err := CheckPythonSyntaxBatch(map[string][]byte{path: []byte(prefix + "x='\x00'\ny='\xff'")})
	if e, ok := err.(*SyntaxError); !ok || e.Filename != "" || e.Line != 0 || e.Error() != nul {
		t.Fatalf("raw NUL precedence: %#v", err)
	}
	for _, name := range []string{"utf-7", "UTF7", "UTF_7", "U7", "unicode-1-1-utf-7"} {
		if err := CheckPythonSyntaxBatch(map[string][]byte{path: []byte("# coding: " + name + "\n+AGE-=1")}); err != nil {
			t.Errorf("alias %q: %v", name, err)
		}
	}
	for _, body := range []string{"s='text'", "s='+-'", "+AGE=1", "s='+AOk-'", "s='+2D3eAA-'", "s='+2D3eAABh-'", "s=1+AAA- @@@\nif :"} {
		if err := CheckPythonSyntaxBatch(map[string][]byte{path: []byte(prefix + body)}); err != nil {
			t.Errorf("UTF-7 %q: %v", body, err)
		}
	}
}

func TestUTF7DecodedBytes(t *testing.T) {
	for raw, want := range map[string]string{
		"+AGE-=1\n": "a=1\n", "+AGE=1\n": "a=1\n", "+-\n": "+\n",
		"+AAA-end\n": "\x00end\n", "+AOk-\n": "é\n", "+2D3eAABh-\n": "😀a\n",
	} {
		got, err := decodeUTF7([]byte(raw))
		if err != nil || got != want {
			t.Errorf("decoded %q: got %q %v, want %q", raw, got, err, want)
		}
	}
}
