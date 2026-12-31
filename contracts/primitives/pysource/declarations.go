package pysource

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
	if first.text == "'" && !p.preludeStarted && !p.pastImports {
		p.preludeStarted = true
	} else {
		p.pastImports = true
	}
	switch first.text {
	case "global", "nonlocal":
		if first.text == "nonlocal" && !s.outerFunction {
			return invalid(first.line, "no enclosing function for nonlocal binding")
		}
		for _, t := range stmt[1:] {
			if s.bound[t.text] {
				return invalid(first.line, "name '"+t.text+"' assigned before "+first.text+" declaration")
			}
		}
	default:
		if len(stmt) > 1 && identifier(first.text) && (stmt[1].text == "=" || stmt[1].text == ":") {
			s.bound[first.text] = true
		}
	}
	return nil
}
