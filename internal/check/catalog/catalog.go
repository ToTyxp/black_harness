// Package catalog checks the frozen Python handoff. A registered scenario is
// acceptance work to perform, never proof that the work passed.
package catalog

import (
	"bytes"
	"encoding/json"
	"fmt"
	"io"
	"io/fs"
	"maps"
	"os"
	"path/filepath"
	"slices"
	"strings"
)

const (
	baseline    = "34b70c13aa33e8052f001f2d97695b91aea87f88"
	manifest    = "tests/suites.json"
	engineering = "工程核验"
	pending     = "待迁移"
)

// Keep an independent inventory of the public names at baseline. Counting
// alone would let a duplicated entry hide the loss of another contract.
var checks = map[string]string{
	"check_fast": engineering, "check_repo_layout": engineering,
	"check_box_boundaries": engineering, "check_primitives_ssot": engineering,
	"check_architecture_docs": engineering, "check_docs_and_notes": engineering,
	"check_test_suites": engineering, "check_no_test_backdoors": engineering,
	"check_hardcoding_ssot": engineering, "check_lifecycle_coverage": engineering,
	"check_handoff_contracts": pending, "check_mcp_schemas": pending,
	"check_output_ssot": pending, "check_guard_ssot": pending,
	"check_model_policy": pending, "check_review_ssot": pending,
}

var suites = map[string]string{
	"security-guard": pending, "conductor-and-observer": pending,
	"codex-runner": pending, "lease-kernel": pending, "occ-core": pending,
	"occ-gc": pending, "occ-plan-tree": pending, "review-engine": pending,
	"cli-and-protocol": pending, "repo-fences": engineering,
	"dirty-rollback": pending, "assembly-release-smoke": pending,
	"assembly-mcp-and-hooks": pending, "assembly-occ-delivery": pending,
	"observer-node": "原仓待验",
}

// Only these subsets retire. Their containing suites still have live cases.
var retirements = map[string]string{
	"lease-kernel":           "仅供版本回滚的租约侧表",
	"occ-core":               "旧实体克隆",
	"occ-gc":                 "旧 jj 清收",
	"dirty-rollback":         "版本回滚、M2 与 HEAD 双向切换及其前滚对账",
	"assembly-release-smoke": "跨代稳定名单",
}

type scenario struct {
	ID, State, Owner, Gate, Trigger, Scope, Evidence, Reject, Retire string
	Required                                                         []string `json:"required,omitempty"`
	Release                                                          []string `json:"release,omitempty"`
	External                                                         []string `json:"external,omitempty"`
}

type catalog struct {
	Baseline       string
	Checks, Suites []scenario
	Version        int `json:"activation_version,omitempty"`
}

// Check validates a tree with no dependency on a checkout of the old project.
func Check(root string) error {
	return inspect(root, local)
}

func inspect(root string, stage checkpoint) error {
	raw, err := os.ReadFile(filepath.Join(root, manifest))
	if err != nil {
		return err
	}
	var plans catalog
	decoder := json.NewDecoder(bytes.NewReader(raw))
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(&plans); err != nil {
		return fmt.Errorf("%s: %w", manifest, err)
	}
	if decoder.Decode(new(any)) != io.EOF || plans.Baseline != baseline {
		return fmt.Errorf("%s: expected one manifest at %s", manifest, baseline)
	}
	if plans.Version != 0 && plans.Version != activeVersion {
		return fmt.Errorf("%s: unknown activation_version %d", manifest, plans.Version)
	}
	if err := plans.validate("checks", plans.Checks, checks); err != nil {
		return err
	}
	if err := plans.validate("suites", plans.Suites, suites); err != nil {
		return err
	}
	if err := checkDoc(root, "docs/migration.md", baseline); err != nil {
		return err
	}
	if err := checkDoc(root, "docs/architecture.md", "assembly", "boxes", "contracts", "vocab"); err != nil {
		return err
	}
	tree := migrationTree{
		packages: make(map[string]bool),
		fixtures: make(map[string]bool),
		units:    make(map[string]registration),
	}
	if err := fs.WalkDir(os.DirFS(root), ".", tree.checkOwnership); err != nil {
		return err
	}
	if err := tree.checkRegistrations(root); err != nil || stage == local {
		return err
	}
	return plans.checkActivation(root, tree.units, stage)
}

func (plans catalog) validate(group string, entries []scenario, expected map[string]string) error {
	seen := make(map[string]bool)
	for i, entry := range entries {
		id := entry.ID
		where := fmt.Sprintf("%s %s[%d] %q", manifest, group, i, id)
		if seen[id] || expected[id] == "" {
			return fmt.Errorf("%s: duplicate or unknown baseline ID", where)
		}
		seen[id] = true
		if !entry.validState(plans.Version, expected[id]) || entry.Retire != retirements[id] {
			return fmt.Errorf("%s: expected %s with approved exclusions only", where, expected[id])
		}
		if !entry.assigned() {
			return fmt.Errorf("%s: require owner, gate, trigger, scope, evidence and rejection case", where)
		}
	}
	for _, id := range slices.Sorted(maps.Keys(expected)) {
		if !seen[id] {
			return fmt.Errorf("%s %s: missing %s", manifest, group, id)
		}
	}
	return nil
}

func (s scenario) assigned() bool {
	switch s.Gate {
	case "fast", "unit", "integration", "system", "merge":
		for _, value := range []string{s.Owner, s.Trigger, s.Scope, s.Evidence, s.Reject} {
			if strings.TrimSpace(value) == "" {
				return false
			}
		}
		return true
	}
	return false
}

func checkDoc(root, path string, markers ...string) error {
	data, err := os.ReadFile(filepath.Join(root, path))
	if err != nil {
		return err
	}
	for _, marker := range markers {
		if !bytes.Contains(data, []byte(marker)) {
			return fmt.Errorf("%s: missing %s", path, marker)
		}
	}
	return nil
}

func (tree *migrationTree) checkOwnership(path string, entry fs.DirEntry, err error) error {
	if err != nil {
		return err
	}
	if path == ".git" && entry.IsDir() {
		return fs.SkipDir
	}
	if entry.IsDir() {
		return nil
	}
	dir := filepath.ToSlash(filepath.Dir(path))
	switch {
	case strings.HasPrefix(path, migrationDir+"/"):
		tree.records = append(tree.records, path)
	case dir == fixtureDir && strings.HasSuffix(path, ".json"):
		tree.fixtures[path] = false
	case strings.HasSuffix(path, ".go") && productPath(path):
		tree.packages[dir] = false
	case strings.HasSuffix(path, "_test.go") && !testDirectory(dir):
		return fmt.Errorf("%s: no test owner in %s", path, manifest)
	}
	return nil
}

func testDirectory(dir string) bool {
	path := dir + "/"
	return dir == "tests/integration" || dir == "tests/system" ||
		strings.HasPrefix(path, "internal/check/") || strings.HasPrefix(path, "cmd/bbx-check/") ||
		strings.HasPrefix(path, "experiments/")
}
