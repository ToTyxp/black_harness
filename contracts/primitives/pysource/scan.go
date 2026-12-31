// Package pysource statically checks Python edits and estimates decision
// complexity from logical statements. It never imports or executes the input.
// It is a structural recognizer, not a complete Python grammar or compiler.
package pysource

import (
	"fmt"
	"path"
	"strings"
	"unicode/utf8"

	"bbx-go/contracts/primitives/pathrules/unicodecanon"
)

// SyntaxError has no location only when Filename is empty and Line is zero.
// A codec error can carry a filename and an explicit line zero.
type SyntaxError struct {
	Filename string
	Line     int
	Message  string
}

func (e *SyntaxError) Error() string {
	if e.Filename == "" && e.Line == 0 {
		return e.Message
	}
	return fmt.Sprintf("%s (%s, line %d)", e.Message, path.Base(e.Filename), e.Line)
}

func invalid(line int, msg string) *SyntaxError {
	return &SyntaxError{Line: line, Message: msg}
}

// Only the batch boundary translates this internal marker to the zero value.
const unlocatedLine = -1

func unlocated(message string) *SyntaxError {
	return invalid(unlocatedLine, message)
}

type token struct {
	interpolations   [][]token // Parsed fields in evaluation order; retained only for this analysis.
	text             string
	name             string // Normalized identity, distinct from the exact spelling of keywords.
	line, depth      int
	decisions        int
	bytesLiteral     bool
	formattedLiteral bool // f- or t-string, even when it has no replacement fields.
	templateLiteral  bool
	literalStart     int // Physical start before a triple-quoted token advances line.
}

type statement struct {
	// A suite must agree on both the tab-expanded column and the column
	// obtained by treating a tab as one character.
	indent, prefixChars int
	tokens              []token
}

func nameStart(r rune) bool {
	return unicodecanon.IsIdentifierStart(r)
}

func namePart(r rune) bool {
	return unicodecanon.IsIdentifierContinue(r)
}

// Byte literals may encode arbitrary bytes through escapes, but all literal
// source characters (also in raw and triple-quoted strings) must be ASCII.
func asciiByteLiteral(chars []rune) bool {
	for _, r := range chars {
		if r >= utf8.RuneSelf {
			return false
		}
	}
	return true
}

// A template mismatch points at the preceding literal. Mixing bytes with
// text instead reports the end of the entire adjacent group.
func checkLiteralGroups(tokens []token) *SyntaxError {
	for i := 0; i < len(tokens); {
		first := tokens[i]
		i++
		if first.text != "'" {
			continue
		}
		mixedBytes := false
		for i < len(tokens) && tokens[i].text == "'" {
			next := tokens[i]
			if !mixedBytes && first.templateLiteral != next.templateLiteral {
				return invalid(tokens[i-1].literalStart, "cannot mix t-string literals with string or bytes literals")
			}
			mixedBytes = mixedBytes || first.bytesLiteral != next.bytesLiteral
			i++
		}
		if mixedBytes {
			return invalid(tokens[i-1].line, "cannot mix bytes and nonbytes literals")
		}
	}
	return nil
}

type literalMode struct {
	raw, binary, formatted bool
	template, triple       bool
	quote                  rune
}

func quoted(chars []rune, line int, mode literalMode, fields *[][]token) (int, int, int, *SyntaxError) {
	q := chars[0]
	mode.quote = q
	mode.triple = len(chars) >= 3 && chars[1] == q && chars[2] == q
	start := line
	cc := 0
	i := 1
	if mode.triple {
		i = 3
	}
	var badEscape *SyntaxError
	segment, segmentLine := i, line
	for ; i < len(chars); i++ {
		switch chars[i] {
		case '{', '}':
			if !mode.formatted {
				continue
			}
			if badEscape != nil {
				return 0, line, 0, badEscape
			}
			if i+1 < len(chars) && chars[i+1] == chars[i] {
				i++
				segment, segmentLine = i+1, line
				continue
			}
			if chars[i] == '}' {
				return 0, line, 0, mode.fieldError(line, "single '}' is not allowed")
			}
			n, decisions, err := replacement(chars[i+1:], line, mode, fields)
			if err != nil {
				return 0, line, 0, err
			}
			cc += decisions
			line += strings.Count(string(chars[i+1:i+1+n]), "\n")
			i += n
			segment, segmentLine = i+1, line
		case '\\':
			n, reason := mode.escapeWidth(chars[i+1:])
			if reason != "" && badEscape == nil {
				badEscape = mode.escapeError(chars[segment:i], chars[i+1:i+1+n], segmentLine, reason, false)
			}
			i += n
			if n == 1 && chars[i] == '\n' {
				line++
			}
		case '\n':
			if !mode.triple {
				return 0, line, 0, mode.unterminated(start, line)
			}
			line++
		case q:
			if !mode.closes(chars[i:]) {
				continue
			}
			if mode.binary && !asciiByteLiteral(chars[:i]) {
				return 0, line, 0, invalid(start, "bytes can only contain ASCII literal characters")
			}
			if mode.triple {
				i += 2
			}
			return i + 1, line, cc, badEscape
		}
	}
	if chars[len(chars)-1] == '\n' {
		line--
	}
	return 0, line, 0, mode.unterminated(start, line)
}

// Logical newlines inside brackets, strings, or explicit continuations must
// not open a new suite. Token line numbers retain the original physical line.
func scan(source string) ([]statement, *SyntaxError) {
	return scanAt(source, 1)
}

// A replacement field begins on the physical line of its opening brace.
func scanAt(source string, line int) ([]statement, *SyntaxError) {
	if strings.IndexByte(source, 0) >= 0 {
		return nil, invalid(line, "expected UTF-8 source without NUL")
	}
	source = strings.TrimPrefix(source, "\uFEFF")
	source = sourceNewlines(source)
	if err := sourceUTF8Error(source, line); err != nil {
		return nil, err
	}
	chars := []rune(source)
	var lines []statement
	var current statement
	var stack []token
	for i := 0; i < len(chars); {
		start := i
		c := chars[i]
		i++
		switch c {
		case ' ', '\t', '\f':
			if len(current.tokens) == 0 {
				switch c {
				case '\t':
					current.indent += 8 - current.indent%8
					current.prefixChars++
				case '\f':
					current.indent = 0
					current.prefixChars = 0
				default:
					current.indent++
					current.prefixChars++
				}
			}
			continue
		case '#':
			for i < len(chars) && chars[i] != '\n' {
				i++
			}
			continue
		case '\n':
			if len(stack) == 0 {
				if len(current.tokens) > 0 {
					lines = append(lines, current)
				}
				current = statement{}
			}
			line++
			continue
		case '\\':
			if i == len(chars) || chars[i] == '\n' && i+1 == len(chars) {
				return nil, invalid(line, "unexpected EOF while parsing")
			}
			if chars[i] != '\n' {
				return nil, invalid(line, "unexpected character after line continuation character")
			}
			i++
			line++
			continue
		}
		t := token{line: line, depth: len(stack)}
		switch {
		case c == '\'' || c == '"':
			var mode literalMode
			if n := len(current.tokens); n > 0 && namePart(chars[start-1]) {
				// Only an adjacent literal prefix is part of the same atom.
				prefix := strings.ToLower(current.tokens[n-1].text)
				switch prefix {
				case "r", "u", "b", "rb", "br", "f", "fr", "rf", "t", "tr", "rt":
					current.tokens = current.tokens[:n-1]
					mode.raw = strings.Contains(prefix, "r")
					mode.binary = strings.Contains(prefix, "b")
					t.formattedLiteral = strings.ContainsAny(prefix, "ft")
					mode.formatted = t.formattedLiteral
					t.templateLiteral = strings.Contains(prefix, "t")
					mode.template = t.templateLiteral
				}
			}
			t.bytesLiteral = mode.binary
			n, end, cc, err := quoted(chars[start:], line, mode, &t.interpolations)
			if err != nil {
				return nil, err
			}
			t.literalStart = line
			line, i = end, start+n
			t.decisions = cc
			t.line = end
			t.text = "'"
		case asciiDigit(c) || c == '.' && i < len(chars) && asciiDigit(chars[i]):
			n, reason := numericLiteral(chars[start:])
			if reason != "" {
				return nil, invalid(line, reason)
			}
			i = start + n
			t.text = "0"
		case c == '.' && i+1 < len(chars) && chars[i] == '.' && chars[i+1] == '.':
			i += 2
			t.text = "..."
		case nameStart(c):
			for i < len(chars) && namePart(chars[i]) {
				i++
			}
			t.text = string(chars[start:i])
			t.name = unicodecanon.NFKC(t.text)
		case strings.ContainsRune("([{", c):
			if n := len(current.tokens); n > 0 && current.tokens[n-1].text == "def" {
				return nil, invalid(line, "invalid syntax")
			}
			t.text = string(c)
			stack = append(stack, t)
		case strings.ContainsRune(")]}", c):
			open := "([{"[strings.IndexRune(")]}", c)]
			if len(stack) == 0 || stack[len(stack)-1].text != string(open) {
				return nil, delimiterError(stack, c, line)
			}
			stack = stack[:len(stack)-1]
			t.depth = len(stack)
			t.text = string(c)
		case strings.ContainsRune("=+-*/%@&|^~<>!:.,;", c):
			if i < len(chars) && c == chars[i] && strings.ContainsRune("*/<>", c) {
				i++
				if i < len(chars) && chars[i] == '=' {
					i++
				}
			} else if i < len(chars) && (chars[i] == '=' && strings.ContainsRune("=+-*/%@&|^<>!:", c) || c == '-' && chars[i] == '>') {
				i++
			}
			t.text = string(chars[start:i])
		default:
			return nil, characterError(c, line)
		}
		current.tokens = append(current.tokens, t)
	}
	if len(stack) > 0 {
		open := stack[len(stack)-1]
		return nil, invalid(open.line, fmt.Sprintf("'%s' was never closed", open.text))
	}
	if len(current.tokens) > 0 {
		lines = append(lines, current)
	}
	for _, stmt := range lines {
		if err := checkLiteralGroups(stmt.tokens); err != nil {
			return nil, err
		}
	}
	return lines, nil
}
