package pysource

const assignmentSuggestion = "invalid syntax. Maybe you meant '==' or ':=' instead of '='?"

// literalTargetKind names the value in an assignment error. For example,
// bool and None have their own diagnoses despite being constants.
func literalTargetKind(first token) string {
	switch first.text {
	case "True", "False", "None":
		return first.text
	case "...":
		return "ellipsis"
	}
	if first.templateLiteral {
		return "t-string expression"
	}
	if first.interpolations != nil {
		return "f-string expression"
	}
	return "literal"
}

func unpackAtom(slot []token) string {
	first := slot[0]
	if slot[len(slot)-1].text == ")" {
		return "function call"
	}
	if first.text == "{" {
		if len(slot) > 2 && atDepth(slot, first.depth+1, ":") < 0 {
			return "set display"
		}
		return "dict literal"
	}
	return literalTargetKind(first)
}

func unpackOperation(slot []token, i int) *unpackFault {
	op := slot[i]
	if eq := atDepth(slot, slot[0].depth, "="); eq > 0 && eq+1 < len(slot) {
		if reason := assignmentHint(slot[:eq]); reason != "" {
			return &unpackFault{line: slot[0].line, syntax: reason}
		}
	}
	kind, _ := unpackOperatorKind(slot)
	missingOperand := i+1 == len(slot) && op.text != "yield"
	invalidOperator := op.text != "await" && op.text != "yield" && !needsOperand(op.text)
	if kind == "" || missingOperand || invalidOperator || (i == 0 && op.text == "**") {
		return &unpackFault{line: op.line, syntax: "invalid syntax"}
	}
	return &unpackFault{line: slot[0].line, operand: kind}
}

// Only the outer operators matter. Comparisons, conditions and Boolean
// operations need grouping before they can form a comparison operand.
func unpackOperatorKind(slot []token) (kind string, needsGroup bool) {
	for i, op := range slot {
		if op.depth != slot[0].depth {
			continue
		}
		switch op.text {
		case "yield":
			if i == 0 && op.depth > 0 {
				return "yield expression", true
			}
		case "await":
			kind = "await expression"
		case "if":
			return "conditional expression", true
		case ":=":
			return "named expression", true
		case "and", "or":
			kind, needsGroup = "expression", true
		case "not":
			if i == 0 {
				kind, needsGroup = "expression", true
			}
		case "<", ">", "==", ">=", "<=", "!=", "in", "is":
			if !needsGroup {
				kind, needsGroup = "comparison", true
			}
		case "+", "-", "/", "*", "%", "**", "//", "@", "|", "&", "^", "~", "<<", ">>":
			if !needsGroup {
				kind = "expression"
			}
		}
	}
	return kind, needsGroup
}

// A failed assignment can instead be parsed as a comparison up to the
// first '='. A trailing comma or an enclosing target list rules that out.
func (f unpackFault) diagnostic(chain []token) *SyntaxError {
	if f.syntax != "" {
		return invalid(f.line, f.syntax)
	}
	if i := atDepth(chain, 0, "="); i >= 0 {
		if chain[i+1].text == "*" || chain[i+1].text == "not" {
			return invalid(f.line, "cannot assign to "+f.operand)
		}
		chain = chain[:i]
	}
	for i := len(chain) - 1; i >= 0; i-- {
		if chain[i].depth == 0 && chain[i].text == "," {
			chain = chain[i+1:]
			break
		}
	}
	if len(chain) > 0 {
		if reason := assignmentHint(chain); reason != "" {
			return invalid(chain[0].line, reason)
		}
	}
	return invalid(f.line, "cannot assign to "+f.operand)
}

func assignmentHint(part []token) string {
	if len(part) == 1 && identifier(part[0].text) {
		return assignmentSuggestion
	}
	if kind := comparisonOperand(part); kind != "" {
		return "cannot assign to " + kind + " here. Maybe you meant '==' instead of '='?"
	}
	return ""
}

func comparisonOperand(part []token) string {
	grouped := false
	for part[0].text == "(" && groupEnd(part) == len(part) {
		if len(part) == 2 || atDepth(part, part[0].depth+1, ",") >= 0 {
			if grouped {
				return "tuple"
			}
			return ""
		}
		grouped = true
		part = part[1 : len(part)-1]
	}
	first := part[0]
	if first.text == "[" && groupEnd(part) == len(part) {
		if grouped {
			return "list"
		}
		return ""
	}
	if !grouped && (first.text == "*" || first.text == "True" || first.text == "False" || first.text == "None") {
		return ""
	}
	if kind, needsGroup := unpackOperatorKind(part); kind != "" {
		if needsGroup && !grouped {
			return ""
		}
		return kind
	}
	if len(part) == 1 && identifier(first.text) {
		return "name"
	}
	if len(part) >= 3 && part[len(part)-2].text == "." {
		return "attribute"
	}
	if part[len(part)-1].text == "]" {
		return "subscript"
	}
	return unpackAtom(part)
}
