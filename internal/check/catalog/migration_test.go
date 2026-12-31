package catalog

import (
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

const (
	contractFile = "vocab/ids_test.go"
	unitSource   = `package vocab_test
import tt "testing"
import "bbx-go/vocab"
func TestIDs(t *tt.T) { if vocab.ID("x") != "id:x" { t.Error("ids") } }
`
	integrationSource = `package integration
import "testing"
import "bbx-go/vocab"
func TestIDs(t *testing.T) { if vocab.ID("abc") != "id:abc" { t.Error("ids") } }
`
)

func sampleTree(t *testing.T) string {
	t.Helper()
	root := t.TempDir()
	register(t, root)
	write(t, root, "docs/architecture.md", "assembly boxes contracts vocab")
	write(t, root, "docs/migration.md", baseline)
	write(t, root, "vocab/ids.go", `package vocab
func ID(v string) string { return "id:" + v }`)
	write(t, root, contractFile, unitSource)
	return root
}

func sampleRecord(t *testing.T, root, id string) registration {
	t.Helper()
	r := registration{
		Package: "vocab", Suite: "cli-and-protocol", Source: []string{"vocab/ids.py"},
		Contract: "TestIDs", Integration: "tests/integration/" + id + "_test.go",
		Fixture: "tests/fixtures/" + id + ".json",
	}
	write(t, root, r.Fixture, `{"baseline":"`+baseline+`","cases":[{"id":"abc"}]}`)
	write(t, root, r.Integration, strings.ReplaceAll(integrationSource, "TestIDs", "TestIDs"+id))
	record(t, root, id, r)
	return r
}

func record(t *testing.T, root, id string, r registration) {
	t.Helper()
	data, err := json.Marshal(r)
	if err != nil {
		t.Fatal(err)
	}
	write(t, root, migrationDir+"/"+id+".json", string(data))
}

func TestContractOwnership(t *testing.T) {
	root := sampleTree(t)
	expectError(t, root, "vocab: 待迁移")
	sampleRecord(t, root, "ids")
	if err := Check(root); err != nil {
		t.Fatal(err)
	}
	r := sampleRecord(t, root, "ids_v2")
	expectError(t, root, "duplicate contract")
	r.Contract = "TestMoreIDs"
	record(t, root, "ids_v2", r)
	expectError(t, root, "TestMoreIDs")
	write(t, root, "vocab/more_test.go", strings.ReplaceAll(unitSource, "TestIDs", r.Contract))
	if err := Check(root); err != nil {
		t.Fatal(err)
	}
	write(t, root, "tests/fixtures/orphan.json", "{}")
	expectError(t, root, "orphan.json: 待迁移")
}

func TestBadRegistration(t *testing.T) {
	root := sampleTree(t)
	for _, test := range []struct {
		name, want string
		change     func(*registration)
	}{
		{"unknown suite", "product suite", func(r *registration) { r.Suite = "unknown" }},
		{"external suite", "product suite", func(r *registration) { r.Suite = "observer-node" }},
		{"fence suite", "product suite", func(r *registration) { r.Suite = "repo-fences" }},
		{"source omitted", "source", func(r *registration) { r.Source = nil }},
		{"duplicate source", "duplicate baseline", func(r *registration) { r.Source = append(r.Source, r.Source[0]) }},
		{"source escape", "invalid", func(r *registration) { r.Source[0] = "vocab/../ids.py" }},
		{"deleted package", "no product package", func(r *registration) { r.Package = "boxes/unknown" }},
		{"wrong fixture", "paths", func(r *registration) { r.Fixture = "../ids.json" }},
		{"wrong integration", "paths", func(r *registration) { r.Integration = "tests/integration/other_test.go" }},
		{"test omitted", "one runnable", func(r *registration) { r.Contract = "" }},
	} {
		t.Run(test.name, func(t *testing.T) {
			r := sampleRecord(t, root, "ids")
			test.change(&r)
			record(t, root, "ids", r)
			expectError(t, root, test.want)
		})
	}
	write(t, root, migrationDir+"/ids.json", `{"passed":true}`)
	expectError(t, root, "unknown field")
	write(t, root, migrationDir+"/Bad.json", "{}")
	expectError(t, root, "<id>")
	var r registration
	if err := r.read(root, "missing.json"); !os.IsNotExist(err) {
		t.Fatalf("missing record: %v", err)
	}
}

func TestMissingAndInactiveEvidence(t *testing.T) {
	for _, test := range []struct{ name, path, contents, want string }{
		{"no fixture", "tests/fixtures/ids.json", "", "ids.json"},
		{"no cases", "tests/fixtures/ids.json", `{"baseline":"` + baseline + `","cases":[]}`, "nonempty cases"},
		{"wrong baseline", "tests/fixtures/ids.json", `{"baseline":"main","cases":[1]}`, "baseline"},
		{"missing code", "vocab/ids.go", "", "missing active Go package"},
		{"missing test", contractFile, "", "one runnable contract"},
		{"inactive contract", contractFile, "//go:build cgo\n\n" + unitSource, "one runnable contract"},
		{"duplicate test", "vocab/other_test.go", unitSource, "got 2"},
		{"invalid body", contractFile, unitSource + "!", "ids_test.go"},
		{"non-test", contractFile, strings.Replace(unitSource, "*tt.T", "tt.T", 1), "one runnable contract"},
		{"wrong type", contractFile, strings.Replace(unitSource, "*tt.T", "*T", 1), "one runnable contract"},
		{"missing integration", "tests/integration/ids_test.go", "", "active integration"},
		{"excluded integration", "tests/integration/ids_test.go", "//go:build cgo\n\n" + integrationSource, "active integration"},
		{"malformed integration", "tests/integration/ids_test.go", integrationSource + "!", "ids_test.go"},
		{"external integration", "tests/integration/ids_test.go", "package integration_test", "expected package integration"},
		{"empty integration", "tests/integration/ids_test.go", `package integration
import "testing"
func TestFake(t *testing.T) {}
func Testhelper(t *testing.T) { t.Fail() }
func (r T) TestMethod(t *testing.T) { t.Fail() }
func TestMain(m *testing.M) { m.Run() }`, "no runnable integration test"},
	} {
		t.Run(test.name, func(t *testing.T) {
			root := sampleTree(t)
			sampleRecord(t, root, "ids")
			if test.contents != "" {
				write(t, root, test.path, test.contents)
			} else if err := os.Remove(filepath.Join(root, test.path)); err != nil {
				t.Fatal(err)
			}
			expectError(t, root, test.want)
		})
	}
}
