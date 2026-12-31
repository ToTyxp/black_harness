package pysource

import "strings"

// replacement receives the text after a single opening brace. Ignore literal
// formatting instructions, but visit replacement expressions nested in them.
func replacement(chars []rune, line int, mode literalMode) (int, int, *SyntaxError) {
	depth := 0
	end := -1
	cc := 0
	for i := 0; i < len(chars); i++ {
		c := chars[i]
		if end >= 0 && c == '\\' {
			n := mode.escapeWidth(chars[i+1:])
			if n < 0 {
				return 0, 0, invalid(line, "invalid string escape")
			}
			i += n
			continue
		}
		if end >= 0 && c == '{' {
			n, child, err := replacement(chars[i+1:], line, mode)
			if err != nil {
				return 0, 0, err
			}
			cc += child
			i += n
			continue
		}
		if end >= 0 && c != '}' {
			continue
		}
		switch c {
		case '\'', '"':
			// Only skip the quoted span here. The expression scan below sees
			// the original prefix and applies its escape rules exactly once.
			n, _, _, err := quoted(chars[i:], line, literalMode{raw: true})
			if err != nil {
				return 0, 0, err
			}
			i += n - 1
		case '(', '[', '{':
			depth++
		case ')', ']':
			depth--
		case ':', '!':
			if depth == 0 && !(c == '!' && i+1 < len(chars) && chars[i+1] == '=') {
				if c == '!' && (i+2 >= len(chars) || !strings.ContainsRune("sra", chars[i+1]) || !strings.ContainsRune(":}", chars[i+2])) {
					return 0, 0, invalid(line, "invalid conversion character")
				}
				end = i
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
			text := strings.TrimSuffix(strings.TrimRight(string(chars[:end]), " \r\n\t\f"), "=")
			parts, err := scan("(" + text + ")")
			if err != nil {
				return 0, 0, invalid(line+err.Line-1, err.Message)
			}
			if strings.TrimSpace(text) == "" || len(parts) != 1 || expression(parts[0].tokens) != nil {
				return 0, 0, invalid(line, "invalid replacement expression")
			}
			return i + 1, cc + expressionCC(parts[0].tokens), nil
		}
	}
	return 0, 0, invalid(line, "unclosed replacement field")
}
