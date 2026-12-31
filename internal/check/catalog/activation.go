package catalog

import (
	"encoding/json"
	"errors"
	"fmt"
	"go/token"
	"io/fs"
	"slices"
	"strings"
)

type checkpoint int

const (
	local checkpoint = iota
	merge
	release
)
const activeVersion = 1

// An entry is an acceptance obligation, never a claim about execution.
// Minimum anchors are independent of the candidate's editable lists.
// @id refers to the already verified registration, including its fixture,
// package-level contract and independent integration test.
type obligation struct{ required, release, external string }

var obligations = map[string]obligation{
	"check_fast":               {"cmd/bbx-check:TestFast", "", ""},
	"check_repo_layout":        {"internal/check/source:TestReject", "", ""},
	"check_box_boundaries":     {"internal/check/architecture:TestForbidden", "", ""},
	"check_primitives_ssot":    {"internal/check/architecture:TestPrimitiveOwnership", "", ""},
	"check_architecture_docs":  {"internal/check/catalog:TestDocsAndOwnership", "", ""},
	"check_docs_and_notes":     {"cmd/bbx-check:TestMergedCatalogRemainsRequired", "", "manual-review"},
	"check_test_suites":        {"internal/check/catalog:TestFrozenInventory", "", ""},
	"check_no_test_backdoors":  {"internal/check/unit:TestUnacceptableRun", "", ""},
	"check_hardcoding_ssot":    {"internal/check/source:TestProductCommandOwnership", "", "manual-review"},
	"check_lifecycle_coverage": {"tests/integration:TestUnstagedRepairAndStaleReports", "@occgc", ""},
	"check_handoff_contracts":  {"@worktreeport", "@occengine", ""},
	"check_mcp_schemas":        {"@mcp", "tests/system:TestBBXMCPProcess", ""},
	"check_output_ssot":        {"@receipt", "tests/system:TestBBXCLIProcess", ""},
	"check_guard_ssot":         {"@guardpolicy", "@guard_facade", ""},
	"check_model_policy":       {"@modelpolicy", "@runnerrun", ""},
	"check_review_ssot":        {"@reviewpolicy", "@review_engine", ""},
	"security-guard":           {"@guard_auth", "@guard_facade", ""},
	"conductor-and-observer":   {"@agymeter", "@agyrelay", ""},
	"codex-runner":             {"@runnerdefaults", "@runnerrun", "real-agent"},
	"lease-kernel":             {"@occleaseowner", "@occsubmit", ""},
	"occ-core":                 {"@occ_context", "@occ_land", ""},
	"occ-gc":                   {"@occgcrefs", "@occgc", ""},
	"occ-plan-tree":            {"boxes/worktree_occ:TestOCCSnapshotContract", "@occ_child_gate", ""},
	"review-engine":            {"@review_report", "@review_engine", "real-agent"},
	"cli-and-protocol":         {"@grammar", "tests/system:TestBBXCLIProcess", "python-baseline"},
	"repo-fences":              {"tests/system:TestCommitThroughInstalledHooks", "", ""},
	"dirty-rollback":           {"boxes/worktree_occ:TestAdvanceRestoreAndAbort", "tests/system:TestBBXWorkflow", ""},
	"assembly-release-smoke":   {"@release", "@releasecmd", ""},
	"assembly-mcp-and-hooks":   {"@mcpmain", "tests/system:TestBBXMCPProcess", ""},
	"assembly-occ-delivery":    {"@runtime", "tests/system:TestBBXWorkflow", "real-agent"},
	"observer-node":            {"tests/integration:TestLedgerBindingPersistence", "tests/system:TestRuntimeHookObserverInput", "observer"},
}

// CheckMerge checks the obligations activated for the final merged tree.
// It does not run tests or evaluate external evidence.
func CheckMerge(root string) error { return inspect(root, merge) }

// CheckRelease additionally requires every declared release entry point.
// A successful return still requires real execution and external review.
func CheckRelease(root string) error { return inspect(root, release) }

func (s scenario) validState(version int, prior string) bool {
	if version == 0 {
		return s.State == prior && len(s.Required)+len(s.Release)+len(s.External) == 0
	}
	if s.ID == "observer-node" {
		return s.State == "原仓待验"
	}
	if len(s.Release) > 0 {
		return s.State == "分项启用"
	}
	return s.State == "已启用"
}

func (c catalog) checkActivation(root string, units map[string]registration, stage checkpoint) error {
	if c.Version != activeVersion {
		return fmt.Errorf("%s: activation_version=%d required on the final tree", manifest, activeVersion)
	}
	var problems []error
	for _, s := range slices.Concat(c.Checks, c.Suites) {
		if err := s.bind(root, units, stage); err != nil {
			problems = append(problems, fmt.Errorf("%s %s: %w", manifest, s.ID, err))
		}
	}
	return errors.Join(problems...)
}

func (s scenario) bind(root string, units map[string]registration, stage checkpoint) error {
	want := obligations[s.ID]
	if !slices.Contains(s.Required, want.required) {
		return fmt.Errorf("required entry missing: %s", want.required)
	}
	entries := slices.Concat(s.Required, s.Release)
	if want.release != "" && !slices.Contains(entries, want.release) {
		return fmt.Errorf("release entry missing: %s", want.release)
	}
	if want.external == "" && len(s.External) != 0 || want.external != "" && !slices.Equal(s.External, []string{want.external}) {
		return fmt.Errorf("expected external responsibility %q", want.external)
	}
	seen := map[string]bool{}
	for i, entry := range entries {
		if seen[entry] {
			return fmt.Errorf("duplicate requirement: %s", entry)
		}
		seen[entry] = true
		if err := s.checkEntry(root, units, entry, stage == release || i < len(s.Required)); err != nil {
			return err
		}
	}
	return nil
}

func (s scenario) checkEntry(root string, units map[string]registration, entry string, required bool) error {
	if id, ok := strings.CutPrefix(entry, "@"); ok {
		if !recordPath.MatchString(migrationDir + "/" + id + ".json") {
			return fmt.Errorf("invalid registration %q", entry)
		}
		unit, ok := units[id]
		if !ok && !required {
			return nil
		}
		if !ok {
			return fmt.Errorf("missing %s/%s.json", migrationDir, id)
		}
		if suites[s.ID] != "" && s.ID != unit.Suite {
			return fmt.Errorf("%s belongs to %s", entry, unit.Suite)
		}
		return nil
	}
	dir, name, _ := strings.Cut(entry, ":")
	if !fs.ValidPath(dir) || !testDirectory(dir) && !productPath(dir) || !token.IsIdentifier(name) || !strings.HasPrefix(name, "Test") {
		return fmt.Errorf("invalid test selector %q", entry)
	}
	if !required {
		return nil
	}
	return checkTest(root, dir, name)
}

// CheckTransition compares the submitted manifests. The caller supplies each
// immediate parent independently, including both sides of a merge.
func CheckTransition(parent, candidate []byte) error {
	if len(parent) == 0 {
		return nil
	}
	var old, next catalog
	if err := json.Unmarshal(parent, &old); err != nil {
		return fmt.Errorf("%s parent: %w", manifest, err)
	}
	if err := json.Unmarshal(candidate, &next); err != nil || next.Version < old.Version || next.Version > activeVersion {
		return fmt.Errorf("%s: cannot drop activation_version=%d", manifest, old.Version)
	}
	if next.Version == 0 {
		return nil
	}
	rows := map[string]scenario{}
	for _, r := range slices.Concat(next.Checks, next.Suites) {
		rows[r.ID] = r
	}
	for _, prior := range slices.Concat(old.Checks, old.Suites) {
		if !rows[prior.ID].preserves(prior) {
			return fmt.Errorf("%s %s: changed owner, gate or removed obligation", manifest, prior.ID)
		}
	}
	return nil
}

func (s scenario) preserves(prior scenario) bool {
	if s.ID == "" || s.Owner != prior.Owner || s.Gate != prior.Gate {
		return false
	}
	return includes(s.Required, prior.Required) && includes(slices.Concat(s.Required, s.Release), prior.Release) && includes(s.External, prior.External)
}

func includes(got, want []string) bool {
	for _, value := range want {
		if !slices.Contains(got, value) {
			return false
		}
	}
	return true
}
