// Package inventory matches the candidate's Go sources to one native build.
package inventory

import (
	"bytes"
	"encoding/json"
	"fmt"
	"go/ast"
	"go/parser"
	"go/token"
	"io"
	"io/fs"
	"maps"
	"os"
	"os/exec"
	"path"
	"path/filepath"
	"slices"
	"strings"
)

// Package uses import paths, including for files in coverage profiles.
type Package struct {
	Path         string
	Files        []string // Every file with a function body needs a measured block.
	Declarations []string // No function bodies, so Go has nothing to instrument.
	Tests        []string
	Imports      []string // Direct imports in production, internal and external tests.
}

// List checks every Go file under absolute root against go list. A tree without
// Go sources returns an empty inventory, not a successful coverage result.
func List(root string, env []string) ([]Package, error) {
	files, err := sources(root)
	if err != nil || len(files) == 0 {
		return nil, err
	}
	const fields = "Dir,ImportPath,GoFiles,TestGoFiles,XTestGoFiles,Imports,TestImports,XTestImports"
	cmd := exec.Command("go", "list", "-json="+fields, "./...")
	cmd.Dir, cmd.Env = root, env
	out, err := cmd.Output()
	if err != nil {
		if exit, ok := err.(*exec.ExitError); ok {
			return nil, fmt.Errorf("go list: %w: %s", err, bytes.TrimSpace(exit.Stderr))
		}
		return nil, fmt.Errorf("go list: %w", err)
	}
	return match(root, files, out)
}

type kind int

const (
	implementation kind = iota
	declaration
	test
)

func sources(root string) (map[string]kind, error) {
	files := make(map[string]kind)
	err := fs.WalkDir(os.DirFS(root), ".", func(name string, d fs.DirEntry, err error) error {
		if err != nil {
			return err
		}
		if d.IsDir() {
			if name == ".git" {
				return fs.SkipDir
			}
			return nil
		}
		if d.Name() == "go.mod" && name != "go.mod" {
			return fmt.Errorf("%s: nested module", name)
		}
		if !strings.HasSuffix(name, ".go") {
			return nil
		}
		if !d.Type().IsRegular() {
			return fmt.Errorf("%s: not a regular Go source", name)
		}
		files[name], err = classify(filepath.Join(root, name))
		return err
	})
	return files, err
}

func classify(filename string) (kind, error) {
	f, err := parser.ParseFile(token.NewFileSet(), filename, nil, parser.SkipObjectResolution)
	if err != nil {
		return 0, err
	}
	if strings.HasSuffix(filename, "_test.go") {
		for _, decl := range f.Decls {
			if fn, ok := decl.(*ast.FuncDecl); ok && isEntryPoint(fn) {
				return 0, fmt.Errorf("%s: %s entry in test file", filename, fn.Name)
			}
		}
		return test, nil
	}
	for node := range ast.Preorder(f) {
		// Includes closures in package variable initializers.
		if _, ok := node.(*ast.BlockStmt); ok {
			return implementation, nil
		}
	}
	return declaration, nil
}

func isEntryPoint(fn *ast.FuncDecl) bool {
	return fn.Recv == nil && (fn.Name.Name == "main" || fn.Name.Name == "init")
}

func separateSuite(dir string) bool {
	return dir == "tests/integration" || dir == "tests/system"
}

// Consume each file exactly once, including external tests and suite files.
// Omitted packages, build tags and Go's directory exclusions leave leftovers.
func match(root string, files map[string]kind, output []byte) ([]Package, error) {
	var packages []Package
	dec := json.NewDecoder(bytes.NewReader(output))
	for {
		var list struct {
			Dir, ImportPath                    string
			GoFiles, TestGoFiles, XTestGoFiles []string
			Imports, TestImports, XTestImports []string
		}
		err := dec.Decode(&list)
		if err == io.EOF {
			break
		}
		if err != nil {
			return nil, fmt.Errorf("go list: %w", err)
		}
		dir, err := filepath.Rel(root, list.Dir)
		if err != nil {
			return nil, err
		}
		dir = filepath.ToSlash(dir)
		if separateSuite(dir) != (len(list.GoFiles) == 0) {
			return nil, fmt.Errorf("%s: only tests/integration and tests/system must contain tests alone", dir)
		}
		imports := slices.Concat(list.Imports, list.TestImports, list.XTestImports)
		slices.Sort(imports)
		pkg := Package{Path: list.ImportPath, Imports: slices.Compact(imports)}
		for _, base := range slices.Concat(list.GoFiles, list.TestGoFiles, list.XTestGoFiles) {
			name := path.Join(dir, base)
			k, ok := files[name]
			if !ok {
				return nil, fmt.Errorf("%s: unexpected or duplicate go list entry", name)
			}
			delete(files, name)
			file := path.Join(pkg.Path, base)
			switch k {
			case implementation:
				pkg.Files = append(pkg.Files, file)
			case declaration:
				pkg.Declarations = append(pkg.Declarations, file)
			case test:
				pkg.Tests = append(pkg.Tests, file)
			}
		}
		if !separateSuite(dir) {
			packages = append(packages, pkg)
		}
	}
	if len(files) != 0 {
		return nil, fmt.Errorf("not selected by this build: %s", strings.Join(slices.Sorted(maps.Keys(files)), ", "))
	}
	return packages, nil
}
