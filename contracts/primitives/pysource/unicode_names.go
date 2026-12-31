package pysource

import (
	"sort"
	"strconv"
	"strings"
	"unicode/utf8"
)

// Each record starts with a prefix length and four base-36 code point digits.
const unicodeNameHeader = 5

// lookupUnicodeName handles single-character Python \N{...} escapes.
// Only ASCII case folds. NUL is a valid alias, so zero alone is not a miss.
func lookupUnicodeName(name string) (rune, bool) {
	if len(name) > longestUnicodeName {
		return 0, false
	}
	for i := range len(name) {
		if name[i] >= utf8.RuneSelf {
			return 0, false
		}
	}
	name = strings.ToUpper(name)
	prefix, digits, _ := strings.Cut(name, "-")
	if ranges := numberedUnicodeRanges(prefix); ranges != nil {
		return numberedUnicodeValue(digits, ranges)
	}
	// Compare each byte position by the first name in its newline-terminated
	// block. The upper bound lands just past the only possible match.
	next := sort.Search(len(unicodeNameBlocks), func(i int) bool {
		start := strings.LastIndexByte(unicodeNameBlocks[:i], '\n') + 1
		block := unicodeNameBlocks[start+unicodeNameHeader:]
		return block[:strings.IndexAny(block, "|\n")] > name
	})
	if next == 0 {
		return 0, false
	}
	before := unicodeNameBlocks[:next-1]
	return nameInBlock(name, before[strings.LastIndexByte(before, '\n')+1:])
}

func numberedUnicodeValue(digits string, ranges [][2]uint64) (rune, bool) {
	if (len(digits) != 4 && len(digits) != 5) || digits[0] == '0' {
		return 0, false
	}
	n, err := strconv.ParseUint(digits, 16, 32)
	if err != nil {
		return 0, false
	}
	for _, r := range ranges {
		if r[0] <= n && n <= r[1] {
			return rune(n), true
		}
	}
	return 0, false
}

func nameInBlock(name, block string) (rune, bool) {
	var word [longestUnicodeName]byte
	for entry := range strings.SplitSeq(block, "|") {
		prefix := int(entry[0] - '!')
		end := prefix + copy(word[prefix:], entry[unicodeNameHeader:])
		if string(word[:end]) == name {
			n, err := strconv.ParseUint(entry[1:unicodeNameHeader], 36, 32)
			return rune(n), err == nil
		}
	}
	return 0, false
}
