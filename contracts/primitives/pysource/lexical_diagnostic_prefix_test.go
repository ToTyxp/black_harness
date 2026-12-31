package pysource

import "testing"

func TestLexicalPrefixWithoutFields(t *testing.T) {
	for _, tc := range []struct {
		prefix              string
		formatted, template bool
	}{
		{"", false, false}, {"b", false, false}, {"r", false, false},
		{"f", true, false}, {"RF", true, false}, {"t", true, true}, {"Tr", true, true},
	} {
		statements, err := scan(tc.prefix + "'abc'")
		if err != nil || len(statements) != 1 || len(statements[0].tokens) != 1 {
			t.Fatalf("%q: %v %v", tc.prefix, statements, err)
		}
		literal := statements[0].tokens[0]
		if literal.formattedLiteral != tc.formatted || literal.templateLiteral != tc.template || len(literal.interpolations) != 0 {
			t.Errorf("%q produced %+v", tc.prefix, literal)
		}
	}
}
