// Package source validates the language, file roles and static process entry
// points of a candidate, including Go files excluded from the active build.
package source

import (
	"bytes"
	"crypto/sha256"
	"encoding/json"
	"fmt"
	"go/ast"
	"go/constant"
	"go/parser"
	"go/token"
	"go/types"
	"io/fs"
	"os"
	"path"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"unicode/utf8"
)

type rules struct {
	MaxBytes int64               `json:"max_file_bytes"`
	GoRoots  []string            `json:"go_roots"`
	Assets   map[string][]string `json:"assets"`
	Tools    []string            `json:"tools"`
}

// Check uses the caller's policy, not a configuration found in the candidate.
func Check(root string, policy []byte) error {
	var cfg struct {
		Source rules `json:"source"`
	}
	if err := json.Unmarshal(policy, &cfg); err != nil {
		return fmt.Errorf("check-policy.json: %w", err)
	}
	r := cfg.Source
	if r.MaxBytes <= 0 || len(r.GoRoots) == 0 || len(r.Assets) == 0 || len(r.Tools) == 0 {
		return fmt.Errorf("check-policy.json: incomplete source policy")
	}
	tree := os.DirFS(root)
	assets := 0
	err := fs.WalkDir(tree, ".", func(name string, entry fs.DirEntry, err error) error {
		if err != nil {
			return err
		}
		if entry.IsDir() {
			if name == ".git" {
				return fs.SkipDir
			}
			return nil
		}
		if !entry.Type().IsRegular() || !r.allowedPath(name) {
			return fmt.Errorf("%s: forbidden file or location", name)
		}
		if err := r.checkFile(tree, name); err != nil {
			return fmt.Errorf("%s: %w", name, err)
		}
		if isConductorPath(name) {
			assets++
		}
		return nil
	})
	// Historical trees may predate the plugin. Never admit a partial snapshot.
	if err == nil && assets != 0 && assets != len(conductorAssets) {
		return fmt.Errorf("boxes/conductor: incomplete snapshot (%d/%d files)", assets, len(conductorAssets))
	}
	return err
}

func (r rules) allowedPath(name string) bool {
	if isConductorPath(name) {
		return conductorAssets[name] != ""
	}
	if path.Ext(name) == ".go" {
		for _, root := range r.GoRoots {
			if strings.HasPrefix(name, root+"/") {
				return true
			}
		}
	}
	for _, asset := range r.Assets[path.Ext(name)] {
		if name == asset || strings.HasSuffix(asset, "/") && strings.HasPrefix(name, asset) {
			return true
		}
	}
	return false
}

// Only the project-level agents setting is a supported TOML asset.
var codexConfig = regexp.MustCompile(`^\s*\[agents\][ \t]*\r?\n\s*max_concurrent_threads_per_session[ \t]*=[ \t]*[1-9][0-9]*\s*$`)

func (r rules) checkFile(tree fs.FS, name string) error {
	info, err := fs.Stat(tree, name)
	if err != nil {
		return err
	}
	if info.Mode().Perm()&0111 != 0 {
		return fmt.Errorf("executable files are forbidden")
	}
	if info.Size() > r.MaxBytes {
		return fmt.Errorf("%d bytes exceeds limit %d", info.Size(), r.MaxBytes)
	}
	src, err := fs.ReadFile(tree, name)
	if err != nil {
		return err
	}
	if !utf8.Valid(src) || bytes.IndexByte(src, 0) >= 0 || hasShebang(string(src)) {
		return fmt.Errorf("binary or script content")
	}
	if want, ok := conductorAssets[name]; ok && fmt.Sprintf("%x", sha256.Sum256(src)) != want {
		return fmt.Errorf("content differs from frozen Conductor asset")
	}
	switch path.Ext(name) {
	case ".go":
		return r.checkGo(name, src)
	case ".json":
		if !json.Valid(src) {
			return fmt.Errorf("invalid JSON")
		}
	case ".toml":
		if !codexConfig.Match(src) {
			return fmt.Errorf("expected only the project agents setting")
		}
	}
	return nil
}

func hasShebang(text string) bool {
	interpreter, marker := strings.CutPrefix(strings.TrimSpace(strings.TrimPrefix(text, "\uFEFF")), "#!")
	return marker && interpreter != ""
}

// Process calls with runtime-computed names still need contract review.
func (r rules) checkGo(name string, src []byte) error {
	pos := token.NewFileSet()
	file, err := parser.ParseFile(pos, name, src, parser.SkipObjectResolution)
	if err != nil {
		return err
	}
	commands, err := processImports(file, pos)
	if err != nil {
		return err
	}
	// Go scans physical lines for directives, even within a raw string.
	for i, line := range strings.Split(string(src), "\n") {
		if strings.HasPrefix(line, "//go:generate ") || strings.HasPrefix(line, "//go:generate\t") {
			return fmt.Errorf("line %d: implicit generator entry point", i+1)
		}
	}
	// Collect constant values in this file without resolving imports or
	// running the package. Full package validation belongs to the build.
	values := types.Info{Types: map[ast.Expr]types.TypeAndValue{}}
	if len(commands) != 0 {
		config := types.Config{Error: func(error) {}}
		_, _ = config.Check(file.Name.Name, pos, []*ast.File{file}, &values)
	}
	dialog := approvedDialog(name, file, commands)
	testFile := strings.HasSuffix(name, "_test.go")
	// A test without a process launcher may hold inert rejection samples.
	checkDialog := !testFile || len(commands) != 0
	for node := range ast.Preorder(file) {
		switch n := node.(type) {
		case *ast.BasicLit:
			if n.Kind == token.STRING {
				value, _ := strconv.Unquote(n.Value)
				if !testFile && hasShebang(value) || checkDialog && !dialog.contains(n) && scriptEntry(value) {
					return fmt.Errorf("line %d: embedded script", pos.Position(n.Pos()).Line)
				}
			}
		case *ast.BinaryExpr:
			if v := values.Types[n].Value; v != nil && v.Kind() == constant.String && scriptEntry(constant.StringVal(v)) {
				return fmt.Errorf("line %d: computed script entry", pos.Position(n.Pos()).Line)
			}
		case *ast.CallExpr:
			index, ok := commands[astName(n.Fun)]
			if !ok || len(n.Args) <= index {
				continue
			}
			if dialog.contains(n) || allowedProductCall(name, n, values) {
				continue
			}
			if err := r.checkTool(n.Args[index], values, pos); err != nil {
				return err
			}
		case *ast.CompositeLit:
			if _, ok := commands[astName(n.Type)+"{Path}"]; !ok {
				continue
			}
			for _, element := range n.Elts {
				if field, ok := element.(*ast.KeyValueExpr); ok && astName(field.Key) == "Path" {
					if err := r.checkTool(field.Value, values, pos); err != nil {
						return err
					}
				}
			}
		}
	}
	return nil
}

// Map each imported launcher to the position of its executable argument.
func processImports(file *ast.File, pos *token.FileSet) (map[string]int, error) {
	commands := map[string]int{}
	for _, spec := range file.Imports {
		pkg, _ := strconv.Unquote(spec.Path.Value)
		alias := path.Base(pkg)
		if spec.Name != nil {
			alias = spec.Name.Name
		}
		prefix := ""
		if alias != "." {
			prefix = alias + "."
		}
		switch pkg {
		case "C":
			return nil, fmt.Errorf("line %d: cgo import", pos.Position(spec.Pos()).Line)
		case "os/exec":
			commands[prefix+"Command"] = 0
			commands[prefix+"CommandContext"] = 1
			commands[prefix+"Cmd{Path}"] = 0
		case "os":
			commands[prefix+"StartProcess"] = 0
		case "syscall", "golang.org/x/sys/unix":
			commands[prefix+"Exec"] = 0
			commands[prefix+"ForkExec"] = 0
			commands[prefix+"StartProcess"] = 0
		}
	}
	return commands, nil
}

func astName(expr ast.Expr) string {
	switch n := ast.Unparen(expr).(type) {
	case *ast.Ident:
		return n.Name
	case *ast.SelectorExpr:
		return astName(n.X) + "." + n.Sel.Name
	}
	return ""
}

func (r rules) checkTool(expr ast.Expr, values types.Info, pos *token.FileSet) error {
	if v := values.Types[expr].Value; v != nil && v.Kind() == constant.String {
		tool := constant.StringVal(v)
		if !slices.Contains(r.Tools, path.Base(tool)) || dialogLauncher.MatchString(tool) {
			return fmt.Errorf("line %d: unauthorized tool %q", pos.Position(expr.Pos()).Line, tool)
		}
	}
	return nil
}
