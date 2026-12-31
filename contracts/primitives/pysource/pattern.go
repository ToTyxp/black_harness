package pysource

import "maps"

// Python validates bindings and unreachable alternatives during compilation.
// A guard can reject even a pattern that matches every value.
func (s scope) bindPattern(tokens []token) (bool, *SyntaxError) {
	line := tokens[0].line
	guard := atDepth(tokens, 0, "if")
	if guard >= 0 {
		tokens = tokens[:guard]
	}
	names := captures{}
	total, err := names.pattern(tokens, 0, line)
	if err != nil {
		return false, err
	}
	maps.Copy(s.bound, names)
	return total && guard < 0, nil
}

type captures map[string]bool

func (c captures) put(t token) *SyntaxError {
	if c[t.name] {
		return invalid(t.line, "multiple assignments to name '"+t.name+"' in pattern")
	}
	c[t.name] = true
	return nil
}

func (c captures) pattern(tokens []token, depth, line int) (bool, *SyntaxError) {
	if len(tokens) == 0 {
		return false, invalid(line, "empty pattern")
	}
	first := tokens[0]
	if atDepth(tokens, depth, ",") >= 0 {
		return false, c.sequence(tokens, depth)
	}
	if i := atDepth(tokens, depth, "as"); i >= 0 {
		if i == 0 || i+2 != len(tokens) || !identifier(tokens[i+1].text) || tokens[i+1].text == "_" {
			return false, invalid(first.line, "invalid pattern alias")
		}
		if err := c.put(tokens[i+1]); err != nil {
			return false, err
		}
		return c.pattern(tokens[:i], depth, first.line)
	}
	if atDepth(tokens, depth, "|") >= 0 {
		return c.alternatives(tokens, depth)
	}
	if first.text == "(" && len(tokens) > 2 && atDepth(tokens, depth+1, ",") < 0 {
		return c.pattern(tokens[1:len(tokens)-1], depth+1, first.line)
	}
	if first.text == "[" || first.text == "{" || first.text == "(" {
		return false, c.sequence(tokens[1:len(tokens)-1], depth+1)
	}
	if i := atDepth(tokens, depth, "("); i > 0 && i+1 < len(tokens) {
		return false, c.sequence(tokens[i+1:len(tokens)-1], depth+1)
	}
	if len(tokens) == 1 && identifier(first.text) {
		if first.text == "_" {
			return true, nil
		}
		return true, c.put(first)
	}
	return false, nil
}

func (c captures) sequence(tokens []token, depth int) *SyntaxError {
	hasStar := false
	for len(tokens) > 0 {
		n := atDepth(tokens, depth, ",")
		if n < 0 {
			n = len(tokens)
		}
		if n == 0 {
			return invalid(tokens[0].line, "missing sequence pattern")
		}
		part := tokens[:n]
		tokens = tokens[min(n+1, len(tokens)):]
		// Mapping keys and class keyword labels are outside the capture.
		line := part[0].line
		value := max(atDepth(part, depth, ":"), atDepth(part, depth, "="))
		part = part[value+1:]
		if len(part) > 0 && (part[0].text == "*" || part[0].text == "**") {
			if hasStar {
				return invalid(part[0].line, "multiple starred names in pattern")
			}
			hasStar = true
			part = part[1:]
		}
		if _, err := c.pattern(part, depth, line); err != nil {
			return err
		}
	}
	return nil
}

func (c captures) alternatives(tokens []token, depth int) (bool, *SyntaxError) {
	var expected captures
	line := tokens[0].line
	for {
		n := atDepth(tokens, depth, "|")
		if n < 0 {
			n = len(tokens)
		}
		names := maps.Clone(c)
		all, err := names.pattern(tokens[:n], depth, line)
		if err != nil {
			return false, err
		}
		if expected != nil && !maps.Equal(expected, names) {
			return false, invalid(tokens[0].line, "alternative patterns bind different names")
		}
		if n == len(tokens) {
			maps.Copy(c, names)
			return all, nil
		}
		if all {
			return false, invalid(tokens[0].line, "irrefutable pattern before last alternative")
		}
		expected = names
		tokens = tokens[n+1:]
	}
}
