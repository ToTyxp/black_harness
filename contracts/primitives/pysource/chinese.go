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

func chineseEncoding(name string) chinesePage {
	switch name {
	case "gbk":
		return chinesePage{pairs: gbkPairs()}
	case "gb2312":
		return chinesePage{pairs: gb2312Pairs()}
	case "gb18030":
		return chinesePage{pairs: gb18030Pairs(), quads: gb18030Quads()}
	case "big5":
		return chinesePage{pairs: big5Pairs()}
	case "cp950":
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

func (page chinesePage) quadPrefix(data []byte) bool {
	return page.quads != nil && len(data) >= 2 && asciiDigit(rune(data[1]))
}

func (page chinesePage) multibyte(data []byte) (rune, int) {
	if len(data) < 2 {
		return -1, 0
	}
	if page.quadPrefix(data) {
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
	source := raw
	var out strings.Builder
	for len(raw) > 0 {
		if raw[0] < utf8.RuneSelf {
			out.WriteByte(raw[0])
			raw = raw[1:]
			continue
		}
		r, n := page.multibyte(raw)
		if r < 0 {
			index := len(source) - len(raw)
			if page.quadPrefix(raw) {
				if size := len(compilerBytes(raw)); size < 4 {
					return "", codecDecodeError(name, source, index, size, "incomplete multibyte sequence")
				}
			}
			return "", codecDecodeError(name, source, index, 1, "illegal multibyte sequence")
		}
		out.WriteRune(r)
		raw = raw[n:]
	}
	return out.String(), nil
}
