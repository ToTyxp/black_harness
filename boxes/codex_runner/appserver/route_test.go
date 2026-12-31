package appserver

import (
	"encoding/json"
	"os"
	"slices"
	"testing"

	"bbx-go/boxes/codex_runner/protocol"
)

func TestTurnRouteContract(t *testing.T) {
	data, err := os.ReadFile("../../../tests/fixtures/runnerroute.json")
	if err != nil {
		t.Fatal(err)
	}
	var f struct {
		Cases []struct {
			Name, SID, Parent string
			Params            Message
			Pending           []string
			Active, Done      [][2]string
			Revision          int
		}
	}
	if err := json.Unmarshal(data, &f); err != nil || len(f.Cases) != 4 {
		t.Fatalf("bad routing fixture: %v", err)
	}
	r := NewTurnRoute()
	r.Dispatched("child", "parent", Message{"id": "spawn", "tool": "spawnAgent"})
	r.Finished("child", "old")
	r.Started("child", "running")
	for _, id := range []string{"one", "one", "two"} {
		r.Dispatched("child", "parent", Message{"id": id, "tool": "sendInput"})
	}
	for _, id := range []string{"new", "running", "old", "new"} {
		r.Finished("child", id)
	}
	for _, tc := range f.Cases {
		if tc.Params != nil {
			wire, err := protocol.Encode(Message{"method": "thread/started", "params": tc.Params})
			if err != nil {
				t.Fatal(err)
			}
			msg, err := protocol.DecodeFrame(wire)
			if err != nil {
				t.Fatal(err)
			}
			params := msg["params"].(Message)
			if ThreadID(params) != tc.SID || ParentID(params) != tc.Parent {
				t.Errorf("%s: unexpected route %v", tc.Name, params)
			}
			continue
		}
		if tc.Name == "settled" {
			r.Finished("child", "another")
		}
		s := r.Snapshot()
		if s.Revision != tc.Revision || len(s.Pending) != len(tc.Pending) || len(s.Active) != len(tc.Active) || len(s.Completed) != len(tc.Done) ||
			!s.Spawned["child"] || s.Pending["child"] != slices.Contains(tc.Pending, "child") {
			t.Fatalf("%s: got %+v", tc.Name, s)
		}
		for _, pair := range tc.Done {
			if !s.Completed[TurnKey{pair[0], pair[1]}] {
				t.Fatalf("missing %v", pair)
			}
		}
	}
}

func TestMatchTerminals(t *testing.T) {
	if !coversDispatches([]map[string]bool{{}, {"b": true}}, []string{"a", "b"}) {
		t.Error("must reassign the first dispatch")
	}
	if coversDispatches([]map[string]bool{{"b": true}, {"b": true}}, []string{"a", "b"}) {
		t.Error("terminal was reused")
	}
	r := NewTurnRoute()
	r.Finished("sibling", "one")
	r.Finished("child", "early")
	r.Started("child", "early")
	r.Dispatched("child", "parent", Message{"tool": "spawnAgent"})
	if len(r.Snapshot().Pending) != 0 {
		t.Fatal("early terminal lost")
	}
	r.Dispatched("child", "parent", Message{"tool": "sendInput"})
	s := r.Snapshot()
	delete(s.Pending, "child")
	if !r.Snapshot().Pending["child"] {
		t.Fatal("external map mutation")
	}
	r.Started("child", "next")
	select {
	case <-s.Changed:
	default:
		t.Fatal("new activity did not wake detach")
	}
	r.Started("child", "next")
	if r.Snapshot().Revision != 3 {
		t.Fatal("duplicate start changed revision")
	}
}

func TestThreadSpellings(t *testing.T) {
	if ThreadID(nil) != "" || ThreadID(Message{"threadId": false, "conversationId": "other"}) != "other" || ThreadID(Message{"threadId": []any{1}, "conversationId": "other"}) != "" {
		t.Fatal("thread fallback order")
	}
	keys := protocol.SpawnKeys()
	sub := Message{keys[0]: Message{"parentThreadId": "p"}}
	if ParentID(Message{"thread": Message{"source": Message{"subAgent": sub}}}) != "p" || ParentID(nil) != "" {
		t.Fatal("nested parent spelling")
	}
	if !IsTerminal("turn_aborted") || IsTerminal("inProgress") {
		t.Fatal("status classification")
	}
}
