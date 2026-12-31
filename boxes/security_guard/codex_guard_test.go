package securityguard

import (
	"encoding/json"
	"os"
	"path/filepath"
	"testing"

	"bbx-go/contracts/ports/guard"
	"bbx-go/contracts/ports/worktree/snapshot"
	"bbx-go/contracts/primitives/runtimeenv"
)

func TestGuardCodexContract(t *testing.T) {
	for _, file := range []string{"guard_codex", "guard_codex_tools"} {
		b, err := os.ReadFile("../../tests/fixtures/" + file + ".json")
		if err != nil {
			t.Fatal(err)
		}
		var f struct {
			Cases []struct {
				Request  guard.HostToolRequest
				Child    bool
				Expected guard.GuardVerdict
			}
		}
		if err := json.Unmarshal(b, &f); err != nil || len(f.Cases) == 0 {
			t.Fatal(err)
		}
		for i, tc := range f.Cases {
			got, err := InspectCodexTool(tc.Request, tc.Child, nil)
			if err != nil || got != tc.Expected || got.Identity != nil || got.Action == guard.VerdictAllow {
				t.Errorf("%s[%d] got %+v %v want %+v", file, i, got, err, tc.Expected)
			}
		}
	}
}

func TestGuardCodexHandoff(t *testing.T) {
	if got := codexShellResult(ShellCheck{Ask: []string{"bbx update-spec"}}); got.Action != guard.VerdictAsk || got.Reason != "Confirm command (bbx update-spec)." {
		t.Fatal(got)
	}
	if got := inspectCodexAt(guard.HostToolRequest{}, true, nil, "/bad\x00"); got != invalidCodex() {
		t.Fatal(got)
	}
	root := t.TempDir()
	home := t.TempDir()
	paths := ProtectedPaths{Home: home, Roots: flagSet("/blocked")}
	holder := delegationLookup{current: snapshot.NewBranchInstanceSnapshot("refs/heads/feat/topic", "id")}
	holder.current.Coordinator = "codex"
	c := codexContext{paths: paths, workspace: root, binding: holder}
	for _, tc := range []struct {
		cmd    string
		args   map[string]any
		action guard.VerdictAction
		rule   string
	}{
		{"status", map[string]any{"repo": 1}, guard.VerdictDeny, invalidRequest},
		{"status", map[string]any{"repo": "/blocked"}, guard.VerdictDeny, protectedPath},
		{"status", map[string]any{"branch": "feat/job--dep-x"}, guard.VerdictDeny, branchProtect},
		{"branch", map[string]any{"repo": root, "coordinator": "codex"}, guard.VerdictAbstain, ""},
		{"branch", map[string]any{"repo": root}, guard.VerdictDeny, branchProtect},
		{"submit", map[string]any{"repo": root, "branch": "feat/topic", "allow": []any{"../bad"}}, guard.VerdictDeny, branchProtect},
		{"submit", map[string]any{"repo": "/missing"}, guard.VerdictDeny, invalidRequest},
		{"update-spec", map[string]any{"patch": map[string]any{"edits": true}}, guard.VerdictDeny, branchProtect},
		{"update-spec", map[string]any{"patch": map[string]any{"intent": "retry"}}, guard.VerdictAsk, confirmCommand},
		{"merge-main", map[string]any{"repo": root, "branch": "feat/topic"}, guard.VerdictAbstain, ""},
	} {
		v := c.bbx(tc.cmd, tc.args, root)
		if v.Action != tc.action || v.Rule != tc.rule || v.Identity != nil {
			t.Errorf("%s: %+v want %s %s", tc.cmd, v, tc.action, tc.rule)
		}
	}
	req := guard.HostToolRequest{ToolName: "Bash", CWD: "/project"}
	for _, tc := range []struct {
		command string
		action  guard.VerdictAction
	}{
		{"bbx-release", guard.VerdictForceAsk}, {"echo bbx-release", guard.VerdictAbstain},
	} {
		req.Args = map[string]any{"command": tc.command}
		if got, err := InspectCodexTool(req, false, nil); err != nil || got.Action != tc.action || got.Identity != nil {
			t.Fatal(got, err)
		}
	}
}

func TestGuardCodexCurrentRuntime(t *testing.T) {
	home := t.TempDir()
	entry := runtimeenv.ExpandHostUser(runtimeenv.DefaultPluginsDir, home) + "/bbx-runtime/bin/bbx"
	if err := os.MkdirAll(filepath.Dir(entry), 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(entry, nil, 0700); err != nil {
		t.Fatal(err)
	}
	c := codexContext{paths: ProtectedPaths{Home: home}}
	inv, err := ParseInvocation(SplitCommands("'"+entry+"' status", home), home, home)
	if err != nil || inv == nil || !inv.Trusted {
		t.Fatal(inv, err)
	}
	if got := c.direct(*inv, home, entry+"-hook"); got.Action != guard.VerdictAbstain {
		t.Fatal(got)
	}
	if got := c.direct(*inv, home, home+"/other"); got.Action != guard.VerdictDeny {
		t.Fatal(got)
	}
	inv.Parsed.Options["--patch"] = "{"
	if got := c.direct(*inv, home, entry); got.Reason != invalidCodex().Reason {
		t.Fatal(got)
	}
	c.paths.Roots = flagSet(entry)
	if got := c.direct(*inv, home, entry); got.Action != guard.VerdictDeny {
		t.Fatal(got)
	}
	for _, invalid := range []string{"./bad\x00 arg", "echo ./bad\x00"} {
		if v := c.bash(invalid, home); v.Rule != invalidRequest {
			t.Fatal(v)
		}
	}
}
