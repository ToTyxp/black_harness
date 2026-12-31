package pysource

const missingElseValue = "expected expression after 'else', but statement is given"

// Most missing operands are reported at the next token. For a missing
// keyword argument value the '=' itself is the diagnostic location.
func missingOperand(prefix []token, line int) *SyntaxError {
	last := prefix[len(prefix)-1]
	if last.text == "else" && atDepth(prefix, last.depth, "if") >= 0 {
		return invalid(line, missingElseValue)
	}
	if last.text == "=" && last.depth > 0 {
		if key := callArgumentKey(prefix[:len(prefix)-1], last.depth); len(key) > 0 {
			if len(key) == 1 {
				if identifier(key[0].text) {
					return invalid(last.line, "expected argument value expression")
				}
				if isNamedConstant(key[0].text) {
					return invalid(key[0].line, "cannot assign to "+key[0].text)
				}
			}
			return invalid(key[0].line, `expression cannot contain assignment, perhaps you meant "=="?`)
		}
	}
	return invalid(line, "invalid syntax")
}

// Limit the search to the innermost argument list. An '=' inside a
// nested tuple or list is not a keyword of the enclosing call.
func callArgumentKey(tokens []token, depth int) []token {
	start := 0
	for i := len(tokens) - 1; i >= 0; i-- {
		if tokens[i].depth < depth {
			if tokens[i].text == "(" && opensCall(tokens, i) {
				return tokens[max(start, i+1):]
			}
			break
		}
		if start == 0 && tokens[i].depth == depth && tokens[i].text == "," {
			start = i + 1
		}
	}
	return nil
}

func isNamedConstant(text string) bool {
	return text == "None" || text == "False" || text == "True"
}
