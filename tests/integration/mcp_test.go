package integration

import (
	"reflect"
	"slices"
	"testing"

	"bbx-go/contracts/cli/grammar"
	"bbx-go/contracts/cli/mcp"
	"bbx-go/contracts/primitives/jsonstrict"
)

func TestMCPHostToCLI(t *testing.T) {
	raw := map[string]any{"ServerName": "bbx-runtime_bbx", "ToolName": "bbx_consult", "Arguments": `{"prompt_text":"--问\nline 2","toolSummary":"host"}`}
	command, host, err := mcp.NormalizeHostTool("call_mcp_tool", raw)
	if err != nil || command != "consult" || len(host) != 1 {
		t.Fatalf("host: %q %v %v", command, host, err)
	}
	bound, err := mcp.BindWorkspace(command, host, "/workspace/with spaces")
	if err != nil {
		t.Fatal(err)
	}
	argv, stdin, err := mcp.ArgsToCLI(command, bound, nil)
	if err != nil || stdin != nil {
		t.Fatalf("bridge: %v %v %v", argv, stdin, err)
	}
	flags, operands := grammar.ParseSubcommandArgs(argv[0], argv[1:])
	if !reflect.DeepEqual(flags, map[string]string{"--prompt-text": "--问\nline 2"}) || !slices.Equal(operands, []string{"/workspace/with spaces"}) {
		t.Fatalf("CLI lost literal operands: %q %q", flags, operands)
	}
	options := map[string]any{}
	for k, v := range flags {
		options[k] = v
	}
	if err := grammar.ValidateOptions(command, options, operands); err != nil {
		t.Fatal(err)
	}
}

func TestMCPPatchToDecodedOptions(t *testing.T) {
	args := map[string]any{"repo": "/repo", "run_id": "r", "slice_id": "s", "patch": map[string]any{"context_refs": []any{"a:1-2"}}}
	argv, stdin, err := mcp.ArgsToCLI("update-spec", args, nil)
	if err != nil || stdin == nil {
		t.Fatalf("payload: %v %v", stdin, err)
	}
	flags, operands := grammar.ParseSubcommandArgs(argv[0], argv[1:])
	if flags["--patch"] != "-" || !slices.Equal(operands, []string{"/repo", "r", "s"}) {
		t.Fatalf("CLI: %q %q", flags, operands)
	}
	decoded, err := jsonstrict.Load([]byte(*stdin), "cli")
	if err != nil || !reflect.DeepEqual(decoded, args["patch"]) {
		t.Fatalf("stdin: %v %v", decoded, err)
	}
	if err := grammar.ValidateDecodedOptions("update-spec", map[string]any{"--patch": decoded}, operands); err != nil {
		t.Fatal(err)
	}
	args["patch"] = map[string]any{"context_refs": []any{"a:3-2"}}
	if _, _, err := mcp.ArgsToCLI("update-spec", args, nil); err == nil {
		t.Fatal("invalid range accepted at host boundary")
	}
	if err := grammar.ValidateDecodedOptions("update-spec", map[string]any{"--patch": args["patch"]}, operands); err == nil {
		t.Fatal("invalid range accepted after stdin decode")
	}
}
