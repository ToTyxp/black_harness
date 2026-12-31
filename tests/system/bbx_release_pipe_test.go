package system_test

import (
	"bytes"
	"encoding/json"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
)

// These fixed Go peers serve only the publish-time status, hook, metadata and
// MCP probes. They have no model, network or command execution capability.
const releaseProbe = `package main
import("encoding/json";"fmt";"io";"os";"path/filepath";"strings")
func main(){
	switch filepath.Base(os.Args[0]){
	case "bbx-release":
		if len(os.Args)!=3 || os.Args[1]!="--write-policy-dir" || os.CopyFS(os.Args[2],os.DirFS("policies"))!=nil {os.Exit(1)}
	case "bbx":
		if strings.Join(os.Args[1:]," ")!="status --pool" {os.Exit(2)}
		fmt.Println("{}")
	case "bbx-runtime-hook":
		if strings.Join(os.Args[1:]," ")=="--event Stop" {return}
		if strings.Join(os.Args[1:]," ")!="--event PreToolUse" {os.Exit(3)}
		data,err:=io.ReadAll(os.Stdin)
		if err!=nil {os.Exit(4)}
		decision,rule:="allow",""
		if len(data)==0 {decision="deny"} else {
			var call struct{TranscriptPath string; ToolCall struct{Name string}}
			if json.Unmarshal(data,&call)!=nil {os.Exit(5)}
			msg,err:=os.ReadFile(call.TranscriptPath)
			if err!=nil {os.Exit(6)}
			if strings.Contains(string(msg),"SUBAGENT_LOCK"){decision,rule="deny","guard:host.untrusted"}
			if call.ToolCall.Name=="bbx-runtime_bbx_bbx_branch" {decision,rule="deny","guard:host.bbx_role_denied"}
		}
		json.NewEncoder(os.Stdout).Encode(map[string]string{"decision":decision,"reason":rule})
	case "bbx-mcp":
		if len(os.Args)==2 && os.Args[1]=="--release-host-timeout" {fmt.Println(%d);return}
		fmt.Println("{\"id\":1,\"result\":{\"serverInfo\":{\"name\":\"bbx\"}}}")
		fmt.Println(%q)
	default:os.Exit(7)
	}
}`

func pipeCheck(t *testing.T, err error) {
	t.Helper()
	if err != nil {
		t.Fatal(err)
	}
}

func pipeSource(t *testing.T, repo string) {
	t.Helper()
	var fixture struct {
		Cases []struct {
			Tools       []string
			HostTimeout int
		}
	}
	data, err := os.ReadFile("../fixtures/release.json")
	pipeCheck(t, err)
	pipeCheck(t, json.Unmarshal(data, &fixture))
	var tools []object
	for _, tool := range fixture.Cases[0].Tools {
		tools = append(tools, object{"name": tool})
	}
	frame, err := json.Marshal(object{"id": 2, "result": object{"tools": tools}})
	pipeCheck(t, err)
	pipeCheck(t, os.WriteFile(repo+"/go.mod", []byte("module release-fixture\n\ngo 1.25.0\n"), 0600))
	pipeCheck(t, os.CopyFS(repo+"/boxes/conductor", os.DirFS("../../boxes/conductor")))
	for _, name := range []string{"bbx", "bbx-mcp", "bbx-runtime-hook", "bbx-release", "bbx-git-hook", "bbx-job-host", "bbx-pool-daemon", "bbx-codex-hook", "bbx-codex-mode"} {
		dir := repo + "/assembly/cmd/" + name
		pipeCheck(t, os.MkdirAll(dir, 0700))
		pipeCheck(t, os.WriteFile(dir+"/main.go", []byte(fmt.Sprintf(releaseProbe, fixture.Cases[0].HostTimeout, string(frame))), 0600))
	}
}

func privatePublishRoot(t *testing.T) string {
	t.Helper()
	dir, err := os.MkdirTemp(os.TempDir(), "p")
	pipeCheck(t, err)
	t.Cleanup(func() {
		err := filepath.WalkDir(dir, func(path string, entry os.DirEntry, err error) error {
			if err == nil && entry.IsDir() {
				return os.Chmod(path, 0700)
			}
			return err
		})
		if err != nil {
			t.Error(err)
		}
		if err := os.RemoveAll(dir); err != nil {
			t.Error(err)
		}
	})
	root, err := filepath.EvalSymlinks(dir)
	pipeCheck(t, err)
	for _, name := range []string{"empty-home", "cfg", "source/policies"} {
		pipeCheck(t, os.MkdirAll(root+"/"+name, 0700))
	}
	for _, name := range []string{"git", "go"} {
		exe, err := exec.LookPath(name)
		pipeCheck(t, err)
		pipeCheck(t, os.Symlink(exe, root+"/"+name))
	}
	return root
}

// Real fd 1 can deliver SIGPIPE instead of a Go write error. Check both
// process status and all three publication pointers after the reader closes.
func TestPublishedReleaseSurvivesClosedPipe(t *testing.T) {
	root := privatePublishRoot(t)
	repo := root + "/source"
	bin := root + "/bbx-release"
	compileBBX(t, bin, "./assembly/cmd/bbx-release")
	pipeSource(t, repo)
	env := append(isolatedProcess(root), "GIT_CONFIG_GLOBAL="+os.DevNull, "BBX_PROXY_PORT=0")
	command := func(exe string, args ...string) *exec.Cmd {
		cmd := exec.CommandContext(t.Context(), exe, args...)
		cmd.Env = env
		cmd.Dir = repo
		return cmd
	}
	run := func(cmd *exec.Cmd) string {
		out, err := cmd.CombinedOutput()
		if err != nil {
			t.Fatalf("%v: %v %s", cmd.Args, err, out)
		}
		return strings.TrimSpace(string(out))
	}
	run(command(bin, "--write-policy-dir", repo+"/policies"))
	run(command("git", "init", "-qb", "main"))
	run(command("git", "add", "."))
	run(command("git", "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "release fixture"))
	sha := run(command("git", "rev-parse", "HEAD"))
	releases, plugins := root+"/releases", root+"/plugins"
	current := releases + "/current"
	cmd := command(bin, "--target-sha", sha, "--releases-dir", releases, "--plugins-dir", plugins, "--config-dir", root+"/cfg")
	reader, writer, err := os.Pipe()
	pipeCheck(t, err)
	defer writer.Close()
	pipeCheck(t, reader.Close())
	var stderr bytes.Buffer
	cmd.Stdout = writer
	cmd.Stderr = &stderr
	err = cmd.Run()
	t.Logf("publisher %v, diagnostic %q", err, stderr.String())
	for link, want := range map[string]string{current: releases + "/" + sha, plugins + "/bbx-runtime": current + "/bbx-runtime", plugins + "/bbx-conductor": current + "/bbx-conductor"} {
		target, err := os.Readlink(link)
		if err != nil || target != want {
			t.Fatalf("%s target %q, want %q, error %v", link, target, want, err)
		}
	}
	if cmd.ProcessState == nil || cmd.ProcessState.ExitCode() != 1 ||
		!strings.Contains(stderr.String(), "Release "+sha+" published at "+current) ||
		!strings.Contains(stderr.String(), "Writing the receipt failed") || !strings.Contains(stderr.String(), "broken pipe") ||
		strings.Contains(stderr.String(), "transaction failed") {
		t.Fatal("lost distinction between committed publication and failed receipt")
	}
}
