package integration

import (
	"reflect"
	"testing"

	"bbx-go/contracts/cli/grammar"
	"bbx-go/contracts/cli/mcp"
	"bbx-go/contracts/policies/guardpolicy"
	"bbx-go/contracts/policies/modelpolicy"
	"bbx-go/contracts/ports/lead"
	"bbx-go/contracts/ports/runner"
	"bbx-go/contracts/ports/worktree/snapshot"
)

func TestGrammarTracksPolicyAndPorts(t *testing.T) {
	for _, c := range []struct {
		cmd, flag     string
		args, choices []string
	}{
		{"lead", "--tier", []string{"--branch=feat/plan"}, lead.LeadTiers()},
		{"lead", "--action", []string{"--branch=feat/plan", "--tier=" + lead.LeadTiers()[0], "--conversation=id"}, lead.RelayResumeActions()},
		{"branch", "--coordinator", []string{"--branch=feat/plan", "--gate=test", "--goal=x"}, snapshot.BranchCoordinators()},
		{"run", "--effort", []string{"run", "slice"}, modelpolicy.Default().Roles["worker"].AllowedEfforts},
		{"exec", "--sandbox", []string{"--prompt-text=q"}, guardpolicy.ValidSandboxModes()},
	} {
		base := append([]string{"bbx", c.cmd, "/repo"}, c.args...)
		for _, choice := range c.choices {
			argv := append(base, c.flag+"="+choice)
			if result, err := grammar.Parse(argv); err != nil || result.Values[c.flag[2:]] != choice {
				t.Fatalf("%v lost port choice: %+v (%v)", argv, result, err)
			}
		}
		if _, err := grammar.Parse(append(base, c.flag+"=outside-contract")); err == nil {
			t.Fatalf("%s accepted an unknown %s", c.cmd, c.flag)
		}
	}
}

func TestExecSandboxContract(t *testing.T) {
	repo := t.TempDir()
	defaults := runner.NewTurnRequest(t.Context(), repo, repo, "q")
	parsed, err := grammar.Parse([]string{"bbx", "exec", repo, "--prompt-text=q"})
	if err != nil || parsed.Values["sandbox"] != defaults.Sandbox || defaults.Sandbox != runner.DefaultExecSandbox || defaults.Role != runner.ExecRole {
		t.Fatalf("CLI and runner defaults diverged: %v %+v %v", parsed.Values, defaults, err)
	}
	argv, _, err := mcp.ArgsToCLI("exec", map[string]any{"repo": repo, "prompt_text": "q"}, nil)
	if err != nil {
		t.Fatal(err)
	}
	implicit, err := grammar.Parse(append([]string{"bbx"}, argv...))
	if err != nil || implicit.Values["sandbox"] != defaults.Sandbox {
		t.Fatalf("MCP handoff changed default: %q %v", argv, err)
	}
	properties := map[string]map[string]any{}
	for _, tool := range mcp.ToolSchemas() {
		properties[tool["name"].(string)] = tool["inputSchema"].(map[string]any)["properties"].(map[string]any)
	}
	want := map[string]any{"type": "string", "enum": guardpolicy.ValidSandboxModes(), "default": runner.DefaultExecSandbox}
	if got := properties["bbx_exec"]["sandbox"]; !reflect.DeepEqual(got, want) {
		t.Fatalf("MCP exec sandbox: got %v want %v", got, want)
	}
	if _, present := properties["bbx_consult"]["sandbox"]; present || properties["bbx_consult"] == nil {
		t.Fatal("consult schema must not expose sandbox selection")
	}
	for _, mode := range guardpolicy.ValidSandboxModes() {
		args := map[string]any{"repo": repo, "prompt_text": "q", "sandbox": mode}
		argv, _, err := mcp.ArgsToCLI("exec", args, nil)
		if err != nil {
			t.Fatal(err)
		}
		exec, err := grammar.Parse(append([]string{"bbx"}, argv...))
		if err != nil || exec.Values["sandbox"] != mode {
			t.Fatalf("lost explicit sandbox %q: %v %v", mode, argv, err)
		}
		if _, _, err := mcp.ArgsToCLI("consult", args, nil); err == nil {
			t.Fatalf("MCP consult accepted %q", mode)
		}
		if _, err := grammar.Parse([]string{"bbx", "consult", repo, "--prompt-text=q", "--sandbox=" + mode}); err == nil {
			t.Fatalf("CLI consult accepted %q", mode)
		}
	}
	if _, _, err := mcp.ArgsToCLI("exec", map[string]any{"repo": repo, "prompt_text": "q", "sandbox": "invalid"}, nil); err == nil {
		t.Fatal("MCP accepted an unknown sandbox")
	}
}
