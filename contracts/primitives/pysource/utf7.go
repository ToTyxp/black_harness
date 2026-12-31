package pysource

import (
	"fmt"
	"strings"
	"unicode/utf16"
	"unicode/utf8"
)

const utf7Alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"

// decodeUTF7 receives compilerBytes, so a terminal LF always closes a shift.
// Preserve decoded NUL until the caller has checked the complete input.
func decodeUTF7(raw []byte) (string, *SyntaxError) {
	chars := make([]rune, 0, len(raw))
	start, base := -1, 0
	var bits uint32
	var count uint
	for i, b := range raw {
		if start >= 0 {
			if digit := strings.IndexByte(utf7Alphabet, b); digit >= 0 {
				bits = bits<<6 | uint32(digit)
				count += 6
				if count >= 16 {
					count -= 16
					chars = appendUTF7Unit(chars, base, rune(bits>>count))
					bits &= (1 << count) - 1
				}
				continue
			}
			// The terminator is part of a malformed sequence's diagnostic span.
			switch {
			case i == start+1 && b != '-':
				return "", codecDecodeError("utf7", raw, start, i-start+1, "ill-formed sequence")
			case i == start+1:
				chars = append(chars, '+')
			case count >= 6:
				return "", codecDecodeError("utf7", raw, start, i-start+1, "partial character in shift sequence")
			case bits != 0:
				return "", codecDecodeError("utf7", raw, start, i-start+1, "non-zero padding bits in shift sequence")
			}
			start = -1
			if b == '-' {
				continue
			}
		}
		switch {
		case b == '+':
			start, base, bits, count = i, len(chars), 0, 0
		case b >= utf8.RuneSelf:
			return "", codecDecodeError("utf7", raw, i, 1, "unexpected special character")
		default:
			chars = append(chars, rune(b))
		}
	}
	return decodedSourceRunes(chars)
}

// Surrogate pairs combine only within one run of shifted UTF-16 units.
func appendUTF7Unit(chars []rune, base int, unit rune) []rune {
	if len(chars) > base {
		last := len(chars) - 1
		if pair := utf16.DecodeRune(chars[last], unit); pair != utf8.RuneError {
			chars[last] = pair
			return chars
		}
	}
	return append(chars, unit)
}

// Python converts the decoded source to UTF-8 before tokenization. Report the
// first run of unpaired surrogates.
func decodedSourceRunes(chars []rune) (string, *SyntaxError) {
	for start, r := range chars {
		if !utf16.IsSurrogate(r) {
			continue
		}
		end := start + 1
		for end < len(chars) && utf16.IsSurrogate(chars[end]) {
			end++
		}
		if end == start+1 {
			return "", invalid(0, fmt.Sprintf("'utf-8' codec can't encode character '\\u%04x' in position %d: surrogates not allowed", r, start))
		}
		return "", invalid(0, fmt.Sprintf("'utf-8' codec can't encode characters in position %d-%d: surrogates not allowed", start, end-1))
	}
	return string(chars), nil
}
