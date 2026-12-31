package system_test

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
	"time"
)

// The child only echoes the CLI handoff. It never performs a BBX operation.
func echoRuntime(t *testing.T, root string, bound int) string {
	t.Helper()
	cli := filepath.Join(root, "bbx-runtime", "bin", "bbx")
	contract := filepath.Join(root, "bbx-runtime", "contracts", "cli", "contract.json")
	if err := os.MkdirAll(filepath.Dir(cli), 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(filepath.Dir(contract), 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(contract, []byte(`{"contract_version":"16.0","bridge_handover":true}`), 0600); err != nil {
		t.Fatal(err)
	}
	source := filepath.Join(root, "peer.go")
	const echo = `package main
import ("os";"io";"encoding/json";"strings";"slices")
func main(){
 if slices.Equal(os.Args[1:],[]string{"status","--","/contract"}){io.WriteString(os.Stdout,strings.Repeat("X",%d));return}
 raw,err:=io.ReadAll(os.Stdin)
 if err!=nil{panic(err)}
 var payload any
 if len(raw)>0{payload=string(raw)}
 json.NewEncoder(os.Stdout).Encode(map[string]any{"ok":true,"profile":os.Getenv("BBX_OUTPUT_PROFILE"),"argv":os.Args[1:],"stdin":payload})
}`
	if err := os.WriteFile(source, []byte(fmt.Sprintf(echo, bound+1)), 0600); err != nil {
		t.Fatal(err)
	}
	compileBBX(t, cli, source)
	return cli
}

func toolContent(t *testing.T, frame any) object {
	t.Helper()
	result := frame.(object)["result"].(object)
	items := result["content"].([]any)
	if len(items) != 1 || items[0].(object)["type"] != "text" {
		t.Fatal(result)
	}
	return items[0].(object)
}

func receiveRPC(t *testing.T, reader *bufio.Reader) any {
	t.Helper()
	raw, err := reader.ReadBytes('\n')
	if err != nil {
		t.Fatalf("incomplete MCP frame: %q (%v)", raw, err)
	}
	var response any
	if err := json.Unmarshal(raw, &response); err != nil {
		t.Fatal(err)
	}
	return response
}

// The frozen session comes from assembly.bbx_mcp.main. Successful argv/stdin
// pairs come separately from bind_mcp_workspace and mcp_args_to_cli_argv.
func TestBBXMCPProcess(t *testing.T) {
	var fixture struct {
		Baseline     string
		Cases        []struct{ Request, Reply any }
		Translations []struct{ Params, Expected object }
		Events       []object
		Exit         int
	}
	readBaseline(t, "bbx_mcp", &fixture)
	if fixture.Baseline != originalBBX || len(fixture.Cases) == 0 || len(fixture.Translations) != 15 {
		t.Fatal("incomplete bridge fixture")
	}
	root := t.TempDir()
	binary := filepath.Join(root, "bbx-mcp")
	compileBBX(t, binary, "./assembly/cmd/bbx-mcp")
	var limits struct {
		Baseline                       string
		Limit                          int
		Input, Output, Recovery, Event object
	}
	readBaseline(t, "bbx_mcp_limits", &limits)
	if limits.Baseline != originalBBX || limits.Limit <= 0 {
		t.Fatal("invalid MCP limits fixture")
	}
	cli := echoRuntime(t, root, limits.Limit)
	ctx, cancel := context.WithTimeout(t.Context(), 30*time.Second)
	defer cancel()
	child := exec.CommandContext(ctx, binary)
	child.Dir = root
	child.Env = append(isolatedProcess(root), "BBX_RUNTIME_BIN="+cli)
	var stderr bytes.Buffer
	child.Stderr = &stderr
	in, err := child.StdinPipe()
	if err != nil {
		t.Fatal(err)
	}
	out, err := child.StdoutPipe()
	if err != nil {
		t.Fatal(err)
	}
	if err = child.Start(); err != nil {
		t.Fatal(err)
	}
	defer func() {
		if child.ProcessState == nil {
			in.Close()
			cancel()
			child.Wait()
		}
	}()
	writer, reader := json.NewEncoder(in), bufio.NewReader(out)
	links := eventLinks{}
	listed := map[string]bool{}
	for i, pair := range fixture.Cases {
		if err := writer.Encode(pair.Request); err != nil {
			t.Fatal(err)
		}
		if pair.Reply == nil {
			continue
		}
		got := receiveRPC(t, reader)
		if frame, ok := pair.Reply.(object); ok {
			result, _ := frame["result"].(object)
			if result["isError"] == true {
				actual, expected := toolContent(t, got), toolContent(t, frame)
				compareReceipt(t, links, actual["text"].(string), expected["text"].(string))
				delete(actual, "text")
				delete(expected, "text")
			}
			if tools, ok := result["tools"].([]any); ok {
				for _, raw := range tools {
					listed[raw.(object)["name"].(string)] = true
				}
			}
		}
		if !reflect.DeepEqual(got, pair.Reply) {
			t.Fatalf("frame %d differs for %v: got %.1100v want %.1100v", i, pair.Request, got, pair.Reply)
		}
	}
	if len(listed) != len(fixture.Translations) {
		t.Fatalf("advertised %d tools", len(listed))
	}
	for i, tc := range fixture.Translations {
		name := tc.Params["name"].(string)
		if !listed[name] {
			t.Fatalf("unknown or repeated translation: %s", name)
		}
		delete(listed, name)
		id := 100 + i
		if err := writer.Encode(object{"jsonrpc": "2.0", "id": id, "method": "tools/call", "params": tc.Params}); err != nil {
			t.Fatal(err)
		}
		reply := receiveRPC(t, reader).(object)
		if reply["id"] != float64(id) || reply["jsonrpc"] != "2.0" || reply["result"].(object)["isError"] != false {
			t.Fatalf("%s: %v", name, reply)
		}
		var got object
		text := toolContent(t, reply)["text"].(string)
		if err := json.Unmarshal([]byte(text), &got); err != nil {
			t.Fatal(name, err, text)
		}
		tc.Expected["ok"], tc.Expected["profile"] = true, "mcp"
		if !reflect.DeepEqual(got, tc.Expected) {
			t.Errorf("%s: got %v want %v", name, got, tc.Expected)
		}
	}
	// Oversized input and oversized child output are distinct framing errors.
	requests := []object{
		{"jsonrpc": "2.0", "id": 1, "method": "ping", "params": object{"value": strings.Repeat("A", limits.Limit)}},
		{"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": object{"name": "bbx_status", "arguments": object{"repo": "/contract"}}},
		{"jsonrpc": "2.0", "id": 3, "method": "ping"},
	}
	for i, want := range []object{limits.Input, limits.Output, limits.Recovery} {
		if err := writer.Encode(requests[i]); err != nil {
			t.Fatal(err)
		}
		got := receiveRPC(t, reader).(object)
		switch i {
		case 0:
			details := got["error"].(object)["data"].(object)
			linked := want["error"].(object)["data"].(object)
			assigned, _ := details["preflight_event_id"].(string)
			if assigned == "" {
				t.Fatal("oversized request lost its event", got)
			}
			links[linked["preflight_event_id"].(string)] = assigned
			linked["preflight_event_id"] = assigned
			fixture.Events = append(fixture.Events, limits.Event)
		case 1:
			actual, expected := toolContent(t, got), toolContent(t, want)
			compareReceipt(t, links, actual["text"].(string), expected["text"].(string))
			delete(actual, "text")
			delete(expected, "text")
		}
		if !reflect.DeepEqual(got, want) {
			t.Fatalf("limit response %d: got %v want %v", i, got, want)
		}
	}
	if err := in.Close(); err != nil {
		t.Fatal(err)
	}
	extra, err := io.ReadAll(reader)
	if err != nil || len(extra) != 0 {
		t.Fatal(err, string(extra))
	}
	if err := child.Wait(); err != nil || child.ProcessState.ExitCode() != fixture.Exit || strings.TrimSpace(stderr.String()) != "" {
		t.Fatal(err, stderr.String())
	}
	checkEvents(t, root, links, fixture.Events)
}
