package appserver

import (
	"context"
	"encoding/json"
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"syscall"
	"testing"

	"bbx-go/boxes/codex_runner/apphold"
	"bbx-go/boxes/codex_runner/defaults"
)

// Replay the recorded handshake before a synthetic catalog page. This peer
// has neither a model client nor any network or subprocess capability.
const fixedPeer = `package main
import ("encoding/json"; "os"; "fmt"; "strings"; "io"; "time")
func main() {
	if _,err:=os.Stat("ignore-eof");err==nil{time.Sleep(30*time.Second);return}
	if strings.Join(os.Args[1:]," ")!="--no-daemon app-server --stdio"{os.Exit(13)}
	type request struct{ID *int;Method string;Params map[string]any}
	var m,ready,list request
	in:=json.NewDecoder(os.Stdin)
	out:=json.NewEncoder(os.Stdout)
	if in.Decode(&m)!=nil || m.Method!="initialize" || m.ID==nil || *m.ID!=1{return}
	if m.Params["clientInfo"].(map[string]any)["name"]!="bbx-runner" || m.Params["capabilities"].(map[string]any)["experimentalApi"]!=true{return}
	fmt.Fprint(os.Stderr,"peer")
	raw,err:=os.ReadFile("initialize.jsonl")
	if err!=nil{return}
	if _,err=os.Stdout.Write(raw);err!=nil{return}
	if in.Decode(&ready)!=nil || ready.Method!="initialized" || ready.ID!=nil{return}
	if in.Decode(&list)!=nil || list.Method!="model/list" || list.ID==nil || *list.ID!=*m.ID+1{return}
	out.Encode(map[string]any{"id":*list.ID,"result":map[string]any{"data":[]any{map[string]any{"model":"fixed"}},"nextCursor":nil}})
	io.Copy(io.Discard,os.Stdin)
}`

func peerBinary(t *testing.T) string {
	t.Helper()
	dir := t.TempDir()
	src, binary := filepath.Join(dir, "peer.go"), filepath.Join(dir, "bbx-fixed-peer")
	check(t, os.WriteFile(src, []byte(fixedPeer), 0600))
	cmd := exec.Command("go", "build", "-o", binary, src)
	cmd.Env = []string{"GOENV=off", "GOTOOLCHAIN=local", "CGO_ENABLED=0", "GOWORK=off", "GOPROXY=off"}
	for _, name := range []string{"PATH", "GOCACHE", "HOME", "TMPDIR", "GOMODCACHE", "GOPATH"} {
		cmd.Env = append(cmd.Env, name+"="+os.Getenv(name))
	}
	if data, err := cmd.CombinedOutput(); err != nil {
		t.Fatalf("build peer: %v %s", err, data)
	}
	return binary
}

func TestAppServerProcess(t *testing.T) {
	data, err := os.ReadFile("../../../tests/fixtures/runnerprocess.json")
	check(t, err)
	var fixture struct {
		InitializeFrames []json.RawMessage `json:"initialize_frames"`
		Cases            []struct {
			First int `json:"first_request_id"`
			PID   *int
		}
	}
	check(t, json.Unmarshal(data, &fixture))
	config := t.TempDir()
	check(t, os.Chmod(config, 0700))
	a := NewAppServer(config, "instance").Replacement()
	if a.PID() != 0 || fixture.Cases[0].PID != nil || !a.Close(t.Context()) || !a.WaitExited(t.Context()) {
		t.Fatal("new app must be offline")
	}
	binary := peerBinary(t)
	if len(fixture.InitializeFrames) != 2 {
		t.Fatal("missing initialization reply or asynchronous notification")
	}
	var hello struct{ ID int }
	var notice map[string]any
	check(t, json.Unmarshal(fixture.InitializeFrames[0], &hello))
	check(t, json.Unmarshal(fixture.InitializeFrames[1], &notice))
	if _, request := notice["id"]; request || hello.ID != fixture.Cases[0].First || notice["method"] != "remoteControl/status/changed" {
		t.Fatal("handshake must include a notification without a request ID")
	}
	dir := t.TempDir()
	var frames strings.Builder
	enc := json.NewEncoder(&frames)
	for _, frame := range fixture.InitializeFrames {
		check(t, enc.Encode(frame))
	}
	check(t, os.WriteFile(filepath.Join(dir, "initialize.jsonl"), []byte(frames.String()), 0600))
	t.Cleanup(func() { a.Close(context.Background()) })
	check(t, a.Start(t.Context(), binary, dir, nil))
	ctx, cancel := context.WithTimeout(t.Context(), defaults.AppRPCTimeout)
	defer cancel()
	reply, err := a.Call(ctx, "model/list", Message{"includeHidden": true, "limit": defaults.ModelCatalogPageSize})
	check(t, err)
	rows, ok := reply["data"].([]any)
	if a.PID() <= 0 || !ok || len(rows) != 1 || rows[0].(Message)["model"] != "fixed" {
		t.Fatalf("notification interfered with the catalog request: %+v", reply)
	}
	if !a.Close(t.Context()) {
		t.Fatal("shutdown not confirmed")
	}
	released, err := apphold.Released(config)
	check(t, err)
	if !released {
		t.Fatal("app hold not released")
	}
	log, err := os.ReadFile(filepath.Join(config, "app-server.stderr.log"))
	check(t, err)
	if string(log) != "peer" {
		t.Fatalf("unexpected log %q", log)
	}
	// A publication failure must not send the initialization request.
	blocked := filepath.Join(config, "blocked")
	check(t, os.WriteFile(blocked, nil, 0600))
	stalled := t.TempDir()
	check(t, os.WriteFile(filepath.Join(stalled, "ignore-eof"), nil, 0600))
	child, err := a.launch(binary, stalled, nil)
	check(t, err)
	unpublished := NewAppServer(blocked, "instance")
	if err := unpublished.initialize(t.Context(), child); err == nil {
		t.Fatal("missing publication")
	}
	select {
	case <-child.exited:
	default:
		t.Fatal("returned before the unpublished child exited")
	}
	if child.cmd.ProcessState == nil || child.cmd.ProcessState.Success() {
		t.Fatal("unowned peer ignored EOF and retained the app hold")
	}
	released, err = apphold.Released(config)
	check(t, err)
	if !released {
		t.Fatal("unpublished child retained inherited hold")
	}
	// An app-server that exits before replying is not ready.
	b := a.Replacement()
	defer b.Close(context.Background())
	badPeer, err := a.launch(binary, t.TempDir(), nil)
	check(t, err)
	check(t, badPeer.stdin.Close())
	if err := b.initialize(t.Context(), badPeer); err == nil {
		t.Fatal("closed initialization succeeded")
	}
}

func TestProcessErrors(t *testing.T) {
	dir := t.TempDir()
	bad := filepath.Join(dir, "file")
	check(t, os.WriteFile(bad, nil, 0600))
	missing := filepath.Join(dir, "missing")
	if err := NewAppServer(bad, "instance").Start(t.Context(), missing, dir, nil); err == nil {
		t.Fatal("invalid config")
	}
	a := NewAppServer(dir, "instance")
	if err := a.Start(t.Context(), missing, dir, nil); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("missing executable: %v", err)
	}
	cmd := exec.Command(missing)
	cmd.Stdin = strings.NewReader("unavailable")
	if _, err := startChild(cmd); err == nil {
		t.Fatal("duplicate stdin")
	}
	a = NewAppServer(bad, "instance")
	a.process = &childProcess{}
	if a.Close(t.Context()) {
		t.Fatal("reported impossible shutdown")
	}
	a = NewAppServer(t.TempDir(), "instance")
	a.process = &childProcess{}
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	if a.Close(ctx) {
		t.Fatal("premature shutdown")
	}
}

func TestStaleStateRemovalError(t *testing.T) {
	// Never share the previous failed launch's inherited process lock.
	config := t.TempDir()
	blocked := filepath.Join(config, "app-server.json")
	occupied := filepath.Join(blocked, "occupied")
	check(t, os.Mkdir(blocked, 0700))
	check(t, os.WriteFile(occupied, []byte("keep"), 0600))
	app := NewAppServer(config, "instance")
	err := app.Start(t.Context(), filepath.Join(config, "missing"), config, nil)
	var pathErr *os.PathError
	if !errors.As(err, &pathErr) || pathErr.Op != "remove" || pathErr.Path != blocked || !errors.Is(err, syscall.ENOTEMPTY) {
		t.Fatalf("expected removal of the occupied state path to fail: %v", err)
	}
	data, err := os.ReadFile(occupied)
	check(t, err)
	released, err := apphold.Released(config)
	check(t, err)
	if string(data) != "keep" || !released || app.PID() != 0 {
		t.Fatal("failed removal changed state, retained the lock or launched a child")
	}
}
