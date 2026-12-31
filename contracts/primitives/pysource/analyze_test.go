package pysource_test

import (
	"bbx-go/contracts/primitives/pysource"
	"encoding/json"
	"os"
	"strings"
	"testing"
)

func TestPythonSourceContract(t *testing.T) {
	raw, err := os.ReadFile("../../../tests/fixtures/pysource.json")
	if err != nil {
		t.Fatal(err)
	}
	var samples struct {
		Cases []struct {
			Path, Source, Function string
			Valid                  bool
			Line, CC               int
		}
	}
	if err = json.Unmarshal(raw, &samples); err != nil || len(samples.Cases) == 0 {
		t.Fatalf("missing cases: %v", err)
	}
	for _, c := range samples.Cases {
		t.Run(c.Path, func(t *testing.T) {
			err := pysource.CheckPythonSyntaxBatch(map[string][]byte{c.Path: []byte(c.Source), "binary": {0xff}})
			if (err == nil) != c.Valid {
				t.Errorf("valid=%t want %t, diagnostic %v", err == nil, c.Valid, err)
			}
			if err != nil {
				e, ok := err.(*pysource.SyntaxError)
				if !ok || e.Filename != c.Path || e.Line != c.Line || !strings.Contains(e.Error(), c.Path) {
					t.Errorf("want %s:%d, got %v", c.Path, c.Line, err)
				}
			}
			cc, fn := pysource.PeakFunctionCC(c.Source)
			if cc != c.CC || fn != c.Function {
				t.Errorf("peak %d in %q, want %d in %q", cc, fn, c.CC, c.Function)
			}
		})
	}
}

func TestPythonStructuralFailures(t *testing.T) {
	for _, source := range []string{
		"\x00", "\xff", "x=\\a", "$", "'''no end", " unexpected", "if x:\n    y=\n", "def f(): if x: pass",
		"def f():\n    if True: return 1\n  return 2", "else: pass", "try: pass", "@x",
		"if: pass", "try x: pass", "class: pass", "for x: pass", "def x: pass", "def f(,): pass",
		"def f() ->: pass", "def f() 123: pass", "def f(1): pass", "x;;y", "a b", "f(=x)", "a = = 1",
	} {
		if err := pysource.CheckPythonSyntaxBatch(map[string][]byte{"x.py": []byte(source)}); err == nil {
			t.Errorf("accepted %q", source)
		}
	}
}

func TestPythonStructuralFeatures(t *testing.T) {
	for _, source := range []string{
		"\uFEFF\fpass", "s = 'quoted\\'text'", "s='a\\\nb'", "from abc import *", "a = 1; b=a+2;",
		"try: pass\nexcept A: pass\nexcept B: pass\nfinally: pass",
		"def f(a, /, *, b: int) -> int: return a == b",
		"class BatchEdit:\n    old: str | None = None\n",
		"class C:\n    @property\n    def name(self): return self._name",
	} {
		if err := pysource.CheckPythonSyntaxBatch(map[string][]byte{"x.py": []byte(source)}); err != nil {
			t.Errorf("%q: %v", source, err)
		}
	}
}
