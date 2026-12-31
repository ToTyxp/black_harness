package integration

import (
	"bytes"
	"encoding/json"
	"io"
	"os"
	"reflect"
	"testing"

	"bbx-go/assembly/mcp"
	contract "bbx-go/contracts/cli/mcp"
)

// Run a complete session through real file descriptors, checking both
// version-specific batches and egress framing against frozen host responses.
func TestMCPBridgeSession(t *testing.T) {
	var fixture struct{ Cases []struct{ Input, Output any } }
	raw, err := os.ReadFile("../fixtures/mcpbridge.json")
	if err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal(raw, &fixture); err != nil {
		t.Fatal(err)
	}
	in, write, err := os.Pipe()
	if err != nil {
		t.Fatal(err)
	}
	defer in.Close()
	wire := json.NewEncoder(write)
	for _, c := range fixture.Cases {
		if err := wire.Encode(c.Input); err != nil {
			t.Fatal(err)
		}
	}
	if err := wire.Encode(map[string]any{"jsonrpc": "2.0", "id": "tools", "method": "tools/list"}); err != nil {
		t.Fatal(err)
	}
	if err := write.Close(); err != nil {
		t.Fatal(err)
	}
	var out bytes.Buffer
	if err := mcp.Serve(mcp.Config{Entry: "/bin/bbx-mcp"}, in, &out, io.Discard); err != nil {
		t.Fatal(err)
	}
	frames := json.NewDecoder(&out)
	for _, c := range fixture.Cases {
		var got any
		if err := frames.Decode(&got); err != nil || !reflect.DeepEqual(got, c.Output) {
			t.Fatalf("for %v: got %v %v, want %v", c.Input, got, err, c.Output)
		}
	}
	var final struct {
		ID     string
		Result struct{ Tools []map[string]any }
	}
	if err := frames.Decode(&final); err != nil {
		t.Fatal(err)
	}
	got, _ := json.Marshal(final.Result.Tools)
	want, _ := json.Marshal(contract.ToolSchemas())
	if final.ID != "tools" || !bytes.Equal(got, want) {
		t.Fatalf("wrong tools/list frame %s", got)
	}
	if err := frames.Decode(new(any)); err != io.EOF {
		t.Fatal("unexpected trailing frame", err)
	}
}
