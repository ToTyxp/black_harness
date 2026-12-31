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
			if !unpackList(target, false, compile) {
				return invalid(target[0].line, "invalid unpacking target")
			}
		}
	}
	return nil
}

// Only one starred slot is allowed at each sequence level. Multiple stars
// are caught at compilation and do not by themselves invalidate the AST.
func unpackList(tokens []token, list, compile bool) bool {
	starred := false
	for len(tokens) > 0 {
		n := atDepth(tokens, tokens[0].depth, ",")
		if n < 0 {
			n = len(tokens)
		} else {
			list = true
		}
		if n == 0 {
			return false
		}
		slot := tokens[:n]
		tokens = tokens[min(n+1, len(tokens)):]
		if slot[0].text == "*" {
			if !list || compile && starred || len(slot) == 1 {
				return false
			}
			starred = true
			slot = slot[1:]
		}
		if !unpackSlot(slot, compile) {
			return false
		}
	}
	return true
}

// Delimiters have already been paired by the scanner. A call can supply the
// receiver of an attribute or subscription, but the call itself is read-only.
func unpackSlot(slot []token, compile bool) bool {
	first := slot[0]
	if len(slot) == 1 {
		return identifier(first.text)
	}
	n := 1
	switch first.text {
	case "(", "[", "{":
		n = groupEnd(slot)
		if n == len(slot) && first.text != "{" {
			return unpackList(slot[1:n-1], first.text == "[", compile)
		}
	case "'", "...", "None", "True", "False":
		// A literal is only a receiver. The last trailer must be writable.
	default:
		if !identifier(first.text) && !number(first.text) {
			return false
		}
	}
	store := false
	for n < len(slot) {
		switch slot[n].text {
		case ".":
			if n+1 == len(slot) || !identifier(slot[n+1].text) {
				return false
			}
			store = true
			n += 2
		case "(", "[":
			store = slot[n].text == "["
			consumed := groupEnd(slot[n:])
			if store && consumed == 2 {
				return false
			}
			n += consumed
		default:
			return false
		}
	}
	return store
}

func groupEnd(tokens []token) int {
	i := 1
	for tokens[i].depth != tokens[0].depth {
		i++
	}
	return i + 1
}
