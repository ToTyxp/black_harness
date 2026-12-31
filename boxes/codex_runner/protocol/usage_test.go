package protocol

import (
	"bbx-go/contracts/primitives/jsonstrict"
	"encoding/json"
	"reflect"
	"testing"
	"time"
)

func TestCodexUsageContract(t *testing.T) {
	data, err := jsonstrict.Decode(fixtureData(t, "codexusage"))
	if err != nil {
		t.Fatal(err)
	}
	effort, model, tier, sandbox := "high", "fixed", "fast", "readonly"
	u := NewTurnUsage(&effort, func() map[string]bool { return map[string]bool{"child": true} }, &tier, &model, &sandbox, "p")
	rows := data.(Message)["cases"].([]any)
	if len(rows) == 0 {
		t.Fatal("no reference usage events")
	}
	for _, raw := range rows {
		row := raw.(Message)
		args := row["params"].([]any)
		switch row["event"] {
		case "update":
			u.Update(args[0].(string), args[1].(Message))
		case "record_denial":
			u.RecordDenial(args[0].(string))
		case "record_step":
			u.RecordStep(args[0].(string), args[1].(Message), args[2].(Message))
		case "snapshot":
		default:
			t.Fatalf("unknown usage event: %v", row)
		}
		snapshot := u.Snapshot(false)
		delete(snapshot, "elapsed_sec")
		delete(snapshot, "tok_per_sec")
		got, err := json.Marshal(snapshot)
		if err != nil {
			t.Fatal(err)
		}
		want, err := json.Marshal(row["expect"])
		if err != nil || string(got) != string(want) {
			t.Fatalf("after %v %v got %s, want %s", row["event"], args, got, want)
		}
	}
	if u.Compactions[[2]string{"child", "t"}] != 1 {
		t.Fatal("wrong compaction identity")
	}
	copy := u.Snapshot(false)
	copy["denial_rules"].([]string)[0] = "changed"
	if u.DenialRules[0] != "guard:read" {
		t.Fatal("leaked mutable denial rules")
	}
}

func TestCodexUsageWindows(t *testing.T) {
	const agent = "item/agentMessage/delta"
	children := map[string]bool{}
	u := NewTurnUsage(nil, func() map[string]bool { return children }, nil, nil, nil, "")
	delta := Message{"itemId": "u", "delta": "x"}
	u.RecordStream(agent, delta)
	u.Update("root", nil)
	u.StartAttempt()
	u.RecordStream("unrelated", delta)
	u.RecordStream(agent, Message{"delta": "x"})
	u.RecordStream(agent, Message{"itemId": "a", "delta": ""})
	if !u.FirstOutput.IsZero() || !u.LastUpdated.IsZero() {
		t.Fatal("spurious output")
	}
	u.RecordStream("item/reasoning/textDelta", delta)
	if u.FirstOutput.IsZero() || !u.FirstMessage.IsZero() {
		t.Fatal("reasoning is not agent output")
	}
	first := u.FirstOutput
	u.RecordStream(agent, delta)
	message := u.FirstMessage
	u.RecordStream(agent, delta)
	if u.FirstOutput != first || message.IsZero() || u.FirstMessage != message {
		t.Fatal("wrong delta order")
	}
	u.Update("root", Message{"total": Message{"outputTokens": 7}})
	u.Update("root", Message{"total": Message{"outputTokens": 3}})
	u.Update("root", Message{"total": Message{"outputTokens": 6}, "last": Message{"outputTokens": 1}})
	children["child"] = true
	u.Update("child", Message{"last": Message{"outputTokens": 4}})
	if u.rootOutput.Int64() != 8 || u.counts[2].Int64() != 12 {
		t.Fatal("child or reset charged to root")
	}

	start := time.Unix(100, 0)
	u.Started = start
	u.Dispatched = start.Add(time.Second)
	u.FirstOutput = u.Dispatched.Add(200 * time.Millisecond)
	u.FirstMessage = start.Add(2 * time.Second)
	u.Finished = start.Add(5 * time.Second)
	tier := "fast"
	u.ResolvedTier = &tier
	got := u.Snapshot(true)
	for k, v := range (Message{"ttft_ms": 200.0, "elapsed_sec": 5.0, "decode_ms": 3000.0, "decode_tok_per_sec": 2.667, "tok_per_sec": 2.4, "resolved_tier": "fast", "effort": nil, "subagent_spawns": 1}) {
		if got[k] != v {
			t.Errorf("%s got %v, want %v", k, got[k], v)
		}
	}
	u.StartAttempt()
	settled := u.Snapshot(true)
	if u.rootOutput.Sign() != 0 || !u.FirstOutput.IsZero() || !u.FirstMessage.IsZero() || settled["output_tokens"] != 12 || !reflect.DeepEqual(settled, u.Snapshot(false)) {
		t.Fatal("attempt did not reset window and preserve totals")
	}
}

func TestUsageBeyondMachineRange(t *testing.T) {
	u := NewTurnUsage(nil, func() map[string]bool { return nil }, nil, nil, nil, "")
	u.Update("u", Message{"total": Message{"inputTokens": 10}})
	u.Update("u", Message{"last": Message{"inputTokens": 9223372036854775807}})
	if v := u.Snapshot(false)["input_tokens"]; v != json.Number("9223372036854775817") {
		t.Fatalf("overflowed total %v", v)
	}
	total := Message{"inputTokens": json.Number("9223372036854775830"), "cachedInputTokens": json.Number("-3")}
	u.Update("u", Message{"total": total})
	u.Update("u", Message{"total": total})
	snapshot := u.Snapshot(false)
	if snapshot["input_tokens"] != json.Number("18446744073709551637") || snapshot["cached_input_tokens"] != 0 {
		t.Fatalf("incorrect large delta %v", snapshot)
	}
	line, err := Encode(snapshot)
	if err != nil {
		t.Fatal(err)
	}
	restored, err := DecodeFrame(line)
	if err != nil || restored["input_tokens"] != snapshot["input_tokens"] {
		t.Fatalf("wire integer changed %v %v", restored, err)
	}
}
