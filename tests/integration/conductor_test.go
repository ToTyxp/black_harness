package integration

import (
	"encoding/json"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"slices"
	"strings"
	"testing"

	"bbx-go/internal/check/source"
)

type conductorBaseline struct {
	Baseline, Source, Tree, Runtime string
	Retired                         struct {
		Path, Text string
		Line       int
	}
	Cases []struct{ CLI, MCP string }
}

func conductorRead(t *testing.T, dir, name string) string {
	t.Helper()
	data, err := os.ReadFile(filepath.Join(dir, name))
	if err != nil {
		t.Fatal(err)
	}
	return string(data)
}

func conductorFixture(t *testing.T) conductorBaseline {
	t.Helper()
	var b conductorBaseline
	if err := json.Unmarshal([]byte(conductorRead(t, "../fixtures/conductor", "baseline.json")), &b); err != nil {
		t.Fatal(err)
	}
	if b.Baseline != "34b70c13aa33e8052f001f2d97695b91aea87f88" || b.Source != "boxes/conductor" {
		t.Fatalf("unexpected Conductor source %s at %s", b.Source, b.Baseline)
	}
	return b
}

// Restore only the retired row in a private copy. Comparing the full Git tree
// checks all names, modes, paths and bytes without needing the Python checkout.
func TestConductorSnapshot(t *testing.T) {
	b := conductorFixture(t)
	root := t.TempDir()
	plugin := filepath.Join(root, b.Source)
	if err := os.CopyFS(plugin, os.DirFS(filepath.Join("../..", b.Source))); err != nil {
		t.Fatal(err)
	}
	policy := []byte(conductorRead(t, "../..", "check-policy.json"))
	if err := source.Check(root, policy); err != nil {
		t.Fatal(err)
	}
	removed := b.Retired
	if removed.Path != "rules/REPO_HYGIENE.md" || removed.Line != 18 || !strings.Contains(removed.Text, "STABLE_RELEASES") {
		t.Fatalf("unexpected retirement %+v", removed)
	}
	hygiene := conductorRead(t, plugin, removed.Path)
	if strings.Contains(hygiene, "STABLE_RELEASES") || strings.Contains(hygiene, "docs/rollback.md") {
		t.Fatal("retired release procedure still present")
	}
	lines := strings.Split(hygiene, "\n")
	lines = slices.Insert(lines, removed.Line-1, removed.Text)
	if err := os.WriteFile(filepath.Join(plugin, removed.Path), []byte(strings.Join(lines, "\n")), 0644); err != nil {
		t.Fatal(err)
	}
	if err := source.Check(root, policy); err == nil || !strings.Contains(err.Error(), removed.Path) {
		t.Fatalf("unexpected result after restoring the retired row: %v", err)
	}
	git := func(args ...string) string {
		t.Helper()
		cmd := exec.Command("git", args...)
		cmd.Dir = root
		cmd.Env = []string{"HOME=" + root, "TMPDIR=" + root, "PATH=" + os.Getenv("PATH"), "GIT_CONFIG_NOSYSTEM=1"}
		output, err := cmd.CombinedOutput()
		if err != nil {
			t.Fatalf("git %v: %v %s", args, err, output)
		}
		return strings.TrimSpace(string(output))
	}
	git("init", "-q", "--template=", "--object-format=sha1")
	git("add", "--", b.Source)
	if got := git("write-tree", "--prefix="+b.Source+"/"); got != b.Tree {
		t.Fatalf("Conductor tree %s, want %s at %s", got, b.Tree, b.Baseline)
	}
}

func TestConductorAgentIsolation(t *testing.T) {
	b := conductorFixture(t)
	dir := filepath.Join("../..", b.Source)
	var manifest struct{ Name, Version string }
	if err := json.Unmarshal([]byte(conductorRead(t, dir, "plugin.json")), &manifest); err != nil || manifest.Name != "bbx-conductor" || manifest.Version != "10.0.0" {
		t.Fatalf("manifest %+v: %v", manifest, err)
	}
	for _, role := range []string{"relay", "scout", "deputy-lead", "squad-lead"} {
		name := "bbx-" + role
		header, _, found := strings.Cut(conductorRead(t, dir, "agents/"+name+".md"), "\n---\n")
		if !found || !strings.Contains(header, "name: "+name+"\n") || !strings.Contains(header, "excludeDefaultComponents: true") {
			t.Fatalf("%s: invalid isolated agent header", role)
		}
		if strings.Contains(header, "mainAgent: true") != (role == "relay") || strings.Contains(header, "subagent: true") != (role != "relay") {
			t.Errorf("%s: wrong main/subagent role", role)
		}
		if strings.Contains(header, "mcpServers: [{name: none, disabled: true}]") != (role == "relay" || role == "scout") {
			t.Errorf("%s: unexpected MCP access", role)
		}
		if role == "scout" && !strings.Contains(header, "tools: [read_file, send_message]") {
			t.Errorf("%s: expected read-only tools", role)
		}
		if strings.Contains(header, "manage_subagents") != (role == "squad-lead") || strings.Contains(header, "invoke_subagent") != (role == "squad-lead" || role == "relay") {
			t.Errorf("%s: unexpected delegation tools", role)
		}
	}
}

// These are examples for the published runtime. Only parse their text.
func TestConductorRuntimeReferences(t *testing.T) {
	b := conductorFixture(t)
	dir := filepath.Join("../..", b.Source)
	commands := make(map[string]bool)
	for _, guide := range []string{"rules/WORKFLOWS.md", "agents/bbx-squad-lead.md", "skills/bbx-plan-max/SKILL.md"} {
		for line := range strings.Lines(conductorRead(t, dir, guide)) {
			if args, ok := strings.CutPrefix(line, b.Runtime+" "); ok {
				command, _, _ := strings.Cut(args, " ")
				commands[command] = true
			}
		}
	}
	table := regexp.MustCompile("(?m)^\\| [^|]+ \\| `(bbx_\\w+)` \\| `bbx ([\\w-]+)` \\|$")
	rows := table.FindAllStringSubmatch(conductorRead(t, dir, "rules/WORKFLOWS.md"), -1)
	tools := make(map[string]string)
	for _, row := range rows {
		tools[row[2]] = row[1]
	}
	if len(commands) != 18 || len(b.Cases) != 18 || len(rows) != 15 || len(tools) != 15 {
		t.Fatalf("unexpected CLI/MCP examples: %v %v", commands, tools)
	}
	for _, c := range b.Cases {
		if !commands[c.CLI] || tools[c.CLI] != c.MCP {
			t.Errorf("expected CLI %s, MCP %q; listed=%t MCP=%q", c.CLI, c.MCP, commands[c.CLI], tools[c.CLI])
		}
		delete(commands, c.CLI)
	}
	links := regexp.MustCompile("\\]\\(([^)#]+)(?:#[^)]*)?\\)")
	err := filepath.WalkDir(dir, func(file string, entry os.DirEntry, err error) error {
		if err != nil || entry.IsDir() || filepath.Ext(file) != ".md" {
			return err
		}
		data, err := os.ReadFile(file)
		if err != nil {
			return err
		}
		for _, match := range links.FindAllStringSubmatch(string(data), -1) {
			path := filepath.Join(filepath.Dir(file), match[1])
			if !strings.HasPrefix(path, dir+"/") {
				t.Fatalf("%s: link outside plugin %s", file, match[1])
			}
			if info, err := os.Stat(path); err != nil || !info.Mode().IsRegular() {
				t.Errorf("%s: broken plugin link %s", file, match[1])
			}
		}
		return nil
	})
	if err != nil {
		t.Fatal(err)
	}
}

func TestConductorReviewContract(t *testing.T) {
	dir := filepath.Join("../..", conductorFixture(t).Source, "prompts")
	prompt := conductorRead(t, dir, "CODE_REVIEW_PROMPT.md")
	for _, anchor := range []string{"(CODE_REVIEW_SCHEMA.json)", "base_sha...head_sha", "prior_reviewed_sha..head_sha", "HEAD == head_sha", "intent_aligned"} {
		if !strings.Contains(prompt, anchor) {
			t.Errorf("missing review instruction %q", anchor)
		}
	}
	type schema struct {
		Type                 string
		AdditionalProperties *bool
		Required, Enum       []string
		Properties           map[string]schema
		Items                *schema
	}
	var review schema
	if err := json.Unmarshal([]byte(conductorRead(t, dir, "CODE_REVIEW_SCHEMA.json")), &review); err != nil {
		t.Fatal(err)
	}
	check := func(obj *schema, fields map[string]string) {
		t.Helper()
		if obj == nil || obj.Type != "object" || obj.AdditionalProperties == nil || *obj.AdditionalProperties || len(obj.Properties) != len(fields) || len(obj.Required) != len(fields) {
			t.Fatalf("expected a closed object with required fields %v, got %+v", fields, obj)
		}
		for name, kind := range fields {
			if obj.Properties[name].Type != kind || !slices.Contains(obj.Required, name) {
				t.Errorf("expected required %s field %s", kind, name)
			}
		}
	}
	check(&review, map[string]string{"verdict": "string", "intent_aligned": "boolean", "problem_summary": "string", "issues": "array", "assumptions": "array", "open_items": "array"})
	issue := review.Properties["issues"].Items
	check(issue, map[string]string{"severity": "string", "title": "string", "location": "string", "fix": "string"})
	if !slices.Equal(review.Properties["verdict"].Enum, []string{"PASS", "ISSUES_FOUND"}) || !slices.Equal(issue.Properties["severity"].Enum, []string{"P0", "P1"}) {
		t.Fatal("review verdict or blocking severity changed")
	}
}
