package cli

import (
	"context"
	"errors"
	"fmt"
	"io"
	"os"
	"strings"
	"time"
	"unicode/utf8"

	"bbx-go/assembly/container"
	"bbx-go/contracts/cli/grammar"
	"bbx-go/contracts/policies/modelpolicy"
	"bbx-go/contracts/ports/runner"
	"bbx-go/contracts/primitives/runtimeenv"
)

func optionalTurnText(raw any) *string {
	value, ok := raw.(string)
	if !ok {
		return nil
	}
	return &value
}

func execPolicy(effort, model *string) (modelpolicy.RoleTurnPolicy, error) {
	policy, err := modelpolicy.ResolveRoleTurnPolicy(runner.ExecRole, modelpolicy.Overrides{Model: model, Effort: effort})
	if err != nil {
		return modelpolicy.RoleTurnPolicy{}, cliInputError("cli", "INVALID_ARGUMENTS", err.Error())
	}
	return policy, nil
}

func readPromptFile(raw, flag, phase string) (string, error) {
	path := runtimeenv.ExpandHostPath(raw, nil, "")
	if info, err := os.Stat(path); err != nil || !info.Mode().IsRegular() {
		return "", cliInputError(phase, strings.ToUpper(flag)+"_NOT_FOUND", fmt.Sprintf("Missing --%s file: %s", flag, path))
	}
	data, err := os.ReadFile(path)
	if !utf8.Valid(data) {
		return "", cliInputError(phase, "INVALID_ARGUMENTS", fmt.Sprintf("--%s must be UTF-8: %s", flag, path))
	}
	return strings.NewReplacer("\r\n", "\n", "\r", "\n").Replace(string(data)), err
}

func prompt(args grammar.Namespace, in io.Reader) (string, error) {
	text, supplied := args.Values["prompt_text"].(string)
	if !supplied {
		path, _ := args.Values["prompt"].(string)
		return readPromptFile(path, "prompt", args.Command)
	}
	if text == "-" {
		data, err := io.ReadAll(in)
		return string(data), err
	}
	return text, nil
}

func turnRequest(ctx context.Context, args grammar.Namespace, text string, policy modelpolicy.RoleTurnPolicy) runner.TurnRequest {
	repo := args.Values["repo"].(string)
	request := runner.NewTurnRequest(ctx, repo, repo, text)
	request.Model, request.Effort = policy.Model, policy.Effort
	request.MultiAgent, _ = args.Values["multi_agent"].(bool)
	return request
}

// HandleConsult never creates a writable checkout or receives a session.
func HandleConsult(ctx context.Context, rt *container.RuntimeContainer, args grammar.Namespace, in io.Reader) (map[string]any, int, error) {
	values := args.Values
	if err := CheckHostPaths(rt, "consult", map[string]any{"repo": values["repo"], "prompt": values["prompt"]}); err != nil {
		return nil, 2, err
	}
	policy, err := execPolicy(optionalTurnText(values["effort"]), nil)
	if err != nil {
		return nil, 2, err
	}
	text, err := prompt(args, in)
	if err != nil {
		return nil, 2, err
	}
	request := turnRequest(ctx, args, text, policy)
	request.Sandbox = runner.SandboxReadOnly
	return executeTurn(rt, args, request)
}

func execRequest(ctx context.Context, rt *container.RuntimeContainer, args grammar.Namespace, in io.Reader) (runner.TurnRequest, error) {
	values := args.Values
	policy, err := execPolicy(optionalTurnText(values["effort"]), optionalTurnText(values["model"]))
	if err != nil {
		return runner.TurnRequest{}, err
	}
	paths := map[string]any{}
	for _, key := range []string{"repo", "prompt", "instructions", "schema", "out"} {
		paths[key] = values[key]
	}
	if err := CheckHostPaths(rt, "exec", paths); err != nil {
		return runner.TurnRequest{}, err
	}
	text, err := prompt(args, in)
	if err != nil {
		return runner.TurnRequest{}, err
	}
	request := turnRequest(ctx, args, text, policy)
	session, err := ResolveAGYSession(values["agy_session"])
	if err != nil {
		return runner.TurnRequest{}, err
	}
	var instructions *string
	if path, _ := values["instructions"].(string); path != "" {
		content, err := readPromptFile(path, "instructions", "exec")
		if err != nil {
			return runner.TurnRequest{}, err
		}
		instructions = &content
	}
	request.Instructions = PrependAGYSessionGuidance(instructions, session)
	if path, _ := values["schema"].(string); path != "" {
		raw, err := ReadJSONFile(path, "exec")
		if err != nil {
			return runner.TurnRequest{}, err
		}
		obj, ok := raw.(map[string]any)
		if !ok {
			return runner.TurnRequest{}, cliInputError("exec", "INVALID_SCHEMA", "--schema must contain a JSON object")
		}
		request.OutputSchema = obj
	}
	if sandbox, _ := values["sandbox"].(string); sandbox != "" {
		request.Sandbox = sandbox
	}
	request.SessionID = optionalTurnText(values["session"])
	return request, nil
}

func HandleExec(ctx context.Context, rt *container.RuntimeContainer, args grammar.Namespace, in io.Reader) (map[string]any, int, error) {
	request, err := execRequest(ctx, rt, args, in)
	if err != nil {
		return nil, 2, err
	}
	return executeTurn(rt, args, request)
}

func executeTurn(rt *container.RuntimeContainer, args grammar.Namespace, request runner.TurnRequest) (map[string]any, int, error) {
	started := time.Now()
	var stop, closeSandbox func() error
	if request.Sandbox == "cow" {
		handle, release, err := rt.OCC.CreateCowSandbox(request.Repo)
		if err != nil {
			return nil, 1, err
		}
		request.CWD, stop, closeSandbox = handle.Checkout, handle.MarkStopped, release
	}
	head, err := repoHead(request.CWD, args.Command)
	if err != nil {
		// No model turn was launched, so the checkout has no writers.
		if closeSandbox != nil {
			err = errors.Join(err, stop(), closeSandbox())
		}
		return nil, 2, err
	}
	turn, err := rt.Runner.RunTurn(request, nil)
	if closeSandbox != nil {
		if err == nil && turn.CanReleaseCheckout() {
			err = stop()
		}
		err = errors.Join(err, closeSandbox())
	}
	if err != nil {
		return nil, 1, err
	}
	return finishTurn(rt, args, turn, started, request.Sandbox, head)
}
