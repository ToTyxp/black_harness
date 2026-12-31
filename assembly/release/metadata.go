package release

import (
	"fmt"
	"io/fs"
	"os"
	"path/filepath"
	"reflect"
	"slices"
	"strings"

	"bbx-go/assembly/defaults"
	"bbx-go/contracts/cli/grammar"
	"bbx-go/contracts/cli/mcp"
	"bbx-go/contracts/policies/guardpolicy"
	"bbx-go/contracts/policies/modelpolicy"
	"bbx-go/contracts/policies/reviewpolicy"
	"bbx-go/contracts/primitives/atomicio"
	"bbx-go/contracts/primitives/jsonstrict"
)

type object = map[string]any

// ExportPolicies writes only compiler-embedded policy data to a new runtime.
func ExportPolicies(dir string) error {
	for _, p := range []struct{ name, data string }{
		{"model-policy.json", modelpolicy.DefaultJSON}, {"review-policy.json", reviewpolicy.DefaultJSON}, {"guard-policy.json", guardpolicy.DefaultJSON},
	} {
		if err := os.WriteFile(filepath.Join(dir, p.name), []byte(p.data), 0600); err != nil {
			return err
		}
	}
	return nil
}

func targetPolicy(root string) (int, []string, error) {
	model, err := modelpolicy.LoadModelPolicy(filepath.Join(root, "model-policy.json"))
	if err != nil {
		return 0, nil, err
	}
	review, err := reviewpolicy.LoadReviewPolicy(filepath.Join(root, "review-policy.json"))
	if err != nil {
		return 0, nil, err
	}
	guard, err := guardpolicy.LoadGuardPolicy(filepath.Join(root, "guard-policy.json"))
	if err != nil {
		return 0, nil, err
	}
	opts := mcp.DefaultTimeoutOptions()
	opts.TurnSec = model.MaxTurnSec()
	opts.WorkerTurnSec = model.MaxWorkerTurnSec()
	opts.MaxContextRounds = model.WorkerContext.MaxContextRounds
	opts.CatalogSec = model.Timeouts["model_catalog_sec"]
	opts.DetachSec = model.Timeouts["detach_sec"]
	opts.Gate = &review.Preflight.GateExecution
	timeouts, err := mcp.DeriveTimeouts(opts)
	return timeouts.HostSec, guard.HostConfirmation.ReleaseRuleFiles, err
}

func metadata(timeout int) map[string]object {
	lifecycle := object{}
	for _, event := range []string{"PreToolUse", "PostToolUse", "Stop"} {
		hook := object{"type": "command", "command": "./bin/bbx-runtime-hook --event " + event, "timeout": defaults.HookTimeoutSec}
		if event != "Stop" {
			hook = object{"matcher": "*", "hooks": []any{hook}}
		}
		lifecycle[event] = []any{hook}
	}
	return map[string]object{
		"plugin.json":                 {"name": runtimeBundle, "displayName": "BBX Runtime · 无头沙箱工兵底座", "version": "10.0.0", "description": "BBX V10 无头物理执行底座：三级 Git 工作树 OCC、临时检出副本验测、回环代理闭锁、常驻 Codex 热池、槽 2 单调安全守卫与追加事实账本。"},
		"hooks.json":                  {"bbx-runtime-lifecycle": lifecycle},
		"mcp_config.json":             {"mcpServers": object{mcp.ServerKey: object{"command": "${PLUGIN_ROOT}/bin/bbx-mcp", "args": []any{}, "timeoutSeconds": timeout}}},
		"contracts/cli/contract.json": {"contract_version": grammar.ContractVersion, "bridge_handover": true},
	}
}

func writeMetadata(runtime string) error {
	timeout, _, err := targetPolicy(runtime)
	if err != nil {
		return err
	}
	if err := os.MkdirAll(filepath.Join(runtime, "contracts/cli"), 0755); err != nil {
		return err
	}
	indent := "  "
	for name, data := range metadata(timeout) {
		if err := atomicio.WriteJSONAtomic(filepath.Join(runtime, name), data, &atomicio.JSONOptions{Mode: 0600, SortKeys: true, Indent: &indent}); err != nil {
			return err
		}
	}
	return nil
}

func readObject(path string) (object, error) {
	data, err := os.ReadFile(path)
	if err != nil {
		return nil, err
	}
	value, err := jsonstrict.Decode(data)
	if err != nil {
		return nil, fmt.Errorf("Invalid %s: %w", path, err)
	}
	obj, _ := value.(object)
	if len(obj) == 0 {
		return nil, fmt.Errorf("Invalid %s: expected a non-empty JSON object", path)
	}
	return obj, nil
}

func conductorAssets() []string {
	return []string{"plugin.json", "agents/bbx-relay.md", "agents/bbx-squad-lead.md", "agents/bbx-deputy-lead.md", "agents/bbx-scout.md",
		"skills/bbx-plan-max/SKILL.md", "prompts/CODEX.md", "prompts/PLAN_AUDIT_PROMPT.md", "prompts/CODE_REVIEW_PROMPT.md", "prompts/CODE_REVIEW_SCHEMA.json"}
}

func validateConductor(root string, rules []string) error {
	for _, path := range conductorAssets() {
		if info, err := os.Stat(filepath.Join(root, path)); err != nil || !info.Mode().IsRegular() {
			return fmt.Errorf("Missing release file: bbx-conductor/%s", path)
		}
	}
	if _, err := readObject(filepath.Join(root, "plugin.json")); err != nil {
		return err
	}
	entries, err := os.ReadDir(filepath.Join(root, "rules"))
	if err != nil {
		return err
	}
	if len(rules) < 3 || len(entries) != len(rules) {
		return fmt.Errorf("bbx-conductor/rules must contain exactly %v", rules)
	}
	for _, entry := range entries {
		if !entry.Type().IsRegular() || !slices.Contains(rules, entry.Name()) {
			return fmt.Errorf("Unexpected release rule: %s", entry.Name())
		}
	}
	return nil
}

func validateEntry(path string, entry fs.DirEntry, err error) error {
	if err != nil {
		return err
	}
	info, err := entry.Info()
	if err != nil {
		return err
	}
	if !info.IsDir() && !info.Mode().IsRegular() {
		return fmt.Errorf("Non-regular release entry: %s", path)
	}
	if info.Mode()&0222 != 0 {
		return fmt.Errorf("Writable release entry: %s", path)
	}
	if strings.EqualFold(filepath.Ext(path), ".py") {
		return fmt.Errorf("Unexpected release file: %s", path)
	}
	return nil
}

func ValidateReleaseSnapshot(root string) error {
	root = filepath.Clean(root)
	observed := make(map[string]bool)
	if err := filepath.WalkDir(root, func(path string, entry fs.DirEntry, err error) error {
		if err := validateEntry(path, entry, err); err != nil {
			return err
		}
		if path != root {
			observed[strings.TrimPrefix(path, root+"/")] = entry.IsDir()
		}
		return nil
	}); err != nil {
		return err
	}
	entries, err := os.ReadDir(root)
	if err != nil {
		return err
	}
	if len(entries) != 2 || entries[0].Name() != conductorBundle || entries[1].Name() != runtimeBundle || !entries[0].IsDir() || !entries[1].IsDir() {
		return fmt.Errorf("Expected only %s and %s directories in %s", conductorBundle, runtimeBundle, root)
	}
	runtime := filepath.Join(root, runtimeBundle)
	executables := hookFiles()
	for _, name := range binaries() {
		executables = append(executables, "bin/"+name)
	}
	for _, path := range executables {
		if info, err := os.Stat(filepath.Join(runtime, path)); err != nil || !info.Mode().IsRegular() || info.Mode()&0111 == 0 {
			return fmt.Errorf("Missing or non-executable release entry: bbx-runtime/%s", path)
		}
	}
	timeout, rules, err := targetPolicy(runtime)
	if err != nil {
		return err
	}
	for name, want := range metadata(timeout) {
		obj, err := readObject(filepath.Join(runtime, name))
		if err != nil {
			return err
		}
		if !reflect.DeepEqual(obj, want) {
			return fmt.Errorf("Invalid bbx-runtime/%s: expected %v", name, want)
		}
	}
	if err := validateConductor(filepath.Join(root, conductorBundle), rules); err != nil {
		return err
	}
	return inventory(observed, executables, rules, timeout)
}

// Match the full snapshot, including directories. Merely finding all required
// files would still admit a second launcher or an untracked plugin payload.
func inventory(observed map[string]bool, executables, rules []string, timeout int) error {
	want := map[string]bool{}
	add := func(bundle, name string) {
		path := filepath.Join(bundle, name)
		want[path] = false
		for dir := filepath.Dir(path); dir != "."; dir = filepath.Dir(dir) {
			want[dir] = true
		}
	}
	for _, name := range executables {
		add(runtimeBundle, name)
	}
	for _, name := range []string{"model-policy.json", "review-policy.json", "guard-policy.json"} {
		add(runtimeBundle, name)
	}
	for name := range metadata(timeout) {
		add(runtimeBundle, name)
	}
	for _, name := range conductorAssets() {
		add(conductorBundle, name)
	}
	for _, name := range rules {
		add(conductorBundle, "rules/"+name)
	}
	for path, isDir := range observed {
		if kind, ok := want[path]; !ok || kind != isDir {
			return fmt.Errorf("Unexpected release entry: %s", path)
		}
	}
	return nil
}
