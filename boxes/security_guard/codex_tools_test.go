package securityguard

import (
	"encoding/json"
	"os"
	"path/filepath"
	"testing"

	"bbx-go/contracts/ports/guard"
)

func TestGuardCodexToolsContract(t *testing.T) {
	data, err := os.ReadFile("../../tests/fixtures/guard_codex_tools.json")
	if err != nil {
		t.Fatal(err)
	}
	var sample struct {
		Cases []struct {
			Request  guard.HostToolRequest
			Expected guard.GuardVerdict
		}
	}
	if err = json.Unmarshal(data, &sample); err != nil || len(sample.Cases) == 0 {
		t.Fatal(err)
	}
	paths := ProtectedPaths{Host: true, ProtectSliceWorktrees: true, Home: "/example/home"}
	for i, tc := range sample.Cases {
		req := tc.Request
		var got guard.GuardVerdict
		if req.ToolName == "apply_patch" {
			cmd, cwd, denied := codexCommand(req, paths)
			if denied != nil {
				got = *denied
			} else {
				got = inspectCodexPatch(cmd, cwd, paths)
			}
		} else {
			name, _, result := inspectCodexMCP(req.ToolName, req.Args)
			switch {
			case result != nil:
				got = *result
			case codexBBXRoleDenied(name, req.Subagent):
				got = hostDenial(codexRootRequired, roleDenied)
			default:
				if name != "status" || tc.Expected.Action != guard.VerdictAbstain {
					t.Fatal(name, tc)
				}
				continue
			}
		}
		if got != tc.Expected || got.Action == guard.VerdictAllow || got.Identity != nil {
			t.Errorf("%d: %+v want %+v", i, got, tc.Expected)
		}
	}
}

func TestGuardCodexToolsHandoff(t *testing.T) {
	req := guard.NewHostToolRequest("Bash")
	req.CWD = "/example"
	req.Args["command"] = "cat file"
	root := t.TempDir()
	link := filepath.Join(root, "loop")
	if err := os.Symlink(link, link); err != nil {
		t.Fatal(err)
	}
	paths := ProtectedPaths{Roots: flagSet("/blocked"), Home: "/example/home"}
	for _, raw := range []any{false, "bad\x00", link, "/blocked"} {
		req.Args["workdir"] = raw
		if _, _, denial := codexCommand(req, paths); denial == nil || denial.Action != guard.VerdictDeny {
			t.Fatal(denial)
		}
	}
	req.Args["cwd"] = "src"
	if cmd, dir, denial := codexCommand(req, paths); denial != nil || cmd != "cat file" || dir != "/example/src" {
		t.Fatal(cmd, dir, denial)
	}
	for _, path := range []string{"bad\x00", link} {
		if got := inspectCodexPatch("*** Begin Patch\n*** Add File: "+path+"\n*** End Patch", root, paths); got.Action != guard.VerdictDeny || got.Rule != invalidRequest {
			t.Fatal(got)
		}
	}
}
