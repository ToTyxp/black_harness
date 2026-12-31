package pysource

import (
	"fmt"
	"strconv"
	"strings"
	"unicode/utf8"
)

// CPython expands non-ASCII source to \UXXXXXXXX before unicodeescape
// decoding. A single backslash preceding that expansion becomes \u005c.
func unicodeEscapeSize(chars []rune) int {
	size := 0
	escaped := false
	for _, r := range chars {
		if r < utf8.RuneSelf {
			size++
		} else {
			size += len(`\U00000000`)
			if escaped {
				size += len(`\u005c`) - 1
			}
		}
		escaped = !escaped && r == '\\'
	}
	return size
}

func (mode literalMode) escapeError(before, consumed []rune, line int, reason string, spec bool) *SyntaxError {
	if mode.binary {
		return invalid(line, fmt.Sprintf(`(value error) invalid \x escape at position %d`, len(before)))
	}
	start := unicodeEscapeSize(before)
	end := start + unicodeEscapeSize(consumed)
	message := fmt.Sprintf("'unicodeescape' codec can't decode bytes in position %d-%d: %s", start, end, reason)
	// A format specification propagates the decoder's own unlocated error.
	if spec {
		return unlocated(message)
	}
	return invalid(line, "(unicode error) "+message)
}

// Return the number of runes consumed after the backslash, including only
// the hex digits that actually belong to a malformed escape.
func (mode literalMode) escapeWidth(tail []rune) (int, string) {
	if len(tail) == 0 || mode.formatted && (tail[0] == '{' || tail[0] == '}') {
		return 0, ""
	}
	if mode.raw {
		return 1, ""
	}
	_, n, reason := mode.escapeValue(tail)
	return n, reason
}

// Shared by literal validation and the byte source codecs. A literal needs
// only the width and diagnostic, while a codec also emits the decoded rune.
func (mode literalMode) escapeValue(tail []rune) (rune, int, string) {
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
		return mode.namedEscape(tail)
	default:
		return tail[0], 1, ""
	}
	n := 1
	for n <= digits && n < len(tail) && strings.ContainsRune("0123456789abcdefABCDEF", tail[n]) {
		n++
	}
	if n <= digits {
		return 0, n, fmt.Sprintf(`truncated \%c%s escape`, tail[0], strings.Repeat("X", digits))
	}
	value, _ := strconv.ParseUint(string(tail[1:n]), 16, 32)
	if value > utf8.MaxRune {
		if mode.raw {
			return 0, n, `\Uxxxxxxxx out of range`
		}
		return 0, n, "illegal Unicode character"
	}
	return rune(value), n, ""
}

func (mode literalMode) namedEscape(tail []rune) (rune, int, string) {
	const malformed = `malformed \N character escape`
	if len(tail) < 2 || tail[1] != '{' {
		return 0, 1, malformed
	}
	// The braces belong to this named character, even in an f-string.
	escaped := false
	end := 2
	for end < len(tail) {
		r := tail[end]
		if r == '}' || !escaped && (mode.closes(tail[end:]) || r == '\n' && !mode.triple) {
			break
		}
		escaped = r == '\\' && !escaped
		end++
	}
	if end == len(tail) || end == 2 || tail[end] != '}' {
		return 0, end, malformed
	}
	value, ok := lookupUnicodeName(string(tail[2:end]))
	if !ok {
		return 0, end + 1, "unknown Unicode character name"
	}
	return value, end + 1, ""
}

func (mode literalMode) closes(tail []rune) bool {
	return tail[0] == mode.quote && (!mode.triple || len(tail) >= 3 && tail[1] == mode.quote && tail[2] == mode.quote)
}
