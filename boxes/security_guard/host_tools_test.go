package securityguard

import (
	"encoding/json"
	"os"
	"slices"
	"strings"
	"testing"

	"bbx-go/contracts/ports/guard"
)

func TestGuardToolsContract(t *testing.T) {
	data, err := os.ReadFile("../../tests/fixtures/guard_tools.json")
	if err != nil {
		t.Fatal(err)
	}
	var sample struct {
		Cases []struct {
			Request  guard.HostToolRequest
			Expected guard.GuardVerdict
		}
	}
	if err := json.Unmarshal(data, &sample); err != nil || len(sample.Cases) == 0 {
		t.Fatal(err)
	}
	for i, tc := range sample.Cases {
		req := tc.Request
		tool, denial, err := routeHostTool(req, Authenticate(req))
		if denial == nil && err == nil && tool.command == "" {
			args := map[string]any{}
			for k, v := range req.Args {
				args[strings.ToLower(k)] = v
			}
			_, err = toolPaths(args, req.CWD, "/home", false)
		}
		if err != nil {
			if tc.Expected.Rule != invalidRequest || tc.Expected.Action != guard.VerdictDeny {
				t.Errorf("unexpected error %d %v", i, err)
			}
		} else if tc.Expected.Action == guard.VerdictDeny {
			if denial == nil || denial.Action != guard.VerdictDeny || denial.Reason != tc.Expected.Reason || denial.Rule != tc.Expected.Rule {
				t.Errorf("%d: got %+v want %+v", i, denial, tc.Expected)
			}
		} else if denial != nil || tool.name != req.ToolName {
			t.Errorf("unexpected denial %d %+v", i, denial)
		}
	}
}

func TestGuardToolsHandoff(t *testing.T) {
	id := guard.SessionIdentity{Kind: guard.AuthLocked, Lock: &guard.SubagentLock{Role: guard.RoleDeputy}}
	for _, name := range []string{"invoke_subagent", "manage_subagents", "read_file", "edit_file", "bbx_status", "other"} {
		tool, denial, err := routeHostTool(guard.NewHostToolRequest(name), id)
		if err != nil {
			t.Fatal(err)
		}
		if name == "other" {
			if denial == nil || denial.Rule != "guard:deputy.tool_denied" {
				t.Fatal(denial)
			}
		} else if denial != nil || tool.lockedSpawn != spawnTool(name) || (name == "bbx_status" && tool.command != "status") {
			t.Fatalf("%s: %+v %+v", name, tool, denial)
		}
	}
	paths, err := toolPaths(map[string]any{"other": false, "file_paths": []any{"~/docs", "src"}}, "/repo", "/home", true)
	if err != nil || !slices.Equal(paths, []string{"/home/docs", "/repo/src"}) {
		t.Fatal(paths, err)
	}
	for _, path := range []string{"\x00", "  "} {
		if targets, err := toolPaths(map[string]any{"path": path}, "/repo", "/home", true); err == nil || targets != nil {
			t.Fatal(targets, err)
		}
	}
	if !isMoveTool("rename_file") || !fileEdit("delete_directory") || !directoryMutation("move_file") || fileRead("other") {
		t.Fatal("role classification")
	}
	if !unknownBBXTool(guard.HostToolRequest{ToolName: "call_mcp_tool", Args: map[string]any{"serverName": "bbx"}}) || !unknownBBXTool(guard.HostToolRequest{ToolName: "demo_bbx_bbx_unknown"}) {
		t.Fatal("missed malformed MCP")
	}
	req := guard.HostToolRequest{ToolName: "call_mcp_tool", Args: map[string]any{"ServerName": "bbx", "ToolName": "bbx_status", "Arguments": "{"}}
	if _, denied, err := routeHostTool(req, id); err == nil && denied == nil {
		t.Fatal("malformed MCP payload")
	}
}
