package pysource

// An import supplies a binding for inner functions. Unlike assignment, it
// does not by itself prohibit a later global declaration in its own scope.
func (s scope) recordImports(stmt []token) {
	if s.imports == nil {
		s.imports = make(map[string]bool)
	}
	var name string
	for _, t := range stmt[atDepth(stmt, 0, "import")+1:] {
		switch t.text {
		case ",":
			s.imports[name] = true
			name = ""
		case "as":
			name = ""
		default:
			if name == "" && identifier(t.text) {
				name = t.name
			}
		}
	}
	if name != "" {
		s.imports[name] = true
	}
}

// A type alias binds its name here but evaluates the RHS lazily.
// The ordinary builtin call type(x) is still a read.
func typeAliasStatement(stmt []token) bool {
	return len(stmt) >= 4 && stmt[0].text == "type" && identifier(stmt[1].text) &&
		(stmt[2].text == "=" || stmt[2].text == "[" && atDepth(stmt, 0, "=") > 2)
}

// A non-generic class evaluates bases and explicit keywords in the defining
// scope. A type-parameter list introduces a separate annotation scope.
func (s scope) recordClassReads(args []token) {
	if open := atDepth(args, 0, "("); open == 1 {
		s.recordReads(args[open+1 : atDepth(args, 0, ")")])
	}
}

// Pattern captures are bindings, and _ is a wildcard. Value/class patterns
// look up their leading names. A guard reads names in the enclosing block.
func (s scope) recordCaseReads(tokens []token) {
	for i, t := range tokens {
		if t.depth == 0 && t.text == "if" {
			s.recordReads(tokens[i+1:])
			return
		}
		if i+1 < len(tokens) && (tokens[i+1].text == "." || tokens[i+1].text == "(") && localRead(tokens, i) {
			s.recordReads(tokens[i : i+1])
		}
	}
}

func localRead(tokens []token, i int) bool {
	return identifier(tokens[i].text) && (i == 0 || tokens[i-1].text != "." && tokens[i-1].text != "as") &&
		(i+1 == len(tokens) || tokens[i+1].text != "=" && tokens[i+1].text != ":=")
}

func (s scope) recordReads(tokens []token) {
	for i := 0; i < len(tokens); i++ {
		t := tokens[i]
		for _, field := range t.interpolations {
			s.recordReads(field)
		}
		switch t.text {
		case "lambda":
			i += s.lambdaReads(tokens[i:])
		case "(", "[", "{":
			end := i + 1
			for end < len(tokens) && tokens[end].depth > t.depth {
				end++
			}
			s.recordReads(outerExpression(tokens[i+1:end], t.depth+1))
			i = end
		default:
			if localRead(tokens, i) {
				if s.reads == nil {
					s.reads = make(map[string]bool)
				}
				s.reads[t.name] = true
			}
		}
	}
}

// Only the leftmost iterable of a comprehension is evaluated outside
// its implicit scope. Nested groups are examined at their own depth.
func outerExpression(group []token, depth int) []token {
	loop := atDepth(group, depth, "for")
	if loop < 0 {
		return group
	}
	rest := group[loop+1:]
	iterable := rest[atDepth(rest, depth, "in")+1:]
	for i, t := range iterable {
		if t.depth == depth && (t.text == "if" || t.text == "for") {
			return iterable[:i]
		}
	}
	return iterable
}

// Record default expressions but leave the body to the lambda's own scope.
// The first comma after the signature and body resumes the outer expression.
func (s scope) lambdaReads(tokens []token) int {
	depth := tokens[0].depth
	nested, start := 0, -1
	body := false
	for i, t := range tokens {
		if t.depth != depth {
			continue
		}
		switch t.text {
		case "lambda":
			nested++
		case ":":
			nested--
		case "=":
			if nested == 1 && !body {
				start = i + 1
			}
		}
		if body && nested == 0 && t.text == "," {
			return i
		}
		if !body && (nested == 1 && t.text == "," || nested == 0 && t.text == ":") {
			if start >= 0 {
				s.recordReads(tokens[start:i])
				start = -1
			}
			body = nested == 0
		}
	}
	return len(tokens)
}

// Function defaults run in the defining scope. Parameters and the function
// body belong to the child scope and cannot mark the parent's names as used.
func (s scope) recordDefaultReads(args []token) {
	params := args[atDepth(args, 0, "(")+1 : atDepth(args, 0, ")")]
	for len(params) > 0 {
		end := parameterEnd(params)
		part := params[:end]
		if at := atDepth(part, 1, "="); at >= 0 {
			s.recordReads(part[at+1:])
		}
		params = params[min(len(params), end+1):]
	}
}

func annotationConflict(line int, name, directive string) *SyntaxError {
	return invalid(line, "annotated name '"+name+"' can't be "+directive)
}

func (s scope) declareName(directive, name token) *SyntaxError {
	prior, exists := s.declared[name.name]
	// A name may have several binding flags. Preserve the compiler's
	// diagnostic priority independently of their order in the source.
	switch {
	case s.parameters[name.name]:
		return invalid(directive.line, "name '"+name.name+"' is parameter and "+directive.text)
	case s.reads[name.name]:
		return invalid(directive.line, "name '"+name.name+"' is used prior to "+directive.text+" declaration")
	case s.annotated[name.name]:
		return annotationConflict(directive.line, name.name, directive.text)
	case s.bound[name.name]:
		return invalid(directive.line, "name '"+name.name+"' is assigned to before "+directive.text+" declaration")
	case exists && prior.text != directive.text:
		return invalid(prior.line, "name '"+name.name+"' is nonlocal and global")
	}
	if s.declared == nil {
		s.declared = make(map[string]token)
	}
	if !exists {
		s.declared[name.name] = directive
	}
	return nil
}
