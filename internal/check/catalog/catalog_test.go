package catalog

import (
	"encoding/json"
	"errors"
	"io/fs"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
)

func write(t *testing.T, root, path, contents string) {
	t.Helper()
	name := filepath.Join(root, path)
	if err := os.MkdirAll(filepath.Dir(name), 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(name, []byte(contents), 0600); err != nil {
		t.Fatal(err)
	}
}

func register(t *testing.T, root string) []byte {
	t.Helper()
	data, err := os.ReadFile(filepath.Join("../../..", manifest))
	if err != nil {
		t.Fatal(err)
	}
	write(t, root, manifest, string(data))
	return data
}

func expectError(t *testing.T, root, want string) {
	t.Helper()
	if err := Check(root); err == nil || !strings.Contains(err.Error(), want) {
		t.Fatalf("Check() = %v, want error containing %q", err, want)
	}
}

func TestFrozenInventory(t *testing.T) {
	root := t.TempDir()
	expectError(t, root, "suites.json")
	original := register(t, root)
	for input, want := range map[string]string{
		"[": manifest, "{} {}": "one manifest", `{"passed":true}`: "unknown field",
	} {
		write(t, root, manifest, input)
		expectError(t, root, want)
	}
	for _, test := range []struct {
		name, want string
		change     func(*catalog)
	}{
		{"floating", baseline, func(c *catalog) { c.Baseline = "main" }},
		{"missing check", "checks: missing check_fast", func(c *catalog) {
			c.Checks = slices.DeleteFunc(c.Checks, func(s scenario) bool { return s.ID == "check_fast" })
		}},
		{"missing suite", "suites: missing dirty-rollback", func(c *catalog) {
			c.Suites = slices.DeleteFunc(c.Suites, func(s scenario) bool { return s.ID == "dirty-rollback" })
		}},
		{"duplicate", "duplicate", func(c *catalog) { c.Checks[0] = c.Checks[1] }},
		{"unknown", "unknown baseline ID", func(c *catalog) { c.Checks[0].ID = "extra_check" }},
		{"owner", "require owner", func(c *catalog) { c.Checks[0].Owner = " " }},
		{"invalid gate", "require owner", func(c *catalog) { c.Checks[0].Gate = "maybe" }},
		{"no evidence", "require owner", func(c *catalog) { c.Suites[0].Evidence = "" }},
		{"unverified claim", "approved exclusions", func(c *catalog) { c.Suites[0].State = "已通过" }},
		{"retired whole", "dirty-rollback", func(c *catalog) { suite(t, c, "dirty-rollback").State = "退役" }},
		{"expanded cut", "occ-gc", func(c *catalog) { suite(t, c, "occ-gc").Retire = "全部回收" }},
		{"observer moved", "observer-node", func(c *catalog) { suite(t, c, "observer-node").State = "待迁移" }},
	} {
		var c catalog
		if err := json.Unmarshal(original, &c); err != nil {
			t.Fatal(err)
		}
		test.change(&c)
		t.Run(test.name, func(t *testing.T) {
			changed, err := json.Marshal(c)
			if err != nil {
				t.Fatal(err)
			}
			write(t, root, manifest, string(changed))
			expectError(t, root, test.want)
		})
	}
}

func suite(t *testing.T, c *catalog, name string) *scenario {
	t.Helper()
	for i := range c.Suites {
		if c.Suites[i].ID == name {
			return &c.Suites[i]
		}
	}
	t.Fatalf("missing %s", name)
	return nil
}

func TestDocsAndOwnership(t *testing.T) {
	root := t.TempDir()
	register(t, root)
	expectError(t, root, "docs/migration.md")
	write(t, root, "docs/migration.md", "main")
	expectError(t, root, baseline)
	write(t, root, "docs/migration.md", baseline)
	expectError(t, root, "docs/architecture.md")
	write(t, root, "docs/architecture.md", "assembly boxes contracts")
	expectError(t, root, "missing vocab")
	write(t, root, "docs/architecture.md", "assembly boxes contracts vocab")
	for _, name := range []string{
		".git/tmp/unowned_test.go", "internal/check/x/check_test.go",
		"cmd/bbx-check/main_test.go", "experiments/timing/run_test.go",
		"tests/integration/sample_test.go", "tests/system/sample_test.go",
	} {
		write(t, root, name, "package tests")
	}
	if err := Check(root); err != nil {
		t.Fatal(err)
	}
	write(t, root, "tests/system/nested/unclaimed_test.go", "package tests")
	expectError(t, root, "no test owner")
	if err := os.Remove(filepath.Join(root, "tests/system/nested/unclaimed_test.go")); err != nil {
		t.Fatal(err)
	}
	write(t, root, "boxes/security_guard/entry.go", "package guard")
	expectError(t, root, "待迁移")
}

func TestWalkFailure(t *testing.T) {
	var tree migrationTree
	if err := tree.checkOwnership("tests", nil, fs.ErrPermission); !errors.Is(err, fs.ErrPermission) {
		t.Fatalf("got %v, want permission error", err)
	}
}
