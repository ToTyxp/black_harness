package pysource

type bindings struct {
	bound, global map[string]bool
	outer         *bindings
}

func (s scope) childBindings(names map[string]bool) *bindings {
	parent := s.outer
	if s.inFunction {
		parent = s.bindings
	}
	return &bindings{bound: names, outer: parent}
}

type freeName struct {
	token
	outer *bindings
}

// A definition in the enclosing function may appear later in the file.
// Module globals and attributes of intervening classes do not bind a closure.
func (n freeName) resolves() bool {
	for s := n.outer; s != nil; s = s.outer {
		if s.global[n.name] {
			return false
		}
		if s.bound[n.name] {
			return true
		}
	}
	return false
}

func (s scope) recordTargets(kind string, tokens []token) {
	if kind == "for" {
		s.recordTuple(tokens[:atDepth(tokens, 0, "in")])
	}
	for i, t := range tokens {
		if i == 0 || !identifier(t.text) || i+1 < len(tokens) && tokens[i+1].text == "as" {
			continue
		}
		previous := tokens[i-1].text
		if previous == "as" || previous == "import" || (kind == "import" || kind == "from") && previous == "," || i+1 < len(tokens) && tokens[i+1].text == ":=" {
			s.bound[t.name] = true
		}
	}
}

// Only names in destructuring targets bind variables. In xs[i] and obj.x
// every name is read from an existing binding.
func (s scope) recordTuple(tokens []token) {
	for len(tokens) > 0 {
		n := atDepth(tokens, tokens[0].depth, ",")
		if n < 0 {
			n = len(tokens)
		}
		target := tokens[:n]
		tokens = tokens[min(n+1, len(tokens)):]
		if len(target) > 0 && target[0].text == "*" {
			target = target[1:]
		}
		if len(target) == 1 && identifier(target[0].text) {
			s.bound[target[0].name] = true
		} else if len(target) >= 2 && (target[0].text == "(" || target[0].text == "[") {
			s.recordTuple(target[1 : len(target)-1])
		}
	}
}

func augmentedAssignment(op string) bool {
	switch op {
	case "+=", "-=", "*=", "/=", "%=", "|=", "&=", "^=", "@=", "**=", "//=", "<<=", ">>=":
		return true
	}
	return false
}

func (s scope) recordAssignments(stmt []token) {
	if stmt[0].text == "del" {
		s.recordTuple(stmt[1:])
		return
	}
	start := 0
	for i, t := range stmt {
		if t.depth != 0 {
			continue
		}
		switch {
		case t.text == "lambda":
			return
		case t.text == ":" || t.text == "=" || augmentedAssignment(t.text):
			s.recordTuple(stmt[start:i])
			start = i + 1
			if t.text != "=" {
				return
			}
		}
	}
}

// Compile-only checks. AST discovery and the complexity advisory must still
// see syntactically valid definitions even when their binding is illegal.
func (p *analyzer) declaration(s scope, stmt []token) *SyntaxError {
	first := stmt[0]
	if len(stmt) >= 3 && first.text == "from" && stmt[1].text == "__future__" && stmt[2].text == "import" {
		if p.pastImports {
			return invalid(first.line, "future import must occur at the beginning of the file")
		}
		p.preludeStarted = true
		return nil
	}
	if first.text == "'" && !first.bytesLiteral && !p.preludeStarted && !p.pastImports {
		p.preludeStarted = true
	} else {
		p.pastImports = true
	}
	switch first.text {
	case "global", "nonlocal":
		for _, t := range stmt[1:] {
			if t.text == "," {
				continue
			}
			if s.bound[t.name] {
				return invalid(first.line, "name '"+t.text+"' assigned before "+first.text+" declaration")
			}
			if first.text == "nonlocal" {
				p.nonlocals = append(p.nonlocals, freeName{t, s.outer})
			} else {
				if s.global == nil {
					s.global = map[string]bool{}
				}
				s.global[t.name] = true
			}
		}
	default:
		s.recordAssignments(stmt)
		s.recordTargets(first.text, stmt)
	}
	return nil
}
