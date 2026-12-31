package source

import (
	"os"
	"strings"
	"testing"
)

// Use one original asset so the gate can be tested before the plugin lands.
const pluginManifest = `{
  "name": "bbx-conductor",
  "displayName": "BBX Conductor",
  "version": "10.0.0",
  "description": "规划、隔离派工、代码审查与主干交付的编排规则。",
  "suggestedPrompts": [
    "/bbx-plan-max 对当前计划做一次只读核验"
  ]
}
`

func TestFrozenConductor(t *testing.T) {
	const manifest = "boxes/conductor/plugin.json"
	root := t.TempDir()
	write(t, root, manifest, pluginManifest)
	policy := projectPolicy(t)
	if err := (rules{MaxBytes: int64(len(pluginManifest))}).checkFile(os.DirFS(root), manifest); err != nil {
		t.Fatal(err)
	}
	if err := Check(root, policy); err == nil || !strings.Contains(err.Error(), "incomplete snapshot (1/13 files)") {
		t.Fatalf("partial plugin accepted: %v", err)
	}
	for _, tc := range []struct{ path, data, want string }{
		{manifest, pluginManifest + " ", "differs"},
		{"boxes/conductor/agents/bbx-scout.md", "tools: [run_command]", "differs"},
		{"boxes/conductor/prompts/CODE_REVIEW_SCHEMA.json", "{}", "differs"},
		{"boxes/conductor/extra.md", "# unknown", "forbidden"},
		{"boxes/conductor/nested/plugin.json", pluginManifest, "forbidden"},
		{"boxes/conductor/tool.go", "package tool", "forbidden"},
		{"boxes/conductor-old/plugin.json", pluginManifest, "forbidden"},
	} {
		dir := t.TempDir()
		write(t, dir, tc.path, tc.data)
		if err := Check(dir, policy); err == nil || !strings.Contains(err.Error(), tc.path) || !strings.Contains(err.Error(), tc.want) {
			t.Errorf("%s: want %s, got %v", tc.path, tc.want, err)
		}
	}
}
