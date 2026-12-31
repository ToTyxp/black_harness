// Package architecture enforces BBX module ownership on all source files,
// including imports in tests and files not selected by the current build.
package architecture

import (
	"fmt"
	"go/ast"
	"go/parser"
	"go/token"
	"io/fs"
	"os"
	"path"
	"path/filepath"
	"strconv"
	"strings"
)

type layer int

// Only the product layers are ordered. Tools and tests have explicit access.
const (
	unknown layer = iota
	vocab
	primitives
	policies
	ports
	cli
	box
	assembly
	checker
	integration
	system
	experiment
)

var owners = map[string]layer{
	"vocab": vocab, "contracts/primitives": primitives, "contracts/policies": policies,
	"contracts/ports": ports, "contracts/cli": cli,
	"boxes/agy_relay": box, "boxes/codex_runner": box, "boxes/fact_ledger": box,
	"boxes/review_engine": box, "boxes/security_guard": box, "boxes/worktree_occ": box,
	"assembly": assembly, "cmd/bbx-check": checker, "internal/check": checker,
	"tests/integration": integration, "tests/system": system, "experiments": experiment,
}

func owner(dir string) (string, layer) {
	first, rest, _ := strings.Cut(dir, "/")
	if l := owners[first]; l != unknown {
		return first, l
	}
	second, _, _ := strings.Cut(rest, "/")
	key := first + "/" + second
	return key, owners[key]
}

func canImportLocal(from, target string) bool {
	name, src := owner(from)
	other, dst := owner(target)
	switch src {
	case checker:
		return dst == checker
	case integration:
		return dst == checker || dst == assembly || dst >= vocab && dst <= cli
	case system:
		return false // Observe the deployed binary only.
	case experiment:
		return dst == experiment || dst == assembly || dst >= vocab && dst <= cli
	}
	if src == box && dst == box {
		return name == other
	}
	return dst != unknown && dst <= src
}

func canImport(dir, dependency string, test bool) bool {
	first, target, _ := strings.Cut(dependency, "/")
	if first == "bbx-go" {
		return canImportLocal(dir, target)
	}
	if first == "testing" {
		return test
	}
	_, src := owner(dir)
	if src == vocab {
		return purePackages[dependency]
	}
	return src != primitives || !strings.Contains(first, ".")
}

// The vocabulary only needs value operations. Formatters are checked separately.
var purePackages = map[string]bool{
	"bytes": true, "cmp": true, "encoding/hex": true, "encoding/base64": true,
	"errors": true, "fmt": true, "maps": true, "math": true, "math/big": true,
	"path": true, "regexp": true, "slices": true, "strconv": true, "strings": true,
	"unicode": true, "unicode/utf8": true, "unicode/utf16": true,
}

func checkVocab(fset *token.FileSet, file *ast.File, formatters map[string]bool) error {
	for node := range ast.Preorder(file) {
		switch n := node.(type) {
		case *ast.Ident:
			if n.Name == "print" || n.Name == "println" {
				return fmt.Errorf("%s: vocab 禁止 I/O (%s)", fset.Position(n.Pos()), n)
			}
		case *ast.SelectorExpr:
			id, ok := n.X.(*ast.Ident)
			if ok && formatters[id.Name] {
				switch n.Sel.Name {
				case "Sprint", "Sprintf", "Sprintln", "Errorf":
				default:
					return fmt.Errorf("%s: vocab 禁止 fmt.%s", fset.Position(n.Pos()), n.Sel)
				}
			}
		}
	}
	return nil
}

type declaration struct {
	layer layer
	pos   token.Position
}

// Go methods belong to their receiver and do not declare a package-level name.
func packageNames(d ast.Decl) (names []*ast.Ident, mutable bool) {
	switch decl := d.(type) {
	case *ast.FuncDecl:
		if decl.Recv == nil {
			names = append(names, decl.Name)
		}
	case *ast.GenDecl:
		mutable = decl.Tok == token.VAR
		for _, spec := range decl.Specs {
			switch s := spec.(type) {
			case *ast.TypeSpec:
				names = append(names, s.Name)
			case *ast.ValueSpec:
				names = append(names, s.Names...)
			}
		}
	}
	return names, mutable
}

// Primitive symbols have a single production owner, even across packages.
func checkDeclarations(fset *token.FileSet, file *ast.File, src layer, seen map[string]declaration) error {
	for _, d := range file.Decls {
		names, mutable := packageNames(d)
		for _, id := range names {
			if mutable && src >= primitives && src <= cli && id.Name != "_" {
				return fmt.Errorf("%s: 契约禁止可变全局变量 %s", fset.Position(id.Pos()), id)
			}
			if !id.IsExported() {
				continue
			}
			pos := fset.Position(id.Pos())
			if prev, ok := seen[id.Name]; ok && (prev.layer == primitives || src == primitives) {
				return fmt.Errorf("%s: 原语 %s 重复归属，已声明于 %s", pos, id, prev.pos)
			}
			seen[id.Name] = declaration{src, pos}
		}
	}
	return nil
}

func checkFile(root, name string, seen map[string]declaration) error {
	dir := path.Dir(name)
	_, src := owner(dir)
	if src == unknown {
		return fmt.Errorf("%s: Go 文件没有架构归属", name)
	}
	fset := token.NewFileSet()
	file, err := parser.ParseFile(fset, filepath.Join(root, name), nil, parser.SkipObjectResolution)
	if err != nil {
		return err
	}
	test := strings.HasSuffix(name, "_test.go")
	formatters := make(map[string]bool)
	for _, imp := range file.Imports {
		dep, _ := strconv.Unquote(imp.Path.Value) // Parsed Go string literal.
		if !canImport(dir, dep, test) {
			return fmt.Errorf("%s: %s 禁止导入 %q", fset.Position(imp.Pos()), dir, dep)
		}
		if src == vocab && dep == "fmt" {
			alias := "fmt"
			if imp.Name != nil {
				alias = imp.Name.Name
			}
			if alias == "." {
				return fmt.Errorf("%s: vocab 禁止点导入 fmt", fset.Position(imp.Pos()))
			}
			formatters[alias] = true
		}
	}
	if src == vocab {
		if err := checkVocab(fset, file, formatters); err != nil {
			return err
		}
	}
	if !test && src <= assembly {
		return checkDeclarations(fset, file, src, seen)
	}
	return nil
}

// Check validates architecture without loading or executing candidate packages.
func Check(root string) error {
	seen := make(map[string]declaration)
	return fs.WalkDir(os.DirFS(root), ".", func(name string, entry fs.DirEntry, err error) error {
		if err != nil {
			return fmt.Errorf("%s: %w", root, err)
		}
		if name == ".git" {
			return fs.SkipDir
		}
		if entry.IsDir() || !strings.HasSuffix(name, ".go") {
			return nil
		}
		if !entry.Type().IsRegular() {
			return fmt.Errorf("%s: Go 源码必须是普通文件", name)
		}
		return checkFile(root, name, seen)
	})
}
