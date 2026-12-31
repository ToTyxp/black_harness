package system_test

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"net"
	"os"
	"os/exec"
	"path/filepath"
	"reflect"
	"strings"
	"syscall"
	"testing"
	"time"
)

const (
	poolTestLimit = 25 * time.Second
	poolTestPoll  = 20 * time.Millisecond
	fixedAnswer   = "固定回复"
)

// This Go peer implements the app-server stdio contract only. It has no model,
// tools, network client or service launcher. It deliberately withholds evidence
// for the "uncertain" turn, so the daemon must retain the slot until reaping.
const appPeerSource = `package main
import("encoding/json";"fmt";"os";"strings";"path/filepath";"time")
type m=map[string]any
func main(){
 if strings.Join(os.Args[1:]," ")!="--no-daemon app-server --stdio"{os.Exit(2)}
 in,out:=json.NewDecoder(os.Stdin),json.NewEncoder(os.Stdout)
 exe,_:=os.Executable()
 dir:=filepath.Dir(exe)
 configPath:=filepath.Join(dir,"peer-config.json")
 var script struct{Poll time.Duration;Replies []struct{Mode,Text,Require,Forbid string}}
 var methods *os.File
 if raw,err:=os.ReadFile(configPath);err==nil{
  if json.Unmarshal(raw,&script)!=nil||script.Poll<=0||len(script.Replies)==0{os.Exit(3)}
  methods,err=os.Create(filepath.Join(dir,"calls"));if err!=nil{os.Exit(4)}
  defer methods.Close()
  // An interrupted test releases its peer even before a pool is published.
  go func(){for{if _,err:=os.Stat(configPath);err!=nil{os.Exit(0)};time.Sleep(script.Poll)}}()
 }else if !os.IsNotExist(err){os.Exit(5)}
 serial:=0
 var sid,tid,mode,state string
 for{
  var req m
  if in.Decode(&req)!=nil{return}
  params,_:=req["params"].(m)
  reply:=func(body m){out.Encode(m{"id":req["id"],"result":body})}
  event:=func(method string,turn m){out.Encode(m{"method":method,"params":m{"threadId":sid,"turnId":tid,"turn":turn}})}
  if methods!=nil{fmt.Fprintln(methods,req["method"])}
  switch req["method"]{
  case "initialize":reply(m{})
  case "initialized":
  case "model/list":reply(m{"data":[]any{m{"model":"fixed","id":"fixed","isDefault":true,"additionalSpeedTiers":[]string{"ultrafast","fast"}}}})
  case "thread/start","thread/resume":
   serial++
   sid=fmt.Sprintf("s%d",serial)
   if resume,ok:=params["threadId"].(string);ok{sid=resume}
   config:=params["config"].(m)
   access:=config["permissions"].(m)[config["default_permissions"].(string)].(m)["filesystem"].(m)
   var writable []string
   for path,mode:=range access{if mode=="write"{writable=append(writable,path)}}
   sandbox:=m{"type":"readOnly","networkAccess":false}
   if len(writable)>0{sandbox=m{"type":"workspaceWrite","networkAccess":false,"writableRoots":writable,"excludeSlashTmp":true,"excludeTmpdirEnvVar":true}}
   reply(m{"thread":m{"id":sid},"cwd":params["cwd"],"approvalPolicy":"on-request","approvalsReviewer":"user",
    "activePermissionProfile":config["default_permissions"],"sandbox":sandbox,
    "model":"fixed","serviceTier":params["serviceTier"]})
  case "turn/start":
   mode=params["input"].([]any)[0].(m)["text"].(string)
   answer:="固定回复"
   failure:="fixed failure"
   if methods!=nil{
    if len(script.Replies)==0{mode="failed";failure="unexpected extra turn"}else{
     sample:=script.Replies[0];script.Replies=script.Replies[1:]
     if !strings.Contains(mode,sample.Require)||(sample.Forbid!=""&&strings.Contains(mode,sample.Forbid)){
      mode="failed";failure="unexpected prompt"
     }else{mode,answer=sample.Mode,sample.Text}
    }
   }
   tid=fmt.Sprintf("t%d",serial)
   state="inProgress"
   reply(m{"turnId":tid,"turn":m{"id":tid,"status":state}})
   event("turn/started",m{"id":tid,"status":state})
   if mode=="wait"||mode=="uncertain"{continue}
   state="completed"
   if mode=="fail"{state="failed";answer="partial"}else if mode=="failed"{state="failed"}
   event("turn/completed",m{"id":tid,"status":state,"error":failure,
    "items":[]any{m{"type":"agentMessage","text":answer,"id":"reply"}}})
  case "thread/turns/list":
   reply(m{"data":[]any{m{"id":tid,"status":state}}})
  case "turn/interrupt":
   reply(m{})
   if mode!="uncertain"{
    state="interrupted"
    event("turn/completed",m{"id":tid,"status":state})
   }
  case "thread/backgroundTerminals/clean","thread/unsubscribe":reply(m{})
  default:out.Encode(m{"id":req["id"],"error":m{"code":-32601,"message":"unknown method"}})
  }
 }
}`

type poolRun struct {
	root, config, daemon, peer, token, socket string
}

func buildPool(t *testing.T) *poolRun {
	t.Helper()
	root := t.TempDir()
	config, err := os.MkdirTemp("", "p")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		if err := os.RemoveAll(config); err != nil {
			t.Error(err)
		}
	})
	if len(filepath.Join(config, "pool.sock")) > 100 {
		t.Fatal("pool test needs a shorter in-repository TMPDIR")
	}
	d := &poolRun{root: root, config: config, daemon: filepath.Join(root, "bbx-pool-daemon"), peer: filepath.Join(root, "codex")}
	source := filepath.Join(root, "peer.go")
	if err := os.WriteFile(source, []byte(appPeerSource), 0600); err != nil {
		t.Fatal(err)
	}
	compileBBX(t, d.peer, source)
	compileBBX(t, d.daemon, "./assembly/cmd/bbx-pool-daemon")
	return d
}

func (p *poolRun) loadState() bool {
	data, err := os.ReadFile(filepath.Join(p.config, "pool-state.json"))
	if err != nil {
		return false
	}
	var state struct {
		Token  string
		Socket string `json:"socket_path"`
	}
	if json.Unmarshal(data, &state) != nil || state.Socket == "" || state.Token == "" {
		return false
	}
	p.token, p.socket = state.Token, state.Socket
	return true
}

func (p *poolRun) open(t *testing.T, request object) net.Conn {
	t.Helper()
	conn, err := net.DialTimeout("unix", p.socket, poolTestLimit)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { conn.Close() })
	if err = conn.SetDeadline(time.Now().Add(poolTestLimit)); err != nil {
		t.Fatal(err)
	}
	request["token"] = p.token
	if err = json.NewEncoder(conn).Encode(request); err != nil {
		t.Fatal(err)
	}
	return conn
}

func readPool(t *testing.T, conn net.Conn) object {
	t.Helper()
	defer conn.Close()
	var reply object
	if err := json.NewDecoder(conn).Decode(&reply); err != nil {
		t.Fatal(err)
	}
	return reply
}

func (p *poolRun) control(t *testing.T, action string) object {
	t.Helper()
	return readPool(t, p.open(t, object{"action": action}))
}

func (p *poolRun) start(t *testing.T) {
	t.Helper()
	lock, err := os.OpenFile(filepath.Join(p.config, "pool.lock"), os.O_CREATE|os.O_RDWR, 0600)
	if err != nil {
		t.Fatal(err)
	}
	defer lock.Close()
	if err = syscall.Flock(int(lock.Fd()), syscall.LOCK_EX|syscall.LOCK_NB); err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithTimeout(context.WithoutCancel(t.Context()), poolTestLimit)
	cmd := exec.CommandContext(ctx, p.daemon, p.config, p.peer, p.root, "3")
	cmd.Dir = p.root
	cmd.ExtraFiles = []*os.File{lock}
	cmd.Env = append(isolatedProcess(p.root), "CODEX_BIN="+p.peer, "BBX_CONFIG_DIR="+p.config)
	cmd.Stdin = strings.NewReader("{\"proxy\":{},\"denied_paths\":[]}\n")
	var diagnostic bytes.Buffer
	cmd.Stderr = &diagnostic
	if err = cmd.Start(); err != nil {
		cancel()
		t.Fatal(err)
	}
	done := make(chan struct{})
	var failure error
	go func() { failure = cmd.Wait(); close(done) }()
	t.Cleanup(func() {
		defer cancel()
		if p.loadState() {
			p.control(t, "stop")
		}
		<-done
		if failure != nil {
			t.Errorf("daemon: %v %s", failure, diagnostic.String())
		}
		p.checkCleanup(t)
	})
	for !p.loadState() {
		select {
		case <-done:
			t.Fatalf("daemon exited before publishing state: %v %s", failure, diagnostic.String())
		case <-time.After(poolTestPoll):
		}
	}
}

func (p *poolRun) checkCleanup(t *testing.T) {
	t.Helper()
	for _, file := range []string{"pool-state.json", "pool-observer.json", "pool.sock"} {
		if _, err := os.Lstat(filepath.Join(p.config, file)); !os.IsNotExist(err) {
			t.Errorf("left behind %s: %v", file, err)
		}
	}
	for _, file := range []string{"pool.lock", "app-hold.lock"} {
		f, err := os.Open(filepath.Join(p.config, file))
		if err != nil {
			t.Error(err)
			continue
		}
		if err = syscall.Flock(int(f.Fd()), syscall.LOCK_EX|syscall.LOCK_NB); err != nil {
			t.Errorf("held lock %s: %v", file, err)
		}
		f.Close()
	}
}

func (p *poolRun) submit(t *testing.T, status object, prompt string) net.Conn {
	t.Helper()
	identity := object{}
	for _, k := range []string{"codex", "snapshot_root", "proxy_digest", "config_digest"} {
		identity[k] = status[k]
	}
	policy := object{"profile_name": "test", "policy_id": "fixed", "role": "exec", "sandbox": "readonly", "cwd": p.root, "repo": p.root,
		"turn_tmp": nil, "filesystem": object{p.root: "read"}, "writable_roots": []string{}, "denied_roots": []string{}, "network_access": false,
		"env_set": object{}, "git_dir_access": "read", "allow_git_write": false, "allow_jj": false}
	request := object{"sandbox_policy": policy, "prompt": prompt, "role": "exec", "sandbox": "readonly", "cwd": p.root, "repo": p.root,
		"lease_id": "lease-" + prompt, "generation": 1, "session_id": nil, "model": "fixed", "multi_agent": false,
		"effort": nil, "instructions": nil, "output_schema": nil, "budget": nil, "timeout_sec": nil, "service_tier": nil}
	return p.open(t, object{"action": "run", "identity": identity, "turn": request})
}

func (p *poolRun) waitLive(t *testing.T) {
	t.Helper()
	end := time.Now().Add(poolTestLimit)
	for {
		status := p.control(t, "status")
		live, _ := status["live_turns"].([]any)
		if len(live) == 1 && live[0].(object)["turn_id"] != nil {
			return
		}
		if time.Now().After(end) {
			t.Fatalf("no turn became active: %v", status)
		}
		time.Sleep(poolTestPoll)
	}
}

func TestBBXPoolProtocol(t *testing.T) {
	p := buildPool(t)
	p.start(t)
	status := p.control(t, "status")
	if status["codex"] != p.peer || status["active_turns"] != float64(0) {
		t.Fatal(status)
	}
	for _, test := range []struct {
		prompt, final, reason string
		code                  int
	}{
		{"success", fixedAnswer, "", 0}, {"fail", "partial", "turn_failed", 1},
	} {
		msg := readPool(t, p.submit(t, status, test.prompt))
		if msg["frame_type"] != "result" || msg["status"] != float64(test.code) || msg["reason"] != test.reason || msg["final"] != test.final || msg["stop_unconfirmed"] != false {
			t.Fatal(msg)
		}
	}
	for _, prompt := range []string{"wait", "uncertain"} {
		conn := p.submit(t, status, prompt)
		p.waitLive(t)
		if err := json.NewEncoder(conn).Encode(object{"action": "cancel"}); err != nil {
			t.Fatal(err)
		}
		reply := readPool(t, conn)
		if reply["status"] != float64(130) || reply["reason"] != "turn_cancelled" || reply["stop_unconfirmed"] != (prompt == "uncertain") {
			t.Fatalf("%s: %v", prompt, reply)
		}
		proof := readPool(t, p.open(t, object{"action": "confirm_stopped", "pool_instance_id": status["pool_instance_id"], "lease_id": "lease-" + prompt, "generation": 1}))
		if proof["confirmed"] != (prompt == "wait") {
			t.Fatal(prompt, proof)
		}
	}
	if after := p.control(t, "status"); after["active_turns"] != float64(1) {
		t.Fatal("uncertain turn lost before reaping", after)
	}
}

// Accept TCP connectivity checks on a local ephemeral port. No proxy requests
// or credentials leave the fixture.
func probePort(t *testing.T) string {
	t.Helper()
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	done := make(chan struct{})
	go func() {
		defer close(done)
		for {
			conn, err := listener.Accept()
			if err != nil {
				return
			}
			conn.Close()
		}
	}()
	t.Cleanup(func() { listener.Close(); <-done })
	_, port, err := net.SplitHostPort(listener.Addr().String())
	if err != nil {
		t.Fatal(err)
	}
	return port
}

func poolCLI(t *testing.T, p *poolRun) (string, string, []string) {
	t.Helper()
	path := filepath.Join(p.root, "bbx")
	compileBBX(t, path, "./assembly/cmd/bbx")
	git, err := exec.LookPath("git")
	if err != nil {
		t.Fatal(err)
	}
	if err = os.Symlink(git, filepath.Join(p.root, "git")); err != nil {
		t.Fatal(err)
	}
	repo := filepath.Join(p.root, "repo")
	if err = os.Mkdir(repo, 0700); err != nil {
		t.Fatal(err)
	}
	env := append(isolatedProcess(p.root),
		"CODEX_BIN="+p.peer, "CODEX_HOME="+filepath.Join(p.root, "empty-home"),
		"BBX_CONFIG_DIR="+p.config, "BBX_LOG_DIR="+filepath.Join(p.root, "logs"),
		"BBX_PROXY_HOST=127.0.0.1", "BBX_PROXY_PORT="+probePort(t),
		"GIT_AUTHOR_NAME=BBX", "GIT_AUTHOR_EMAIL=fixture@example.invalid",
		"GIT_COMMITTER_NAME=BBX", "GIT_COMMITTER_EMAIL=fixture@example.invalid")
	run := func(args ...string) string {
		t.Helper()
		c := exec.CommandContext(t.Context(), git, args...)
		c.Dir, c.Env = repo, env
		out, err := c.CombinedOutput()
		if err != nil {
			t.Fatal(args, string(out), err)
		}
		return strings.TrimSpace(string(out))
	}
	run("init", "-q", "-b", "main")
	run("commit", "-q", "--allow-empty", "-m", "test(pool):创建命令样本")
	return path, run("rev-parse", "HEAD"), env
}

func (p *poolRun) drainClient(t *testing.T) {
	t.Helper()
	if !p.loadState() {
		return
	}
	reply := p.control(t, "stop")
	if reply["stopping"] != true {
		t.Error(reply)
	}
	end := time.Now().Add(poolTestLimit)
	for time.Now().Before(end) {
		lock, err := os.Open(filepath.Join(p.config, "pool.lock"))
		if err != nil {
			t.Error(err)
			break
		}
		acquired := syscall.Flock(int(lock.Fd()), syscall.LOCK_EX|syscall.LOCK_NB) == nil
		lock.Close()
		if acquired {
			break
		}
		time.Sleep(poolTestPoll)
	}
	p.checkCleanup(t)
}

// Expected receipt fields were frozen at assembly.bbx_cli.main with a fixed
// TurnResult. Git identity, archive path and telemetry are checked independently.
func TestBBXExecAndConsult(t *testing.T) {
	var f struct {
		Baseline string
		Cases    []struct {
			Args    []string
			Receipt object
		}
	}
	readBaseline(t, "bbx_pool", &f)
	if f.Baseline != originalBBX || len(f.Cases) != 3 {
		t.Fatal("missing turn reference cases")
	}
	p := buildPool(t)
	binary, head, env := poolCLI(t, p)
	t.Cleanup(func() { p.drainClient(t) })
	repo := filepath.Join(p.root, "repo")
	var instance string
	for _, tc := range f.Cases {
		ctx, cancel := context.WithTimeout(t.Context(), poolTestLimit)
		child := exec.CommandContext(ctx, binary, tc.Args...)
		child.Dir, child.Env = repo, env
		var stderr bytes.Buffer
		child.Stderr = &stderr
		out, err := child.Output()
		cancel()
		var exit *exec.ExitError
		if err != nil && !errors.As(err, &exit) {
			t.Fatal(err)
		}
		if float64(child.ProcessState.ExitCode()) != tc.Receipt["exit_code"] || stderr.Len() != 0 {
			t.Fatalf("%v: %v stdout=%s stderr=%s", tc.Args, err, out, stderr.String())
		}
		var got object
		if err = json.Unmarshal(out, &got); err != nil {
			t.Fatal(err, string(out))
		}
		for key, want := range tc.Receipt {
			if value, ok := got[key]; !ok || !reflect.DeepEqual(value, want) {
				t.Errorf("%v: %s got %#v want %#v", tc.Args, key, value, want)
			}
		}
		if got["repo_head_sha"] != head || got["head_drifted"] == true || got["metrics"] == nil || got["preflight_event_id"] == nil {
			t.Fatalf("missing evidence %v", got)
		}
		if !p.loadState() {
			t.Fatal("missing pool state")
		}
		status := p.control(t, "status")
		current, _ := status["pool_instance_id"].(string)
		if instance == "" {
			instance = current
		}
		if current == "" || instance != current || status["codex"] != p.peer || status["active_turns"] != float64(0) {
			t.Fatal("unexpected pool", status)
		}
		path := filepath.Join(repo, "result.md")
		if tc.Args[0] == "consult" {
			path, _ = got["out"].(string)
			relative, err := filepath.Rel(p.root, path)
			if err != nil || !filepath.IsLocal(relative) || !strings.HasPrefix(filepath.Base(path), "consult_") || filepath.Ext(path) != ".md" {
				t.Fatal("unexpected consult archive", path)
			}
		} else if tc.Receipt["ok"] == false {
			path += ".partial"
		}
		if data, err := os.ReadFile(path); err != nil || string(data) != tc.Receipt["raw_text"] {
			t.Fatalf("output %s: %q (%v)", path, data, err)
		}
	}
	// Target only the CLI child started by this test. Wait for positive turn
	// identity before signaling, so this exercises cancellation after admission.
	ctx, cancel := context.WithTimeout(t.Context(), poolTestLimit)
	defer cancel()
	worker := exec.CommandContext(ctx, binary, "exec", ".", "--prompt-text=wait")
	worker.Dir, worker.Env = repo, env
	var final, diag bytes.Buffer
	worker.Stdout, worker.Stderr = &final, &diag
	if err := worker.Start(); err != nil {
		t.Fatal(err)
	}
	defer func() {
		if worker.ProcessState == nil {
			cancel()
			worker.Wait()
		}
	}()
	p.waitLive(t)
	if err := worker.Process.Signal(syscall.SIGTERM); err != nil {
		t.Fatal(err)
	}
	var exit *exec.ExitError
	if err := worker.Wait(); !errors.As(err, &exit) || exit.ExitCode() != 130 || diag.Len() != 0 {
		t.Fatalf("cancel result %v stdout %s stderr %s", err, final.String(), diag.String())
	}
	var receipt object
	if err := json.Unmarshal(final.Bytes(), &receipt); err != nil || receipt["ok"] != false || receipt["reason"] != "turn_cancelled" || receipt["repo_head_sha"] != head {
		t.Fatal(final.String(), err)
	}
	if status := p.control(t, "status"); status["pool_instance_id"] != instance || status["active_turns"] != float64(0) {
		t.Fatal("stopped turn did not release its slot", status)
	}
}

// A configured peer consumes exactly one fixture per turn/start. Prompt checks
// are made before returning any supplied response, including context requests.
type peerReply struct{ Mode, Text, Require, Forbid string }

func (p *poolRun) setPeerReplies(t *testing.T, replies ...peerReply) {
	t.Helper()
	for _, r := range replies {
		switch r.Mode {
		case "completed", "failed", "wait", "uncertain":
		default:
			t.Fatal("invalid fixture mode", r.Mode)
		}
	}
	path := filepath.Join(p.root, "peer-config.json")
	data, err := json.Marshal(struct {
		Poll    time.Duration
		Replies []peerReply
	}{poolTestPoll, replies})
	if err != nil {
		t.Fatal(err)
	}
	if err = os.WriteFile(path, data, 0600); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		if t.Failed() {
			// Unblock the fixture even if launch or turn registration failed.
			if err := os.Remove(path); err != nil {
				t.Error(err)
			}
			end := time.Now().Add(poolTestLimit)
			for p.loadState() && time.Now().Before(end) {
				time.Sleep(poolTestPoll)
			}
			if p.loadState() {
				t.Error("test daemon did not remove its state")
			}
		}
	})
}
