package pysource

import "maps"

// The last case may be irrefutable. Its body, including nested matches,
// ends at the next statement with equal or smaller indentation.
func hasFollowingCase(lines []statement, indent int) bool {
	for _, next := range lines {
		if next.indent <= indent {
			return next.indent == indent && next.tokens[0].text == "case"
		}
	}
	return false
}

func (s scope) bindPattern(tokens []token, followed bool) *SyntaxError {
	if guard := atDepth(tokens, 0, "if"); guard >= 0 {
		if guard == 0 {
			return invalid(tokens[0].line, "invalid syntax")
		}
		tokens = tokens[:guard]
		followed = false
	}
	names := captures{}
	if err := names.pattern(tokens, 0, followed); err != nil {
		return err
	}
	maps.Copy(s.bound, names)
	return nil
}

type captures map[string]bool

func (c captures) put(t token) *SyntaxError {
	if c[t.name] {
		return invalid(t.line, "multiple assignments to name '"+t.name+"' in pattern")
	}
	c[t.name] = true
	return nil
}

func (c captures) pattern(tokens []token, depth int, followed bool) *SyntaxError {
	first := tokens[0]
	if atDepth(tokens, depth, ",") >= 0 {
		return c.sequence(tokens, depth, first.line)
	}
	if i := atDepth(tokens, depth, "as"); i >= 0 {
		if i == 0 || i+1 == len(tokens) {
			return invalid(tokens[i].line, "invalid syntax")
		}
		alias := tokens[i+1]
		if alias.text == "_" {
			return invalid(alias.line, "cannot use '_' as a target")
		}
		if i+2 != len(tokens) || !identifier(alias.text) {
			return invalidPatternAlias(tokens[i+1:])
		}
		if err := c.pattern(tokens[:i], depth, followed); err != nil {
			return err
		}
		alias.line = first.line
		return c.put(alias)
	}
	if atDepth(tokens, depth, "|") >= 0 {
		return c.alternatives(tokens, depth, followed)
	}
	if first.text == "(" && len(tokens) > 2 && atDepth(tokens, depth+1, ",") < 0 {
		return c.pattern(tokens[1:len(tokens)-1], depth+1, followed)
	}
	if first.text == "[" || first.text == "{" || first.text == "(" {
		return c.sequence(tokens[1:len(tokens)-1], depth+1, first.line)
	}
	if i := atDepth(tokens, depth, "("); i > 0 && i+1 < len(tokens) {
		return c.sequence(tokens[i+1:len(tokens)-1], depth+1, first.line)
	}
	if len(tokens) == 1 && !literalPattern(first.text) {
		if !identifier(first.text) {
			return invalid(first.line, "invalid syntax")
		}
		if followed {
			reason := "wildcard"
			if first.text != "_" {
				reason = "name capture '" + first.name + "'"
			}
			return invalid(first.line, reason+" makes remaining patterns unreachable")
		}
		if first.text != "_" {
			return c.put(first)
		}
	}
	return nil
}

// A single-token pattern can be a literal, wildcard or capture. Operators
// have meaning only as part of a larger pattern.
func literalPattern(text string) bool {
	return number(text) || text == "'" || text == "True" || text == "False" || text == "None"
}

func invalidPatternAlias(alias []token) *SyntaxError {
	first := alias[0]
	if identifier(first.text) {
		if alias[1].text != "." && alias[1].text != "(" {
			return invalid(alias[1].line, "invalid syntax")
		}
	} else if !number(first.text) {
		switch first.text {
		case "True", "False", "None", "...", "'", "(", "[", "{", "-", "+":
		default:
			return invalid(first.line, "invalid syntax")
		}
	}
	return invalid(first.line, "cannot use "+targetKind(alias, true)+" as pattern target")
}

func (c captures) sequence(tokens []token, depth, start int) *SyntaxError {
	hasStar := false
	for len(tokens) > 0 {
		n := atDepth(tokens, depth, ",")
		if n < 0 {
			n = len(tokens)
		}
		if n == 0 {
			return invalid(tokens[0].line, "invalid syntax")
		}
		part := tokens[:n]
		tokens = tokens[min(n+1, len(tokens)):]
		// Mapping keys and class keyword labels are outside the capture.
		line := part[0].line
		value := max(atDepth(part, depth, ":"), atDepth(part, depth, "="))
		part = part[value+1:]
		if len(part) > 0 && (part[0].text == "*" || part[0].text == "**") {
			if hasStar {
				return invalid(start, "multiple starred names in sequence pattern")
			}
			hasStar = true
			part = part[1:]
		}
		if len(part) == 0 {
			return invalid(line, "invalid syntax")
		}
		if err := c.pattern(part, depth, false); err != nil {
			return err
		}
	}
	return nil
}

func (c captures) alternatives(tokens []token, depth int, followed bool) *SyntaxError {
	var expected captures
	line := tokens[0].line
	for {
		n := atDepth(tokens, depth, "|")
		if n < 0 {
			n = len(tokens)
		} else if n == 0 || n+1 == len(tokens) {
			return invalid(tokens[n].line, "invalid syntax")
		}
		names := maps.Clone(c)
		if err := names.pattern(tokens[:n], depth, followed || n < len(tokens)); err != nil {
			return err
		}
		if expected != nil && !maps.Equal(expected, names) {
			return invalid(line, "alternative patterns bind different names")
		}
		if n == len(tokens) {
			maps.Copy(c, names)
			return nil
		}
		expected = names
		tokens = tokens[n+1:]
	}
}
