package pysource

// The scanner has paired delimiters. Each pair owns its comma-separated
// elements, independent of any nested calls, literals or subscriptions.
type elementGroup struct {
	start                  int
	lambdaParams           int
	loopTarget             bool
	call, keyword, mapping bool
	positionalAfterKeyword bool
	previousLine           int
}

func opensCall(tokens []token, i int) bool {
	if i == 0 || tokens[i].text != "(" {
		return false
	}
	previous := tokens[i-1].text
	return identifier(previous) || previous == ")" || previous == "]"
}

func (g *elementGroup) separates(text string) bool {
	switch text {
	case "lambda":
		g.lambdaParams++
	case ":":
		if g.lambdaParams > 0 {
			g.lambdaParams--
		}
	case "for":
		g.loopTarget = true
	case "in":
		g.loopTarget = false
	case ",":
		return g.lambdaParams == 0 && !g.loopTarget
	}
	return false
}

func nestedElements(tokens []token) *SyntaxError {
	var stack []elementGroup
	for i, t := range tokens {
		switch t.text {
		case "(", "[", "{":
			stack = append(stack, elementGroup{start: i + 1, call: opensCall(tokens, i)})
			continue
		}
		if len(stack) == 0 {
			continue
		}
		current := &stack[len(stack)-1]
		close := t.text == ")" || t.text == "]" || t.text == "}"
		if !close && !current.separates(t.text) {
			continue
		}
		if part := tokens[current.start:i]; len(part) > 0 {
			if err := current.check(part, t); err != nil {
				return err
			}
		}
		current.start = i + 1
		current.previousLine = t.line
		if close {
			if current.positionalAfterKeyword {
				return invalid(t.line, "positional argument follows keyword argument")
			}
			stack = stack[:len(stack)-1]
		}
	}
	return nil
}

func (g *elementGroup) check(part []token, boundary token) *SyntaxError {
	last := part[len(part)-1]
	if needsOperand(last.text) {
		return invalid(boundary.line, "missing operand before element boundary")
	}
	if g.call {
		return g.argument(part)
	}
	return nil
}

// A named argument still permits *items. Once **options has appeared,
// only more keyword arguments and mapping unpacking can follow.
func (g *elementGroup) argument(part []token) *SyntaxError {
	first := part[0]
	switch {
	case first.text == "**":
		g.mapping = true
	case first.text == "*":
		if g.mapping {
			return invalid(g.previousLine, "iterable unpacking follows keyword unpacking")
		}
	case len(part) > 1 && part[1].text == "=":
		g.keyword = true
	case g.keyword || g.mapping:
		// Python reports this after consuming the complete argument list.
		g.positionalAfterKeyword = true
	}
	return nil
}
