package pysource

// An assignment chain may have several independent target lists. Commas at
// call depth belong to arguments, and '=' in a lambda introduces a default.
func checkUnpacking(stmt []token, compile bool) *SyntaxError {
	start := 0
	for i, t := range stmt {
		if t.depth != 0 {
			continue
		}
		if t.text == "lambda" || t.text == ":" {
			break
		}
		if t.text != "=" {
			continue
		}
		target := stmt[start:i]
		start = i + 1
		if len(target) > 0 && (atDepth(target, 0, ",") >= 0 || target[0].text == "(" || target[0].text == "[" || target[0].text == "*") {
			if fault := unpackList(target, target[0].line, false, compile); fault != nil {
				return fault.diagnostic(stmt[:i])
			}
		}
	}
	return nil
}

// Grammar errors carry a direct diagnosis. Non-writable expressions also
// need the surrounding assignment to choose the appropriate suggestion.
type unpackFault struct {
	line            int
	syntax, operand string
	emptyIndex      bool
}

// Only one starred slot is allowed at each sequence level. Multiple stars
// are caught at compilation and do not by themselves invalidate the AST.
func unpackList(tokens []token, parentLine int, list, compile bool) *unpackFault {
	starred, first := false, true
	for len(tokens) > 0 {
		n := atDepth(tokens, tokens[0].depth, ",")
		if n < 0 {
			n = len(tokens)
		} else {
			list = true
		}
		if n == 0 {
			return &unpackFault{line: tokens[0].line, syntax: "invalid syntax"}
		}
		slot := tokens[:n]
		tokens = tokens[min(n+1, len(tokens)):]
		if slot[0].text == "*" {
			line := slot[0].line
			switch {
			case len(slot) == 1 && first && slot[0].depth > 0:
				return &unpackFault{line: line, syntax: "Invalid star expression"}
			case len(slot) == 1:
				return &unpackFault{line: line, syntax: "invalid syntax"}
			case !list && slot[0].depth > 0:
				return &unpackFault{line: line, syntax: "cannot use starred expression here"}
			case !list:
				return &unpackFault{line: line, syntax: "starred assignment target must be in a list or tuple"}
			case compile && starred:
				return &unpackFault{line: parentLine, syntax: "multiple starred expressions in assignment"}
			}
			starred = true
			slot = slot[1:]
		}
		if fault := unpackSlot(slot, compile); fault != nil {
			if fault.emptyIndex && !first && len(tokens) == 1 && identifier(tokens[0].text) {
				return &unpackFault{line: tokens[0].line, syntax: assignmentSuggestion}
			}
			return fault
		}
		first = false
	}
	return nil
}

// Delimiters have already been paired by the scanner. A call can supply the
// receiver of an attribute or subscription, but the call itself is read-only.
func unpackSlot(slot []token, compile bool) *unpackFault {
	first := slot[0]
	n := 1
	switch first.text {
	case "(", "[", "{":
		n = groupEnd(slot)
		if n == len(slot) && first.text != "{" {
			return unpackList(slot[1:n-1], first.line, first.text == "[", compile)
		}
	case "'", "...", "None", "True", "False":
		// A literal is only a receiver. The last trailer must be writable.
	default:
		if !identifier(first.text) && !number(first.text) {
			return unpackOperation(slot, 0)
		}
	}
	store := identifier(first.text)
	for n < len(slot) {
		switch slot[n].text {
		case ".":
			if n+1 == len(slot) || !identifier(slot[n+1].text) {
				return &unpackFault{line: slot[n].line, syntax: "invalid syntax"}
			}
			store = true
			n += 2
		case "(", "[":
			store = slot[n].text == "["
			consumed := groupEnd(slot[n:])
			if store && consumed == 2 {
				if first.depth > 0 {
					return &unpackFault{line: first.line, syntax: "invalid syntax. Perhaps you forgot a comma?"}
				}
				return &unpackFault{line: slot[n].line, syntax: "invalid syntax", emptyIndex: true}
			}
			n += consumed
		default:
			return unpackOperation(slot, n)
		}
	}
	if store {
		return nil
	}
	return &unpackFault{line: first.line, operand: unpackAtom(slot)}
}

func groupEnd(tokens []token) int {
	i := 1
	for tokens[i].depth != tokens[0].depth {
		i++
	}
	return i + 1
}
