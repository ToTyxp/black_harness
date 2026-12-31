package pysource

import "testing"

// Frozen with CPython 3.14.11 compile on ordinary string literals. In
// particular, unicodedata.lookup accepts sequences that \N does not.
func TestUnicodeNames(t *testing.T) {
	for _, name := range []string{
		"ABACUS", "ZWSP", "ADLAM CAPITAL LETTER MIIM", "ADLAM CAPITAL LETTER NHA",
		"snowman", "SnOwMaN", "LATIN CAPITAL LETTER GHA", "PADDING CHARACTER",
		"BYTE ORDER MARK", "NUL", "Line Feed", "vs16", "TODHRI LETTER A",
		"HANGUL SYLLABLE A", "hangul syllable ga", "HANGUL SYLLABLE HIH",
		"cjk compatibility ideograph-fa0a", "KHITAN SMALL SCRIPT CHARACTER-18B00",
		"EGYPTIAN HIEROGLYPH-13460", "NUSHU CHARACTER-1B170",
		"TANGUT IDEOGRAPH-17000", "TANGUT IDEOGRAPH-187F7", "TANGUT IDEOGRAPH-18D00", "tangut ideograph-18d08",
		"BOX DRAWINGS LIGHT DIAGONAL UPPER CENTRE TO MIDDLE LEFT AND MIDDLE RIGHT TO LOWER CENTRE",
	} {
		if !validUnicodeName(name) {
			t.Errorf("rejected %q", name)
		}
	}
	for _, name := range []string{
		"", "NOT A CHARACTER NAME", "SNOWMAN ", " SNOWMAN",
		"LATIN  SMALL LETTER A", "LATIN\tSMALL LETTER A", "ſnowman", "\xff", "NUL\x00",
		"KEYCAP DIGIT ONE", "keycap number sign", "HANGUL SYLLABLE GAX", "HANGUL SYLLABLE G",
		"EGYPTIAN HIEROGLYPH-143FB", "NUSHU CHARACTER-1B2FC", "KHITAN SMALL SCRIPT CHARACTER-18CD6",
		"TANGUT IDEOGRAPH-017000", "TANGUT IDEOGRAPH-187F8", "TANGUT IDEOGRAPH-18D09",
		"BOX DRAWINGS LIGHT DIAGONAL UPPER CENTRE TO MIDDLE LEFT AND MIDDLE RIGHT TO LOWER CENTREX",
	} {
		if validUnicodeName(name) {
			t.Errorf("accepted %q", name)
		}
	}
}

func TestUnicodeIdeographNames(t *testing.T) {
	for _, digits := range []string{
		"3400", "4DBF", "4E00", "9fff", "20000", "2A6DF", "2a700", "2B739", "2B740", "2B81D",
		"2B820", "2CEA1", "2CEB0", "2EBE0", "2EBF0", "2EE5D", "30000", "3134A", "31350", "323AF",
	} {
		if !validUnicodeName("cjk unified ideograph-" + digits) {
			t.Errorf("rejected %q", digits)
		}
	}
	for _, digits := range []string{
		"", "4E0", "04E00", "020000", "+4E00", "4_E00", "4EG0", "4E00 ", "33FF", "4DC0",
		"4DFF", "A000", "2A6E0", "2B73A", "2B81E", "2CEA2", "2EBE1", "2EE5E", "3134B", "323B0",
	} {
		if validUnicodeName("CJK UNIFIED IDEOGRAPH-" + digits) {
			t.Errorf("accepted %q", digits)
		}
	}
}
