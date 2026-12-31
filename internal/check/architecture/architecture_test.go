package architecture_test

import (
	"os"
	"path/filepath"
	"strings"
	"testing"

	"bbx-go/internal/check/architecture"
)

func writeSource(t *testing.T, root, name, content string) {
	t.Helper()
	file := filepath.Join(root, name)
	if err := os.MkdirAll(filepath.Dir(file), 0755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(file, []byte(content), 0644); err != nil {
		t.Fatal(err)
	}
}

func TestAllowed(t *testing.T) {
	root := t.TempDir()
	for name, content := range map[string]string{
		".git/bbx/ignored.go": "not a source file",
		"docs/guide.md":       "architecture",
		"assembly/bind.go": `package assembly
import (
	"bbx-go/boxes/security_guard"
	"bbx-go/boxes/worktree_occ"
	"bbx-go/contracts/ports"
)
var _ ports.SecurityGuardPort = security_guard.New()
var _ ports.WorktreeOccPort = worktree_occ.New()`,
		"boxes/worktree_occ/model.go": `package worktree_occ
import ("bbx-go/contracts/cli"; "bbx-go/boxes/worktree_occ/state"; "bbx-go/vocab"; "golang.org/x/sys/unix")
type Handle struct{}
func (Handle) ScopeAtom() {}
func New() Handle { return Handle{} }`,
		"boxes/security_guard/model.go": "package security_guard\nfunc New() int {return 1}",
		"boxes/security_guard/state_test.go": `package security_guard_test
import ("testing"; "bbx-go/boxes/security_guard")`,
		"contracts/cli/a.go": `package cli; import "bbx-go/contracts/ports"`,
		"contracts/ports/a.go": `package ports
import "bbx-go/contracts/policies"
type SecurityGuardPort interface{}
type WorktreeOccPort interface{}
var _ SecurityGuardPort = 1`,
		"contracts/policies/a.go": `package policies; import "bbx-go/contracts/primitives"`,
		"contracts/primitives/path_rules.go": `package primitives
import ("strings"; "bbx-go/vocab")
type ScopeAtom string
const Limit = 1
func private() {}`,
		"contracts/primitives/a_test.go": "package primitives\nvar state int",
		"vocab/id.go": `package vocab
import ("fmt"; "errors"; "strings")
func ID(x string) string { return fmt.Sprintf("%s", strings.TrimSpace(x)) }`,
		"vocab/id_test.go":               `package vocab_test; import ("testing"; "bbx-go/vocab")`,
		"internal/check/sample/a.go":     "package sample",
		"cmd/bbx-check/run.go":           `package main; import "bbx-go/internal/check/sample"`,
		"tests/integration/port_test.go": `package integration; import ("bbx-go/assembly"; "bbx-go/internal/check/sample"; "bbx-go/contracts/ports")`,
		"tests/system/binary_test.go":    `package system; import "os/exec"`,
		"experiments/batch/main.go":      `package main; import ("bbx-go/assembly"; "bbx-go/contracts/ports")`,
	} {
		writeSource(t, root, name, content)
	}
	if err := architecture.Check(root); err != nil {
		t.Fatal(err)
	}
}

func TestForbidden(t *testing.T) {
	for _, tc := range []struct{ name, file, body, want string }{
		{"cross-box", "boxes/worktree_occ/a.go", `import "bbx-go/boxes/review_engine"`, "boxes/review_engine"},
		{"aliased raw literal", "boxes/security_guard/a.go", "import r `bbx-go/boxes/codex_runner/secret`", "codex_runner"},
		{"cross-box test", "boxes/review_engine/a_test.go", `import . "bbx-go/boxes/worktree_occ"`, "worktree_occ"},
		{"upwards", "boxes/agy_relay/a.go", `import "bbx-go/assembly"`, "assembly"},
		{"port to box", "contracts/ports/a.go", `import "bbx-go/boxes/fact_ledger"`, "fact_ledger"},
		{"port to cli", "contracts/ports/a_test.go", `import "bbx-go/contracts/cli"`, "contracts/cli"},
		{"policy to port", "contracts/policies/a.go", `import "bbx-go/contracts/ports"`, "contracts/ports"},
		{"primitive to policy", "contracts/primitives/a.go", `import "bbx-go/contracts/policies"`, "contracts/policies"},
		{"primitive external", "contracts/primitives/a.go", `import "golang.org/x/text/cases"`, "golang.org"},
		{"mutable state", "contracts/ports/a.go", "var (_, State = true, false)", "State"},
		{"vocab upwards", "vocab/a.go", `import "bbx-go/contracts/primitives"`, "primitives"},
		{"vocab external", "vocab/a.go", `import "golang.org/x/sys/unix"`, "unix"},
		{"filesystem", "vocab/a.go", `import _ "os"`, "os"},
		{"network", "vocab/a.go", `import "net/http"`, "net/http"},
		{"stdout", "vocab/a.go", `import f "fmt"; func x(){ f.Println("hello") }`, "fmt.Println"},
		{"dot", "vocab/a.go", `import . "fmt"`, "点导入"},
		{"builtin", "vocab/a.go", "func x(){ println(42) }", "I/O"},
		{"test api", "assembly/a.go", `import "testing/fstest"`, "testing/fstest"},
		{"product to tools", "assembly/a.go", `import "bbx-go/internal/check/coverage"`, "check/coverage"},
		{"product to tests", "assembly/a.go", `import "bbx-go/tests/integration"`, "tests/integration"},
		{"product to experiment", "assembly/a.go", `import "bbx-go/experiments/batch"`, "experiments"},
		{"unowned target", "assembly/a.go", `import "bbx-go/boxes/unknown"`, "unknown"},
		{"tool to product", "internal/check/observer/a.go", `import "bbx-go/assembly"`, "assembly"},
		{"system bypass", "tests/system/a_test.go", `import "bbx-go/internal/check/coverage"`, "check/coverage"},
		{"integration to box", "tests/integration/a_test.go", `import "bbx-go/boxes/agy_relay"`, "agy_relay"},
		{"experiment to box", "experiments/batch/main.go", `import "bbx-go/boxes/agy_relay"`, "agy_relay"},
		{"contract root", "contracts/a.go", "", "没有架构归属"},
		{"unknown box", "boxes/other/a.go", "", "没有架构归属"},
		{"rules only", "boxes/conductor/a.go", "", "没有架构归属"},
		{"syntax", "vocab/a.go", "func (", "expected"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			root := t.TempDir()
			writeSource(t, root, tc.file, "//go:build future\n\npackage sample\n"+tc.body+"\n")
			err := architecture.Check(root)
			if err == nil || !strings.Contains(err.Error(), tc.file) || !strings.Contains(err.Error(), tc.want) {
				t.Fatalf("want %q and %q in diagnostic, got %v", tc.file, tc.want, err)
			}
		})
	}
}

func TestPrimitiveOwnership(t *testing.T) {
	for _, duplicate := range []string{"assembly/a.go", "vocab/a.go", "contracts/primitives/other/a.go"} {
		t.Run(duplicate, func(t *testing.T) {
			root := t.TempDir()
			const original = "contracts/primitives/path_rules.go"
			const declaration = "package p\ntype ScopeAtom string"
			writeSource(t, root, original, declaration)
			writeSource(t, root, duplicate, declaration)
			err := architecture.Check(root)
			if err == nil || !strings.Contains(err.Error(), original) || !strings.Contains(err.Error(), duplicate) || !strings.Contains(err.Error(), "ScopeAtom") {
				t.Fatalf("want both owners and symbol, got %v", err)
			}
		})
	}
}

func TestUnreadableInputs(t *testing.T) {
	root := t.TempDir()
	if err := architecture.Check(filepath.Join(root, "absent")); err == nil || !strings.Contains(err.Error(), "absent") {
		t.Fatalf("missing root accepted: %v", err)
	}
	if err := os.Symlink("absent", filepath.Join(root, "link.go")); err != nil {
		t.Fatal(err)
	}
	if err := architecture.Check(root); err == nil || !strings.Contains(err.Error(), "link.go") {
		t.Fatalf("symlink accepted: %v", err)
	}
}
