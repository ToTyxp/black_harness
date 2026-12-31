package pysource

import (
	"fmt"
	"strings"
	"unicode"
	"unicode/utf8"
)

// Default UTF-8 uses the first malformed byte and its physical source line.
// A correctly encoded replacement character consumes three bytes, not one.
func sourceUTF8Error(source string, line int) *SyntaxError {
	for i, r := range source {
		if r != utf8.RuneError {
			continue
		}
		if _, width := utf8.DecodeRuneInString(source[i:]); width == 1 {
			line += strings.Count(source[:i], "\n")
			return invalid(line, fmt.Sprintf("Non-UTF-8 code starting with '\\x%02x' on line %d, but no encoding declared; see https://peps.python.org/pep-0263/ for details", source[i], line))
		}
	}
	return nil
}

func characterError(r rune, line int) *SyntaxError {
	if !unicode.IsPrint(r) {
		return invalid(line, fmt.Sprintf("invalid non-printable character %U", r))
	}
	if r < utf8.RuneSelf {
		return invalid(line, "invalid syntax")
	}
	return invalid(line, fmt.Sprintf("invalid character '%c' (%U)", r, r))
}

func delimiterError(stack []token, closing rune, line int) *SyntaxError {
	if len(stack) == 0 {
		return invalid(line, fmt.Sprintf("unmatched '%c'", closing))
	}
	opening := stack[len(stack)-1]
	message := fmt.Sprintf("closing parenthesis '%c' does not match opening parenthesis '%s'", closing, opening.text)
	if opening.line != line {
		message += fmt.Sprintf(" on line %d", opening.line)
	}
	return invalid(line, message)
}
