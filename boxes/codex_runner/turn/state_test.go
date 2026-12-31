package turn

import (
	"encoding/json"
	"os"
	"reflect"
	"slices"
	"testing"

	"bbx-go/boxes/codex_runner/appserver"
	"bbx-go/boxes/codex_runner/modeltiers"
	"bbx-go/contracts/policies/modelpolicy"
	"bbx-go/contracts/primitives/jsonstrict"
)

func must(t *testing.T, err error) {
	t.Helper()
	if err != nil {
		t.Fatal(err)
	}
}
func frozen(t *testing.T, name string) Message {
	t.Helper()
	raw, err := os.ReadFile("../../../tests/fixtures/" + name + ".json")
	must(t, err)
	f, err := jsonstrict.Decode(raw)
	must(t, err)
	return f.(Message)["cases"].([]any)[0].(Message)
}
func request(t *testing.T) Message { return frozen(t, "runnerturnstate")["request"].(Message) }

func TestTurnTierPreference(t *testing.T) {
	policy, err := modelpolicy.GetRolePolicy("worker")
	must(t, err)
	direct, err := New(nil, request(t), TurnOptions{})
	must(t, err)
	if !slices.Equal(direct.options.TierCandidates, policy.ServiceTierPreference) ||
		direct.usage.RequestedTier == nil || *direct.usage.RequestedTier != modeltiers.PreferredTier() {
		t.Fatalf("missing worker preference: %v", direct.options.TierCandidates)
	}
	model := "fixed"
	filtered := modeltiers.ResolveServiceTierCandidates(nil, &model, map[string]modeltiers.Set{model: {}}, nil, nil)
	empty, err := New(nil, request(t), TurnOptions{TierCandidates: filtered})
	must(t, err)
	if empty.options.TierCandidates == nil || len(empty.options.TierCandidates) != 0 || empty.usage.RequestedTier != nil {
		t.Fatalf("repopulated an empty catalog result: %v", empty.options.TierCandidates)
	}
	explicit := []string{"fixture-tier"}
	pinned, err := New(nil, request(t), TurnOptions{TierCandidates: explicit})
	must(t, err)
	if !slices.Equal(pinned.options.TierCandidates, explicit) || pinned.usage.RequestedTier == nil || *pinned.usage.RequestedTier != explicit[0] {
		t.Fatalf("changed explicit candidate: %v", pinned.options.TierCandidates)
	}
}

func TestTurnState(t *testing.T) {
	f := frozen(t, "runnerturnstate")
	app := appserver.NewAppServer("", "pool")
	tr, err := New(app, f["request"].(Message), TurnOptions{PoolInstanceID: "pool"})
	must(t, err)
	b := tr.Binding()
	data, err := json.Marshal(b)
	must(t, err)
	actual, err := jsonstrict.Decode(data)
	must(t, err)
	if !reflect.DeepEqual(actual, f["binding"]) {
		t.Fatalf("binding %+v", actual)
	}
	public := tr.Snapshot(true)
	delete(public, "elapsed_sec")
	if !reflect.DeepEqual(public, f["public"]) {
		t.Fatalf("public %+v vs %+v", public, f["public"])
	}
	private := tr.Snapshot(false)
	if private["pool_instance_id"] != "pool" || private["policy_id"] != "id" {
		t.Fatalf("private %+v", private)
	}
	tr.SetPrepared(&b)
	tr.SetPoolExited(true)
	tr.SetStartUnknown(true)
	if tr.SessionID() != "s" || tr.TurnID() != "" || tr.Prepared().LeaseID != "lease" || !tr.PoolExited() || !tr.StartUnknown() {
		t.Fatal("state not published")
	}
	tr.QueueWait(45)
	updated, usage := tr.UsageSnapshot()
	if !updated.IsZero() || usage["queue_wait_ms"] != float64(45) {
		t.Fatalf("unmeasured usage %v %v", updated, usage)
	}
	tr.usage.LastUpdated = tr.usage.Started.Add(1)
	if updated, _ := tr.UsageSnapshot(); updated != tr.usage.LastUpdated {
		t.Fatal("not reporting last measured usage")
	}
	tr.MarkSettled()
	tr.MarkSettled()
	select {
	case <-tr.FinalSettled():
	default:
		t.Fatal("not settled")
	}
}

func TestFrozenPolicyAndBudget(t *testing.T) {
	for _, v := range []any{make(chan int), Message{"bad": 1}} {
		req := request(t)
		req["budget"] = v
		if _, err := New(nil, req, TurnOptions{}); err == nil {
			t.Errorf("invalid budget %v", v)
		}
	}
	for _, key := range []string{"sandbox_policy", "role", "sandbox", "repo", "cwd"} {
		req := request(t)
		req[key] = "wrong"
		if _, err := New(nil, req, TurnOptions{}); err == nil {
			t.Errorf("mismatch %s", key)
		}
	}
	req := request(t)
	req["budget"] = Message{"attempt_id": "a"}
	req["effort"] = "medium"
	tr, err := New(nil, req, TurnOptions{TierCandidates: []string{}, ModelKey: "m"})
	must(t, err)
	delete(tr.Request(), "prompt")
	if tr.AttemptID() != "a" || !slices.Equal(tr.StartedAttemptIDs(), []string{}) || tr.Request()["prompt"] != "task" {
		t.Fatal("lost budget state")
	}
}

func TestEnvelopeIDs(t *testing.T) {
	for _, c := range []struct {
		role, prompt string
		want         Message
	}{
		{"exec", `{"slice_id":"s"}`, Message{}}, {"review", "invalid", Message{}},
		{"review", `{"branch":"refs/heads/task"}`, Message{"branch": "task"}},
		{"worker", `{"slice_id":"s","run_id":"r","instance_id":"invalid/"}`, Message{"slice_id": "s", "run_id": "r"}},
		{"worker", `{"slice_id":null,"run_id":"r"}`, Message{}},
	} {
		if got := envelopeIDs(c.role, c.prompt); !reflect.DeepEqual(got, c.want) {
			t.Errorf("%s %q: %+v", c.role, c.prompt, got)
		}
	}
}

func TestBudgetSnapshot(t *testing.T) {
	if trial(t).Budget() != nil {
		t.Fatal("invented reservation")
	}
	tr := withBudget(t)
	deadline := 123.0
	tr.budget.DeadlineTS = &deadline
	copy := tr.Budget()
	*copy.DeadlineTS = 0
	*copy.FrozenModel = "changed"
	copy.AttemptID = "changed"
	if got := tr.Budget(); *got.DeadlineTS != 123 || *got.FrozenModel != "fixed" || got.AttemptID != "one" {
		t.Fatal("budget mutation crossed handoff")
	}
}
