package pysource

import (
	"cmp"
	"slices"
)

// PythonSymbol covers the declaration line through the end of the final
// statement, excluding decorators, trailing blank lines, and comments.
type PythonSymbol struct {
	Name      string `json:"name"`
	StartLine int    `json:"start_line"`
	EndLine   int    `json:"end_line"`
}

type declaration struct {
	PythonSymbol
	level int
}

// PythonSymbols reports classes and named functions in breadth-first order.
// A successful parse with no declarations is distinct from a syntax error.
func PythonSymbols(source string) ([]PythonSymbol, bool) {
	p, err := analyze(source, false)
	if err != nil {
		return nil, false
	}
	slices.SortStableFunc(p.symbols, func(a, b declaration) int { return cmp.Compare(a.level, b.level) })
	out := make([]PythonSymbol, len(p.symbols))
	for i, d := range p.symbols {
		out[i] = d.PythonSymbol
	}
	return out, true
}

func describe(tokens []token, level, end int) declaration {
	name := 1
	if tokens[0].text == "async" {
		name++
	}
	return declaration{PythonSymbol{tokens[name].name, tokens[0].line, end}, level}
}

// Python represents each elif by an If within the preceding orelse, and
// places the statements of an except under an ExceptHandler node.
func declarationLevel(depth, previousLevel int, previous, kind string) int {
	switch kind {
	case "except":
		return depth + 1
	case "elif":
		return previousLevel + 1
	case "else":
		if previous == "elif" {
			return previousLevel
		}
	}
	return depth
}
