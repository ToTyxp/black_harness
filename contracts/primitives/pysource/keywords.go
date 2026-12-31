package pysource

// Repeated keyword arguments are a compile-time error. Keep separate name
// sets for nested calls. A lambda parameter list may contain its own defaults.
func checkCallKeywords(tokens []token) *SyntaxError {
	type arguments struct {
		seen    map[string]bool
		lambdas int
	}
	calls := map[int]*arguments{}
	for i, t := range tokens {
		if t.text == "(" {
			calls[t.depth+1] = &arguments{seen: map[string]bool{}}
			continue
		}
		if t.text == ")" {
			delete(calls, t.depth+1)
			continue
		}
		args := calls[t.depth]
		if args == nil {
			continue
		}
		switch t.text {
		case "lambda":
			args.lambdas++
		case ":":
			if args.lambdas > 0 {
				args.lambdas--
			}
		case "=":
			if i >= 2 && args.lambdas == 0 && (tokens[i-2].text == "(" || tokens[i-2].text == ",") {
				name := tokens[i-1]
				if args.seen[name.text] {
					return invalid(name.line, "keyword argument repeated: "+name.text)
				}
				args.seen[name.text] = true
			}
		}
	}
	return nil
}
