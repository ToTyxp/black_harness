package turn

import (
	"bufio"
	"os"
	"strings"
	"testing"

	"bbx-go/boxes/codex_runner/protocol"
	"bbx-go/contracts/primitives/jsonstrict"
)

func trial(t *testing.T) *Turn {
	t.Helper()
	tr, err := New(nil, request(t), TurnOptions{})
	must(t, err)
	return tr
}

func TestTurnOutput(t *testing.T) {
	data, err := os.ReadFile("../../../tests/fixtures/runneroutput.json")
	must(t, err)
	doc, err := jsonstrict.Decode(data)
	must(t, err)
	cases := doc.(Message)["cases"].([]any)
	if len(cases) != 3 {
		t.Fatal("missing frozen output cases")
	}
	for _, raw := range cases {
		tr := trial(t)
		tc := raw.(Message)
		if steps, ok := tc["steps"].([]any); ok {
			for i, want := range steps {
				if got := tr.CommandRepeated("s", tc["item"].(Message)); got != want {
					t.Errorf("step %d: %t", i, got)
				}
			}
			continue
		}
		r := tr.Complete(tc["turn"].(Message), false)
		for _, k := range []string{"final", "status", "reason", "detail"} {
			if expected, ok := tc[k]; ok && r[k] != expected {
				t.Errorf("%s got %v, want %v", k, r[k], expected)
			}
		}
		if expected, ok := tc["bytes"]; ok && r["metrics"].(Message)["partial_output_bytes"] != expected {
			t.Fatal(r)
		}
	}
}

func TestPartialOutput(t *testing.T) {
	tr := trial(t)
	tr.RecordMessage(Message{"type": "agentMessage", "phase": "commentary", "id": "note", "text": "ignore"}, false)
	tr.RecordMessage(Message{"type": "agentMessage", "delivery": "async", "text": "ignore"}, false)
	tr.RecordMessage(Message{"type": "agentMessage", "id": "background", "delivery": "async", "text": "ignore"}, false)
	if tr.Result(0, "", "")["final"] != "" {
		t.Fatal("async content entered the answer")
	}
	if tr.recordDelta(Message{"itemId": "note", "delta": "bad"}) || tr.recordDelta(Message{"itemId": "answer", "delta": "答"}) {
		t.Fatal("unexpected loop")
	}
	tr.RecordMessage(Message{"type": "agentMessage", "id": "answer"}, false)
	if got := tr.Result(1, "failed", ""); got["final"] != "答" || got["metrics"].(Message)["partial_output_bytes"] != 3 {
		t.Fatal(got)
	}
	tr.RecordMessage(Message{"type": "agentMessage", "id": "answer"}, true)
	tr.RecordMessage(Message{"type": "agentMessage"}, true)
	if got := tr.Complete(Message{"status": "completed"}, true); got["reason"] != "app_server_protocol_error" || got["final"] != "答" {
		t.Fatal(got)
	}
	if tr.Complete(Message{"status": "turn_aborted"}, false)["status"] != 130 {
		t.Fatal("interrupt")
	}
	if tr.Complete(Message{"status": "failed"}, false)["detail"] != "failed" {
		t.Fatal("missing failure text")
	}
	tr.RecordMessage(Message{"type": "commandExecution"}, false)
}

func TestRepeatedOutput(t *testing.T) {
	tr := trial(t)
	if !tr.recordDelta(Message{"itemId": "a", "delta": strings.Repeat("ab", tailBytes/2)}) {
		t.Fatal("periodic output not stopped")
	}
	if tr.CommandRepeated("p", Message{}) {
		t.Fatal("noncommand")
	}
	ok := Message{"type": "commandExecution", "command": "list", "exitCode": 0, "aggregatedOutput": "ok"}
	for i := 1; i <= maxIdenticalSuccesses; i++ {
		if tr.CommandRepeated("p", ok) != (i == maxIdenticalSuccesses) {
			t.Errorf("success %d", i)
		}
	}
	if tr.CommandRepeated("other", ok) {
		t.Fatal("cross-thread count")
	}
}

func TestStructuredFailure(t *testing.T) {
	r := trial(t).Complete(Message{"status": "failed", "error": Message{"code": 404, "context": []any{nil, true, false, Message{"note": "missing"}}, "message": "bad request"}}, false)
	if r["detail"] != `{'code': 404, 'context': [None, True, False, {'note': 'missing'}], 'message': 'bad request'}` {
		t.Fatal(r)
	}
}

func TestWireFailureDetails(t *testing.T) {
	tr := trial(t)
	for _, tc := range []struct{ raw, want string }{
		{`false`, "failed"}, {`0`, "failed"}, {`0.0`, "failed"}, {`[]`, "failed"}, {`{}`, "failed"}, {`""`, "failed"}, {`null`, "failed"},
		{`{"message":"reason","code":12,"rate":1.0}`, `{'message': 'reason', 'code': 12, 'rate': 1.0}`},
		{`{"rate":1.0,"code":12,"message":"reason"}`, `{'rate': 1.0, 'code': 12, 'message': 'reason'}`},
		{`"  x "`, "  x "},
	} {
		wire := `{"params":{"turn":{"status":"failed","error":` + tc.raw + "}}}\n"
		msg, err := protocol.ReadFrame(bufio.NewReader(strings.NewReader(wire)))
		must(t, err)
		r := tr.Complete(msg["params"].(Message)["turn"].(Message), false)
		if r["detail"] != tc.want || r["reason"] != "turn_failed" || r["status"] != 1 {
			t.Fatalf("%s: %+v", tc.raw, r)
		}
	}
	if got := tr.Complete(Message{"status": "failed", "error": Message{}}, false); got["detail"] != "failed" {
		t.Fatal(got)
	}
}
