package pysource

import "strings"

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

func numericLiteral(s []rune) (int, bool) {
	const decimal = "0123456789"
	if s[0] == '0' && len(s) > 1 {
		allowed := ""
		switch s[1] {
		case 'X', 'x':
			allowed = "0123456789abcdefABCDEF"
		case 'O', 'o':
			allowed = "01234567"
		case 'B', 'b':
			allowed = "01"
		}
		if allowed != "" {
			start := 2
			if start < len(s) && s[start] == '_' {
				start++
			}
			n := digits(s, start, allowed)
			return n, n > start && (n == len(s) || !namePart(s[n]))
		}
	}
	integer := digits(s, 0, decimal)
	n := integer
	if n < len(s) && s[n] == '.' {
		n = digits(s, n+1, decimal)
		if n+1 < len(s) && s[n] == '.' && asciiDigit(s[n+1]) {
			return 0, false
		}
	}
	if n < len(s) && (s[n] == 'e' || s[n] == 'E') {
		n++
		if n < len(s) && (s[n] == '-' || s[n] == '+') {
			n++
		}
		if n == len(s) || !asciiDigit(s[n]) {
			return 0, false
		}
		n = digits(s, n, decimal)
	}
	if n < len(s) && (s[n] == 'j' || s[n] == 'J') {
		n++
	}
	// Only decimal integers consisting entirely of zeros may start with 0.
	if n == integer && n > 1 && s[0] == '0' && strings.Trim(string(s[:n]), "0_") != "" {
		return 0, false
	}
	return n, n == len(s) || !namePart(s[n])
}
