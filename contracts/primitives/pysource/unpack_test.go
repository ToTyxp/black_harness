package pysource

import (
	"errors"
	"testing"
)

func TestUnpackDiagnostics(t *testing.T) {
	const (
		eq         = " here. Maybe you meant '==' instead of '='?"
		assignHint = "invalid syntax. Maybe you meant '==' or ':=' instead of '='?"
	)
	for _, tc := range []struct {
		target, msg string
		line        int
	}{
		{"other, 32", "cannot assign to literal" + eq, 1},
		{"(item,\n function())", "cannot assign to function call", 2},
		{"other, [flag, None]", "cannot assign to None", 1},
		{"other, False", "cannot assign to False", 1},
		{"(True)", "cannot assign to True" + eq, 1},
		{"...,", "cannot assign to ellipsis", 1},
		{"*tail", "starred assignment target must be in a list or tuple", 1},
		{"foo, (*rest)", "cannot use starred expression here", 1},
		{"value, bare(), item", assignHint, 1},
		{"result = make(),", assignHint, 1},
		{"1, obj.key", "cannot assign to attribute" + eq, 1},
		{"1, values[0]", "cannot assign to subscript" + eq, 1},
		{"(left, right+1)", "cannot assign to expression", 1},
		{"item, left - right", "cannot assign to expression" + eq, 1},
		{"item, a is not c,", "cannot assign to comparison", 1},
		{"item, not a", "cannot assign to expression", 1},
		{"item, a and b==c,", "cannot assign to expression", 1},
		{"(x, b*c = other)", "cannot assign to expression" + eq, 1},
		{"(yield x)", "cannot assign to yield expression" + eq, 1},
		{"item, a and b", "cannot assign to expression", 1},
		{"item, a if x else b", "cannot assign to conditional expression", 1},
		{"item, a < b", "cannot assign to comparison", 1},
		{"item, (x:=1),", "cannot assign to named expression", 1},
		{"item, {x:2},", "cannot assign to dict literal", 1},
		{"item, {x},", "cannot assign to set display", 1},
		{"item, f'{value}',", "cannot assign to f-string expression", 1},
		{"item, f'fixed',", "cannot assign to f-string expression", 1},
		{"item, t'fixed',", "cannot assign to t-string expression", 1},
		{"item, t'{value}',", "cannot assign to t-string expression", 1},
		{"q 'text'.k, x", "invalid syntax", 1},
		{"lhs, [*x, *y]", "multiple starred expressions in assignment", 1},
		{"a, *,", "invalid syntax", 1},
		{"a, obj[], end", assignHint, 1},
		{"[a, obj[]]", "invalid syntax. Perhaps you forgot a comma?", 1},
		{"(*,x)", "Invalid star expression", 1},
		{"other, a + b[1]", "cannot assign to expression" + eq, 1},
		{"item = *call(),", "cannot assign to function call", 1},
		{"1, (name)", "cannot assign to name" + eq, 1},
		{"1, g()", "cannot assign to function call" + eq, 1},
		{"([x,1])", "cannot assign to list" + eq, 1},
		{"((1, other))", "cannot assign to tuple" + eq, 1},
		{"(one,\n *two,\n *three)", "multiple starred expressions in assignment", 1},
	} {
		err := CheckPythonSyntaxBatch(map[string][]byte{"unpack.py": []byte(tc.target + " = values\n")})
		var failure *SyntaxError
		if !errors.As(err, &failure) || failure.Message != tc.msg || failure.Line != tc.line {
			t.Errorf("%q: %v, want line %d %s", tc.target, err, tc.line, tc.msg)
		}
	}
}

func TestWritableUnpackTargets(t *testing.T) {
	for _, target := range []string{"call()[key], source().entry", "(left+right).x, (item,), *more", "a, *b, [*c]", "source= other, *rest"} {
		if err := CheckPythonSyntaxBatch(map[string][]byte{"positive.py": []byte(target + " = values\n")}); err != nil {
			t.Errorf("%s: %v", target, err)
		}
	}
}

func TestUnpackAwait(t *testing.T) {
	err := CheckPythonSyntaxBatch(map[string][]byte{"async.py": []byte("async def f():\n    item, await start() = data")})
	var failure *SyntaxError
	if !errors.As(err, &failure) || failure.Message != "cannot assign to await expression here. Maybe you meant '==' instead of '='?" || failure.Line != 2 {
		t.Errorf("await assignment: %v", err)
	}
}
