package daemon

import (
	"context"
	"encoding/json"
	"io"
	"net"
	"os"
	"reflect"
	"testing"

	"bbx-go/contracts/primitives/jsonstrict"
)

func exchange(t *testing.T, p *pool, req message, run runHandler) message {
	t.Helper()
	local, peer := net.Pipe()
	defer peer.Close()
	done := make(chan error, 1)
	go func() { done <- p.session(t.Context(), local, run) }()
	sendFrame(t, peer, req)
	data, err := io.ReadAll(peer)
	if err != nil {
		t.Fatal(err)
	}
	if err := <-done; err != nil {
		t.Fatal(err)
	}
	if len(data) == 0 {
		return nil
	}
	got, err := jsonstrict.Decode(data)
	if err != nil {
		t.Fatal(err)
	}
	return got.(message)
}

func TestPoolSession(t *testing.T) {
	raw, err := os.ReadFile("../../../tests/fixtures/poolsession.json")
	if err != nil {
		t.Fatal(err)
	}
	var fixture struct {
		Cases []struct{ Request, Reply message }
	}
	if err := json.Unmarshal(raw, &fixture); err != nil || len(fixture.Cases) == 0 {
		t.Fatal(err)
	}
	p := newPool(t.TempDir(), message{"codex": "demo"})
	p.instance, p.token, p.observerToken = "pool", "request", "observer"
	for _, tc := range fixture.Cases {
		reply := exchange(t, p, tc.Request, nil)
		// The Python fixture used pid=-1 to suppress OS-specific samples.
		if n, ok := reply["app_rss_bytes"].(int); !ok || n <= 0 {
			t.Fatal(reply)
		}
		reply["app_rss_bytes"] = nil
		if _, internal := tc.Reply["pid"]; internal {
			if reply["pid"] != os.Getpid() {
				t.Fatal(reply)
			}
			reply["pid"] = -1
		}
		data, err := json.Marshal(reply)
		if err != nil {
			t.Fatal(err)
		}
		var normalized message
		if err := json.Unmarshal(data, &normalized); err != nil || !reflect.DeepEqual(normalized, tc.Reply) {
			t.Fatal(reply, tc.Reply, err)
		}
	}
}

func TestPoolControlIsolation(t *testing.T) {
	p := newPool(t.TempDir(), message{})
	for _, req := range []message{{}, {"token": "unrelated", "action": "stop"}, {"token": p.observerToken, "action": "stop"}, {"token": p.token, "action": "unknown"}} {
		if got := exchange(t, p, req, nil); got != nil || p.stopping {
			t.Fatal(got)
		}
	}
	req := interruptRequest()
	req["token"], req["allow_unstarted_fence"] = p.token, true
	reply := exchange(t, p, req, nil)
	if reply["confirmed"] != true || reply["unstarted"].(message)["lease_id"] != req["lease_id"] {
		t.Fatal(reply)
	}
	req["action"] = "confirm_stopped"
	if got := exchange(t, p, req, nil); got["confirmed"] != false || got["unstarted"] != nil {
		t.Fatal(got)
	}
	req["action"] = "run"
	got := exchange(t, p, req, func(ctx context.Context, req message, c *turnConnection) error {
		return c.send(ctx, message{"run": req["request_id"]})
	})
	if got["run"] != "r" {
		t.Fatal(got)
	}
	local, peer := net.Pipe()
	peer.Close()
	if err := p.session(t.Context(), local, nil); err == nil {
		t.Fatal("expected EOF")
	}
}
