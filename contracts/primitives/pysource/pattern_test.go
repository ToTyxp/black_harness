package pysource

import (
	"errors"
	"testing"
)

func TestPatternDiagnostics(t *testing.T) {
	const wildcard = "wildcard makes remaining patterns unreachable"
	for _, tc := range []struct {
		pattern  string
		followed bool
		line     int
		message  string
	}{
		{"(0 | \n _)", true, 3, wildcard},
		{"_ as captured", true, 2, wildcard},
		{"(_ | value) as other", false, 2, wildcard},
		{"(key as alias) | 2", false, 2, "name capture 'key' makes remaining patterns unreachable"},
		{"(key as key)", true, 2, "name capture 'key' makes remaining patterns unreachable"},
		{"(key as key)", false, 2, "multiple assignments to name 'key' in pattern"},
		{"1 | key", true, 2, "name capture 'key' makes remaining patterns unreachable"},
		{"(1 |\n key)", false, 2, "alternative patterns bind different names"},
		{"[head,\n *middle, *tail]", false, 2, "multiple starred names in sequence pattern"},
		{"[x,\n x]", false, 3, "multiple assignments to name 'x' in pattern"},
		{"(0 as\n _)", false, 3, "cannot use '_' as a target"},
		{"1 as 2", false, 2, "cannot use literal as pattern target"},
		{"1 as a.b", false, 2, "cannot use attribute as pattern target"},
		{"1 as (x, y)", false, 2, "cannot use tuple as pattern target"},
		{"1 as None", false, 2, "cannot use None as pattern target"},
		{"1 as x as y", false, 2, "invalid syntax"},
		{"1 as class", false, 2, "invalid syntax"},
		{"1 as", false, 2, "invalid syntax"},
		{"if condition", false, 2, "invalid syntax"},
		{"[*]", false, 2, "invalid syntax"},
		{"name |", false, 2, "invalid syntax"},
		{"!", false, 2, "invalid syntax"},
		{"!", true, 2, "invalid syntax"},
	} {
		source := "match value:\n    case " + tc.pattern + ": pass\n"
		if tc.followed {
			source += "    case 3: pass\n"
		}
		err := CheckPythonSyntaxBatch(map[string][]byte{"pattern.py": []byte(source)})
		var fault *SyntaxError
		if !errors.As(err, &fault) || fault.Line != tc.line || fault.Message != tc.message {
			t.Errorf("%q: %v, want line %d %s", source, err, tc.line, tc.message)
		}
	}
}

func TestPatternFallthrough(t *testing.T) {
	for _, source := range []string{
		"match x:\n    case (0 | _) if guard: pass\n    case name: pass\n",
		"match x:\n    case [a, *b] | [*b, a]: pass\n    case _: pass\n",
		"match x:\n    case value:\n        match value:\n            case 1: pass\n            case _: pass\nprint(x)\n",
	} {
		if err := CheckPythonSyntaxBatch(map[string][]byte{"pattern.py": []byte(source)}); err != nil {
			t.Errorf("%q: %v", source, err)
		}
	}
}
