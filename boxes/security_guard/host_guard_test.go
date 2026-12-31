package securityguard

import (
	"encoding/json"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"

	"bbx-go/contracts/ports/guard"
	"bbx-go/contracts/primitives/runtimeenv"
)

func TestGuardHostContract(t *testing.T) {
	for _, name := range []string{"host", "confirmation", "tools", "relay"} {
		data, err := os.ReadFile("../../tests/fixtures/guard_" + name + ".json")
		if err != nil {
			t.Fatal(err)
		}
		var f struct {
			Cases []struct {
				Request           guard.HostToolRequest
				Expected, Verdict guard.GuardVerdict
			}
		}
		if err := json.Unmarshal(data, &f); err != nil || len(f.Cases) == 0 {
			t.Fatal(err)
		}
		for i, tc := range f.Cases {
			var binding guard.BranchBindingLookup
			if name == "relay" {
				tc.Expected = tc.Verdict
				status := guard.NewBranchWorktreeStatus("/child", true)
				status.Protect = []string{"docs/**"}
				binding = delegationLookup{child: status}
			}
			got, err := EvaluateHostTool(tc.Request, binding)
			if err != nil || !reflect.DeepEqual(got, tc.Expected) {
				t.Errorf("%s[%d] got %+v identity %+v %v, want %+v identity %+v", name, i, got, got.Identity, err, tc.Expected, tc.Expected.Identity)
			}
		}
	}
}

func TestGuardHostHandoff(t *testing.T) {
	const prompt = "[SUBAGENT_LOCK role=squad_lead branch=feat/topic repo=/project protect=docs/**]"
	req := guard.HostToolRequest{ToolName: "run_command", CWD: "/child", LastUserInput: prompt}
	status := guard.NewBranchWorktreeStatus("/child", true)
	b := delegationLookup{child: status}
	check := func(tool string, args map[string]any, want guard.VerdictAction, rule string) {
		t.Helper()
		req.ToolName, req.Args = tool, args
		got, err := EvaluateHostTool(req, b)
		if err != nil || got.Action != want || got.Rule != rule || got.Identity == nil {
			t.Errorf("%s %v: %+v %v want %s %q", tool, args, got, err, want, rule)
		}
	}
	check("run_command", map[string]any{"CommandLine": "echo ok"}, guard.VerdictAllow, "")
	check("run_command", map[string]any{"CommandLine": "echo ok > docs/a"}, guard.VerdictDeny, branchProtect)
	check("run_command", map[string]any{"CommandLine": "git push"}, guard.VerdictDeny, branchProtect)
	req.CWD = "/other"
	check("run_command", map[string]any{"CommandLine": "pwd"}, guard.VerdictDeny, branchProtect)
	check("manage_subagents", map[string]any{"Action": "list"}, guard.VerdictAllow, "")
	check("bbx_status", map[string]any{"repo": "/project"}, guard.VerdictAllow, "")
	check("bbx_status", map[string]any{"repo": "/other"}, guard.VerdictDeny, branchProtect)
	check("bbx_status", map[string]any{"repo": "/project", "branch": "feat/topic--dep-doc"}, guard.VerdictDeny, branchProtect)
	submit := map[string]any{"repo": "/project", "branch": "feat/topic", "request_id": "task", "verify_cmd": "true", "allow": []any{"src/**"}, "protect": []any{"docs/**"}}
	check("bbx_submit", submit, guard.VerdictAllow, "")
	submit["branch"] = "main"
	check("bbx_submit", submit, guard.VerdictDeny, invalidRequest)
	submit["branch"] = "feat/topic"
	submit["allow"] = []any{".git/config"}
	check("bbx_submit", submit, guard.VerdictDeny, branchProtect)
	b.child.Protect = []string{"../bad"}
	check("bbx_submit", submit, guard.VerdictDeny, invalidRequest)
	b.child = status
	review := map[string]any{"repo": "/project", "branch": "feat/topic", "protect": []any{"docs/**"}}
	b.child.Registered = false
	check("bbx_review", review, guard.VerdictDeny, branchProtect)
	b.child.Registered = true
	b.child.BaseRef = "refs/heads/feat/other"
	check("bbx_review", review, guard.VerdictDeny, roleDenied)
	check("bbx_merge_branch", map[string]any{"repo": "/project", "branch": "feat/topic--dep-doc", "verified_sha": strings.Repeat("a", 40)}, guard.VerdictDeny, roleDenied)
	b = spawnBinding()
	check("bbx_status", map[string]any{}, guard.VerdictDeny, roleDenied)
	req.LastUserInput = "[SUBAGENT_LOCK role=deputy branch=feat/topic--dep-doc parent=feat/topic delegation=d gen=1 repo=/project]"
	check("bbx_status", map[string]any{"repo": "/other"}, guard.VerdictDeny, deputyMismatch)
	b.child.DelegationState = "ESCALATED"
	check("read_file", map[string]any{}, guard.VerdictDeny, "guard:deputy.revoked")
	b.child.DelegationID = "other"
	check("read_file", map[string]any{}, guard.VerdictDeny, deputyMismatch)
	req.LastUserInput = "Inspect the publication"
	check("run_command", map[string]any{"CommandLine": "bbx-release"}, guard.VerdictForceAsk, confirmCommand)
	check("run_command", map[string]any{"CommandLine": "echo bbx-release"}, guard.VerdictAbstain, "")
}

func TestGuardHostMalformedRequests(t *testing.T) {
	h := hostContext{identity: guard.SessionIdentity{Kind: guard.AuthCoordinator}, paths: ProtectedPaths{Home: "/example", Roots: flagSet("/blocked")}}
	for _, args := range []map[string]any{{"cwd": 1}, {"cwd": "bad\x00"}, {"paths": false}} {
		h.req.Args = args
		if _, err := h.localTool(hostTool{name: "read_file"}, "/example"); err == nil {
			t.Fatal(args)
		}
	}
	for _, args := range []map[string]any{{"cwd": "/blocked"}, {"paths": []any{"/blocked/f"}}} {
		h.req.Args = args
		if v, err := h.localTool(hostTool{name: "read_file"}, "/example"); err != nil || v.Rule != protectedPath {
			t.Fatal(v, err)
		}
	}
	h.req = guard.HostToolRequest{ToolName: "run_command", Workspace: "/example"}
	if v, err := h.dispatch("/example/home"); err != nil || v.Rule != invalidRequest {
		t.Fatal(v, err)
	}
	h.req.Workspace = ""
	if firstHostDirectory(h.req) != "." {
		t.Fatal("missing cwd default")
	}
	if _, err := h.dispatch("bad\x00"); err == nil {
		t.Fatal("invalid home")
	}
	h.req.CWD = "bad\x00"
	if _, err := h.dispatch("/example"); err == nil {
		t.Fatal("invalid cwd")
	}
	h.req = guard.HostToolRequest{ToolName: "bbx_status", CWD: "/example/.ssh"}
	if v, err := h.dispatch("/example"); err != nil || v.Rule != protectedPath {
		t.Fatal(v, err)
	}
	h.req = guard.HostToolRequest{ToolName: "call_mcp_tool", Args: map[string]any{"ServerName": "bbx", "ToolName": "bbx_status", "Arguments": "{"}}
	if _, err := h.dispatch("/example"); err == nil {
		t.Fatal("malformed argument")
	}
	for _, tc := range []struct {
		name string
		args map[string]any
		rule string
	}{
		{"unknown", nil, roleDenied},
		{"update-spec", map[string]any{"patch": map[string]any{"edits": []any{}}}, branchProtect},
		{"status", map[string]any{"repo": "/blocked"}, protectedPath},
	} {
		if v, err := h.bbx(tc.name, tc.args, "/example"); err != nil || v.Rule != tc.rule {
			t.Error(tc, v, err)
		}
	}
	h.identity = guard.SessionIdentity{Kind: guard.AuthLocked, Lock: &guard.SubagentLock{Role: guard.RoleSquadLead, Repo: "/project", Branch: "feat/topic"}}
	if v, err := h.bbx("status", nil, "/home"); err != nil || v.Rule != branchProtect {
		t.Fatal(v, err)
	}
	if v, err := h.shell("pwd", "/child"); err != nil || v.Rule != branchProtect {
		t.Fatal(v, err)
	}
	status := guard.NewBranchWorktreeStatus("/child", true)
	status.AllowedScope = []string{"../bad"}
	h.status = &status
	h.binding = delegationLookup{}
	if _, err := h.shell("pwd", "/child"); err == nil {
		t.Fatal("invalid write scope")
	}
	h.identity.Lock.Role = guard.RoleDeputy
	if _, err := h.bbx("submit", map[string]any{"branch": "feat/topic", "protect": false}, "/child"); err == nil {
		t.Fatal("invalid protection")
	}
	if got := hostShellResult(ShellCheck{Denied: "bad"}, true); got.Rule != branchProtect {
		t.Fatal(got)
	}
}

func TestGuardHostDirectEntry(t *testing.T) {
	home := t.TempDir()
	entry := runtimeenv.ExpandHostUser(runtimeenv.DefaultPluginsDir, home) + "/bbx-runtime/bin/bbx"
	if err := os.MkdirAll(filepath.Dir(entry), 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(entry, nil, 0700); err != nil {
		t.Fatal(err)
	}
	h := hostContext{identity: guard.SessionIdentity{Kind: guard.AuthCoordinator}, paths: ProtectedPaths{Home: home}}
	for _, tc := range []struct {
		cmd    string
		action guard.VerdictAction
		rule   string
	}{
		{"status", guard.VerdictAllow, ""},
		{"invalid", guard.VerdictDeny, invalidRequest},
		{"gc /project --apply", guard.VerdictForceAsk, confirmCommand},
	} {
		got, err := h.shell("'"+entry+"' "+tc.cmd, home)
		if err != nil || got.Action != tc.action || got.Rule != tc.rule {
			t.Errorf("%s %+v %v", tc.cmd, got, err)
		}
	}
	h.paths.Roots = flagSet(entry)
	if got, err := h.shell("'"+entry+"' status", home); err != nil || got.Rule != protectedPath {
		t.Fatal(got, err)
	}
	invalid := guard.NewExtractedBbxCommand("update-spec")
	invalid.Options["--patch"] = "{"
	if _, err := h.directBBX(BBXInvocation{Parsed: &invalid, Trusted: true}, home); err == nil {
		t.Fatal("invalid handoff accepted")
	}
	h.paths.Home = "bad\x00"
	if _, err := h.shell("~/bin/bbx status", home); err == nil {
		t.Fatal("malformed host path accepted")
	}
}
