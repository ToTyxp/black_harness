package daemon

import (
	"context"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"bbx-go/boxes/codex_runner/appserver"
	"bbx-go/boxes/codex_runner/catalog"
	"bbx-go/boxes/codex_runner/protocol"
	"bbx-go/boxes/codex_runner/stops"
	"bbx-go/boxes/codex_runner/transport"
	"bbx-go/boxes/codex_runner/turn"
	"bbx-go/contracts/policies/guardpolicy"
	"bbx-go/contracts/ports/guard"
	"bbx-go/contracts/ports/runner"
)

func testRequest(t *testing.T, leased bool) message {
	t.Helper()
	root := t.TempDir()
	req := runner.NewTurnRequest(t.Context(), root, root, "fixed input")
	policy, err := guard.NewTurnSandboxPolicy(guard.TurnSandboxPolicy{ProfileName: "test", PolicyID: "policy", Role: req.Role, Sandbox: req.Sandbox, CWD: root, Repo: root, Filesystem: map[string]guardpolicy.SandboxAccess{root: "read"}})
	if err != nil {
		t.Fatal(err)
	}
	if leased {
		budget := runner.NewBudgetEnvelope()
		budget.AttemptID = "a"
		lease, gen := "l", 1
		req.Budget, req.LeaseID, req.Generation = &budget, &lease, &gen
	}
	request, err := protocol.Request(req)
	if err != nil {
		t.Fatal(err)
	}
	request["sandbox_policy"] = policy.ToDict()
	if leased {
		request["request_id"] = "r"
	}
	return request
}

func testBroker(t *testing.T) *broker {
	t.Helper()
	b := &broker{pool: newPool(t.TempDir(), message{})}
	b.catalog = catalog.New(nil, nil)
	return b
}

func testTurn(t *testing.T, b *broker, c *turnConnection, request message) *turn.Turn {
	t.Helper()
	tr, err := turn.New(b.child.(*appserver.AppServer), request, b.turnOptions(request, c))
	if err != nil {
		t.Fatal(err)
	}
	return tr
}

func TestPoolAttempt(t *testing.T) {
	raw, err := os.ReadFile("../../../tests/fixtures/poolattempt.json")
	if err != nil {
		t.Fatal(err)
	}
	var fixture struct {
		Cases []struct {
			Base, Expected string
			Count          int
		}
	}
	if err = json.Unmarshal(raw, &fixture); err != nil || len(fixture.Cases) == 0 {
		t.Fatal(err)
	}
	for _, tc := range fixture.Cases {
		got, err := retryID(&runner.BudgetEnvelope{AttemptID: tc.Base}, tc.Count)
		if err != nil || got != tc.Expected {
			t.Fatal(got, err)
		}
	}
	if _, err = retryID(nil, 0); err == nil {
		t.Fatal("missing budget accepted")
	}
	b := testBroker(t)
	c, _ := pipe(t)
	request := testRequest(t, false)
	model := "example"
	b.model = &model
	if opts := b.turnOptions(request, c); opts.ModelKey != model {
		t.Fatal(opts.ModelKey)
	}
	request["model"] = "override"
	if opts := b.turnOptions(request, c); opts.ModelKey != "override" {
		t.Fatal(opts.ModelKey)
	}
	tr := testTurn(t, b, c, request)
	if err = b.persistStart(tr, ""); err != nil || tr.Prepared() != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	if _, err = b.reserve(ctx, c, tr, "old"); err == nil {
		t.Fatal("canceled exchange succeeded")
	}
}

func TestAttemptReceiptOrdering(t *testing.T) {
	b := testBroker(t)
	c, peer := pipe(t)
	tr := testTurn(t, b, c, testRequest(t, true))
	if err := b.persistStart(tr, "actual"); err == nil {
		t.Fatal("promotion without reservation")
	}
	go c.receive()
	granted := make(chan bool, 1)
	go func() {
		value, err := b.reserve(t.Context(), c, tr, "old")
		granted <- err == nil && value != nil && *value == "a"
	}()
	frame := receiveFrame(t, transport.NewLineReader(peer))
	if frame["frame_type"] != "reserve_attempt" || frame["reserve_attempt"] != "old" {
		t.Fatal(frame)
	}
	if found, err := stops.HasRecord(b.config, testIdentity()); err != nil || !found {
		t.Fatal("grant requested before durable start", err)
	}
	sendFrame(t, peer, message{"approval_id": frame["approval_id"], "frame_type": frame["frame_type"], "result": message{"attempt_id": "a"}})
	if !<-granted {
		t.Fatal("callback not granted")
	}
	peer.Close()
	<-c.done
	prepared := tr.Prepared()
	if prepared == nil || !strings.HasPrefix(*prepared.TurnID, "pending-") {
		t.Fatal(prepared)
	}
	if err := b.persistStart(tr, ""); err != nil || *tr.Prepared().TurnID != *prepared.TurnID {
		t.Fatal("duplicate provisional start", err)
	}
	if err := b.persistStart(tr, "actual"); err != nil || *tr.Prepared().TurnID != "actual" {
		t.Fatal("late start lost", err)
	}
	item := &execution{turn: tr, active: &activeTurn{tr, func() {}}}
	b.turns = append(b.turns, item)
	if err := b.finishAttempt(tr); err != nil || tr.Prepared() != nil || b.bindings[leaseKey{"l", 1}] != item.active {
		t.Fatal(err)
	}
	if value, err := b.reserve(t.Context(), c, tr, "a"); err != nil || value != nil {
		t.Fatal("replay", value, err)
	}
}

func TestAttemptFailurePaths(t *testing.T) {
	b := testBroker(t)
	c, peer := pipe(t)
	req := testRequest(t, true)
	tr := testTurn(t, b, c, req)
	peer.Close()
	if id, err := b.reserve(t.Context(), c, tr, "old"); err == nil || id != nil {
		t.Fatal("missing peer granted")
	}
	if err := os.WriteFile(filepath.Join(b.config, "turn-stops"), nil, 0600); err != nil {
		t.Fatal(err)
	}
	if err := b.finishAttempt(tr); err == nil {
		t.Fatal("stop write ignored")
	}
	b = testBroker(t)
	if err := os.Chmod(b.config, 0500); err != nil {
		t.Fatal(err)
	}
	defer os.Chmod(b.config, 0700)
	tr = testTurn(t, b, c, req)
	if _, err := b.reserve(t.Context(), c, tr, "old"); err == nil || b.phase != draining {
		t.Fatal("start failure not fenced", err)
	}
	req["budget"] = nil
	tr = testTurn(t, b, c, req)
	if _, err := b.reserve(t.Context(), c, tr, "old"); err == nil {
		t.Fatal("missing budget accepted")
	}
}
