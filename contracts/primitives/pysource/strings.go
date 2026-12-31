package pysource

import (
	"slices"
	"strconv"
	"unicode/utf8"
)

// escapeWidth counts runes consumed after a backslash, or returns -1 on
// malformed input. Even a raw f-string needs braces processed separately.
func (mode literalMode) escapeWidth(tail []rune) int {
	if len(tail) == 0 || mode.formatted && (tail[0] == '{' || tail[0] == '}') {
		return 0
	}
	if mode.raw {
		return 1
	}
	// Byte strings accept hex escapes but leave Unicode escapes as text.
	var digits int
	switch {
	case tail[0] == 'x':
		digits = 2
	case !mode.binary && tail[0] == 'u':
		digits = 4
	case !mode.binary && tail[0] == 'U':
		digits = 8
	case !mode.binary && tail[0] == 'N':
		// The braces belong to the named character, even inside an f-string.
		// Never take a closing brace from a later literal.
		close := slices.IndexFunc(tail, func(r rune) bool {
			return r == '}' || r == '\n' || r == '\'' || r == '"'
		})
		if close < 3 || tail[1] != '{' || tail[close] != '}' || !validUnicodeName(string(tail[2:close])) {
			return -1
		}
		return close + 1
	default:
		return 1
	}
	if len(tail) <= digits {
		return -1
	}
	value, err := strconv.ParseUint(string(tail[1:1+digits]), 16, 32)
	if err != nil || value > utf8.MaxRune {
		return -1
	}
	return 1 + digits
}
