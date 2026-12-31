package pysource

import (
	"sort"
	"strconv"
	"strings"
	"unicode/utf8"
)

// validUnicodeName recognizes the name inside a Python string's \N{...}.
// Only ASCII case folds. Neither loose whitespace nor named sequences apply.
func validUnicodeName(name string) bool {
	if len(name) > longestUnicodeName {
		return false
	}
	for i := range len(name) {
		if name[i] >= utf8.RuneSelf {
			return false
		}
	}
	name = strings.ToUpper(name)
	prefix, digits, _ := strings.Cut(name, "-")
	if ranges := numberedUnicodeRanges(prefix); ranges != nil {
		return validUnicodeNumber(digits, ranges)
	}
	// Compare each byte position by the first name in its newline-terminated
	// block. The upper bound lands just past the only possible match.
	next := sort.Search(len(unicodeNameBlocks), func(i int) bool {
		start := strings.LastIndexByte(unicodeNameBlocks[:i], '\n') + 1
		block := unicodeNameBlocks[start+1:] // skip the zero prefix length
		return block[:strings.IndexAny(block, "|\n")] > name
	})
	if next == 0 {
		return false
	}
	before := unicodeNameBlocks[:next-1]
	return nameInBlock(name, before[strings.LastIndexByte(before, '\n')+1:])
}

func validUnicodeNumber(digits string, ranges [][2]uint64) bool {
	if (len(digits) != 4 && len(digits) != 5) || digits[0] == '0' {
		return false
	}
	n, err := strconv.ParseUint(digits, 16, 32)
	if err != nil {
		return false
	}
	for _, r := range ranges {
		if r[0] <= n && n <= r[1] {
			return true
		}
	}
	return false
}

func nameInBlock(name, block string) bool {
	var word [longestUnicodeName]byte
	for entry := range strings.SplitSeq(block, "|") {
		prefix := int(entry[0] - '!')
		end := prefix + copy(word[prefix:], entry[1:])
		if string(word[:end]) == name {
			return true
		}
	}
	return false
}
