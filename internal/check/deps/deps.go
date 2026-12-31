// Package deps checks source imports and the build graph selected by Go.
package deps

import (
	"bytes"
	"encoding/json"
	"fmt"
	"go/parser"
	"go/token"
	"io"
	"io/fs"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
)

type policy struct {
	Module   string
	External map[string][]string
}

type module struct {
	Path    string
	Main    bool
	Replace *module
}

// Check needs the isolated Go environment of a normal (non-race) build.
func Check(root string, policyJSON []byte, env []string) error {
	var config struct{ Deps policy }
	if err := json.Unmarshal(policyJSON, &config); err != nil {
		return fmt.Errorf("check-policy.json: %w", err)
	}
	p := config.Deps
	if p.Module == "" || p.External == nil {
		return fmt.Errorf("check-policy.json: missing deps.module or deps.external")
	}
	if !cgoDisabled(env) {
		return fmt.Errorf("dependency checks require CGO_ENABLED=0")
	}
	run := func(args ...string) ([]byte, error) {
		cmd := exec.Command("go", args...)
		cmd.Dir, cmd.Env = root, env
		var stderr bytes.Buffer
		cmd.Stderr = &stderr
		data, err := cmd.Output()
		if err != nil {
			return nil, fmt.Errorf("go %s: %w: %s", strings.Join(args, " "), err, stderr.String())
		}
		return data, nil
	}
	// Inspect the manifest before resolving anything outside the standard library.
	manifest, err := run("mod", "edit", "-json", "go.mod")
	if err != nil {
		return err
	}
	graphArgs, err := p.graphArgs(manifest)
	if err != nil {
		return err
	}
	std, err := run("list", "std")
	if err != nil {
		return err
	}
	if err := p.checkImports(root, std); err != nil {
		return err
	}
	graph, err := run(graphArgs...)
	if err != nil {
		return err
	}
	return p.checkGraph(graph)
}

func cgoDisabled(env []string) bool {
	// exec.Cmd uses the last value for a repeated key.
	for i := len(env) - 1; i >= 0; i-- {
		if value, ok := strings.CutPrefix(env[i], "CGO_ENABLED="); ok {
			return value == "0"
		}
	}
	return false
}

func (p policy) graphArgs(data []byte) ([]string, error) {
	var file struct {
		Module        module
		Require, Tool []module
		Replace       []json.RawMessage
	}
	if err := json.Unmarshal(data, &file); err != nil {
		return nil, fmt.Errorf("go.mod metadata: %w", err)
	}
	if file.Module.Path != p.Module || len(file.Replace) != 0 {
		return nil, fmt.Errorf("go.mod: expected module %s with no replace directives", p.Module)
	}
	for _, dep := range file.Require {
		if _, ok := p.External[dep.Path]; !ok {
			return nil, fmt.Errorf("go.mod: unapproved module %q", dep.Path)
		}
	}
	args := []string{"list", "-deps", "-test", "-json=ImportPath,Standard,Module,CgoFiles", "--", "./..."}
	for _, tool := range file.Tool {
		args = append(args, tool.Path)
	}
	return args, nil
}

func allowedPath(path string, patterns []string) bool {
	for _, pattern := range patterns {
		base, subtree := strings.CutSuffix(pattern, "/...")
		if path == base || subtree && strings.HasPrefix(path, base+"/") {
			return true
		}
	}
	return false
}

func (p policy) allowsImport(path string, std map[string]bool) bool {
	if !fs.ValidPath(path) {
		return false
	}
	if std[path] || path == p.Module || strings.HasPrefix(path, p.Module+"/") {
		return true
	}
	for _, patterns := range p.External {
		if allowedPath(path, patterns) {
			return true
		}
	}
	return false
}

// Inspect tests and inactive files too. Go list only reports the current target.
func (p policy) checkImports(root string, standard []byte) error {
	std := make(map[string]bool)
	for _, path := range strings.Fields(string(standard)) {
		if !strings.HasPrefix(path, "vendor/") {
			std[path] = true
		}
	}
	return filepath.WalkDir(root, func(path string, entry fs.DirEntry, err error) error {
		if err != nil {
			return err
		}
		if entry.IsDir() && path == filepath.Join(root, ".git") {
			return fs.SkipDir
		}
		if entry.IsDir() || !strings.HasSuffix(path, ".go") {
			return nil
		}
		files := token.NewFileSet()
		file, err := parser.ParseFile(files, path, nil, parser.ImportsOnly|parser.SkipObjectResolution)
		if err != nil {
			return err
		}
		for _, spec := range file.Imports {
			name, _ := strconv.Unquote(spec.Path.Value) // validated string literal
			if !p.allowsImport(name, std) {
				return fmt.Errorf("%s: unapproved import %q", files.Position(spec.Pos()), name)
			}
		}
		return nil
	})
}

func (p policy) checkGraph(data []byte) error {
	dec := json.NewDecoder(bytes.NewReader(data))
	for n := 0; ; n++ {
		var pkg struct {
			ImportPath string
			Standard   bool
			Module     module
			CgoFiles   []string
		}
		err := dec.Decode(&pkg)
		if err == io.EOF {
			if n == 0 {
				return fmt.Errorf("go list: empty dependency graph")
			}
			return nil
		}
		if err != nil {
			return fmt.Errorf("go list: %w", err)
		}
		if len(pkg.CgoFiles) > 0 || pkg.Module.Replace != nil {
			return fmt.Errorf("go list: %q uses CGO or a replaced module", pkg.ImportPath)
		}
		if pkg.Standard || pkg.Module.Main && pkg.Module.Path == p.Module {
			continue
		}
		// Test variants are printed as "pkg [other.test]".
		path, _, _ := strings.Cut(pkg.ImportPath, " [")
		if !allowedPath(path, p.External[pkg.Module.Path]) {
			return fmt.Errorf("go list: unapproved dependency %q from module %q", pkg.ImportPath, pkg.Module.Path)
		}
	}
}
