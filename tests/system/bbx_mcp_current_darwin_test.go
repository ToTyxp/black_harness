package system_test

import (
	"bufio"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"syscall"
	"testing"
	"time"
)

// Both bridge images are the real bbx-mcp. Only their sibling bbx is a Go
// peer. It reports its own release and never connects to a pool or a model.
const versionPeer = `package main
import("encoding/json";"os";"path/filepath";"strconv";"syscall")
func main(){
    if _,set:=os.LookupEnv("BBX_RUNTIME_BIN");set || os.Getenv("BBX_OUTPUT_PROFILE")!="mcp" || os.Args[1]!="status" {os.Exit(2)}
    release:=filepath.Base(filepath.Dir(filepath.Dir(filepath.Dir(os.Args[0]))))
    home:=os.Getenv("HOME")
    if err:=os.WriteFile(filepath.Join(home,"called-"+release),nil,0600);err!=nil {panic(err)}
    if len(os.Args)>2 && os.Args[2]=="--stats"{
        gate,err:=os.Open(filepath.Join(home,"gate"));if err!=nil {panic(err)}
        defer gate.Close()
        if err:=os.WriteFile(filepath.Join(home,"started.tmp"),[]byte(strconv.Itoa(os.Getpid())),0600);err!=nil {panic(err)}
        if err:=os.Rename(filepath.Join(home,"started.tmp"),filepath.Join(home,"started"));err!=nil {panic(err)}
        if err:=syscall.Flock(int(gate.Fd()),syscall.LOCK_SH);err!=nil {panic(err)}
    }
    json.NewEncoder(os.Stdout).Encode(map[string]any{"ok":true,"release":release,"parent":os.Getppid()})
}
`

// Watch the exact PID started here. A reply from a newly selected CLI alone
// would not prove that the long-running bridge actually replaced its image.
func watchBridge(t *testing.T, pid int) func(bool) {
	t.Helper()
	queue, err := syscall.Kqueue()
	workflowOK(t, err)
	syscall.CloseOnExec(queue)
	t.Cleanup(func() { workflowOK(t, syscall.Close(queue)) })
	var event syscall.Kevent_t
	syscall.SetKevent(&event, pid, syscall.EVFILT_PROC, syscall.EV_ADD|syscall.EV_CLEAR)
	event.Fflags = syscall.NOTE_EXEC | syscall.NOTE_EXIT
	_, err = syscall.Kevent(queue, []syscall.Kevent_t{event}, nil, nil)
	workflowOK(t, err)
	return func(expect bool) {
		t.Helper()
		var events [1]syscall.Kevent_t
		var timeout syscall.Timespec
		if expect {
			timeout = syscall.NsecToTimespec(workflowJobTimeout.Nanoseconds())
		}
		n, err := syscall.Kevent(queue, nil, events[:], &timeout)
		workflowOK(t, err)
		if !expect && n == 0 {
			return
		}
		e := events[0]
		if !expect || n != 1 || e.Ident != uint64(pid) || e.Fflags&syscall.NOTE_EXEC == 0 || e.Fflags&syscall.NOTE_EXIT != 0 || e.Flags&syscall.EV_ERROR != 0 {
			t.Fatalf("bridge %d expected exec=%v, received %d events: %+v", pid, expect, n, e)
		}
		t.Logf("observed exec of bridge PID %d", pid)
	}
}

// Keep a read descriptor only to inspect the test's own pipe. The bridge is
// the sole consumer. EVFILT_READ reports how many bytes remain in the kernel,
// independent of how the bridge groups its reads or buffers partial frames.
func observeBridgeInput(t *testing.T, reader *os.File) func() int64 {
	t.Helper()
	queue, err := syscall.Kqueue()
	workflowOK(t, err)
	syscall.CloseOnExec(queue)
	t.Cleanup(func() { workflowOK(t, syscall.Close(queue)) })
	var filter syscall.Kevent_t
	syscall.SetKevent(&filter, int(reader.Fd()), syscall.EVFILT_READ, syscall.EV_ADD)
	_, err = syscall.Kevent(queue, []syscall.Kevent_t{filter}, nil, nil)
	workflowOK(t, err)
	return func() int64 {
		t.Helper()
		var events [1]syscall.Kevent_t
		n, err := syscall.Kevent(queue, nil, events[:], &syscall.Timespec{})
		workflowOK(t, err)
		if n == 0 {
			return 0
		}
		ev := events[0]
		if ev.Ident != filter.Ident || ev.Filter != syscall.EVFILT_READ || ev.Flags&(syscall.EV_ERROR|syscall.EV_EOF) != 0 {
			t.Fatalf("unexpected pipe event: %+v", ev)
		}
		return ev.Data
	}
}

func switchedCLI(t *testing.T, session *runtimeSession, frame object, release string) {
	t.Helper()
	var value object
	workflowOK(t, json.Unmarshal([]byte(toolContent(t, frame)["text"].(string)), &value))
	if frame["result"].(object)["isError"] != false || value["ok"] != true || value["release"] != release || value["parent"] != float64(session.child.Process.Pid) {
		t.Fatalf("unexpected CLI identity %v", value)
	}
}

func currentPeerPID(t *testing.T, dir string) int {
	t.Helper()
	deadline := time.Now().Add(workflowJobTimeout)
	for {
		raw, err := os.ReadFile(filepath.Join(dir, "started"))
		if err == nil {
			pid, err := strconv.Atoi(string(raw))
			if err != nil || pid <= 1 {
				t.Fatal("invalid peer marker", string(raw), err)
			}
			return pid
		}
		if !errors.Is(err, os.ErrNotExist) || time.Now().After(deadline) {
			t.Fatal("no active call", err)
		}
		time.Sleep(workflowStatusPoll)
	}
}

// See 34b70c13 tests/assembly/test_bbx_mcp.py: contract mismatch, protocol
// handover, outstanding response workers and the partial-frame boundary.
func TestBBXMCPCurrent(t *testing.T) {
	var f workflowFixture
	readBaseline(t, "workflow", &f)
	if f.Baseline != originalBBX || f.Version == "" {
		t.Fatal("missing release contract")
	}
	root := t.TempDir()
	releases := filepath.Join(root, "releases")
	source := filepath.Join(root, "peer.go")
	workflowOK(t, os.WriteFile(source, []byte(versionPeer), 0600))
	bridge, cli := filepath.Join(root, "bridge"), filepath.Join(root, "peer")
	compileBBX(t, bridge, "./assembly/cmd/bbx-mcp")
	compileBBX(t, cli, source)
	image, err := os.ReadFile(bridge)
	workflowOK(t, err)
	install := func(name, version string, supported bool) string {
		t.Helper()
		runtime := filepath.Join(releases, name, "bbx-runtime")
		bin, meta := filepath.Join(runtime, "bin"), filepath.Join(runtime, "contracts", "cli")
		workflowOK(t, os.MkdirAll(bin, 0700))
		workflowOK(t, os.MkdirAll(meta, 0700))
		workflowOK(t, os.Link(cli, filepath.Join(bin, "bbx")))
		entry := filepath.Join(bin, "bbx-mcp")
		workflowOK(t, os.WriteFile(entry, image, 0500))
		manifest := object{"contract_version": version, "bridge_handover": supported}
		workflowOK(t, os.WriteFile(filepath.Join(meta, "contract.json"), []byte(workflowJSON(t, manifest)), 0400))
		return entry
	}
	activate := func(name string) {
		t.Helper()
		link := filepath.Join(releases, "current")
		workflowOK(t, os.Symlink(name, link+".new"))
		workflowOK(t, os.Rename(link+".new", link))
	}
	first := install("initial", f.Version, true)
	install("incompatible", "different", true)
	install("no-handover", f.Version, false)
	install("next", f.Version, true)
	install("last", f.Version, true)
	activate("initial")
	ctx, cancel := context.WithTimeout(t.Context(), 3*workflowStepTimeout)
	defer cancel()
	cmd := exec.CommandContext(ctx, first)
	cmd.Dir, cmd.Env = root, isolatedProcess(root)
	inputReader, input, err := os.Pipe()
	workflowOK(t, err)
	defer inputReader.Close()
	defer input.Close()
	cmd.Stdin = inputReader
	unread := observeBridgeInput(t, inputReader)
	initialization := `{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26"}}` + "\n"
	_, err = io.WriteString(input, initialization)
	workflowOK(t, err)
	if got := unread(); got != int64(len(initialization)) {
		t.Fatalf("unstarted bridge: %d pending bytes, expected %d", got, len(initialization))
	}
	output, err := cmd.StdoutPipe()
	workflowOK(t, err)
	s := &runtimeSession{t: t, child: cmd, input: input, output: bufio.NewReader(output), cancel: cancel}
	cmd.Stderr = &s.diag
	workflowOK(t, cmd.Start())
	defer s.close()
	execEvent := watchBridge(t, cmd.Process.Pid)
	s.id = 1
	initial := receiveRPC(t, s.output).(object)
	if initial["id"] != float64(s.id) {
		t.Fatal(initial)
	}
	hello := initial["result"].(object)
	if hello["protocolVersion"] != "2025-03-26" {
		t.Fatal(hello)
	}
	workflowOK(t, json.NewEncoder(input).Encode(object{"jsonrpc": "2.0", "method": "notifications/initialized"}))

	activate("incompatible")
	refused := s.call("status", object{}, false)
	if refused["code"] != "MCP_CONTRACT_MISMATCH" || !strings.Contains(fmt.Sprint(refused["error"]), "runtime different") {
		t.Fatal(refused)
	}
	if _, err := os.Stat(filepath.Join(root, "called-incompatible")); !os.IsNotExist(err) {
		t.Fatal("incompatible CLI invoked", err)
	}
	execEvent(false)
	activate("no-handover")
	status := object{"name": "bbx_status", "arguments": object{}}
	switchedCLI(t, s, s.request("tools/call", status), "no-handover")
	execEvent(false)

	activate("initial")
	gate, err := os.OpenFile(filepath.Join(root, "gate"), os.O_CREATE|os.O_EXCL|os.O_RDWR, 0600)
	workflowOK(t, err)
	var peer int
	defer func() {
		if gate != nil {
			gate.Close()
		}
		if peer > 1 {
			waitForProcessExit(t, peer)
		}
	}()
	workflowOK(t, syscall.Flock(int(gate.Fd()), syscall.LOCK_EX))
	request := object{"jsonrpc": "2.0", "id": "held", "method": "tools/call", "params": object{"name": "bbx_status", "arguments": object{"stats": true}}}
	workflowOK(t, json.NewEncoder(input).Encode(request))
	peer = currentPeerPID(t, root)
	activate("next")
	// The ping proves the old bridge processed a frame after current moved,
	// while the CLI process still holds its original request open.
	s.request("ping", object{})
	execEvent(false)
	workflowOK(t, gate.Close())
	gate = nil
	held := receiveRPC(t, s.output).(object)
	if held["id"] != "held" {
		t.Fatal(held)
	}
	switchedCLI(t, s, held, "initial")
	// No more input has arrived. An idle bridge must follow current on its own.
	execEvent(true)
	switchedCLI(t, s, s.request("tools/call", status), "next")
	execEvent(false)

	// Send the batch prefix before cutover. The preceding ping alone
	// cannot establish whether the prefix has left the pipe.
	_, err = io.WriteString(input, `{"jsonrpc":"2.0","id":40,"method":"ping"}`+"\n"+`[{"jsonrpc":"2.0",`)
	workflowOK(t, err)
	if reply := receiveRPC(t, s.output).(object); reply["id"] != float64(40) {
		t.Fatal(reply)
	}
	deadline := time.Now().Add(workflowJobTimeout)
	for pending := unread(); pending != 0; pending = unread() {
		if time.Now().After(deadline) {
			t.Fatalf("batch prefix still in pipe: %d bytes", pending)
		}
		time.Sleep(workflowStatusPoll)
	}
	t.Log("before changing current: batch prefix sent, zero unread pipe bytes")
	activate("last")
	_, err = io.WriteString(input, `"id":41,"method":"ping"}]`+"\n")
	workflowOK(t, err)
	batchPing(t, s, 41)
	execEvent(true)
	// The second replacement must keep the protocol and every pipelined frame.
	_, err = io.WriteString(input, `[{"jsonrpc":"2.0","id":42,"method":"ping"}]`+"\n"+`[{"jsonrpc":"2.0","id":43,"method":"ping"}]`+"\n")
	workflowOK(t, err)
	batchPing(t, s, 42)
	batchPing(t, s, 43)
	switchedCLI(t, s, s.request("tools/call", status), "last")
	execEvent(false)
}

func batchPing(t *testing.T, s *runtimeSession, id int) {
	t.Helper()
	reply := receiveRPC(t, s.output)
	batch, ok := reply.([]any)
	if !ok || len(batch) != 1 || batch[0].(object)["id"] != float64(id) || batch[0].(object)["result"] == nil {
		t.Fatalf("lost batch protocol at request %d: %v", id, reply)
	}
}
