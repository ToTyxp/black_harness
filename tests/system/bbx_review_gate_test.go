package system_test

import (
	"bytes"
	"encoding/json"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
)

// Frozen at 34b70c13aa33e8052f001f2d97695b91aea87f88.
// tests/assembly/test_assembly_branch_review.py::test_gate_failure_leaves_review_unrecorded.
// The CLI must retain both the verifier's exit code and the distinct review
// exit code when a successful process executed no tests.
func TestBBXReviewGateFailure(t *testing.T) {
	var fixture workflowFixture
	readBaseline(t, "workflow", &fixture)
	if fixture.Baseline != originalBBX {
		t.Fatal("unexpected workflow baseline", fixture.Baseline)
	}
	bin := workflowCommands(t)
	// The only client executable in scope is a local Go sentinel. Even a
	// launch that dies before writing a ledger event leaves evidence.
	client := filepath.Join(filepath.Dir(bin), "sentinel")
	source := client + ".go"
	workflowOK(t, os.WriteFile(source, []byte(`package main
import "os"
func main() {
	if err := os.WriteFile(os.Args[0]+".called", []byte("unexpected client invocation"), 0600); err != nil {
		panic(err)
	}
	os.Exit(97)
}
`), 0600))
	compileBBX(t, client, source)
	for _, tc := range []struct {
		name, gate, reason   string
		gateExit, reviewExit int
	}{
		{"nonzero", "exit 7", "VERIFY_NONZERO_EXIT", 7, 7},
		{"vacuous", "printf 'Ran 0 tests\\n'", "VERIFY_VACUOUS", 0, 1},
	} {
		t.Run(tc.name, func(t *testing.T) {
			w := newWorkflow(t, bin, fixture)
			home := filepath.Join(w.root, "home")
			clientPath := filepath.Join(home, "review-client-sentinel")
			workflowOK(t, os.Link(client, clientPath))
			w.env = append(w.env, "CODEX_BIN="+clientPath)
			const branch = "feat/red-gate"
			row := w.cli(0, "branch", "--branch", branch, "--goal", "Deliver", "--gate", tc.gate)
			id, _ := row["instance_id"].(string)
			if id == "" || row["contract"].(object)["gate"] != tc.gate {
				t.Fatal("gate not frozen", row)
			}
			child := row["child_wt"].(string)
			status := func() object {
				t.Helper()
				branches := w.cli(0, "status")["branches"].([]any)
				if len(branches) != 1 {
					t.Fatal(branches)
				}
				state := branches[0].(object)
				latest, ok := state["latest_review"]
				if state["branch"] != branch || state["review_status"] != "UNREVIEWED" || !ok || latest != nil {
					t.Fatalf("unexpected review state %+v", state)
				}
				return state
			}
			before := status()
			events := reviewGateEvents(t, home)
			export := filepath.Join(w.root, "review.json")
			receipt := w.cli(tc.reviewExit, "review", "--branch", branch, "--out", export)
			if receipt["reason"] != "REVIEW_GATE_FAILED" || receipt["exit_code"] != float64(tc.reviewExit) || receipt["repo_head_sha"] != w.base || receipt["main_base_sha"] != w.base || receipt["instance_id"] != id {
				t.Fatalf("incorrect failure receipt %+v", receipt)
			}
			gate, ok := receipt["gate_result"].(object)
			if !ok || gate["ok"] != false || gate["command"] != tc.gate || gate["exit_code"] != float64(tc.gateExit) || gate["reason"] != tc.reason {
				t.Fatalf("lost verifier result %+v", receipt)
			}
			for _, key := range []string{"round", "out_path", "reviewed_sha", "review_llm_ms"} {
				if _, ok := receipt[key]; ok {
					t.Fatalf("failure recorded %s: %v", key, receipt)
				}
			}
			after := reviewGateEvents(t, home)
			eventID, _ := receipt["preflight_event_id"].(string)
			event, found := after[eventID]
			if eventID == "" || !found || events[eventID] != nil || len(after) != len(events)+1 || event["action"] != "verify_failed" || event["anomaly_type"] != "VERIFY_CMD_FAILED" || event["exit_code"] != float64(tc.reviewExit) {
				t.Fatalf("missing or unrelated review failure event %q: %+v", eventID, after)
			}
			local, metrics := event["local_only"].(object), event["metrics"].(object)
			if local["repo"] != w.repo || local["raw_diag"] != "REVIEW_GATE_FAILED" || metrics["instance_id"] != id || metrics["gate_reason"] != tc.reason {
				t.Fatal("failure event lost branch or gate evidence", event)
			}
			for _, path := range []string{clientPath + ".called", export, filepath.Join(home, "cache", "bbx-reviews")} {
				if _, err := os.Lstat(path); !os.IsNotExist(err) {
					t.Fatalf("unexpected client invocation, export or archive at %s: %v", path, err)
				}
			}
			if current := status(); !reflect.DeepEqual(before, current) {
				t.Fatalf("failed gate changed the branch or review budget: before=%v after=%v", before, current)
			}
			if w.git(child, "rev-parse", "HEAD") != w.base || w.git(child, "status", "--porcelain") != "" {
				t.Fatal("review changed the branch checkout")
			}
			w.assertPrimaryUnchanged()
			t.Logf("gate=%q verifier_exit=%v review_exit=%v reason=%s action=%s event=%s status=%s client_calls=0 archived=false", tc.gate, gate["exit_code"], receipt["exit_code"], tc.reason, event["action"], eventID, before["review_status"])
		})
	}
}

func reviewGateEvents(t *testing.T, home string) map[string]object {
	t.Helper()
	dir := filepath.Join(home, "logs", "events")
	events := map[string]object{}
	entries, err := os.ReadDir(dir)
	if os.IsNotExist(err) {
		return events
	}
	workflowOK(t, err)
	for _, entry := range entries {
		if !entry.Type().IsRegular() || !strings.HasSuffix(entry.Name(), ".jsonl") {
			continue
		}
		data, err := os.ReadFile(filepath.Join(dir, entry.Name()))
		workflowOK(t, err)
		for _, line := range bytes.Split(bytes.TrimSpace(data), []byte("\n")) {
			var row object
			workflowOK(t, json.Unmarshal(line, &row))
			id, _ := row["event_id"].(string)
			if id == "" || events[id] != nil {
				t.Fatal("missing or repeated event ID", row)
			}
			events[id] = row
		}
	}
	return events
}
