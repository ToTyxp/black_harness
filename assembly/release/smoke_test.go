package release

import (
	"encoding/json"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
)

// A private Go peer implements exactly the three read-only smoke operations.
// It never invokes a tool, starts a model or connects to a real service.
const smokePeer = `package main
import("encoding/json";"fmt";"io";"os";"path/filepath";"strings")
func main(){
	exe,_:=os.Executable()
	mode,_:=os.ReadFile(filepath.Join(filepath.Dir(exe),"mode"))
	fail:=string(mode)
	args:=strings.Join(os.Args[1:]," ")
	if fail==args && fail!="" {os.Exit(1)}
	switch filepath.Base(os.Args[0]){
	case "bbx":
		if args!="status --pool" {os.Exit(2)}
		fmt.Println("{}")
	case "bbx-runtime-hook":
		if args=="--event Stop" {return}
		if args!="--event PreToolUse" {os.Exit(3)}
		data,_:=io.ReadAll(os.Stdin)
		if len(data)==0 {fmt.Println("{\"decision\":\"deny\"}");return}
		var req struct{TranscriptPath string; ToolCall struct{Name string}}
		if json.Unmarshal(data,&req)!=nil {os.Exit(4)}
		content,err:=os.ReadFile(req.TranscriptPath)
		if err!=nil {os.Exit(5)}
		decision,rule:="allow",""
		if strings.Contains(string(content),"SUBAGENT_LOCK") {decision,rule="deny","guard:host.untrusted"}
		if req.ToolCall.Name=="bbx-runtime_bbx_bbx_branch" && fail!="bad-verdict" {decision,rule="deny","guard:host.bbx_role_denied"}
		json.NewEncoder(os.Stdout).Encode(map[string]string{"decision":decision,"reason":rule})
	case "bbx-mcp":
		if args=="--release-host-timeout"{if len(os.Environ())!=0{os.Exit(10)};fmt.Println(%d);return}
		if os.Getenv("BBX_RUNTIME_BIN")!=filepath.Join(filepath.Dir(os.Args[0]),"bbx"){os.Exit(9)}
		if fail=="missing-mcp" {os.Exit(6)}
		data,_:=io.ReadAll(os.Stdin)
		if !strings.Contains(string(data),"notifications/initialized") || !strings.Contains(string(data),"tools/list") {os.Exit(7)}
		fmt.Println("{\"id\":1,\"result\":{\"serverInfo\":{\"name\":\"bbx\"}}}")
		if fail!="short" {fmt.Println(%q)}
	default:os.Exit(8)
	}
}`

func peerSource(t *testing.T, timeout int) string {
	t.Helper()
	var tools []object
	for _, name := range frozen(t).Tools {
		tools = append(tools, object{"name": name})
	}
	wire, err := json.Marshal(object{"id": 2, "result": object{"tools": tools}})
	check(t, err)
	return fmt.Sprintf(smokePeer, timeout, string(wire))
}

func peer(t *testing.T, base string) string {
	t.Helper()
	write(t, base+"/peer.go", peerSource(t, frozen(t).HostTimeout))
	bin := base + "/peer"
	cmd := exec.Command("go", "build", "-o", bin, base+"/peer.go")
	cmd.Env = buildEnv()
	_, err := output(cmd)
	check(t, err)
	return bin
}

func TestReleaseSmoke(t *testing.T) {
	t.Setenv("BBX_RUNTIME_BIN", "wrong-unrelated-runtime")
	base := workspace(t)
	bin := base + "/bbx-runtime/bin"
	s := smokeRuntime{bin, base}
	ctx := t.Context()
	rejected(t, SmokeChecks(ctx, base), "bbx")
	check(t, os.MkdirAll(bin, 0700))
	binary := peer(t, base)
	check(t, os.Link(binary, bin+"/bbx"))
	rejected(t, SmokeChecks(ctx, base), "bbx-runtime-hook")
	rejected(t, s.pre(ctx, nil, "deny", ""), "bbx-runtime-hook")
	check(t, os.Link(binary, bin+"/bbx-runtime-hook"))
	check(t, os.Link(binary, bin+"/bbx-mcp"))
	check(t, SmokeChecks(ctx, base))
	for _, tc := range []struct{ mode, reason string }{
		{"--event PreToolUse", "bbx-runtime-hook"}, {"bad-verdict", "guard:host.bbx_role_denied"},
		{"missing-mcp", "bbx-mcp"}, {"short", "handshake"},
	} {
		write(t, bin+"/mode", tc.mode)
		rejected(t, SmokeChecks(ctx, base), tc.reason)
	}
	for _, path := range []string{"boost_transcript_full.jsonl", "bad_lock_transcript_full.jsonl"} {
		check(t, os.Mkdir(base+"/"+path, 0700))
		rejected(t, s.checkHook(ctx), path)
		check(t, os.Remove(base+"/"+path))
	}
	t.Setenv("BBX_SMOKE_TMPDIR", base+"/peer")
	rejected(t, SmokeChecks(ctx, base), "")
	if matches, _ := filepath.Glob(base + "/bbx-smoke-logs-*"); len(matches) != 0 {
		t.Fatal(matches)
	}
}

func TestSmokeRejectsBadReplies(t *testing.T) {
	for _, raw := range []string{"", "{}\n{}", "{\"id\":1,\"result\":{\"serverInfo\":{\"name\":\"bbx\"}}}\n{\"id\":2,\"result\":{\"tools\":[]}}"} {
		if validHandshake([]byte(raw)) {
			t.Fatalf("accepted %q", raw)
		}
	}
	if rpcResult([]byte(strings.Repeat("x", 64)), 1) != nil {
		t.Fatal("malformed RPC response")
	}
}
