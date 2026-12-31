package catalog

import (
	"bytes"
	"encoding/json"
	"fmt"
	"go/ast"
	"go/build"
	"go/parser"
	"go/token"
	"io"
	"io/fs"
	"maps"
	"os"
	"path"
	"path/filepath"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"unicode"
	"unicode/utf8"
)

const (
	fixtureDir   = "tests/fixtures"
	migrationDir = fixtureDir + "/migration"
)

var recordPath = regexp.MustCompile("^" + migrationDir + "/([a-z0-9_]+)\\.json$")

type registration struct {
	Package     string   `json:"package"`
	Suite       string   `json:"suite"`
	Source      []string `json:"source"`
	Fixture     string   `json:"fixture"`
	Contract    string   `json:"contract"`
	Integration string   `json:"integration"`
}

// A package may deliver several contracts. Registration links the artifacts;
// only the unit and integration runners establish that the tests passed.
type migrationTree struct {
	records            []string
	packages, fixtures map[string]bool
	units              map[string]registration
}

func productPath(name string) bool {
	top, _, _ := strings.Cut(name, "/")
	switch top {
	case "assembly", "boxes", "contracts", "vocab":
		return true
	}
	return false
}

func (tree migrationTree) checkRegistrations(root string) error {
	owners := make(map[string]string)
	for _, name := range tree.records {
		match := recordPath.FindStringSubmatch(name)
		if match == nil {
			return fmt.Errorf("%s: expected %s/<id>.json", name, migrationDir)
		}
		var r registration
		if err := r.read(root, name); err != nil {
			return fmt.Errorf("%s: %w", name, err)
		}
		if err := tree.verify(root, match[1], r); err != nil {
			return fmt.Errorf("%s: %w", name, err)
		}
		key := r.Package + ":" + r.Contract
		if prior := owners[key]; prior != "" {
			return fmt.Errorf("%s: duplicate contract %s registered in %s", name, key, prior)
		}
		owners[key] = name
		tree.units[match[1]] = r
		tree.packages[r.Package] = true
		tree.fixtures[r.Fixture] = true
	}
	for _, paths := range []map[string]bool{tree.packages, tree.fixtures} {
		for _, name := range slices.Sorted(maps.Keys(paths)) {
			if !paths[name] {
				return fmt.Errorf("%s: 待迁移 — missing registration in %s", name, migrationDir)
			}
		}
	}
	return nil
}

func (r *registration) read(root, name string) error {
	data, err := os.ReadFile(filepath.Join(root, name))
	if err != nil {
		return err
	}
	dec := json.NewDecoder(bytes.NewReader(data))
	dec.DisallowUnknownFields()
	if err := dec.Decode(r); err != nil {
		return err
	}
	if dec.Decode(new(any)) != io.EOF || len(r.Source) == 0 || suites[r.Suite] != pending {
		return fmt.Errorf("expected one record with source and an applicable product suite, got %q", r.Suite)
	}
	seen := make(map[string]bool)
	for _, source := range r.Source {
		if !fs.ValidPath(source) || strings.Contains(source, "\\") || !productPath(source) || path.Ext(source) == "" || seen[source] {
			return fmt.Errorf("invalid or duplicate baseline source %q", source)
		}
		seen[source] = true
	}
	return nil
}

func (tree migrationTree) verify(root, id string, r registration) error {
	if _, found := tree.packages[r.Package]; !found {
		return fmt.Errorf("no product package %q", r.Package)
	}
	if r.Fixture != fixtureDir+"/"+id+".json" || r.Integration != "tests/integration/"+id+"_test.go" {
		return fmt.Errorf("fixture and integration paths must match %q", id)
	}
	if err := checkFixture(root, r.Fixture); err != nil {
		return err
	}
	if err := checkTest(root, r.Package, r.Contract); err != nil {
		return err
	}
	dir, file := filepath.Split(filepath.Join(root, r.Integration))
	ctx := build.Default
	ctx.CgoEnabled = false
	if ok, err := ctx.MatchFile(dir, file); err != nil || !ok {
		return fmt.Errorf("%s: expected active integration test (match=%t, error=%v)", r.Integration, ok, err)
	}
	names, err := runnableTests(filepath.Join(dir, file), "integration")
	if err != nil {
		return err
	}
	if len(names) == 0 {
		return fmt.Errorf("%s: no runnable integration test", r.Integration)
	}
	return nil
}

func checkFixture(root, name string) error {
	raw, err := os.ReadFile(filepath.Join(root, name))
	if err != nil {
		return err
	}
	var sample struct {
		Baseline string
		Cases    []json.RawMessage
	}
	if err := json.Unmarshal(raw, &sample); err != nil || sample.Baseline != baseline || len(sample.Cases) == 0 {
		return fmt.Errorf("%s: expected baseline %s and nonempty cases", name, baseline)
	}
	return nil
}

func checkTest(root, relative, test string) error {
	dir := filepath.Join(root, relative)
	ctx := build.Default
	ctx.CgoEnabled = false
	pkg, err := ctx.ImportDir(dir, 0)
	if err != nil || len(pkg.GoFiles) == 0 && relative != "tests/system" && relative != "tests/integration" {
		return fmt.Errorf("%s: missing active Go package (error=%v)", relative, err)
	}
	count := 0
	for _, file := range slices.Concat(pkg.TestGoFiles, pkg.XTestGoFiles) {
		names, err := runnableTests(filepath.Join(dir, file), "")
		if err != nil {
			return err
		}
		for _, name := range names {
			if name == test {
				count++
			}
		}
	}
	if count != 1 {
		return fmt.Errorf("%s: expected one runnable contract %q, got %d", relative, test, count)
	}
	return nil
}

func runnableTests(name, wantPackage string) ([]string, error) {
	f, err := parser.ParseFile(token.NewFileSet(), name, nil, parser.SkipObjectResolution)
	if err != nil {
		return nil, err
	}
	if wantPackage != "" && f.Name.Name != wantPackage {
		return nil, fmt.Errorf("%s: expected package %s", name, wantPackage)
	}
	alias := ""
	for _, spec := range f.Imports {
		if pkg, _ := strconv.Unquote(spec.Path.Value); pkg == "testing" {
			alias = pkg
			if spec.Name != nil {
				alias = spec.Name.Name
			}
		}
	}
	var names []string
	for _, d := range f.Decls {
		if fn, ok := d.(*ast.FuncDecl); ok && isTest(fn, alias) {
			names = append(names, fn.Name.Name)
		}
	}
	return names, nil
}

func isTest(fn *ast.FuncDecl, alias string) bool {
	suffix, test := strings.CutPrefix(fn.Name.Name, "Test")
	first, _ := utf8.DecodeRuneInString(suffix)
	if !test || unicode.IsLower(first) || fn.Recv != nil || fn.Type.TypeParams != nil ||
		fn.Type.Results.NumFields() != 0 || fn.Type.Params.NumFields() != 1 ||
		fn.Body == nil || len(fn.Body.List) == 0 {
		return false
	}
	ptr, ok := fn.Type.Params.List[0].Type.(*ast.StarExpr)
	if !ok {
		return false
	}
	sel, ok := ptr.X.(*ast.SelectorExpr)
	if !ok {
		return false
	}
	pkg, ok := sel.X.(*ast.Ident)
	return ok && pkg.Name == alias && sel.Sel.Name == "T"
}
