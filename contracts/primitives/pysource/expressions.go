package pysource

const (
	invalidExpression      = "invalid syntax"
	missingConditionalElse = "expected 'else' after 'if' expression"
)

// The scanner has paired delimiters. Each pair owns its comma-separated
// elements, independent of any nested calls, literals or subscriptions.
type elementGroup struct {
	start                         int
	lambdaParams                  int
	loopTarget                    bool
	call, keyword, mapping        bool
	positionalError               string
	previousLine                  int
	braces, hasMember, dictionary bool
	colon                         int // One-based within a braced member, zero if absent.
	extraColonLine                int
}

func opensCall(tokens []token, i int) bool {
	if i == 0 || tokens[i].text != "(" {
		return false
	}
	previous := tokens[i-1].text
	return identifier(previous) || previous == ")" || previous == "]"
}

func (g *elementGroup) separates(t token, index int) bool {
	switch t.text {
	case "lambda":
		g.lambdaParams++
	case ":":
		if g.lambdaParams > 0 {
			g.lambdaParams--
		} else if g.braces {
			if g.colon == 0 {
				g.colon = index - g.start + 1
			} else if g.extraColonLine == 0 {
				g.extraColonLine = t.line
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
		if !close && !current.separates(t, i) {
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
			if current.positionalError != "" {
				return invalid(t.line, current.positionalError)
			}
			stack = stack[:len(stack)-1]
		}
	}
	return nil
}

func (g *elementGroup) check(part []token, boundary token) *SyntaxError {
	last := part[len(part)-1]
	if needsOperand(last.text) {
		return invalid(boundary.line, invalidExpression)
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
	if g.extraColonLine != 0 {
		return invalid(g.extraColonLine, invalidExpression)
	}
	pair := g.colon > 0 || part[0].text == "**"
	if g.hasMember && g.dictionary != pair {
		if g.dictionary && part[0].text != "*" {
			return invalid(part[0].line, "':' expected after dictionary key")
		}
		if g.colon > 0 {
			return invalid(part[g.colon-1].line, invalidExpression)
		}
		return invalid(part[0].line, invalidExpression)
	}
	g.hasMember, g.dictionary = true, pair
	if g.colon > 0 {
		return dictionaryPairError(part, g.colon)
	}
	return nil
}

func dictionaryPairError(part []token, colon int) *SyntaxError {
	separator := part[colon-1]
	if colon == 1 || needsOperand(part[colon-2].text) || part[0].text == "*" || part[0].text == "**" {
		return invalid(separator.line, invalidExpression)
	}
	if colon == len(part) {
		return invalid(separator.line, "expression expected after dictionary key and ':'")
	}
	value := part[colon]
	switch value.text {
	case "*":
		return invalid(value.line, "cannot use a starred expression in a dictionary value")
	case "**", "for":
		return invalid(value.line, invalidExpression)
	}
	return nil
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
			if awaitingElse {
				return invalid(part[start].line, missingConditionalElse)
			}
			if i == start || needsOperand(part[i-1].text) {
				return invalid(t.line, invalidExpression)
			}
			awaitingElse = true
		case "else":
			if !awaitingElse || needsOperand(part[i-1].text) {
				return invalid(t.line, invalidExpression)
			}
			if i+1 < len(part) && (part[i+1].text == "if" || part[i+1].text == "else") {
				return invalid(part[i+1].line, "expected expression after 'else', but statement is given")
			}
			awaitingElse = false
			start = i + 1
		}
	}
	// A missing else is diagnosed at the start of the true branch.
	if awaitingElse {
		return invalid(part[start].line, missingConditionalElse)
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
	case len(part) > 1 && part[1].text == "=":
		g.keyword = true
	case g.positionalError != "":
		// A second ** group can stop parsing this suffix before ')'.
		// Keep the original error but report the first unconsumed token.
		if g.mapping {
			return invalid(first.line, g.positionalError)
		}
	case first.text == "*":
		if g.mapping {
			return invalid(g.previousLine, "iterable argument unpacking follows keyword argument unpacking")
		}
	case g.keyword || g.mapping:
		// The diagnostic belongs to this prefix. Parse the remaining
		// arguments as a fresh group to find where that diagnostic lands.
		g.positionalError = "positional argument follows keyword argument"
		if g.mapping {
			g.positionalError += " unpacking"
		}
		g.mapping = false
	}
	return nil
}
