package pysource

// Only parentheses around the whole condition or decorator are transparent.
// A call can contain keyword arguments, and a lambda can bind defaults.
func assignmentInExpression(part []token) *SyntaxError {
	for len(part) > 2 && part[0].text == "(" && atDepth(part, part[0].depth, ")") == len(part)-1 {
		part = part[1 : len(part)-1]
	}
	if len(part) == 0 || part[0].text == "lambda" {
		return nil
	}
	depth := part[0].depth
	equal := atDepth(part, depth, "=")
	if equal < 0 {
		return nil
	}
	if equal == 0 || equal == len(part)-1 || atDepth(part[:equal], depth, ",") >= 0 {
		return invalid(part[equal].line, "invalid syntax")
	}
	message := assignmentHint(part[:equal])
	if message == "" {
		message = "invalid syntax"
	}
	return invalid(part[0].line, message)
}

// A literal at the start cannot be an assignment target. After a colon it
// can be part of the annotation, e.g. a field declared as str | None.
func checkAssignmentTarget(target []token, equal token) *SyntaxError {
	prev := target[len(target)-1]
	if prev.text == "=" || prev.text == "(" || prev.text == "return" || prev.text == "," && equal.depth != 0 {
		return invalid(equal.line, "invalid syntax")
	}
	if len(target) == 1 {
		if isNamedConstant(prev.text) {
			return invalid(prev.line, "cannot assign to "+prev.text)
		}
		if number(prev.text) || prev.text == "'" {
			return invalid(prev.line, assignmentHint(target))
		}
	}
	return nil
}
