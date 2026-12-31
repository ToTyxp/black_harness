package integration

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"bbx-go/contracts/cli/grammar"
)

// Exercise a real exec handover. The successor is a Go protocol fixture that
// acknowledges a ping only if it received both the negotiated version and the
// original stdin. No business executable or model is launched.
func TestMCPMainHandover(t *testing.T) {
	root := t.TempDir()
	env := []string{"PATH=" + os.Getenv("PATH"), "HOME=" + root, "TMPDIR=" + root}
	put := func(name, text string) {
		t.Helper()
		if err := os.MkdirAll(filepath.Dir(name), 0700); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(name, []byte(text), 0600); err != nil {
			t.Fatal(err)
		}
	}
	build := func(program, source string) {
		t.Helper()
		cmd := exec.Command("go", "build", "-o", program, source)
		cmd.Dir = "../.."
		cmd.Env = append(env, "GOCACHE="+os.Getenv("GOCACHE"), "GOENV=off", "GOWORK=off", "GOTOOLCHAIN=local", "GOPROXY=off", "CGO_ENABLED=0", "GOFLAGS=-mod=readonly -buildvcs=false")
		if b, err := cmd.CombinedOutput(); err != nil {
			t.Fatalf("build %s: %v %s", program, err, b)
		}
	}
	releases := filepath.Join(root, "releases")
	first := filepath.Join(releases, "old", "bbx-runtime", "bin", "bbx-mcp")
	successor := filepath.Join(releases, "new", "bbx-runtime")
	helper := filepath.Join(root, "successor.go")
	put(helper, `package main
import("bufio";"os";"fmt";"strings";"path/filepath")
func main(){
 for key,dir:=range map[string]string{"BBX_CONFIG_DIR":"config","BBX_LOG_DIR":"logs","BBX_CACHE_DIR":"cache","XDG_CACHE_HOME":"xdg","CODEX_HOME":"empty","CODEX_BIN":"absent"}{
   if os.Getenv(key)!=filepath.Join(os.Getenv("HOME"),dir){os.Exit(2)}
 }
 if os.Getenv("BBX_PROXY_HOST")!="127.0.0.1" || os.Getenv("BBX_PROXY_PORT")!="18765" || os.Getenv("TZ")!="Asia/Shanghai" || os.Getenv("UNRELATED")!=""{os.Exit(3)}
 line,err:=bufio.NewReader(os.Stdin).ReadString('\n')
 if err!=nil || !strings.Contains(line,"ping") || len(os.Args)!=2 {os.Exit(1)}
 fmt.Println(os.Args[1])
}
`)
	build(first, "./assembly/cmd/bbx-mcp")
	t.Run("closed output", func(t *testing.T) {
		reader, writer, err := os.Pipe()
		if err != nil {
			t.Fatal(err)
		}
		if err := reader.Close(); err != nil {
			t.Fatal(err)
		}
		defer writer.Close()
		process := exec.CommandContext(t.Context(), first)
		process.Env, process.Dir = env, root
		process.Stdin = strings.NewReader(`{"jsonrpc":"2.0","id":1,"method":"ping"}` + "\n")
		process.Stdout = writer
		if err := process.Run(); err != nil {
			t.Fatalf("broken output must run graceful bridge shutdown: %v", err)
		}
	})
	build(filepath.Join(successor, "bin", "bbx-mcp"), helper)
	put(filepath.Join(successor, "bin", "bbx"), "unused")
	put(filepath.Join(successor, "contracts", "cli", "contract.json"), fmt.Sprintf(`{"contract_version":%q,"bridge_handover":true}`, grammar.ContractVersion))
	ctx, cancel := context.WithTimeout(t.Context(), 10*time.Second)
	defer cancel()
	cmd := exec.CommandContext(ctx, first)
	cmd.Dir = root
	cmd.Env = append(env, "BBX_PROXY_HOST=127.0.0.1", "BBX_PROXY_PORT=18765", "TZ=Asia/Shanghai",
		"BBX_CONFIG_DIR="+filepath.Join(root, "config"), "BBX_LOG_DIR="+filepath.Join(root, "logs"),
		"BBX_CACHE_DIR="+filepath.Join(root, "cache"), "XDG_CACHE_HOME="+filepath.Join(root, "xdg"),
		"CODEX_HOME="+filepath.Join(root, "empty"), "CODEX_BIN="+filepath.Join(root, "absent"), "UNRELATED=unrelated")
	in, err := cmd.StdinPipe()
	if err != nil {
		t.Fatal(err)
	}
	out, err := cmd.StdoutPipe()
	if err != nil {
		t.Fatal(err)
	}
	var stderr bytes.Buffer
	cmd.Stderr = &stderr
	if err := cmd.Start(); err != nil {
		t.Fatal(err)
	}
	defer func() {
		in.Close()
		cancel()
		if cmd.ProcessState == nil {
			_ = cmd.Wait()
		}
	}()
	if _, err := fmt.Fprintln(in, `{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26"}}`); err != nil {
		t.Fatal(err)
	}
	reader := bufio.NewReader(out)
	line, err := reader.ReadBytes('\n')
	if err != nil {
		t.Fatal(err)
	}
	var hello struct {
		Result struct{ ProtocolVersion string }
	}
	if err := json.Unmarshal(line, &hello); err != nil || hello.Result.ProtocolVersion != "2025-03-26" {
		t.Fatalf("hello %s: %v", line, err)
	}
	if err := os.Symlink("new", filepath.Join(releases, "current")); err != nil {
		t.Fatal(err)
	}
	if _, err := fmt.Fprintln(in, `{"jsonrpc":"2.0","id":2,"method":"ping"}`); err != nil {
		t.Fatal(err)
	}
	if err := in.Close(); err != nil {
		t.Fatal(err)
	}
	answer, err := reader.ReadString('\n')
	if err != nil || strings.TrimSpace(answer) != "--protocol-version="+hello.Result.ProtocolVersion {
		t.Fatalf("handover reply %q, %v", answer, err)
	}
	if err := cmd.Wait(); err != nil || stderr.Len() != 0 {
		t.Fatalf("bridge: %v %s", err, &stderr)
	}
}
