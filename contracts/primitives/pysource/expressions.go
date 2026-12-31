package pysource

// The scanner has paired delimiters. Each pair owns its comma-separated
// elements, independent of any nested calls, literals or subscriptions.
type elementGroup struct {
	start        int
	lambdaParams int
	loopTarget   bool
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
			stack = append(stack, elementGroup{start: i + 1})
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
		if close {
			stack = stack[:len(stack)-1]
		}
	}
	return nil
}

func (g elementGroup) check(part []token, boundary token) *SyntaxError {
	last := part[len(part)-1]
	if needsOperand(last.text) {
		return invalid(boundary.line, "missing operand before element boundary")
	}
	return nil
}
