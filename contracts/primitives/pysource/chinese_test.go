package pysource

import (
	"strings"
	"testing"
)

// These byte pairs distinguish shared tables. A trail byte of 0x5c belongs
// to the preceding character and cannot escape the closing source quote.
func TestChineseSourceTables(t *testing.T) {
	for _, sample := range []struct{ name, bytes, text string }{
		{"gbk", "\x81\x5c\xa1\xa4\xa1\xaa", "乗·—"},
		{"GB2312", "\xa1\xa4\xa1\xaa", "・―"},
		{"gb18030", "\xa1\x45\x81\x40", "\ue4cb丂"},
		{"big5", "\xa1\x45\xa4\x5c", "•么"},
		{"cp950", "\xa1\x45\xa3\xe1\xf9\xfe", "‧€▓"},
		{"cp936", "\xd6\xd0\xce\xc4", "中文"},
		{"euc_cn", "\xd6\xd0\xce\xc4", "中文"},
		{"EUC.CN", "\xd6\xd0\xce\xc4", "中文"},
		{"_gbk--", "\x81\x5c", "乗"},
		{"gb2312___80", "\xa1\xa4", "・"},
		{"gb18030--2000", "\x90\x30\x81\x30", "\U00010000"},
		{"x--mac-trad-chinese", "\xa1\x45", "•"},
		{"_ms950", "\xa1\x45", "‧"},
		{"big5_tw", "\xa4\xa4\xa4\xe5", "中文"},
		{"ms950", "\xa4\xa4\xa4\xe5", "中文"},
		{"gb18030_2000", "\x81\x30\x81\x30\x84\x31\xa4\x37\x84\x31\xa4\x39", "\u0080\ufffd\uffff"},
		{"gb18030", "\x90\x30\x81\x30\x95\x32\x82\x36\x94\x39\xfc\x36\xe3\x32\x9a\x35", "\U00010000𠀀😀\U0010ffff"},
	} {
		header := "# coding: " + sample.name + "\ntext='"
		raw := []byte(header + sample.bytes + "'\n")
		if got, err := decodeSource(raw); err != nil || got != header+sample.text+"'\n" {
			t.Errorf("%s %x: %q %v, want %q", sample.name, sample.bytes, got, err, sample.text)
		}
		if err := CheckPythonSyntaxBatch(map[string][]byte{"sample.py": raw}); err != nil {
			t.Errorf("valid %s source: %v", sample.name, err)
		}
	}
}

func TestChineseAliasBoundaries(t *testing.T) {
	for _, name := range []string{"gbk.ver", "gbk--test", "big_5", "cp_950", "cp-936", "ms-936", ".gbk", "gbk.", "EUC..CN", "EUC-.CN", "EUC._CN"} {
		data := []byte("# coding: " + name + "\npass\n")
		if err := CheckPythonSyntaxBatch(map[string][]byte{"bad.py": data}); err == nil {
			t.Errorf("accepted unsupported alias %s", name)
		}
	}
}

func TestChineseSourceBoundaries(t *testing.T) {
	for name, samples := range map[string][]string{
		"gbk":     {"\xa1\x45", "\x81\x7f", "\x81"},
		"gb2312":  {"\x81\x40", "\xa1"},
		"big5":    {"\xa3\xe1", "\xf9\xfe", "\xa4"},
		"cp950":   {"\x81\x40", "\xa4\x80", "\xa4"},
		"gb18030": {"\x81", "\x810", "\x810\x81", "\x810\x800", "\x810\x81:", "\x800\x810", "\xff0\x810", "\x841\xa50", "\xe32\x9a6"},
	} {
		for _, bytes := range samples {
			_, err := decodeSource([]byte("# coding: " + name + "\npass\n# " + bytes))
			if err == nil || err.Line != 0 || !strings.Contains(err.Message, name) {
				t.Errorf("invalid %s bytes %x: %v", name, bytes, err)
			}
		}
	}
}
