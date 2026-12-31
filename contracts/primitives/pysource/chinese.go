package pysource

import (
	"sort"
	"strings"
	"unicode/utf8"
)

// A span maps consecutive input codes to consecutive offsets. A gap is
// unassigned in this codec, even when the corresponding wider codec accepts it.
type chineseRanges []struct{ first, last, base int }

func (ranges chineseRanges) lookup(code int) int {
	i := sort.Search(len(ranges), func(i int) bool { return ranges[i].last >= code })
	if i == len(ranges) || code < ranges[i].first {
		return -1
	}
	return ranges[i].base + (code - ranges[i].first)
}

type chinesePage struct{ pairs, quads chineseRanges }

// sourceCodec already handles underscores and case. CPython collapses the
// remaining separator runs before checking dotted aliases. A dot remains
// one separator of its own: EUC.CN is valid, EUC..CN and EUC-.CN are not.
func chineseAlias(name string) string {
	parts := strings.FieldsFunc(name, func(c rune) bool { return c == '-' })
	return strings.ReplaceAll(strings.Join(parts, "-"), ".", "-")
}

func chineseEncoding(name string) chinesePage {
	switch chineseAlias(name) {
	case "gbk", "936", "cp936", "ms936":
		return chinesePage{pairs: gbkPairs()}
	case "gb2312", "chinese", "csiso58gb231280", "euc-cn", "euccn", "eucgb2312-cn", "gb2312-1980", "gb2312-80", "iso-ir-58", "x-mac-simp-chinese":
		return chinesePage{pairs: gb2312Pairs()}
	case "gb18030", "gb18030-2000":
		return chinesePage{pairs: gb18030Pairs(), quads: gb18030Quads()}
	case "big5", "big5-tw", "csbig5", "x-mac-trad-chinese":
		return chinesePage{pairs: big5Pairs()}
	case "cp950", "950", "ms950":
		return chinesePage{pairs: cp950Pairs()}
	}
	return chinesePage{}
}

func gbLead(b byte) bool { return 0x81 <= b && b <= 0xfe }

// The four GB18030 positions have respective radices 126, 10, 126 and 10.
// Widen before multiplying. The table excludes reserved pointer intervals.
func gbPointer(data []byte) int {
	hi := int(data[0]-0x81)*10 + int(data[1]-'0')
	lo := int(data[2]-0x81)*10 + int(data[3]-'0')
	return hi*1260 + lo
}

func (page chinesePage) multibyte(data []byte) (rune, int) {
	if len(data) < 2 {
		return -1, 0
	}
	if page.quads != nil && asciiDigit(rune(data[1])) {
		if len(data) < 4 || !gbLead(data[0]) || !gbLead(data[2]) || !asciiDigit(rune(data[3])) {
			return -1, 0
		}
		return rune(page.quads.lookup(gbPointer(data))), 4
	}
	index := page.pairs.lookup(int(data[0])<<8 | int(data[1]))
	if index < 0 {
		return -1, 0
	}
	r, _ := utf8.DecodeRuneInString(chinesePairText[index*3:])
	return r, 2
}

// Decode before tokenization. For example, the trail byte 0x5c can be
// part of a character, not a backslash escape in the source text.
func (page chinesePage) decode(raw []byte, name string) (string, *SyntaxError) {
	var out strings.Builder
	for len(raw) > 0 {
		if raw[0] < utf8.RuneSelf {
			out.WriteByte(raw[0])
			raw = raw[1:]
			continue
		}
		r, n := page.multibyte(raw)
		if r < 0 {
			return "", invalid(0, "invalid or incomplete "+name+" source")
		}
		out.WriteRune(r)
		raw = raw[n:]
	}
	return out.String(), nil
}
