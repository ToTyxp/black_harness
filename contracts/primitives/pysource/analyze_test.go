package pysource_test

import (
	"bytes"
	"encoding/json"
	"fmt"
	"os"
	"path"
	"strings"
	"testing"

	"bbx-go/contracts/primitives/pysource"
)

type syntaxExpectation struct {
	Path  string
	Valid *bool
	Line  int
	Error string
}

// Compare the complete public diagnostic to the original exception text.
// A raw NUL has no location. A decoder can report a filename with line zero.
func (c syntaxExpectation) check(t *testing.T, raw []byte) {
	t.Helper()
	if c.Path == "" || c.Valid == nil || *c.Valid != (c.Error == "") {
		t.Fatalf("incomplete or contradictory syntax fixture for %q", c.Path)
	}
	err := pysource.CheckPythonSyntaxBatch(map[string][]byte{c.Path: raw, "binary": {0xff}})
	if *c.Valid {
		if err != nil {
			t.Errorf("unexpected rejection: %v", err)
		}
		return
	}
	e, ok := err.(*pysource.SyntaxError)
	if !ok {
		t.Fatalf("expected syntax error %q, got %v", c.Error, err)
	}
	filename, message := c.Path, c.Error
	if bytes.IndexByte(raw, 0) >= 0 {
		filename = ""
	} else {
		suffix := fmt.Sprintf(" (%s, line %d)", path.Base(c.Path), c.Line)
		message, ok = strings.CutSuffix(c.Error, suffix)
		if !ok || message == "" {
			t.Fatalf("inconsistent frozen location for %s: %q", c.Path, c.Error)
		}
	}
	if e.Filename != filename || e.Line != c.Line || e.Message != message || e.Error() != c.Error {
		t.Errorf("got %#v (%q), want %s:%d (%q)", e, e.Error(), filename, c.Line, c.Error)
	}
}

type syntaxPopulation struct {
	accepted, rejected int
}

func (p *syntaxPopulation) record(c syntaxExpectation) {
	if c.Error == "" {
		p.accepted++
	} else {
		p.rejected++
	}
}

func TestPythonSourceContract(t *testing.T) {
	raw, err := os.ReadFile("../../../tests/fixtures/pysource.json")
	if err != nil {
		t.Fatal(err)
	}
	var samples struct {
		Cases []struct {
			syntaxExpectation
			Source, Function string
			CC               int
		}
		Encodings []struct {
			syntaxExpectation
			Bytes []byte
		}
	}
	if err = json.Unmarshal(raw, &samples); err != nil {
		t.Fatal(err)
	}
	var text, encoded syntaxPopulation
	for _, c := range samples.Cases {
		text.record(c.syntaxExpectation)
		t.Run(c.Path, func(t *testing.T) {
			c.check(t, []byte(c.Source))
			cc, fn := pysource.PeakFunctionCC(c.Source)
			if cc != c.CC || fn != c.Function {
				t.Errorf("peak %d in %q, want %d in %q", cc, fn, c.CC, c.Function)
			}
		})
	}
	for _, c := range samples.Encodings {
		encoded.record(c.syntaxExpectation)
		t.Run(c.Path, func(t *testing.T) {
			c.check(t, c.Bytes)
		})
	}
	// Check the independently frozen corpus even when a subtest filter is active.
	if want := (syntaxPopulation{accepted: 366, rejected: 313}); text != want {
		t.Errorf("text fixture entries: got %+v, want %+v", text, want)
	}
	if want := (syntaxPopulation{accepted: 510, rejected: 414}); encoded != want {
		t.Errorf("encoding fixture entries: got %+v, want %+v", encoded, want)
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
