package catalog

import (
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func catalogBytes(t *testing.T, c catalog) []byte {
	t.Helper()
	b, err := json.Marshal(c)
	if err != nil {
		t.Fatal(err)
	}
	return b
}

func activatedCatalog(t *testing.T, root string) catalog {
	t.Helper()
	var c catalog
	if err := json.Unmarshal(register(t, root), &c); err != nil {
		t.Fatal(err)
	}
	c.Version = activeVersion
	for _, entries := range [][]scenario{c.Checks, c.Suites} {
		for i := range entries {
			s := &entries[i]
			want := obligations[s.ID]
			s.State = "已启用"
			s.Required = []string{want.required}
			s.Release = nil
			s.External = nil
			if want.release != "" {
				s.Release = []string{want.release}
				s.State = "分项启用"
			}
			if want.external != "" {
				s.External = []string{want.external}
			}
			if s.ID == "observer-node" {
				s.State = "原仓待验"
			}
		}
	}
	return c
}

func checkReason(t *testing.T, err error, contains string) {
	t.Helper()
	if err == nil || !strings.Contains(err.Error(), contains) {
		t.Fatalf("expected error containing %q, got %v", contains, err)
	}
}

func TestActivationCheckpoints(t *testing.T) {
	root := sampleTree(t)
	sampleRecord(t, root, "ids")
	c := activatedCatalog(t, root)
	write(t, root, manifest, string(catalogBytes(t, c)))
	// A per-unit commit never depends on the rest of the migration.
	if err := Check(root); err != nil {
		t.Fatal(err)
	}
	checkReason(t, CheckMerge(root), "missing tests/fixtures/migration/grammar.json")
	checkReason(t, CheckRelease(root), "observer-node")
	c.Version = 9
	write(t, root, manifest, string(catalogBytes(t, c)))
	expectError(t, root, "unknown activation_version")
	// The same checkout still replays as a pre-activation tree under Check.
	c.Version = 0
	for _, entries := range [][]scenario{c.Checks, c.Suites} {
		for i := range entries {
			s := &entries[i]
			s.State = checks[s.ID] + suites[s.ID]
			s.Required = nil
			s.Release = nil
			s.External = nil
		}
	}
	write(t, root, manifest, string(catalogBytes(t, c)))
	if err := Check(root); err != nil {
		t.Fatal(err)
	}
	checkReason(t, CheckMerge(root), "activation_version=1")
	checkReason(t, CheckRelease(root), "activation_version=1")
}

func TestActivationNamedEntries(t *testing.T) {
	root := t.TempDir()
	s := scenario{ID: "cli-and-protocol", Required: []string{"@grammar"}, Release: []string{"tests/system:TestBBXCLIProcess", "@receipt"}, External: []string{"python-baseline"}}
	units := map[string]registration{"grammar": {Suite: s.ID}}
	if err := s.bind(root, units, merge); err != nil {
		t.Fatal(err)
	}
	checkReason(t, s.bind(root, units, release), "tests/system")
	file := "tests/system/cli_test.go"
	source := `package system_test
import "testing"
func TestBBXCLIProcess(t *testing.T) { t.Log("process") }
`
	write(t, root, file, "//go:build cgo\n\n"+source)
	if err := s.bind(root, units, release); err == nil {
		t.Fatal("CGO-only system test accepted")
	}
	write(t, root, file, strings.ReplaceAll(source, "TestBBXCLIProcess", "TestOther"))
	checkReason(t, s.bind(root, units, release), "TestBBXCLIProcess")
	write(t, root, file, source)
	checkReason(t, s.bind(root, units, release), "receipt.json")
	units["receipt"] = registration{Suite: "security-guard"}
	checkReason(t, s.bind(root, units, merge), "belongs to security-guard")
	units["receipt"] = registration{Suite: s.ID}
	if err := s.bind(root, units, release); err != nil {
		t.Fatal(err)
	}
	if err := os.Remove(filepath.Join(root, file)); err != nil {
		t.Fatal(err)
	}
	checkReason(t, s.bind(root, units, release), "tests/system")
	s.External = nil
	checkReason(t, s.bind(root, units, merge), "external responsibility")
	s.Release = nil
	checkReason(t, s.bind(root, units, merge), "release entry")
	s.Required = nil
	checkReason(t, s.bind(root, units, merge), "required entry")
}

func TestActivationSelectors(t *testing.T) {
	root := t.TempDir()
	write(t, root, "cmd/bbx-check/main.go", "package main")
	write(t, root, "cmd/bbx-check/main_test.go", `package main
import "testing"
func TestFast(t *testing.T){t.Log("fast")}
`)
	for _, bad := range []string{"../cmd:TestOther", "cmd/bbx-check:helper", "tests/system:Test.bad", "@../outside", "cmd/bbx-check:TestFast"} {
		s := scenario{ID: "check_fast", Required: []string{"cmd/bbx-check:TestFast", bad}}
		if err := s.bind(root, nil, merge); err == nil {
			t.Fatalf("invalid selector accepted %q", bad)
		}
	}
}

func TestActivationTransition(t *testing.T) {
	prior := scenario{ID: "codex-runner", Owner: "boxes/codex_runner", Gate: "integration", Required: []string{"@runnerdefaults"}, Release: []string{"@runnerrun"}, External: []string{"real-agent"}}
	c := catalog{Version: activeVersion, Suites: []scenario{prior}}
	current := catalogBytes(t, c)
	old := catalogBytes(t, catalog{Suites: []scenario{{ID: prior.ID, Owner: prior.Owner, Gate: prior.Gate}}})
	for _, pair := range [][2][]byte{{nil, old}, {old, old}, {old, current}, {current, current}} {
		if err := CheckTransition(pair[0], pair[1]); err != nil {
			t.Fatal(err)
		}
	}
	checkReason(t, CheckTransition([]byte("{"), current), "parent")
	checkReason(t, CheckTransition(current, old), "activation_version")
	checkReason(t, CheckTransition(current, nil), "activation_version")
	for _, change := range []func(*scenario){
		func(s *scenario) { s.Owner = "wrong" }, func(s *scenario) { s.Gate = "system" },
		func(s *scenario) { s.Required = nil }, func(s *scenario) { s.Release = nil }, func(s *scenario) { s.External = nil },
	} {
		updated := prior
		change(&updated)
		c.Suites = []scenario{updated}
		checkReason(t, CheckTransition(current, catalogBytes(t, c)), prior.ID)
	}
	promoted := prior
	promoted.Required = []string{"@runnerdefaults", "@runnerrun"}
	promoted.Release = nil
	c.Suites = []scenario{promoted}
	if err := CheckTransition(current, catalogBytes(t, c)); err != nil {
		t.Fatal(err)
	}
	checkReason(t, CheckTransition(catalogBytes(t, c), current), prior.ID)
}
