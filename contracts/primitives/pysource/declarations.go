package pysource

type bindings struct {
	bound, imports, reads map[string]bool
	declared              map[string]token
	outer                 *bindings
	nested                bool
}

func (s scope) childBindings(names map[string]bool) *bindings {
	parent := s.outer
	if s.inFunction {
		parent = s.bindings
	}
	return &bindings{bound: names, outer: parent, nested: true}
}

type freeName struct {
	token
	outer *bindings
}

// A definition in the enclosing function may appear later in the file.
// Module globals and attributes of intervening classes do not bind a closure.
func (n freeName) resolves() bool {
	for s := n.outer; s != nil; s = s.outer {
		if s.declared[n.name].text == "global" {
			return false
		}
		if s.bound[n.name] || s.imports[n.name] {
			return true
		}
	}
	return false
}

func (s scope) recordTargets(kind string, tokens []token) {
	switch kind {
	case "class": // The defining scope has already processed the class header.
	case "case":
		s.recordCaseReads(tokens)
	default:
		s.recordStatementReads(tokens)
	}
	if kind == "for" {
		s.recordTuple(tokens[:atDepth(tokens, 0, "in")])
	}
	for i, t := range tokens {
		if i == 0 || !identifier(t.text) || i+1 < len(tokens) && tokens[i+1].text == "as" {
			continue
		}
		previous := tokens[i-1].text
		if previous == "as" || i+1 < len(tokens) && tokens[i+1].text == ":=" {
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
			if err := s.declareName(first, t); err != nil {
				return err
			}
			if first.text == "nonlocal" {
				p.nonlocals = append(p.nonlocals, freeName{t, s.outer})
			}
		}
	case "import", "from":
		if s.nested && stmt[len(stmt)-1].text == "*" {
			return invalid(first.line, "import * only allowed at module level")
		}
		s.recordImports(stmt)
	default:
		if typeAliasStatement(stmt) {
			s.bound[stmt[1].name] = true
			return nil
		}
		if s.nested && len(stmt) > 1 && stmt[1].text == ":" {
			if directive, exists := s.declared[first.name]; exists {
				return invalid(first.line, "annotated name '"+first.text+"' can't be "+directive.text)
			}
		}
		s.recordAssignments(stmt)
		s.recordTargets("", stmt)
	}
	return nil
}
