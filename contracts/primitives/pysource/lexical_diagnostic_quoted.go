package pysource

import (
	"fmt"
	"strings"
)

func (mode literalMode) label() string {
	switch {
	case mode.template:
		return "t-string"
	case mode.formatted:
		return "f-string"
	default:
		return "string"
	}
}

func (mode literalMode) unterminated(start, detected int) *SyntaxError {
	label := mode.label()
	if mode.triple {
		label = "triple-quoted " + label
	}
	return invalid(start, fmt.Sprintf("unterminated %s literal (detected at line %d)", label, detected))
}

func (mode literalMode) fieldError(line int, reason string) *SyntaxError {
	return invalid(line, mode.label()+": "+reason)
}

func (mode literalMode) missingExpression(line int, delimiter rune) *SyntaxError {
	return mode.fieldError(line, fmt.Sprintf("valid expression required before '%c'", delimiter))
}

func fieldSpace(s []rune) int {
	i := 0
	for i < len(s) && strings.ContainsRune(" \t\f\n", s[i]) {
		i++
	}
	return i
}

// A conversion is one identifier immediately following !. Whitespace can
// follow the conversion but cannot separate the ! from its identifier.
func (mode literalMode) conversion(tail []rune, line int) (int, *SyntaxError) {
	first := fieldSpace(tail)
	if first == len(tail) {
		return 0, invalid(line, "'{' was never closed")
	}
	if mode.closes(tail[first:]) {
		return 0, mode.fieldError(line, "expecting '}'")
	}
	if tail[first] == '}' || tail[first] == ':' {
		return 0, mode.fieldError(line, "missing conversion character")
	}
	if !nameStart(tail[first]) {
		return 0, mode.fieldError(line, "invalid conversion character")
	}
	if first != 0 {
		return 0, mode.fieldError(line, "conversion type must come right after the exclamation mark")
	}
	end := 1
	for end < len(tail) && namePart(tail[end]) {
		end++
	}
	if end != 1 || !strings.ContainsRune("sra", tail[0]) {
		return 0, mode.fieldError(line, fmt.Sprintf("invalid conversion character '%s': expected 's', 'r', or 'a'", string(tail[:end])))
	}
	end += fieldSpace(tail[end:])
	if end == len(tail) {
		return 0, invalid(line, "'{' was never closed")
	}
	if mode.closes(tail[end:]) {
		return 0, mode.fieldError(line, "expecting '}'")
	}
	if tail[end] != '}' && tail[end] != ':' {
		return 0, mode.fieldError(line, "expecting ':' or '}'")
	}
	return end, nil
}
