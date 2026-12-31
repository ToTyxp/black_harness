package system_test

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"reflect"
	"strings"
	"syscall"
	"testing"
	"time"
)

// Frozen behavior: tests/assembly/test_lead.py and tests/contracts/test_agy_relay.py
// at 34b70c13aa33e8052f001f2d97695b91aea87f88. No live AGY account is involved.
const (
	leadSession  = "aaaaaaaa-aaaa-4aaa-aaaa-aaaaaaaaaaaa"
	squadSession = "bbbbbbbb-bbbb-4bbb-bbbb-bbbbbbbbbbbb"
	leadTrunk    = "feat/topic"
	leadChild    = "feat/topic--child"
)

// This executable implements only the scripted stream-json conversation. The
// test supplies files beside the binary, outside the checked-out worktree.
const leadPeerSource = `package main

import (
	"encoding/json"
	"os"
	"path/filepath"
	"time"
)

type obj = map[string]any
func check(err error){ if err!=nil {panic(err)} }
func awaitStop(dir string) {
	timeout:=time.NewTimer(15*time.Second)
	defer timeout.Stop()
	tick:=time.NewTicker(25*time.Millisecond)
	defer tick.Stop()
	for {
		select {
		case <-tick.C:
			if _,err:=os.Stat(filepath.Join(dir,"live"));err!=nil{return}
		case <-timeout.C:
			check(os.WriteFile(filepath.Join(dir,"expired"),nil,0600))
			return
		}
	}
}
func main(){
	dir:=os.Getenv("PATH")
	if len(filepath.SplitList(dir))!=1 || !filepath.IsAbs(dir) || filepath.Base(dir)!="tools" {panic("unexpected tool path")}
	if os.Getenv("AGY_CLI_DISABLE_AUTO_UPDATE")!="true" || os.Getenv("GIT_DIR")!="" {panic("unexpected relay environment")}
	raw,err:=os.ReadFile(filepath.Join(dir,"turn.json"))
	check(err)
	var turn struct{ Mode,Session,Squad string; Report obj }
	check(json.Unmarshal(raw,&turn))
	var request map[string]string
	check(json.Unmarshal([]byte(os.Args[len(os.Args)-1]),&request))
	log,err:=os.OpenFile(filepath.Join(dir,"calls.jsonl"),os.O_APPEND|os.O_CREATE|os.O_WRONLY,0600)
	check(err)
	check(json.NewEncoder(log).Encode(obj{"pid":os.Getpid(),"args":os.Args[1:],"request":request}))
	check(log.Close())
	if turn.Mode=="stall" {
		check(os.WriteFile(filepath.Join(dir,"ready"),nil,0600))
		awaitStop(dir)
		return
	}
	if turn.Mode=="malformed" {os.Stdout.WriteString("{bad JSON}\n"); awaitStop(dir); return}
	out:=json.NewEncoder(os.Stdout)
	emit:=func(data obj){ check(out.Encode(data)) }
	emit(obj{"event":"init","conversation_id":turn.Session,"init":obj{"agent":"bbx-relay"}})
	step:=obj{"state":"DONE","conversation_id":turn.Session}
	if request["bbx_relay"]=="start" {
		prompt:=request["lock"]
		if turn.Mode=="wrong-lock" { prompt="other" }
		step["tool_name"]="invoke_subagent"
		step["subagent_info"]=obj{"subagents":[]obj{{"type_name":"bbx-squad-lead","initial_prompt":prompt,"conversation_id":turn.Squad}}}
	} else {
		step["tool_name"]="send_message"
		step["tool_info"]=obj{"parameters":obj{"Recipient":request["recipient"],"Message":request["message"]}}
	}
	emit(obj{"event":"step_update","step_update":step})
	for _,count:=range []int{3,4} {
		emit(obj{"event":"step_update","step_update":obj{"state":"DONE","conversation_id":turn.Session,"usage":obj{"input_tokens":count,"ignored":true}}})
	}
	emit(obj{"event":"step_update","step_update":obj{"state":"RUNNING","conversation_id":turn.Session,"usage":obj{"input_tokens":99}}})
	emit(obj{"event":"step_update","step_update":obj{"state":"DONE","conversation_id":turn.Squad,"usage":obj{"input_tokens":99}}})
	status:="SUCCESS"
	if turn.Mode=="error" {status="ERROR"; os.Stderr.WriteString("fixture failure\n")}
	payload,err:=json.Marshal(turn.Report)
	check(err)
	emit(obj{"event":"result","result":obj{"conversation_id":turn.Session,"status":status,"response":"Working...\n"+string(payload)}})
}
`

type leadCall struct {
	PID     int
	Args    []string
	Request map[string]string
}

type leadScenario struct {
	*workflow
	tools    string
	trunkTip string
	resume   map[string]string
}

func newLead(t *testing.T, bin string) *leadScenario {
	t.Helper()
	var fixture workflowFixture
	readBaseline(t, "workflow", &fixture)
	var protocol struct {
		Baseline string
		Cases    []struct{ Resume map[string]string }
	}
	data, err := os.ReadFile("../../tests/fixtures/leadport.json")
	workflowOK(t, err)
	workflowOK(t, json.Unmarshal(data, &protocol))
	if fixture.Baseline != originalBBX || protocol.Baseline != originalBBX || len(protocol.Cases) == 0 {
		t.Fatal("missing frozen lead protocol")
	}
	w := newWorkflow(t, bin, fixture)
	s := &leadScenario{workflow: w, tools: filepath.Join(w.root, "tools"), resume: protocol.Cases[0].Resume}
	workflowOK(t, os.WriteFile(filepath.Join(s.tools, "live"), nil, 0600))
	t.Cleanup(s.stopPeer)
	r := w.cli(0, "branch", "--branch", leadTrunk, "--coordinator", "codex", "--goal", "Add a file", "--gate", "git status --porcelain", "--protect", fixture.Protected)
	wt, checkout := s.checkout(r, leadTrunk)
	s.createFile(checkout, "new", "delivery\n")
	w.git(wt, "add", "new")
	w.git(wt, "commit", "-qm", "New file")
	s.trunkTip = w.git(wt, "rev-parse", "HEAD")
	return s
}

func (s *leadScenario) stopPeer() {
	if err := os.Remove(filepath.Join(s.tools, "live")); err != nil && !os.IsNotExist(err) {
		s.t.Errorf("remove relay lifetime file: %v", err)
	}
}

func (s *leadScenario) checkout(row object, branch string) (string, *os.Root) {
	s.t.Helper()
	wt, _ := row["child_wt"].(string)
	physical, err := filepath.EvalSymlinks(wt)
	workflowOK(s.t, err)
	rel, err := filepath.Rel(s.root, physical)
	workflowOK(s.t, err)
	inRepo, err := filepath.Rel(s.repo, physical)
	workflowOK(s.t, err)
	if !filepath.IsLocal(rel) || filepath.IsLocal(inRepo) || physical == s.repo || filepath.Base(filepath.Dir(physical)) != "children" {
		s.t.Fatalf("unexpected managed checkout %q under %q", physical, s.root)
	}
	base, err := os.OpenRoot(s.root)
	workflowOK(s.t, err)
	defer base.Close()
	root, err := base.OpenRoot(rel)
	workflowOK(s.t, err)
	s.t.Cleanup(func() { workflowOK(s.t, root.Close()) })
	if got := s.git(physical, "symbolic-ref", "HEAD"); got != "refs/heads/"+branch {
		s.t.Fatalf("unexpected checkout %s for %s", got, branch)
	}
	return physical, root
}

func (s *leadScenario) createFile(root *os.Root, name, data string) os.FileInfo {
	s.t.Helper()
	file, err := root.OpenFile(name, os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0600)
	workflowOK(s.t, err)
	_, writeErr := file.WriteString(data)
	info, statErr := file.Stat()
	workflowOK(s.t, file.Close())
	workflowOK(s.t, writeErr)
	workflowOK(s.t, statErr)
	return info
}

func (s *leadScenario) turn(mode string, report object) {
	s.t.Helper()
	config := object{"mode": mode, "session": leadSession, "squad": squadSession, "report": report}
	workflowOK(s.t, os.WriteFile(filepath.Join(s.tools, "turn.json"), []byte(workflowJSON(s.t, config)), 0600))
}

func (s *leadScenario) dispatch(branch, action string, want int, code string) object {
	s.t.Helper()
	args := []string{"--branch", branch, "--tier", "flash"}
	if action != "" {
		args = append(args, "--conversation", leadSession, "--action", action)
	}
	result := s.cli(want, "lead", args...)
	if want != 0 && result["code"] != code {
		s.t.Fatalf("%s %s: got %+v want %s", branch, action, result, code)
	}
	return result
}

func (s *leadScenario) calls() []leadCall {
	s.t.Helper()
	data, err := os.ReadFile(filepath.Join(s.tools, "calls.jsonl"))
	if os.IsNotExist(err) {
		return nil
	}
	workflowOK(s.t, err)
	var calls []leadCall
	for _, line := range bytes.Split(bytes.TrimSpace(data), []byte("\n")) {
		var call leadCall
		workflowOK(s.t, json.Unmarshal(line, &call))
		if call.PID <= 1 {
			s.t.Fatal("missing peer pid")
		}
		calls = append(calls, call)
	}
	return calls
}

func (s *leadScenario) checkCall(index int, branch, action string) {
	s.t.Helper()
	calls := s.calls()
	if len(calls) != index+1 {
		s.t.Fatalf("peer calls %d, want %d", len(calls), index+1)
	}
	got := calls[index]
	flags := []string{"--agent", "bbx-relay", "--output-format", "stream-json"}
	if action != "start" {
		flags = append(flags, "--conversation", leadSession)
	}
	flags = append(flags, "-p")
	want := map[string]string{"tier": "flash", "bbx_relay": action,
		"lock": fmt.Sprintf(`[SUBAGENT_LOCK role=squad_lead branch=%s repo="%s" protect="%s"]`, branch, s.repo, s.fixture.Protected)}
	if action != "start" {
		want["recipient"], want["message"] = squadSession, s.resume[action]
	}
	if len(got.Args) != len(flags)+1 || !reflect.DeepEqual(got.Args[:len(got.Args)-1], flags) || !reflect.DeepEqual(got.Request, want) {
		s.t.Fatalf("invalid relay envelope: got %+v want flags %v request %v", got, flags, want)
	}
	if err := syscall.Kill(-got.PID, 0); err != syscall.ESRCH {
		s.t.Fatalf("peer group %d not reaped: %v", got.PID, err)
	}
	if _, err := os.Stat(filepath.Join(s.tools, "expired")); !os.IsNotExist(err) {
		s.t.Fatalf("relay exited only after the peer's own deadline: %v", err)
	}
}

func TestBBXLead(t *testing.T) {
	bin := workflowCommands(t)
	source := filepath.Join(filepath.Dir(bin), "lead-peer.go")
	workflowOK(t, os.WriteFile(source, []byte(leadPeerSource), 0600))
	peer := source + ".bin"
	compileBBX(t, peer, source)

	t.Run("trunk_requires_fresh_review", func(t *testing.T) {
		s := newLead(t, bin)
		s.dispatch(leadTrunk, "", 1, "AGY_UNAVAILABLE")
		workflowOK(t, os.Link(peer, filepath.Join(s.tools, "agy")))
		report := object{"branch": leadTrunk, "verified_sha": s.trunkTip, "reviewed_sha": s.trunkTip, "review_verdict": "PASS",
			"intent_aligned": true, "base_ref": "refs/heads/main", "base_sha": s.base}
		s.turn("wrong-lock", report)
		s.dispatch(leadTrunk, "", 1, "INVALID_LEAD_CONTACT")
		s.checkCall(0, leadTrunk, "start")
		s.turn("success", report)
		s.dispatch(leadTrunk, "", 1, "NEW_REVIEW_REQUIRED")
		s.checkCall(1, leadTrunk, "start")
		s.dispatch(leadTrunk, "", 1, "LEAD_ALREADY_BOUND")
		bad := s.cli(1, "lead", "--branch", leadTrunk, "--tier", "flash", "--conversation", squadSession, "--action", "repair")
		if bad["code"] != "RELAY_SESSION_MISMATCH" {
			t.Fatal(bad)
		}
		missing := s.cli(2, "lead", "--branch", leadTrunk, "--tier", "flash", "--conversation", leadSession)
		if missing["code"] != "INVALID_ARGUMENTS" {
			t.Fatal(missing)
		}
		s.cli(0, "branch", "--branch", leadTrunk, "--goal", "Add a file", "--gate", "git status --porcelain", "--protect", "other.txt")
		s.dispatch(leadTrunk, "sync", 1, "RELAY_SESSION_MISMATCH")
		if len(s.calls()) != 2 {
			t.Fatal("invalid session launched another relay")
		}
		s.assertPrimaryUnchanged()
	})
	t.Run("child_delivery_and_resume", func(t *testing.T) {
		s := newLead(t, bin)
		workflowOK(t, os.Link(peer, filepath.Join(s.tools, "agy")))
		child := s.cli(0, "branch", "--branch", leadChild, "--base", leadTrunk, "--goal", "Deliver child", "--gate", "git status --porcelain", "--protect", s.fixture.Protected)
		report := object{"branch": leadChild, "verified_sha": s.trunkTip, "base_ref": "refs/heads/" + leadTrunk, "base_sha": s.trunkTip}
		s.turn("success", report)
		for index, action := range []string{"", "sync", "repair"} {
			result := s.dispatch(leadChild, action, 0, "")
			if action == "" {
				action = "start"
			}
			s.checkCall(index, leadChild, action)
			if result["verified_sha"] != s.trunkTip || result["branch"] != leadChild || result["instance_id"] != child["instance_id"] ||
				result["conversation"] != leadSession || result["recipient"] != squadSession || result["tier"] != "flash" ||
				!reflect.DeepEqual(result["report"], report) || !reflect.DeepEqual(result["relay_usage"], object{"input_tokens": float64(7)}) {
				t.Fatalf("invalid lead receipt: %+v", result)
			}
			if _, present := result["review"]; present {
				t.Fatalf("child claimed a trunk review: %v", result)
			}
			if duration, ok := result["relay_duration_ms"].(float64); !ok || duration < 0 {
				t.Fatalf("missing relay duration: %v", result)
			}
		}
		_, checkout := s.checkout(child, leadChild)
		dirty := s.createFile(checkout, "dirty", "")
		s.dispatch(leadChild, "sync", 1, "DIRTY_CHILD_WORKTREE")
		s.checkCall(3, leadChild, "sync")
		current, err := checkout.Lstat("dirty")
		workflowOK(t, err)
		if !os.SameFile(dirty, current) {
			t.Fatal("dirty marker changed during delivery")
		}
		workflowOK(t, checkout.Remove("dirty"))
		report["verified_sha"] = s.base
		s.turn("success", report)
		s.dispatch(leadChild, "sync", 1, "CHILD_SHA_MISMATCH")
		s.checkCall(4, leadChild, "sync")
		report["verified_sha"] = s.trunkTip
		report["base_ref"] = "refs/heads/main"
		s.turn("success", report)
		s.dispatch(leadChild, "sync", 1, "LEAD_BASE_MISMATCH")
		s.checkCall(5, leadChild, "sync")
		report["branch"] = leadTrunk
		s.turn("success", report)
		s.dispatch(leadChild, "sync", 1, "LEAD_BRANCH_MISMATCH")
		s.checkCall(6, leadChild, "sync")
		s.assertPrimaryUnchanged()
	})
	t.Run("failure", func(t *testing.T) {
		s := newLead(t, bin)
		workflowOK(t, os.Link(peer, filepath.Join(s.tools, "agy")))
		s.turn("malformed", nil)
		s.dispatch(leadTrunk, "", 1, "AGY_PROTOCOL_ERROR")
		s.checkCall(0, leadTrunk, "start")
		s.turn("error", nil)
		failed := s.dispatch(leadTrunk, "", 1, "AGY_FAILED")
		if !strings.Contains(workflowJSON(t, failed), "fixture failure") {
			t.Fatal("missing stderr preview", failed)
		}
		s.checkCall(1, leadTrunk, "start")
		s.dispatch(leadTrunk, "", 1, "LEAD_ALREADY_BOUND")
		if len(s.calls()) != 2 {
			t.Fatal("failed result lost the completed contact")
		}
		s.assertPrimaryUnchanged()
	})
	t.Run("sigterm_reaps_relay", func(t *testing.T) {
		s := newLead(t, bin)
		workflowOK(t, os.Link(peer, filepath.Join(s.tools, "agy")))
		s.turn("stall", nil)
		ctx, cancel := context.WithTimeout(t.Context(), workflowJobTimeout)
		defer cancel()
		cmd := exec.CommandContext(ctx, bin, "lead", s.repo, "--branch", leadTrunk, "--tier", "flash")
		cmd.Dir, cmd.Env = s.repo, s.env
		var stdout, stderr bytes.Buffer
		cmd.Stdout, cmd.Stderr = &stdout, &stderr
		workflowOK(t, cmd.Start())
		stopped := make(chan struct{})
		var waitErr error
		go func() {
			waitErr = cmd.Wait()
			close(stopped)
		}()
		defer func() {
			// If an assertion aborts the test, release the peer before waiting
			// for this command. Never send a signal using a PID read from disk.
			s.stopPeer()
			<-stopped
		}()
		ticker := time.NewTicker(workflowStatusPoll)
		defer ticker.Stop()
		for {
			select {
			case <-stopped:
				t.Fatalf("lead exited before starting relay: %v stdout=%q stderr=%q", waitErr, stdout.String(), stderr.String())
			case <-ticker.C:
				_, err := os.Stat(filepath.Join(s.tools, "ready"))
				if os.IsNotExist(err) {
					continue
				}
				workflowOK(t, err)
			}
			break
		}
		calls := s.calls()
		if len(calls) != 1 {
			t.Fatalf("relay starts: %v", calls)
		}
		workflowOK(t, cmd.Process.Signal(syscall.SIGTERM))
		<-stopped
		var exit *exec.ExitError
		if !errors.As(waitErr, &exit) || exit.ExitCode() != 128+int(syscall.SIGTERM) || stdout.Len() != 0 {
			t.Fatalf("lead interruption: %v stdout=%q stderr=%q", waitErr, stdout.String(), stderr.String())
		}
		s.checkCall(0, leadTrunk, "start")
		s.assertPrimaryUnchanged()
	})
}
