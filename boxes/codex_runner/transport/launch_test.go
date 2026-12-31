package transport

import (
	"bytes"
	"errors"
	"io"
	"net"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"bbx-go/boxes/codex_runner/diagnostics"
)

// A local Go peer speaks only the startup/status handshake. No Codex process
// is involved and the peer exits after replying to its single request.
const peerSource = `package main
import(
    "encoding/json"
    "fmt"
    "net"
    "os"
    "path/filepath"
    "strings"
    "time"
)
func main(){
    config,mode:=os.Args[1],os.Args[2]
    source,present:=os.LookupEnv("CODEX_HOME")
    if mode=="ready" {
        if !present || source!=filepath.Join(os.Getenv("HOME"),"source home"){panic("source Codex home lost at launch")}
    } else if present {panic("invented source Codex home")}
    if _,leaked:=os.LookupEnv("CODEX_UNRELATED_SETTING");leaked{panic("unexpected host variable")}
    if mode=="failure"{fmt.Fprint(os.Stderr,"head"+strings.Repeat("x",6000)+"tail");os.Exit(1)}
    if mode=="wait"{time.Sleep(10*time.Second);return}
    if os.Args[3]!="snapshot"||os.Args[4]!="3"||os.Getenv("UNRELATED_HOST_SETTING")!=""{panic("invalid launch arguments")}
    if _,err:=os.NewFile(3,"lock").Stat();err!=nil{panic(err)}
    var input map[string]any
    if err:=json.NewDecoder(os.Stdin).Decode(&input);err!=nil{panic(err)}
    if input["proxy"].(map[string]any)["mode"]!="local"||len(input["denied_paths"].([]any))!=1||input["denied_paths"].([]any)[0]!="deny"{panic("invalid bootstrap frame")}
    socket:=filepath.Join(config,"pool.sock")
    listener,err:=net.ListenUnix("unix",&net.UnixAddr{Name:socket,Net:"unix"})
    if err!=nil{panic(err)}
    defer listener.Close()
    if err:=os.Chmod(socket,0600);err!=nil{panic(err)}
    fmt.Fprint(os.Stderr,"local peer ready")
    state,err:=json.Marshal(map[string]string{"socket_path":socket,"token":"local"})
    if err!=nil{panic(err)}
    if err=os.WriteFile(filepath.Join(config,"pool-state.json"),append(state,'\n'),0600);err!=nil{panic(err)}
    listener.SetDeadline(time.Now().Add(5*time.Second))
    conn,err:=listener.Accept()
    if err!=nil{panic(err)}
    defer conn.Close()
    var request map[string]string
    if err=json.NewDecoder(conn).Decode(&request);err!=nil{panic(err)}
    if request["action"]!="status"||request["token"]!="local"{panic("bad control frame")}
    fmt.Fprintf(conn,"{\"pid\":%d}\n",os.Getpid())
}
`

func buildPeer(t *testing.T) string {
	t.Helper()
	root := t.TempDir()
	source := filepath.Join(root, "peer.go")
	if err := os.WriteFile(source, []byte(peerSource), 0600); err != nil {
		t.Fatal(err)
	}
	path := filepath.Join(root, "peer")
	cmd := exec.Command("go", "build", "-o", path, source)
	for _, key := range []string{"PATH", "HOME", "TMPDIR", "GOCACHE", "GOPATH", "GOMODCACHE"} {
		cmd.Env = append(cmd.Env, key+"="+os.Getenv(key))
	}
	cmd.Env = append(cmd.Env, "GOTOOLCHAIN=local", "GOENV=off", "CGO_ENABLED=0", "GOPROXY=off", "GOWORK=off", "GOFLAGS=-mod=readonly -buildvcs=false")
	if data, err := cmd.CombinedOutput(); err != nil {
		t.Fatalf("build local peer %v: %s", err, data)
	}
	return path
}

func TestPrivatePoolLaunch(t *testing.T) {
	binary := buildPeer(t)
	t.Chdir(t.TempDir())
	t.Setenv("UNRELATED_HOST_SETTING", "must not be inherited")
	t.Setenv("HOME", t.TempDir())
	t.Setenv("CODEX_UNRELATED_SETTING", "must not be inherited")
	t.Setenv("CODEX_HOME", "")
	if err := os.Unsetenv("CODEX_HOME"); err != nil {
		t.Fatal(err)
	}
	if err := os.Mkdir("cfg", 0700); err != nil {
		t.Fatal(err)
	}
	lock, err := os.Create("cfg/pool.lock")
	if err != nil {
		t.Fatal(err)
	}
	defer lock.Close()
	var log bytes.Buffer
	tr := UnixPoolTransport{Daemon: binary, Stderr: &log}
	launch := func(mode string, deadline time.Time) error {
		return tr.Launch("cfg", lock, message{"codex": mode, "snapshot_root": "snapshot"}, map[string]string{"mode": "local"}, deadline, []string{"deny"}, nil)
	}
	if err = launch("wait", time.Now()); err == nil || !strings.Contains(err.Error(), "timed out") {
		t.Fatalf("timeout: %v", err)
	}
	if err = launch("failure", time.Now().Add(5*time.Second)); err == nil || !strings.HasPrefix(err.Error(), "head") || !strings.Contains(err.Error(), "elided") || !strings.HasSuffix(err.Error(), "tail") {
		t.Fatalf("failure diagnostics: %v", err)
	}
	source := filepath.Join(os.Getenv("HOME"), "source home")
	if err := os.Mkdir(source, 0700); err != nil {
		t.Fatal(err)
	}
	t.Setenv("CODEX_HOME", source)
	if err = launch("ready", time.Now().Add(5*time.Second)); err != nil || log.String() != "local peer ready" {
		t.Fatalf("startup %v log %q", err, log.String())
	}
	if _, err = lock.Stat(); err != nil {
		t.Fatal("borrowed lock closed")
	}
	if info, err := os.Stat(filepath.Join("cfg", diagnostics.DaemonLog)); err != nil || info.Mode().Perm() != 0600 {
		t.Fatalf("log %v: %v", info, err)
	}
}

func TestLaunchErrors(t *testing.T) {
	dir := t.TempDir()
	missing := filepath.Join(dir, "missing")
	tr := UnixPoolTransport{Daemon: missing}
	ready := time.Now().Add(time.Second)
	identity := message{"codex": "unused", "snapshot_root": "snapshot"}
	lock, err := os.Create(filepath.Join(dir, Lock))
	if err != nil {
		t.Fatal(err)
	}
	defer lock.Close()
	if err = tr.Launch(dir, lock, identity, nil, ready, nil, func() bool { return true }); err != ErrTurnCancelled {
		t.Fatal(err)
	}
	previous := os.Args[0]
	os.Args[0] = missing
	err = UnixPoolTransport{}.Launch(dir, lock, identity, nil, ready, nil, nil)
	os.Args[0] = previous
	if err == nil {
		t.Fatal("expected missing entry")
	}
	if resolved, err := daemonPath("", previous); err != nil || filepath.Base(resolved) != daemonBinary {
		t.Fatalf("executable %q %v", resolved, err)
	}
	if err = tr.Launch(dir, nil, identity, nil, ready, nil, nil); err == nil {
		t.Fatal("missing lock")
	}
	if err = tr.Launch(dir, lock, identity, map[string]string{"bad": "\xff"}, ready, nil, nil); err == nil {
		t.Fatal("invalid bootstrap accepted")
	}
	if err = tr.Launch(missing, lock, identity, nil, ready, nil, nil); err == nil {
		t.Fatal("missing log directory")
	}
	if err = tr.Launch(dir, lock, identity, nil, ready, nil, nil); err == nil {
		t.Fatal("missing child")
	}
	if _, err = startupDiagnostics(dir, -1); err == nil {
		t.Fatal("negative budget")
	}
	if _, err = startupDiagnostics(dir, startupBudget); err == nil {
		t.Fatal("read directory")
	}
	if err = tr.awaitReady(dir, missing, 1, nil, time.Now(), nil); !os.IsNotExist(err) {
		t.Fatalf("missing timeout log: %v", err)
	}
	if err = tr.awaitReady(dir, missing, 1, nil, ready, func() bool { return true }); !errors.Is(err, ErrTurnCancelled) {
		t.Fatalf("startup cancellation: %v", err)
	}
	exit := make(chan int, 2)
	exit <- 7
	exit <- 8
	if err = tr.awaitReady(dir, missing, 1, exit, ready, nil); !os.IsNotExist(err) {
		t.Fatalf("missing exit log: %v", err)
	}
	if err = tr.awaitReady(dir, lock.Name(), 1, exit, ready, nil); err == nil || !strings.Contains(err.Error(), "code 8") {
		t.Fatalf("exit code: %v", err)
	}
}

func TestReadinessDiagnostics(t *testing.T) {
	t.Chdir(t.TempDir())
	tr := UnixPoolTransport{}
	if err := os.Mkdir("cfg", 0700); err != nil {
		t.Fatal(err)
	}
	writeState(t, "cfg", `{"socket_path":"cfg/pool.sock","token":"local"}`)
	listener, err := net.ListenUnix("unix", &net.UnixAddr{Name: "cfg/pool.sock", Net: "unix"})
	if err != nil {
		t.Fatal(err)
	}
	defer listener.Close()
	if err = os.Chmod("cfg/pool.sock", 0600); err != nil {
		t.Fatal(err)
	}
	if err = os.WriteFile("ready", []byte("up"), 0600); err != nil {
		t.Fatal(err)
	}
	serverDone := make(chan error, 1)
	go func() {
		for range 2 {
			conn, err := listener.Accept()
			if err != nil {
				serverDone <- err
				return
			}
			_, err = NewLineReader(conn).Read(nil, nil)
			if err == nil {
				_, err = io.WriteString(conn, "{\"pid\":1}\n")
			}
			conn.Close()
			if err != nil {
				serverDone <- err
				return
			}
		}
		serverDone <- nil
	}()
	if err = tr.awaitReady("cfg", "missing", 1, nil, time.Now().Add(time.Second), nil); !os.IsNotExist(err) {
		t.Fatalf("ready log %v", err)
	}
	if err = tr.awaitReady("cfg", "ready", 1, nil, time.Now().Add(time.Second), nil); err != nil {
		t.Fatal(err)
	}
	if err = <-serverDone; err != nil {
		t.Fatal(err)
	}
}
