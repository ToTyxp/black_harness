package daemon

import (
	"encoding/json"
	"os"
	"path/filepath"
	"reflect"
	"testing"
	"time"

	"bbx-go/boxes/codex_runner/protocol"
)

func TestPoolState(t *testing.T) {
	raw, err := os.ReadFile("../../../tests/fixtures/poolstate.json")
	if err != nil {
		t.Fatal(err)
	}
	var fixture struct {
		Cases []struct{ Identity, Turn, Reply message }
	}
	if err = json.Unmarshal(raw, &fixture); err != nil || len(fixture.Cases) == 0 {
		t.Fatal(err)
	}
	p := newPool(t.TempDir(), message{"codex": "test"})
	p.instance = "pool"
	for _, tc := range fixture.Cases {
		item, _, result, err := p.register(tc.Identity, tc.Turn)
		if item != nil || err != nil {
			t.Fatal(item, err)
		}
		frame, err := protocol.ResultFrame(result)
		if err != nil {
			t.Fatal(err)
		}
		encoded, err := json.Marshal(frame)
		if err != nil {
			t.Fatal(err)
		}
		var got message
		if err = json.Unmarshal(encoded, &got); err != nil || !reflect.DeepEqual(got, tc.Reply) {
			t.Fatal(got, tc.Reply, err)
		}
	}
}

type liveSample struct{ *simulated }

func (*liveSample) UsageSnapshot() (time.Time, message) { return time.Now(), message{"tok_per_sec": 2} }

func TestObserverProjection(t *testing.T) {
	id := message{"codex": "/local/bin"}
	p := newPool(t.TempDir(), id)
	id["codex"] = "changed"
	if p.token == p.observerToken || p.identity["codex"] == id["codex"] {
		t.Fatal("unsafe initialization")
	}
	item, key, reply, err := p.register(p.identity, message{"sandbox_policy": message{"cwd": "/r", "turn_tmp": "/tmp/attempt"}})
	if err != nil || reply != nil || item == nil {
		t.Fatal(reply, err)
	}
	p.turns = append(p.turns, &execution{turn: &liveSample{&simulated{boundSample: testBound()}}})
	status := p.status(false)
	if status["codex"] != "/local/bin" || status["pid"] != os.Getpid() || status["pool_instance_id"] != p.instance || len(status["active_sandboxes"].([]message)) != 2 {
		t.Fatal(status)
	}
	p.unregister(item, key, nil)
	public := p.status(true)
	if public["recent_tok_per_sec"] != 2 || public["active_turns"] != 1 {
		t.Fatal(public)
	}
	for _, key := range []string{"codex", "pool_instance_id", "pid", "active_sandboxes", "token"} {
		if _, ok := public[key]; ok {
			t.Errorf("observer received %s", key)
		}
	}
	if _, err = protocol.Encode(public); err != nil {
		t.Fatal(err)
	}
}

func TestRegisterBeforeCallbacks(t *testing.T) {
	p := newPool(t.TempDir(), message{})
	request := message{"lease_id": "l", "generation": 1, "sandbox_policy": message{}}
	for _, bad := range []message{{}, {"lease_id": "l"}, {"lease_id": "l", "generation": 1, "request_id": "r", "budget": message{}}} {
		if _, _, _, err := p.register(p.identity, bad); err == nil {
			t.Fatal("accepted", bad)
		}
	}
	item, key, _, err := p.register(p.identity, request)
	if err != nil || item == nil || item.identity != nil {
		t.Fatal(item, err)
	}
	if _, _, result, _ := p.register(p.identity, request); result["reason"] != "lease_busy" {
		t.Fatal(result)
	}
	p.unregister(item, key, nil)
	request["request_id"], request["budget"] = "r", message{"attempt_id": "a"}
	p.bindings[key] = &stoppedTurn{binding: testBound().binding, request: "r", attempt: "a"}
	if _, _, result, _ := p.register(p.identity, request); result["reason"] != "lease_busy" {
		t.Fatal(result)
	}
	p.bindings[key] = &stoppedTurn{}
	item, key, _, err = p.register(p.identity, request)
	if err != nil || item == nil || *item.identity != testIdentity() {
		t.Fatal(item, err)
	}
	p.bindings[key] = &unstartedTurn{testIdentity(), p.instance}
	result := message{}
	p.unregister(item, key, result)
	if result["stop_unconfirmed"] != true {
		t.Fatal(result)
	}
	delete(p.bindings, key)
	if err := os.WriteFile(filepath.Join(p.config, "turn-stops"), nil, 0600); err != nil {
		t.Fatal(err)
	}
	if _, _, _, err := p.register(p.identity, request); err == nil {
		t.Fatal("accepted inaccessible evidence")
	}
}
