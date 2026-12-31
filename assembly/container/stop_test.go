package container_test

import (
	"encoding/json"
	"errors"
	"io"
	"os"
	"reflect"
	"testing"

	"bbx-go/assembly/container"
	"bbx-go/contracts/ports/runner"
	"bbx-go/contracts/primitives/jsonstrict"
)

type stopWire = map[string]any

type stopRecorder struct {
	runner.CodexRunnerPort
	calls    []any
	snapshot runner.PoolLiveSnapshot
	recorded bool
	fail     string
}

func (r *stopRecorder) call(name string, args []any, kwargs stopWire) error {
	r.calls = append(r.calls, []any{name, args, kwargs})
	if name == r.fail {
		return io.ErrUnexpectedEOF
	}
	return nil
}

func (r *stopRecorder) RecordedStop(id runner.AttemptIdentity, pool, thread, turn *string) (runner.StopConfirmation, error) {
	return runner.StopConfirmation{Confirmed: r.recorded, Reason: "recorded"}, r.call("recorded_stop", []any{id.RequestID, id.AttemptID, id.LeaseID, id.Generation, pool, thread, turn}, stopWire{})
}
func (r *stopRecorder) ReadPoolLiveStatus() (runner.PoolLiveSnapshot, error) {
	return r.snapshot, r.call("read_pool_live_status", []any{}, stopWire{})
}
func (r *stopRecorder) InterruptTurn(pool *string, lease string, generation int, thread, turn, request, attempt *string, allow bool) (runner.StopConfirmation, error) {
	args := stopWire{"pool_instance_id": pool, "lease_id": lease, "generation": generation, "request_id": request, "attempt_id": attempt}
	if pool == nil {
		args["allow_unstarted_fence"] = allow
	} else {
		args["turn_id"], args["thread_id"] = turn, thread
	}
	return runner.StopConfirmation{Confirmed: true, Reason: "interrupted"}, r.call("interrupt_turn", []any{}, args)
}
func (r *stopRecorder) FenceOfflineUnstarted(id runner.AttemptIdentity) (runner.StopConfirmation, error) {
	return runner.StopConfirmation{Confirmed: true, Reason: "not_started"}, r.call("fence_offline_unstarted", []any{id}, stopWire{})
}

func liveSnapshot(input stopWire) runner.PoolLiveSnapshot {
	snap := runner.NewPoolLiveSnapshot(input["running"].(bool))
	if value, ok := input["reachable"].(bool); ok {
		snap.Reachable = value
	}
	if pool, ok := input["pool_instance_id"].(string); ok {
		snap.PoolInstanceID = &pool
	}
	if rows, ok := input["live_turns"].([]any); ok {
		for _, item := range rows {
			snap.LiveTurns = append(snap.LiveTurns, item.(stopWire))
		}
	}
	return snap
}

func TestRuntimeStopContract(t *testing.T) {
	raw, err := os.ReadFile("../../tests/fixtures/rtstop.json")
	if err != nil {
		t.Fatal(err)
	}
	obj, err := jsonstrict.Decode(raw)
	if err != nil {
		t.Fatal(err)
	}
	frozen := obj.(stopWire)
	for _, rawCase := range frozen["cases"].([]any) {
		c := rawCase.(stopWire)
		t.Run(c["name"].(string), func(t *testing.T) {
			port := &stopRecorder{calls: []any{}, snapshot: liveSnapshot(c["snapshot"].(stopWire)), recorded: c["recorded"].(bool)}
			rt := container.RuntimeContainer{RuntimeOptions: container.RuntimeOptions{ConfigDir: frozen["config_dir"].(string)}, Runner: port}
			proof, err := rt.ConfirmStopped(c["binding"].(stopWire))
			if err != nil {
				t.Fatal(err)
			}
			data, err := json.Marshal(stopWire{"calls": port.calls, "proof": proof})
			if err != nil {
				t.Fatal(err)
			}
			got, err := jsonstrict.Decode(data)
			if err != nil || !reflect.DeepEqual(got, c["expected"]) {
				t.Fatalf("got %s %v, want %#v", data, err, c["expected"])
			}
		})
	}
}

func TestStopErrors(t *testing.T) {
	rt := container.RuntimeContainer{}
	binding := stopWire{"request_id": "r", "attempt_id": "a", "lease_id": "l", "generation": 1, "runner_authority": runner.RunnerAuthorityFor(t.TempDir())}
	for _, name := range []string{"recorded_stop", "read_pool_live_status", "interrupt_turn", "fence_offline_unstarted"} {
		port := &stopRecorder{fail: name, snapshot: runner.NewPoolLiveSnapshot(false)}
		rt.Runner = port
		if name == "interrupt_turn" {
			binding["pool_instance_id"] = "p"
		} else {
			delete(binding, "pool_instance_id")
		}
		if name == "fence_offline_unstarted" {
			rt.ConfigDir = t.TempDir()
			binding["host_exited"] = true
			binding["runner_authority"] = runner.RunnerAuthorityFor(rt.ConfigDir)
		}
		if _, err := rt.ConfirmStopped(binding); !errors.Is(err, io.ErrUnexpectedEOF) {
			t.Fatalf("%s: lost error %v", name, err)
		}
	}
	binding["pool_instance_id"] = false
	if proof, err := rt.ConfirmStopped(binding); err != nil || proof.Confirmed || proof.Reason != "binding_unknown" {
		t.Fatalf("mistook malformed binding for absence: %v %v", proof, err)
	}
}
