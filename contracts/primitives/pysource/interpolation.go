package pysource

import "strings"

// replacement receives the text after a single opening brace. Ignore literal
// formatting instructions, but visit replacement expressions nested in them.
func replacement(chars []rune, line int, mode literalMode, fields *[][]token) (int, int, *SyntaxError) {
	depth := 0
	end := -1
	cc := 0
	var formatFields [][]token
	var segment int
	fieldLine, counted := line, 0
	for i := 0; i < len(chars); i++ {
		c := chars[i]
		if end >= 0 && c == '\\' {
			n, reason := mode.escapeWidth(chars[i+1:])
			if reason != "" {
				return 0, 0, mode.escapeError(chars[segment:i], chars[i+1:i+1+n], line, reason, true)
			}
			i += n
			continue
		}
		if end >= 0 && c == '{' {
			fieldLine += strings.Count(string(chars[counted:i]), "\n")
			counted = i
			n, child, err := replacement(chars[i+1:], fieldLine, mode, &formatFields)
			if err != nil {
				return 0, 0, err
			}
			cc += child
			i += n
			segment = i + 1
			continue
		}
		if end >= 0 && c != '}' {
			if mode.closes(chars[i:]) {
				return 0, 0, mode.fieldError(line+strings.Count(string(chars[:i]), "\n"), "expecting '}', or format specs")
			}
			continue
		}
		switch c {
		case '\'', '"':
			// Only skip the quoted span here. The expression scan below sees
			// the original prefix and applies its escape rules exactly once.
			n, _, _, err := quoted(chars[i:], line, literalMode{raw: true}, nil)
			if err != nil {
				if mode.closes(chars[i:]) {
					return 0, 0, mode.fieldError(line+strings.Count(string(chars[:i]), "\n"), "expecting '}'")
				}
				return 0, 0, err
			}
			i += n - 1
		case '(', '[', '{':
			depth++
		case ')', ']':
			depth--
		case ':', '!':
			if depth == 0 && !(c == '!' && i+1 < len(chars) && chars[i+1] == '=') {
				end = i
				segment = i + 1
				here := line + strings.Count(string(chars[:i]), "\n")
				if fieldSpace(chars[:i]) == i {
					return 0, 0, mode.missingExpression(here, c)
				}
				if c == '!' {
					n, err := mode.conversion(chars[i+1:], here)
					if err != nil {
						return 0, 0, err
					}
					i += n
					segment = i + 2
				}
			}
		case '}':
			if depth > 0 {
				depth--
				continue
			}
			if end < 0 {
				end = i
			}
			// Keep leading newlines so nested literal diagnostics retain their
			// physical offset from the opening brace.
			raw := strings.TrimRight(string(chars[:end]), " \r\n\t\f")
			text := strings.TrimSuffix(raw, "=")
			here := line + strings.Count(string(chars[:end]), "\n")
			if strings.TrimSpace(text) == "" {
				before := chars[end]
				if raw != text {
					before = '='
				}
				return 0, 0, mode.missingExpression(here, before)
			}
			parts, err := scanAt("("+text+")", line)
			if err != nil {
				return 0, 0, err
			}
			if len(parts) != 1 || expression(parts[0].tokens) != nil {
				return 0, 0, mode.fieldError(here, "expecting '=', or '!', or ':', or '}'")
			}
			tokens := parts[0].tokens
			cc += expressionCC(tokens)
			// Discard the artificial parentheses before handing the expression
			// to the enclosing declaration scope. Format fields execute next.
			inner := tokens[1 : len(tokens)-1 : len(tokens)-1]
			for j := range inner {
				inner[j].depth--
			}
			*fields = append(*fields, inner)
			*fields = append(*fields, formatFields...)
			return i + 1, cc, nil
		}
	}
	if end < 0 {
		return 0, 0, invalid(line, "'{' was never closed")
	}
	if mode.triple {
		return 0, 0, mode.unterminated(line, line+strings.Count(string(chars), "\n"))
	}
	return 0, 0, mode.fieldError(line, "newlines are not allowed in format specifiers for single quoted "+mode.label()+"s")
}
