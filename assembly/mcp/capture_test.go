package mcp

import (
	"bytes"
	"context"
	"errors"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"syscall"
	"testing"
	"time"

	"bbx-go/contracts/cli/grammar"
	"bbx-go/contracts/cli/receipt"
)

// Compile a Go-only CLI double. The executable sees only this test's temporary
// files and responds over the same pipes used by a real release.
func fakeCLI(t *testing.T) string {
	t.Helper()
	root := t.TempDir()
	source := filepath.Join(root, "cli.go")
	binary := filepath.Join(root, "bbx")
	put(t, source, strings.ReplaceAll(`package main
import("os";"fmt";"io";"strings";"syscall";"os/exec";"os/signal";"time";"encoding/json")
func main(){
  if len(os.Args)>2 && os.Args[2]=="--probe" {
    json.NewEncoder(os.Stdout).Encode(map[string]string{"contract_version":os.Getenv("VERSION")})
    return
  }
  switch os.Args[1] {
  case "bad":os.Stdout.Write([]byte{255})
  case "kill":syscall.Kill(os.Getpid(),syscall.SIGKILL)
  case "hang":time.Sleep(time.Minute)
  case "linger":
    child:=exec.Command(os.Args[0],"descendant")
    if err:=child.Start();err!=nil {panic(err)}
    time.Sleep(time.Minute)
  case "descendant","ignore":
    signal.Ignore(syscall.SIGTERM)
    os.WriteFile(os.Getenv("MARKER"),[]byte(fmt.Sprint(os.Getpid())),0600)
    time.Sleep(time.Minute)
  case "large":fmt.Print(strings.Repeat("x",LIMIT))
  case "submit":fmt.Print(strings.Repeat("x",LIMIT+1))
  default:
    body,_:=io.ReadAll(os.Stdin)
    fmt.Fprint(os.Stderr,"diagnostic")
    json.NewEncoder(os.Stdout).Encode(map[string]any{"ok":true,"payload":string(body),"profile":os.Getenv("BBX_OUTPUT_PROFILE"),"args":os.Args[1:]})
  }
}
`, "LIMIT", strconv.Itoa(receipt.MCPOutputLimitBytes)))
	cmd := exec.Command("go", "build", "-o", binary, source)
	cmd.Dir = root
	cmd.Env = []string{"PATH=" + os.Getenv("PATH"), "HOME=" + root, "TMPDIR=" + root, "CGO_ENABLED=0", "GOWORK=off", "GOENV=off", "GOTOOLCHAIN=local", "GOPROXY=off", "GOCACHE=" + os.Getenv("GOCACHE")}
	if out, err := cmd.CombinedOutput(); err != nil {
		t.Fatalf("build test CLI: %v %s", err, out)
	}
	return binary
}

func TestCLIProcess(t *testing.T) {
	cli := fakeCLI(t)
	var diag bytes.Buffer
	b := newBridge(Config{Workspace: "/workspace", Env: map[string]string{"BBX_RUNTIME_BIN": cli, "VERSION": grammar.ContractVersion}}, io.Discard, &diag)
	ctx := context.Background()
	text := assertTool(t, b.call(ctx, object{"name": "bbx_consult", "arguments": object{"prompt_text": "-"}}), false, `"payload":"-"`)
	if !strings.Contains(text, `"profile":"mcp"`) || !strings.Contains(text, `"/workspace"`) || !strings.Contains(diag.String(), "diagnostic") {
		t.Fatalf("forwarding: %s %s", text, &diag)
	}
	_, content, err := b.capture(ctx, cli, []string{"large"}, nil)
	if err != nil || len(content) != receipt.MCPOutputLimitBytes {
		t.Fatalf("exact limit: %d %v", len(content), err)
	}
	result := b.call(ctx, object{"name": "bbx_submit", "arguments": object{"repo": "/repo", "branch": "feat/t", "request_id": "req"}})
	if text := assertTool(t, result, true, "MCP_OUTPUT_LIMIT_EXCEEDED"); !strings.Contains(text, "req") || len(text) > receipt.MCPOutputLimitBytes {
		t.Fatal("invalid oversize projection")
	}
	if code, content, err := b.capture(ctx, cli, []string{"bad"}, nil); code != 0 || content != "" || err != nil {
		t.Fatal(code, content, err)
	}
	if code, _, err := b.capture(ctx, cli, []string{"kill"}, nil); code != -int(syscall.SIGKILL) || err != nil {
		t.Fatal(code, err)
	}
	b.diagnostics = broken{}
	if _, _, err := b.capture(ctx, cli, []string{"status"}, nil); err == nil {
		t.Fatal("missing diagnostic write error")
	}
	expired, cancel := context.WithDeadline(ctx, time.Now().Add(-time.Second))
	defer cancel()
	if _, _, err := b.capture(expired, cli, nil, nil); err == nil || !strings.Contains(err.Error(), "timed out") {
		t.Fatal(err)
	}
	limited, stop := context.WithTimeout(ctx, 150*time.Millisecond)
	defer stop()
	if _, _, err := b.capture(limited, cli, []string{"hang"}, nil); err == nil || !strings.Contains(err.Error(), "timed out") {
		t.Fatal(err)
	}
}

func markerPID(t *testing.T, path string) int {
	t.Helper()
	deadline := time.Now().Add(5 * time.Second)
	for time.Now().Before(deadline) {
		data, _ := os.ReadFile(path)
		if pid, err := strconv.Atoi(string(data)); err == nil {
			return pid
		}
		time.Sleep(10 * time.Millisecond)
	}
	t.Fatal("test child did not start")
	return 0
}

func TestGroupCancellation(t *testing.T) {
	cli := fakeCLI(t)
	for _, mode := range []string{"ignore", "linger"} {
		t.Run(mode, func(t *testing.T) {
			marker := filepath.Join(t.TempDir(), "pid")
			b := newBridge(Config{Env: map[string]string{"MARKER": marker}}, io.Discard, io.Discard)
			b.timeout.ChildTermGraceSec = 0.15
			ctx, cancel := context.WithCancel(context.Background())
			defer cancel()
			done := make(chan error, 1)
			go func() {
				_, _, err := b.capture(ctx, cli, []string{mode}, nil)
				done <- err
			}()
			pid := markerPID(t, marker)
			cancel()
			if err := <-done; err == nil || !strings.Contains(err.Error(), "cancelled") {
				t.Fatal(err)
			}
			deadline := time.Now().Add(3 * time.Second)
			for !errors.Is(syscall.Kill(pid, 0), syscall.ESRCH) {
				if time.Now().After(deadline) {
					t.Fatal("cancelled process still alive")
				}
				time.Sleep(10 * time.Millisecond)
			}
		})
	}
}

func TestPipeError(t *testing.T) {
	if err := pipeError(io.ErrUnexpectedEOF); err != io.ErrUnexpectedEOF {
		t.Fatalf("lost pipe error: %v", err)
	}
}
