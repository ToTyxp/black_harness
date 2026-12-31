package cli

import (
	"context"
	"encoding/json"
	"errors"
	"os"
	"strings"
	"testing"

	"bbx-go/assembly/container"
	"bbx-go/contracts/cli/grammar"
	"bbx-go/contracts/cli/mcp"
	"bbx-go/contracts/ports/guard"
	"bbx-go/contracts/ports/runner"
	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

func TestDispatchContract(t *testing.T) {
	var ref struct {
		Cases []struct {
			Command string
			MCP     bool
		}
	}
	data, err := os.ReadFile("../../tests/fixtures/clidispatch.json")
	if err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal(data, &ref); err != nil || len(ref.Cases) != 18 {
		t.Fatal(err)
	}
	specs := grammar.Commands()
	if len(ref.Cases) != len(specs) {
		t.Fatal(len(specs))
	}
	for i, tc := range ref.Cases {
		if tc.Command != specs[i].Name {
			t.Fatal(i, tc, specs[i])
		}
		_, exposed := mcp.Subcommand(mcp.ToolName(tc.Command))
		if exposed != tc.MCP {
			t.Fatal(tc.Command, exposed)
		}
		switch tc.Command {
		case "submit", "update-spec", "exec", "consult":
		default:
			if commands()[tc.Command] == nil {
				t.Fatal(tc.Command)
			}
		}
	}
}

type inputDeny struct{ guard.SecurityGuardPort }

func (inputDeny) ValidateBBXPaths(name string, args map[string]any, cwd string, child *string, review bool) (*string, error) {
	reason := "denied " + name
	return &reason, nil
}

type inactivePool struct{ runner.CodexRunnerPort }

func (inactivePool) ReadPoolLiveStatus() (runner.PoolLiveSnapshot, error) {
	return runner.PoolLiveSnapshot{}, nil
}

func TestSpecialDispatch(t *testing.T) {
	rt := &container.RuntimeContainer{Guard: inputDeny{}, Runner: inactivePool{}}
	for _, name := range []string{"submit", "exec", "consult", "update-spec"} {
		args := grammar.Namespace{Command: name, Values: map[string]any{"repo": ".", "patch": "-", "prompt_text": "prompt"}}
		_, _, err := Dispatch(context.Background(), rt, args, strings.NewReader("{"))
		var domain *vocab.BbxError
		if !errors.As(err, &domain) || domain.Phase != name {
			t.Errorf("%s: %v", name, err)
			continue
		}
		if name == "update-spec" {
			if domain.Code != "INVALID_JSON" {
				t.Error(domain)
			}
		} else if domain.Code != "HOST_PATH_DISALLOWED" || domain.Message != "denied "+name {
			t.Error(domain)
		}
	}
	payload, code, err := Dispatch(context.Background(), rt, grammar.Namespace{Command: "status", Values: map[string]any{}}, nil)
	if err != nil || code != 0 || payload["contract_version"] != grammar.ContractVersion {
		t.Fatal(payload, code, err)
	}
}
func TestJobBoundary(t *testing.T) {
	t.Setenv("BBX_OUTPUT_PROFILE", "mcp")
	t.Setenv("GIT_DIR", "not-the-target")
	t.Setenv("CODEX_HOME", t.TempDir())
	env := jobEnvironment()
	if env["BBX_OUTPUT_PROFILE"] != "" || env["GIT_DIR"] != "" || env["CODEX_HOME"] != os.Getenv("CODEX_HOME") {
		t.Fatal("job environment not isolated")
	}
	var ref struct{ Cases []struct{ CLI string } }
	data, err := os.ReadFile("../../tests/fixtures/receipt_ipc.json")
	if err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal(data, &ref); err != nil {
		t.Fatal(err)
	}
	var result worktree.SubmitResult
	if err := json.Unmarshal([]byte(ref.Cases[0].CLI), &result); err != nil || !result.Replayed {
		t.Fatal(err)
	}
	if warning, err := launchJobs(&container.RuntimeContainer{}, "", result); warning != "" || err != nil {
		t.Fatal(warning, err)
	}
}
