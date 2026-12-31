package pysource_test

import (
	"encoding/json"
	"os"
	"slices"
	"testing"

	"bbx-go/contracts/primitives/pysource"
)

func TestPythonSymbolsContract(t *testing.T) {
	data, err := os.ReadFile("../../../tests/fixtures/pysymbols.json")
	if err != nil {
		t.Fatal(err)
	}
	var samples struct {
		Cases []struct {
			Source  string
			Symbols []pysource.PythonSymbol
		}
	}
	if err = json.Unmarshal(data, &samples); err != nil || len(samples.Cases) == 0 {
		t.Fatalf("missing symbol cases: %v", err)
	}
	for _, sample := range samples.Cases {
		symbols, ok := pysource.PythonSymbols(sample.Source)
		if !ok || !slices.Equal(symbols, sample.Symbols) {
			t.Fatalf("%q got %+v want %+v", sample.Source, symbols, sample.Symbols)
		}
	}
	if symbols, ok := pysource.PythonSymbols("def bad("); ok || symbols != nil {
		t.Fatalf("bad parse returned %v %v", symbols, ok)
	}
	if symbols, ok := pysource.PythonSymbols("def f(): pass\x00"); ok || symbols != nil {
		t.Fatalf("NUL-bearing source returned %v %v", symbols, ok)
	}
	if symbols, ok := pysource.PythonSymbols("x = 1"); !ok || len(symbols) != 0 {
		t.Fatalf("empty parse returned %v %v", symbols, ok)
	}
}

func TestPythonBreadthAndExtent(t *testing.T) {
	const source = `@registered
class Outer:
    async def task(self):
        def local(): pass
        return local
    # trailing comment

def top():
    """doc
    string"""

if a:
    def left(): pass
elif b:
    def middle(): pass
else:
    def right(): pass
try:
    def inner(): pass
except Exception:
    def handler(): pass
`
	want := []pysource.PythonSymbol{
		{Name: "Outer", StartLine: 2, EndLine: 5},
		{Name: "top", StartLine: 8, EndLine: 10},
		{Name: "task", StartLine: 3, EndLine: 5},
		{Name: "left", StartLine: 13, EndLine: 13},
		{Name: "inner", StartLine: 19, EndLine: 19},
		{Name: "local", StartLine: 4, EndLine: 4},
		{Name: "middle", StartLine: 15, EndLine: 15},
		{Name: "right", StartLine: 17, EndLine: 17},
		{Name: "handler", StartLine: 21, EndLine: 21},
	}
	if symbols, ok := pysource.PythonSymbols(source); !ok || !slices.Equal(symbols, want) {
		t.Fatalf("got %+v, want %+v", symbols, want)
	}
}

func TestGenericDefinitionOutline(t *testing.T) {
	got, ok := pysource.PythonSymbols("def f[T](x: T) -> T:\n    return x\n")
	want := []pysource.PythonSymbol{{Name: "f", StartLine: 1, EndLine: 2}}
	if !ok || !slices.Equal(got, want) {
		t.Fatalf("generic declaration: got %+v, want %+v", got, want)
	}
}

func TestIdentifierSpelling(t *testing.T) {
	src := "class Ａ:\n    def Kelvin(self, cafe\u0301): return café\n"
	want := []pysource.PythonSymbol{{Name: "A", StartLine: 1, EndLine: 2}, {Name: "Kelvin", StartLine: 2, EndLine: 2}}
	got, ok := pysource.PythonSymbols(src)
	if !ok || !slices.Equal(got, want) {
		t.Fatalf("got %+v, want %+v", got, want)
	}
	if _, ok := pysource.PythonSymbols("def ＿bad(): pass"); ok {
		t.Fatal("normalized an invalid initial character")
	}
	if err := pysource.CheckPythonSyntaxBatch(map[string][]byte{"x.py": []byte("def f(): return g(K=1, K=2)")}); err == nil {
		t.Fatal("accepted duplicate normalized keyword")
	}
}
