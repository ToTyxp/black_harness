package protocol

import (
	"encoding/json"
	"errors"
	"math"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"

	"bbx-go/contracts/ports/guard"
	"bbx-go/contracts/primitives/jsonstrict"
)

func fixtureData(t *testing.T, name string) []byte {
	t.Helper()
	data, err := os.ReadFile("../../../tests/fixtures/" + name + ".json")
	if err != nil {
		t.Fatal(err)
	}
	return data
}

func TestCodexWireContract(t *testing.T) {
	data := fixtureData(t, "codexwire")
	var ref struct {
		Cases []struct {
			Method          string
			Params, Payload Message
			Accept          *bool
		}
		Frames []struct{ Line, Kind string }
	}
	if err := json.Unmarshal(data, &ref); err != nil {
		t.Fatal(err)
	}
	if len(ref.Cases) == 0 || len(ref.Frames) == 0 {
		t.Fatal("incomplete wire reference")
	}
	for _, c := range ref.Cases {
		var decision *guard.RPCApprovalDecision
		if c.Accept != nil {
			decision = &guard.RPCApprovalDecision{Accept: *c.Accept}
		}
		if got := ApprovalPayload(c.Method, c.Params, decision); !reflect.DeepEqual(got, c.Payload) {
			t.Errorf("%s approval = %#v, want %#v", c.Method, got, c.Payload)
		}
	}
	for _, c := range ref.Frames {
		msg, err := DecodeFrame([]byte(c.Line))
		if err != nil {
			t.Fatal(err)
		}
		if kind, err := TurnFrameType(msg); err != nil || kind != c.Kind {
			t.Errorf("%v type=%s err=%v", msg, kind, err)
		}
		line, err := Encode(msg)
		if err != nil || len(line) != len(c.Line) {
			t.Fatalf("wire length %q %v", line, err)
		}
		if decoded, err := DecodeFrame(line); err != nil || !reflect.DeepEqual(decoded, msg) {
			t.Fatalf("round trip %q => %#v: %v", line, decoded, err)
		}
	}
	raw, err := jsonstrict.Decode(data)
	if err != nil {
		t.Fatal(err)
	}
	refData := raw.(Message)
	for _, row := range refData["leases"].([]any) {
		cells := row.([]any)
		if ValidLease(cells[0], cells[1]) != cells[2] {
			t.Errorf("lease %v", row)
		}
	}
	metrics := Message{"input_tokens": 8}
	result := Message{"status": 0, "final": strings.Repeat("字", MessageLimit/3+1), "metrics": metrics, "stop_unconfirmed": true, "started_attempt_ids": []any{"a"}}
	got, err := ResultFrame(result)
	if err != nil || !reflect.DeepEqual(got, refData["oversized"]) {
		t.Fatalf("oversize reason=%v err=%v", got["reason"], err)
	}
	if len(metrics) != 1 || result["status"] != 0 {
		t.Fatal("mutated evidence")
	}
}

func TestCodexWireLimits(t *testing.T) {
	content := strings.Repeat("你\"\\\n\x00", 100)
	frame := Message{"frame_type": "result", "status": 0, "final": content, "metrics": Message{}}
	encoded, err := Encode(frame)
	if err != nil {
		t.Fatal(err)
	}
	for _, size := range []int{len(encoded), len(encoded) - 1, len(content), len(content) - 1} {
		if ok, err := fitsResult(frame, content, size); err != nil || ok != (size == len(encoded)) {
			t.Errorf("size %d: %t %v", size, ok, err)
		}
	}
	for _, s := range []string{strings.Repeat("x", chunkSize-1) + "界", "ok", ""} {
		msg, err := ResultFrame(Message{"final": s})
		if err != nil || msg["final"] != s {
			t.Errorf("valid final length %d: %v", len(s), err)
		}
	}
	if got, err := ResultFrame(Message{"status": 75}); err != nil || got["frame_type"] != "result" || got["status"] != 75 {
		t.Errorf("no final %v %v", got, err)
	}
	for _, bad := range []Message{{"final": false}, {"final": "ok", "error": math.NaN()}, {"final": "\xff"}, {"final": strings.Repeat("\x80", chunkSize+1)}} {
		if _, err := ResultFrame(bad); err == nil {
			t.Error("accepted invalid result")
		}
	}
	for _, bad := range []Message{{"x": math.Inf(1)}, {"x": strings.Repeat("x", MessageLimit)}} {
		if _, err := Encode(bad); err == nil {
			t.Error("accepted invalid message")
		}
	}
	for _, line := range []string{"", "{}", "[1]\n", "{\"x\":1,\"x\":2}\n", strings.Repeat(" ", MessageLimit) + "\n"} {
		var protocolErr PoolProtocolError
		if _, err := DecodeFrame([]byte(line)); !errors.As(err, &protocolErr) || err.Error() == "" {
			t.Errorf("accepted bad line of %d bytes: %v", len(line), err)
		}
	}
	for _, bad := range []Message{{"frame_type": "approval", "approval_id": true}, {"frame_type": "reserve_attempt", "approval_id": 0}, {"frame_type": "result", "status": false}, {"frame_type": "unknown"}} {
		if _, err := TurnFrameType(bad); err == nil {
			t.Errorf("accepted %v", bad)
		}
	}
}

func TestReadPoolState(t *testing.T) {
	dir := t.TempDir()
	name := filepath.Join(dir, State)
	if err := os.WriteFile(name, []byte("{\"pid\": 7}\nignored\n"), 0600); err != nil {
		t.Fatal(err)
	}
	if state, err := ReadState(dir); err != nil || state["pid"] != 7 {
		t.Fatalf("private state %v %v", state, err)
	}
	writer, err := os.OpenFile(name, os.O_WRONLY, 0)
	if err != nil {
		t.Fatal(err)
	}
	if _, err = readState(writer); err == nil {
		t.Fatal("read from write-only state")
	}
	if err = writer.Close(); err != nil {
		t.Fatal(err)
	}
	if _, err = readState(writer); err == nil {
		t.Fatal("accepted closed file")
	}
	if err = os.Chmod(name, 0644); err != nil {
		t.Fatal(err)
	}
	if _, err = ReadState(dir); err != PoolProtocolError("Invalid pool state file") {
		t.Fatalf("public state: %v", err)
	}
	if err = os.Chmod(name, 0600); err != nil {
		t.Fatal(err)
	}
	if err = os.Rename(name, name+".real"); err != nil {
		t.Fatal(err)
	}
	if err = os.Symlink(name+".real", name); err != nil {
		t.Fatal(err)
	}
	if _, err = ReadState(dir); err == nil {
		t.Fatal("followed symlink")
	}
}

func TestRoutingKeys(t *testing.T) {
	var ref struct {
		Parent, Spawn []string
		Turns         [][2]any
	}
	if err := json.Unmarshal(fixtureData(t, "codexwire"), &ref); err != nil {
		t.Fatal(err)
	}
	if !reflect.DeepEqual(ParentKeys(), ref.Parent) || !reflect.DeepEqual(SpawnKeys(), ref.Spawn) {
		t.Fatal("routing key order")
	}
	for _, pair := range ref.Turns {
		id := TurnID(pair[0].(Message))
		if id == nil && pair[1] != nil || id != nil && *id != pair[1] {
			t.Errorf("wrong turn for %v", pair)
		}
	}
}
