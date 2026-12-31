package pysource

import (
	"fmt"
	"strings"
	"unicode/utf8"
)

func asciiDigit(r rune) bool { return r >= '0' && r <= '9' }

// An underscore separates digits. After a base prefix a single underscore is
// also legal. Stop before unmatched underscores so the caller rejects them.
func digits(s []rune, start int, allowed string) int {
	i := start
	for i < len(s) && strings.ContainsRune(allowed, s[i]) {
		i++
		if i+1 < len(s) && s[i] == '_' && strings.ContainsRune(allowed, s[i+1]) {
			i++
		}
	}
	return i
}

func numericSuffix(s []rune, n int, kind string) (int, string) {
	if n == len(s) || !namePart(s[n]) {
		return n, ""
	}
	// A non-ASCII identifier starts a separate token, not a numeric suffix.
	if s[n] >= utf8.RuneSelf {
		return n, "invalid syntax"
	}
	return n, "invalid " + kind + " literal"
}

func basedInteger(s []rune, kind, allowed string) (int, string) {
	start := 2
	if start < len(s) && s[start] == '_' {
		start++
	}
	n := digits(s, start, allowed)
	offending := n
	if n > start && n < len(s) && s[n] == '_' {
		offending++
	}
	if offending < len(s) && asciiDigit(s[offending]) {
		return n, fmt.Sprintf("invalid digit '%c' in %s literal", s[offending], kind)
	}
	if n == start {
		return n, "invalid " + kind + " literal"
	}
	return numericSuffix(s, n, kind)
}

func numericLiteral(s []rune) (int, string) {
	const decimal = "0123456789"
	if s[0] == '0' && len(s) > 1 {
		switch s[1] {
		case 'X', 'x':
			return basedInteger(s, "hexadecimal", "0123456789abcdefABCDEF")
		case 'O', 'o':
			return basedInteger(s, "octal", "01234567")
		case 'B', 'b':
			return basedInteger(s, "binary", "01")
		}
	}
	integer := digits(s, 0, decimal)
	n := integer
	if n < len(s) && s[n] == '.' {
		n = digits(s, n+1, decimal)
		if n+1 < len(s) && s[n] == '.' && asciiDigit(s[n+1]) {
			return 0, "invalid syntax"
		}
	}
	if n < len(s) && (s[n] == 'e' || s[n] == 'E') {
		n++
		if n < len(s) && (s[n] == '-' || s[n] == '+') {
			n++
		}
		if n == len(s) || !asciiDigit(s[n]) {
			return 0, "invalid decimal literal"
		}
		n = digits(s, n, decimal)
	}
	if n < len(s) && (s[n] == 'j' || s[n] == 'J') {
		return numericSuffix(s, n+1, "imaginary")
	}
	// Only decimal integers consisting entirely of zeros may start with 0.
	if n == integer && n > 1 && s[0] == '0' && (n == len(s) || s[n] != '_') && strings.Trim(string(s[:n]), "0_") != "" {
		return 0, "leading zeros in decimal integer literals are not permitted; use an 0o prefix for octal integers"
	}
	return numericSuffix(s, n, "decimal")
}
