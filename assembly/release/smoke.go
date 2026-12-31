package release

import (
	"bytes"
	"context"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"strings"

	"bbx-go/assembly/defaults"
	"bbx-go/contracts/cli/mcp"
	"bbx-go/contracts/primitives/jsonstrict"
	"bbx-go/contracts/primitives/runtimeenv"
)

type smokeRuntime struct {
	bin, logs string
}

func (s smokeRuntime) run(ctx context.Context, input []byte, name string, args ...string) ([]byte, error) {
	check, cancel := context.WithTimeout(ctx, defaults.ReleaseCheckTimeout)
	defer cancel()
	cmd := exec.CommandContext(check, filepath.Join(s.bin, name), args...)
	cmd.Env = []string{"BBX_LOG_DIR=" + s.logs}
	if name == "bbx-mcp" {
		cmd.Env = append(cmd.Env, "BBX_RUNTIME_BIN="+filepath.Join(s.bin, "bbx"))
	}
	for _, key := range []string{"PATH", "HOME", "TMPDIR", "BBX_CONFIG_DIR", "CODEX_HOME", "CODEX_BIN", "BBX_PROXY_HOST", "BBX_PROXY_PORT"} {
		if value, ok := os.LookupEnv(key); ok {
			cmd.Env = append(cmd.Env, key+"="+value)
		}
	}
	cmd.Stdin = bytes.NewReader(input)
	return output(cmd)
}

func (s smokeRuntime) pre(ctx context.Context, input []byte, want, rule string) error {
	raw, err := s.run(ctx, input, "bbx-runtime-hook", "--event", "PreToolUse")
	if err != nil {
		return err
	}
	reply, err := jsonstrict.Decode(raw)
	record, _ := reply.(object)
	reason, _ := record["reason"].(string)
	if err != nil || record["decision"] != want || !strings.Contains(reason, rule) {
		return fmt.Errorf("BBX PreToolUse smoke check failed: expected %s %s, got %q", want, rule, raw)
	}
	return nil
}

const transcriptPrefix = "The following is a <SYSTEM_MESSAGE> not actually sent by the user. It is provided by the system as important information to pay attention to.\n\n<SYSTEM_MESSAGE>\n"

func transcript(path string, messages ...string) error {
	var lines bytes.Buffer
	for i, msg := range messages {
		source := "SYSTEM"
		if strings.Contains(msg, "periodic system reminder") {
			source = "SYSTEM_SDK"
		}
		record := object{"step_index": i, "source": source, "type": "SYSTEM_MESSAGE", "content": transcriptPrefix + msg + "\n</SYSTEM_MESSAGE>"}
		data, _ := jsonstrict.Marshal(record) // fixed string and integer fields
		lines.Write(data)
		lines.WriteByte('\n')
	}
	return os.WriteFile(path, lines.Bytes(), 0600)
}

func (s smokeRuntime) checkHook(ctx context.Context) error {
	if _, err := s.run(ctx, []byte("{}"), "bbx-runtime-hook", "--event", "Stop"); err != nil {
		return err
	}
	if err := s.pre(ctx, nil, "deny", ""); err != nil {
		return err
	}
	boost := filepath.Join(s.logs, "boost_transcript_full.jsonl")
	bad := filepath.Join(s.logs, "bad_lock_transcript_full.jsonl")
	if err := transcript(boost, "This is a periodic system reminder.",
		"[Message] timestamp=2026-12-21T05:05:13Z sender=smoke-parent priority=MESSAGE_PRIORITY_HIGH content=**Task**: /boost smoke check"); err != nil {
		return err
	}
	if err := transcript(bad, "[Message] sender=smoke-parent content=[SUBAGENT_LOCK role=unknown]"); err != nil {
		return err
	}
	invoke := object{"TypeName": "DeepInvestigatorWorkerL0", "Prompt": "smoke"}
	for _, tc := range []struct {
		path, name     string
		args           object
		decision, rule string
	}{
		{boost, "invoke_subagent", invoke, "allow", ""},
		{boost, "run_command", object{"CommandLine": "git status"}, "allow", ""},
		{boost, "bbx-runtime_bbx_bbx_branch", object{"repo": s.logs, "branch": "feat/smoke", "goal": "smoke", "gate": "true"}, "deny", "guard:host.bbx_role_denied"},
		{bad, "invoke_subagent", invoke, "deny", "guard:host.untrusted"},
	} {
		payload := object{"cwd": s.logs, "workspacePaths": []string{s.logs}, "transcriptPath": tc.path, "toolCall": object{"name": tc.name, "args": tc.args}}
		input, _ := jsonstrict.Marshal(payload)
		if err := s.pre(ctx, input, tc.decision, tc.rule); err != nil {
			return err
		}
	}
	return nil
}

const handshake = "{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"initialize\",\"params\":{\"protocolVersion\":\"2025-03-26\"}}\n" +
	"{\"jsonrpc\":\"2.0\",\"method\":\"notifications/initialized\"}\n" +
	"{\"jsonrpc\":\"2.0\",\"id\":2,\"method\":\"tools/list\"}\n"

func rpcResult(line []byte, id int) object {
	value, _ := jsonstrict.Decode(line)
	reply, _ := value.(object)
	if reply["id"] != id || reply["error"] != nil {
		return nil
	}
	result, _ := reply["result"].(object)
	return result
}

func validHandshake(data []byte) bool {
	lines := bytes.Split(bytes.TrimSpace(data), []byte("\n"))
	if len(lines) != 2 {
		return false
	}
	server, _ := rpcResult(lines[0], 1)["serverInfo"].(object)
	tools, _ := rpcResult(lines[1], 2)["tools"].([]any)
	expected := mcp.ExposedSubcommands()
	if server["name"] != mcp.ServerKey || len(tools) == 0 || len(tools) != len(expected) {
		return false
	}
	names := make([]string, len(tools))
	for i, value := range tools {
		tool, _ := value.(object)
		names[i], _ = tool["name"].(string)
		expected[i] = mcp.ToolName(expected[i])
	}
	return slices.Equal(names, expected)
}

// SmokeChecks probes only status, hook decisions and the MCP handshake.
func SmokeChecks(ctx context.Context, plugins string) error {
	logs, err := os.MkdirTemp(runtimeenv.ResolveSmokeTmpdir(nil), "bbx-smoke-logs-")
	if err != nil {
		return err
	}
	defer os.RemoveAll(logs)
	s := smokeRuntime{runtimeenv.ResolvePath(filepath.Join(plugins, runtimeBundle, "bin")), logs}
	if _, err := s.run(ctx, nil, "bbx", "status", "--pool"); err != nil {
		return err
	}
	if err := s.checkHook(ctx); err != nil {
		return err
	}
	result, err := s.run(ctx, []byte(handshake), "bbx-mcp")
	if err != nil {
		return err
	}
	if !validHandshake(result) {
		return fmt.Errorf("BBX MCP handshake smoke check failed")
	}
	return nil
}
