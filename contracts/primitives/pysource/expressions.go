package pysource

// The scanner has paired delimiters. Each pair owns its comma-separated
// elements, independent of any nested calls, literals or subscriptions.
type elementGroup struct {
	start                         int
	lambdaParams                  int
	loopTarget                    bool
	call, keyword, mapping        bool
	positionalAfterKeyword        bool
	previousLine                  int
	braces, hasMember, dictionary bool
	colon                         int // One-based within a braced member, zero if absent.
}

func opensCall(tokens []token, i int) bool {
	if i == 0 || tokens[i].text != "(" {
		return false
	}
	previous := tokens[i-1].text
	return identifier(previous) || previous == ")" || previous == "]"
}

func (g *elementGroup) separates(text string, index int) bool {
	switch text {
	case "lambda":
		g.lambdaParams++
	case ":":
		if g.lambdaParams > 0 {
			g.lambdaParams--
		} else if g.braces {
			if g.colon != 0 {
				g.colon = -1
			} else {
				g.colon = index - g.start + 1
			}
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
			stack = append(stack, elementGroup{start: i + 1, call: opensCall(tokens, i), braces: t.text == "{"})
			continue
		}
		if len(stack) == 0 {
			continue
		}
		current := &stack[len(stack)-1]
		close := t.text == ")" || t.text == "]" || t.text == "}"
		if !close && !current.separates(t.text, i) {
			continue
		}
		if part := tokens[current.start:i]; len(part) > 0 {
			if err := current.check(part, t); err != nil {
				return err
			}
		}
		current.start = i + 1
		current.previousLine = t.line
		current.colon = 0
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
	if err := conditionalError(part); err != nil {
		return err
	}
	if g.call {
		return g.argument(part)
	}
	if g.braces {
		return g.braceMember(part)
	}
	return nil
}

// A braced display contains either key/value pairs and ** unpacking,
// or bare set members. Slice and lambda colons belong to other contexts.
func (g *elementGroup) braceMember(part []token) *SyntaxError {
	if g.colon < 0 {
		return invalid(part[0].line, "multiple dictionary separators")
	}
	if g.colon > 0 && !validDictionaryPair(part, g.colon) {
		return invalid(part[g.colon-1].line, "invalid dictionary key or value")
	}
	pair := g.colon > 0 || part[0].text == "**"
	if g.hasMember && g.dictionary != pair {
		return invalid(part[0].line, "mixed dictionary and set entries")
	}
	g.hasMember, g.dictionary = true, pair
	return nil
}

func validDictionaryPair(part []token, colon int) bool {
	if colon == 1 || colon == len(part) || needsOperand(part[colon-2].text) {
		return false
	}
	first, value := part[0].text, part[colon].text
	return first != "*" && first != "**" && value != "*" && value != "**" && value != "for"
}

// At the same nesting level a conditional starts with an expression, then
// alternates if/else. After a comprehension's for, subsequent if clauses
// filter the iterable; conditions inside parentheses have their own group.
func conditionalError(part []token) *SyntaxError {
	awaitingElse := false
	start := 0
	for i, t := range part {
		if t.depth != part[0].depth {
			continue
		}
		if t.text == "for" {
			break
		}
		switch t.text {
		case "=", ":", ":=", "return", "yield":
			if !awaitingElse {
				start = i + 1
			}
		case "if":
			if awaitingElse || i == start || needsOperand(part[i-1].text) {
				return invalid(t.line, "unexpected if in conditional expression")
			}
			awaitingElse = true
		case "else":
			if !awaitingElse || needsOperand(part[i-1].text) {
				return invalid(t.line, "unexpected else in conditional expression")
			}
			awaitingElse = false
			start = i + 1
		}
	}
	// A missing else is diagnosed at the start of the true branch.
	if awaitingElse {
		return invalid(part[start].line, "incomplete conditional expression")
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
