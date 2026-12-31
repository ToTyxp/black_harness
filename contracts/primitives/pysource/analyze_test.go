package pysource_test

import (
	"encoding/json"
	"fmt"
	"os"
	"path"
	"testing"

	"bbx-go/contracts/primitives/pysource"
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
		Encodings []struct {
			Path  string
			Bytes []byte
			Valid bool
			Line  int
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
				if !ok || e.Filename != c.Path || e.Line != c.Line {
					t.Errorf("want %s:%d, got %v", c.Path, c.Line, err)
				} else if want := fmt.Sprintf("%s (%s, line %d)", e.Message, path.Base(c.Path), c.Line); e.Error() != want {
					t.Errorf("want %q, got %q", want, e.Error())
				}
			}
			cc, fn := pysource.PeakFunctionCC(c.Source)
			if cc != c.CC || fn != c.Function {
				t.Errorf("peak %d in %q, want %d in %q", cc, fn, c.CC, c.Function)
			}
		})
	}
	for _, c := range samples.Encodings {
		t.Run(c.Path, func(t *testing.T) {
			err := pysource.CheckPythonSyntaxBatch(map[string][]byte{c.Path: c.Bytes})
			if (err == nil) != c.Valid {
				t.Fatalf("expected valid=%t, got %v", c.Valid, err)
			}
			if err != nil && err.(*pysource.SyntaxError).Line != c.Line {
				t.Fatalf("want line %d, got %v", c.Line, err)
			}
		})
	}
}

func TestPythonSyntaxErrorDisplay(t *testing.T) {
	for _, tc := range []struct {
		name, source string
		line         int
		display      string
	}{
		{"file.py", "x = 1\nf(a=1, 2)\n", 2, "positional argument follows keyword argument (file.py, line 2)"},
		{"src/lib/file.py", "x = 1\nf(a=1, 2)\n", 2, "positional argument follows keyword argument (file.py, line 2)"},
		{"src/a\\b.py", "x = 1\nf(a=1, 2)\n", 2, "positional argument follows keyword argument (a\\b.py, line 2)"},
		{"库/子目录/程序.py", "x = 1\nf(a=1, 2)\n", 2, "positional argument follows keyword argument (程序.py, line 2)"},
		{"src/diag.py", "\n\n\n(", 4, "'(' was never closed (diag.py, line 4)"},
	} {
		err := pysource.CheckPythonSyntaxBatch(map[string][]byte{tc.name: []byte(tc.source)})
		e, ok := err.(*pysource.SyntaxError)
		if !ok || e.Filename != tc.name || e.Line != tc.line || e.Error() != tc.display {
			t.Errorf("%q: got %#v (%v), want %q", tc.name, err, err, tc.display)
		}
	}
	err := pysource.CheckPythonSyntaxBatch(map[string][]byte{"src/diag.py": []byte("# coding: invalid\nx=\x00")})
	nul, ok := err.(*pysource.SyntaxError)
	if !ok || nul.Filename != "" || nul.Line != 0 || nul.Error() != "source code string cannot contain null bytes" {
		t.Errorf("expected a location-free NUL diagnostic, got %#v", err)
	}
	// Codec failures have an explicit line zero, distinct from a missing location.
	e := &pysource.SyntaxError{Filename: "src/diag.py", Line: 0, Message: "unknown encoding: invalid"}
	if got := e.Error(); got != "unknown encoding: invalid (diag.py, line 0)" {
		t.Errorf("line zero: %q", got)
	}
}

func TestFormatSpecLocation(t *testing.T) {
	for _, tc := range []struct{ source, message string }{
		{`f"{x:\xG}"`, `'unicodeescape' codec can't decode bytes in position 0-1: truncated \xXX escape`},
		{`f"{x:\N{UNKNOWN}}"`, `'unicodeescape' codec can't decode bytes in position 0-10: unknown Unicode character name`},
	} {
		err := pysource.CheckPythonSyntaxBatch(map[string][]byte{"src/edge.py": []byte(tc.source)})
		e, ok := err.(*pysource.SyntaxError)
		if !ok || e.Filename != "" || e.Line != 0 || e.Message != tc.message || e.Error() != tc.message {
			t.Errorf("unlocated format specification %q: %#v", tc.source, err)
		}
	}
	for _, raw := range []string{`"\xG"`, `f"\xG{x}"`} {
		err := pysource.CheckPythonSyntaxBatch(map[string][]byte{"src/edge.py": []byte(raw)})
		e, ok := err.(*pysource.SyntaxError)
		if !ok || e.Filename != "src/edge.py" || e.Line != 1 || e.Error() != e.Message+" (edge.py, line 1)" {
			t.Errorf("located escape %q: %#v", raw, err)
		}
	}
	for _, raw := range []string{`f"{x:\x01}"`, `rf"{x:\xG}"`, `f"{x:\N{SPACE}>3}"`, `f"{x:\\xG}"`} {
		if err := pysource.CheckPythonSyntaxBatch(map[string][]byte{"src/edge.py": []byte(raw)}); err != nil {
			t.Errorf("valid format specification %q: %v", raw, err)
		}
	}
}

func TestPythonStructuralFailures(t *testing.T) {
	for _, source := range []string{
		"\x00", "\xff", "\n\n#coding:latin1\nvalue='\xff'", "x=\\a", "$", "'''no end", " unexpected", "if x:\n    y=\n", "def f(): if x: pass",
		"def f():\n    if True: return 1\n  return 2", "else: pass", "try: pass", "@x", "@\ndef f(): pass",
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

func TestPythonNumbers(t *testing.T) {
	for _, n := range []string{"0", "00_0", "0x_FF", "0b0101", "0o54", "1_000_000", "1e+2", "0.7E-4j", "5J", ".5", "1.", "1.0.is_integer()"} {
		if err := pysource.CheckPythonSyntaxBatch(map[string][]byte{"a.py": []byte("value=" + n)}); err != nil {
			t.Errorf("%q: %v", n, err)
		}
	}
	for _, n := range []string{"0x", "0b203", "01", "1e", "1e-", "0o8", "1__0", "1_", "1.2.3", "0x1g"} {
		if err := pysource.CheckPythonSyntaxBatch(map[string][]byte{"a.py": []byte("value=" + n)}); err == nil {
			t.Errorf("accepted %q", n)
		}
	}
}

func TestReplacementFields(t *testing.T) {
	for _, source := range []string{
		"f'{}'", "f'}'", "f'{x+}'", "f'{x:{}}'", "f'{x:{'", "f'{x:'", "f'{(x}'", "f'{x!z}'", "f'{x!aa}'",
	} {
		if err := pysource.CheckPythonSyntaxBatch(map[string][]byte{"x.py": []byte(source)}); err == nil {
			t.Errorf("accepted %q", source)
		}
	}
	for _, test := range []struct {
		body string
		cc   int
	}{
		{"f'{{if x or y}} {table[\"x\"] if x else 1}'", 2},
		{"fr'{v:{w or 2}}'", 2},
		{"f'{(x != 2) and b=}'", 2},
		{"t'{x or y}'", 2},
		{"'{}'", 1},
		{"f'{ {1: 2} }'", 1},
	} {
		if cc, name := pysource.PeakFunctionCC("def f(): return " + test.body); cc != test.cc || name != "f" {
			t.Errorf("%s got cc=%d, fn=%s", test.body, cc, name)
		}
	}
}
