package mcp_test

import (
	"encoding/json"
	"math"
	"math/big"
	"os"
	"reflect"
	"slices"
	"strings"
	"testing"

	"bbx-go/contracts/cli/mcp"
	"bbx-go/contracts/primitives/jsonstrict"
)

type sample struct {
	Operation, Name, Workspace, Error string
	Threshold                         *int
	Arguments, Result                 json.RawMessage
}

func equalJSON(t *testing.T, got any, want json.RawMessage) {
	t.Helper()
	encoded, err := json.Marshal(got)
	if err != nil {
		t.Fatal(err)
	}
	var actual, expected any
	if err := json.Unmarshal(encoded, &actual); err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal(want, &expected); err != nil {
		t.Fatal(err)
	}
	if !reflect.DeepEqual(actual, expected) {
		t.Fatalf("got %s, want %s", encoded, want)
	}
}

func invoke(t *testing.T, s sample, args map[string]any) (any, error) {
	t.Helper()
	switch s.Operation {
	case "argv":
		argv, payload, err := mcp.ArgsToCLI(s.Name, args, s.Threshold)
		return []any{argv, payload}, err
	case "normalize":
		name, clean, err := mcp.NormalizeHostTool(s.Name, args)
		if name == "" {
			return nil, err
		}
		return []any{name, clean}, err
	case "paths":
		out := [][]any{}
		for _, access := range mcp.HostPathAccess(s.Name, args) {
			out = append(out, []any{access.Path, access.Write})
		}
		return out, nil
	case "verify":
		return mcp.VerifyCommands(s.Name, args), nil
	case "bind":
		return mcp.BindWorkspace(s.Name, args, s.Workspace)
	}
	t.Fatalf("unknown frozen operation %q", s.Operation)
	return nil, nil
}

// Expectations are from contracts.cli.cli_contract at the frozen Python commit.
// No BBX host, subprocess tool or model is started.
func TestMCPContract(t *testing.T) {
	data, err := os.ReadFile("../../../tests/fixtures/mcp.json")
	if err != nil {
		t.Fatal(err)
	}
	var fixture struct {
		Schema   []json.RawMessage
		Cases    []sample
		Timeouts json.RawMessage
	}
	if err := json.Unmarshal(data, &fixture); err != nil {
		t.Fatal(err)
	}
	commands := mcp.ExposedSubcommands()
	tools := mcp.ToolSchemas()
	if len(tools) != len(fixture.Schema) || len(commands) != len(tools) {
		t.Fatalf("tools %d, exposed %d, frozen %d", len(tools), len(commands), len(fixture.Schema))
	}
	for i, tool := range tools {
		t.Run(commands[i], func(t *testing.T) {
			equalJSON(t, tool, fixture.Schema[i])
			if name, ok := mcp.Subcommand(mcp.ToolName(commands[i])); !ok || name != commands[i] {
				t.Fatalf("round-trip: %q", name)
			}
		})
	}
	for _, s := range fixture.Cases {
		t.Run(s.Operation+"/"+s.Name, func(t *testing.T) {
			value, err := jsonstrict.Decode(s.Arguments)
			if err != nil {
				t.Fatal(err)
			}
			got, err := invoke(t, s, value.(map[string]any))
			if s.Error != "" {
				if err == nil || err.Error() != s.Error {
					t.Fatalf("input %s: got %v, want %q", s.Arguments, err, s.Error)
				}
				return
			}
			if err != nil {
				t.Fatalf("input %s: %v", s.Arguments, err)
			}
			equalJSON(t, got, s.Result)
		})
	}
	defaults := mcp.DefaultTimeouts()
	result := []any{defaults.CallSec, defaults.HostSec, defaults.ChildTermGraceSec, defaults.ShutdownGraceSec, defaults.IOPollSec}
	options := mcp.DefaultTimeoutOptions()
	options.TurnSec = 600.01
	options.MaxContextRounds = 0
	options.Gate = nil
	noWorker := options
	options.TurnSec = 600
	options.Gate = mcp.DefaultTimeoutOptions().Gate
	withGate := options
	options.Gate = nil
	options.StartupSec, options.CatalogSec, options.DetachSec = 1.5, 2, 3
	for _, config := range []mcp.TimeoutOptions{noWorker, withGate, options} {
		budget, err := mcp.DeriveTimeouts(config)
		if err != nil {
			t.Fatal(err)
		}
		result = append(result, []int{budget.CallSec, budget.HostSec})
	}
	equalJSON(t, result, fixture.Timeouts)
}

func TestTimeoutBoundaries(t *testing.T) {
	config := mcp.TimeoutOptions{TurnSec: 600, WorkerTurnSec: 601, MaxContextRounds: 2, StartupSec: 25, CatalogSec: 10, DetachSec: 5, VerifySec: 300}
	if got, err := mcp.DeriveTimeouts(config); err != nil || got.CallSec != 2253 || got.HostSec != 2283 {
		t.Fatalf("worker rounds: %+v %v", got, err)
	}
	for _, change := range []func(*mcp.TimeoutOptions){
		func(c *mcp.TimeoutOptions) { c.TurnSec = math.Inf(1) },
		func(c *mcp.TimeoutOptions) { c.TurnSec = 1e30 },
		func(c *mcp.TimeoutOptions) { c.DetachSec = math.NaN() },
		func(c *mcp.TimeoutOptions) { c.VerifySec = 0 },
		func(c *mcp.TimeoutOptions) { c.MaxContextRounds = -1 },
		func(c *mcp.TimeoutOptions) { c.Gate.IdleTimeoutSec = c.Gate.WallTimeoutSec + 1 },
	} {
		options := mcp.DefaultTimeoutOptions()
		change(&options)
		if _, err := mcp.DeriveTimeouts(options); err == nil {
			t.Errorf("invalid timeout accepted: %+v", options)
		}
	}
}

func TestHostScopeAndMetadata(t *testing.T) {
	input := map[string]any{"toolSummary": "meta", "repo": "/r"}
	command, clean, err := mcp.NormalizeHostTool("bbx_status", input)
	if err != nil || command != "status" || clean["repo"] != "/r" || len(clean) != 1 || input["toolSummary"] != "meta" {
		t.Fatalf("%q %v %v", command, clean, err)
	}
	if _, err := mcp.BindWorkspace("unknown", nil, "/workspace"); err == nil {
		t.Fatal("accepted unsupported command")
	}
	if args, err := mcp.BindWorkspace("consult", nil, "//host/./dir//"); err != nil || args["repo"] != "//host/dir" {
		t.Fatalf("workspace: %v %v", args, err)
	}
	if _, _, err := mcp.ArgsToCLI("exec", map[string]any{"repo": "/r", "prompt": "/x\x00z"}, nil); err == nil {
		t.Fatal("accepted NUL")
	}
	if _, _, err := mcp.ArgsToCLI("exec", map[string]any{"repo": "/r", "prompt_text": "a", "multi_agent": false}, nil); err != nil {
		t.Fatal(err)
	}
}

func TestWireBoundaries(t *testing.T) {
	prompt := strings.Repeat("é", 32768)
	for _, text := range []string{prompt, prompt + "\n"} {
		argv, payload, err := mcp.ArgsToCLI("exec", map[string]any{"repo": "/r", "prompt_text": text}, nil)
		if err != nil {
			t.Fatal(err)
		}
		if text == prompt {
			if payload != nil || argv[1] != "--prompt-text="+text {
				t.Fatal("moved to stdin at threshold")
			}
		} else if payload == nil || *payload != text || argv[1] != "--prompt-text=-" {
			t.Fatal("large prompt not sent via stdin")
		}
	}
	args := map[string]any{"repo": "/r", "run_id": "r", "slice_id": "s", "patch": map[string]any{"intent": "问"}}
	want := `{"intent": "问"}`
	limit := len(want)
	argv, payload, err := mcp.ArgsToCLI("update-spec", args, &limit)
	if err != nil || payload != nil || !slices.Contains(argv, "--patch="+want) {
		t.Fatalf("inline: %v %v %v", argv, payload, err)
	}
	limit--
	argv, payload, err = mcp.ArgsToCLI("update-spec", args, &limit)
	if err != nil || payload == nil || *payload != want || !slices.Contains(argv, "--patch=-") {
		t.Fatalf("stdin: %v %v %v", argv, payload, err)
	}
}

func TestNumericAndJSONErrors(t *testing.T) {
	args := map[string]any{"repo": "/repo", "run_id": "r", "slice_id": "s", "expect_round": json.Number("123")}
	if argv, _, err := mcp.ArgsToCLI("run", args, nil); err != nil || !slices.Contains(argv, "--expect-round=123") {
		t.Fatalf("%v %v", argv, err)
	}
	args["findings"] = []any{map[string]any{"value": math.NaN()}}
	if _, _, err := mcp.ArgsToCLI("run", args, nil); err == nil || !strings.Contains(err.Error(), "requires a JSON value") {
		t.Fatal(err)
	}
	if _, _, err := mcp.ArgsToCLI("wait", map[string]any{"repo": "/r", "branch": "feat/x", "timeout_sec": math.Inf(-1)}, nil); err == nil {
		t.Fatal("accepted infinity")
	}
}

// The original number options call isfinite, preserving the integer's text
// unless its conversion overflows. Integer options perform no such conversion.
func TestMCPIntegerAtNumberBoundary(t *testing.T) {
	// The tie after the largest binary64 value rounds to infinity.
	pow2 := func(n uint) *big.Int { return new(big.Int).Lsh(big.NewInt(1), n) }
	tie := new(big.Int).Sub(pow2(1024), pow2(970))
	last := new(big.Int).Sub(tie, big.NewInt(1))
	for _, tc := range []struct {
		value    string
		overflow bool
	}{
		{"9223372036854775808", false},
		{"1" + strings.Repeat("0", 308), false},
		{last.String(), false},
		{tie.String(), true},
		{"1" + strings.Repeat("0", 309), true},
		{"-1" + strings.Repeat("0", 309), true},
		{strings.Repeat("7", 4300), true},
	} {
		value, err := jsonstrict.Decode([]byte(tc.value))
		if err != nil {
			t.Fatal(err)
		}
		for _, command := range []string{"wait", "branch"} {
			args := map[string]any{"repo": "/repo", "branch": "feat/x"}
			flag := "--timeout-sec="
			if command == "wait" {
				args["timeout_sec"] = value
			} else {
				args["goal"], args["gate"], args["deadline_ts"] = "test", "true", value
				flag = "--deadline-ts="
			}
			argv, body, err := mcp.ArgsToCLI(command, args, nil)
			if tc.overflow {
				if err == nil || err.Error() != "int too large to convert to float" || argv != nil || body != nil {
					t.Errorf("%s accepted overflowing %d-byte integer or lost original diagnostic: %v", command, len(tc.value), err)
				}
			} else if err != nil || body != nil || !slices.Contains(argv, flag+tc.value) {
				t.Errorf("%s lost original %d-byte integer: %v", command, len(tc.value), err)
			}
		}
		run := map[string]any{"repo": "/repo", "run_id": "test", "slice_id": "one", "max_attempts": value}
		argv, _, err := mcp.ArgsToCLI("run", run, nil)
		if err != nil || !slices.Contains(argv, "--max-attempts="+tc.value) {
			t.Errorf("integer option changed: %v", err)
		}
		wait := map[string]any{"repo": "/repo", "branch": "job", "timeout_sec": tc.value}
		argv, _, err = mcp.ArgsToCLI("wait", wait, nil)
		if err != nil || !slices.Contains(argv, "--timeout-sec="+tc.value) {
			t.Errorf("literal option changed: %v", err)
		}
	}
}
