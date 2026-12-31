package protocol

import (
	"bbx-go/contracts/ports/runner"
	"bbx-go/contracts/primitives/jsonstrict"
	"context"
	"encoding/json"
	"math"
	"path/filepath"
	"reflect"
	"testing"
)

func assertJSON(t *testing.T, got, want any) {
	t.Helper()
	a, err := json.Marshal(got)
	if err != nil {
		t.Fatal(err)
	}
	b, err := json.Marshal(want)
	decoded, decodeErr := jsonstrict.Decode(a)
	if err != nil || decodeErr != nil || !reflect.DeepEqual(decoded, want) {
		t.Fatalf("got %s, want %s: %v", a, b, err)
	}
}

func TestCodexCodecContract(t *testing.T) {
	ref, err := jsonstrict.Decode(fixtureData(t, "codexcodec"))
	if err != nil {
		t.Fatal(err)
	}
	fixture := ref.(Message)
	dir := t.TempDir()
	req := runner.NewTurnRequest(context.Background(), dir, dir, "审阅")
	req.Role = "worker"
	model, session := "fixed", "s"
	req.SessionID = &session
	budget := runner.NewBudgetEnvelope()
	budget.FrozenModel = &model
	req.Budget = &budget
	req.OutputSchema = runner.WorkerReceiptSchema()
	request, err := Request(req)
	if err != nil {
		t.Fatal(err)
	}
	if request["cwd"] != dir || request["repo"] != dir || !reflect.DeepEqual(request["output_schema"], req.OutputSchema) {
		t.Fatalf("request identity %v", request)
	}
	delete(request, "cwd")
	delete(request, "repo")
	delete(request, "output_schema")
	assertJSON(t, request, fixture["request"])
	for _, row := range fixture["cases"].([]any) {
		record := row.(Message)
		response := record["response"].(Message)
		before, _ := json.Marshal(response)
		out, err := Result(req, response)
		if err != nil {
			t.Fatal(err)
		}
		assertJSON(t, out, record["expect"])
		if after, _ := json.Marshal(response); string(before) != string(after) {
			t.Fatal("modified input")
		}
	}
}

func TestCodexRequestFailures(t *testing.T) {
	dir := t.TempDir()
	original := runner.NewTurnRequest(context.Background(), dir, dir, "x")
	session, empty, tier := "s", "", " FAST "
	pool, lease := "pool", "lease"
	gen := 1
	for _, change := range []func(*runner.TurnRequest){
		func(r *runner.TurnRequest) { r.Sandbox = "bad" },
		func(r *runner.TurnRequest) { r.SessionID = &empty },
		func(r *runner.TurnRequest) { r.LeaseID = &lease },
		func(r *runner.TurnRequest) { r.Generation = &gen },
		func(r *runner.TurnRequest) { r.ExpectedPoolInstanceID = &pool },
		func(r *runner.TurnRequest) { r.ServiceTier = &empty },
		func(r *runner.TurnRequest) { v := math.NaN(); r.TimeoutSec = &v },
		func(r *runner.TurnRequest) { v := math.Inf(1); r.TimeoutSec = &v },
		func(r *runner.TurnRequest) { r.CWD = filepath.Join(dir, "missing") },
	} {
		bad := original
		change(&bad)
		if _, err := Request(bad); err == nil {
			t.Errorf("accepted %+v", bad)
		}
	}
	req := original
	req.SessionID, req.LeaseID, req.Generation, req.ExpectedPoolInstanceID = &session, &lease, &gen, &pool
	if _, err := Request(req); err == nil {
		t.Error("unbound role accepted")
	}
	req.Role, req.ServiceTier = "worker", &tier
	out, err := Request(req)
	if err != nil || out["service_tier"] != "fast" || out["expected_pool_instance_id"] != pool || out["generation"] != 1 {
		t.Fatalf("continuation %v %v", out, err)
	}
}

func TestCodexResultStatus(t *testing.T) {
	var req runner.TurnRequest
	if _, err := Result(req, Message{"status": false}); err == nil {
		t.Fatal("accepted boolean status")
	}
	for _, tt := range []struct {
		code              int
		retry, stop, want bool
	}{{75, true, false, true}, {124, true, false, true}, {75, false, false, false}, {124, true, true, false}, {0, true, false, false}} {
		out, err := Result(req, Message{"status": tt.code, "stop_unconfirmed": tt.stop, "can_retry_salvage": tt.retry, "started_attempt_ids": []string{"1"}})
		if err != nil || out.CanRetrySalvage != tt.want || out.StartUnknown || len(out.StartedAttemptIDs) != 1 {
			t.Fatalf("retry %+v got %+v %v", tt, out, err)
		}
	}
	req.OutputSchema = Message{"type": "object"}
	out, err := Result(req, Message{"status": 0, "final": `{"summary":"ok","assumptions":[1]}`})
	if err != nil || !out.OK || out.Summary != "ok" || len(out.Assumptions) != 0 {
		t.Fatalf("nonworker schema %+v %v", out, err)
	}
	req.OutputSchema = runner.WorkerReceiptSchema()
	out, err = Result(req, Message{"status": 0, "final": `{"extra":1,"state":"failed","assumptions":[],"edits":[],"reads":[]}`})
	if err != nil || out.Reason != "receipt_invalid" {
		t.Fatalf("replaced field: %+v %v", out, err)
	}
}

func TestWorkerSchemaRoundTrip(t *testing.T) {
	schema := runner.WorkerReceiptSchema()
	encoded, err := json.Marshal(schema)
	if err != nil {
		t.Fatal(err)
	}
	decoded, err := jsonstrict.Decode(encoded)
	if err != nil {
		t.Fatal(err)
	}
	out, err := Result(runner.TurnRequest{OutputSchema: decoded.(Message)}, Message{"status": 0, "final": "{}"})
	if err != nil || out.Reason != "receipt_invalid" {
		t.Fatalf("lost schema enforcement: %+v %v", out, err)
	}
}
