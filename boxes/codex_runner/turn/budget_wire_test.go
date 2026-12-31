package turn

import (
	"context"
	"encoding/json"
	"fmt"
	"slices"
	"strings"
	"testing"
	"time"

	"bbx-go/boxes/codex_runner/protocol"
	"bbx-go/contracts/ports/guard"
	"bbx-go/contracts/ports/runner"
	"bbx-go/vocab"
)

// Frozen from 34b70c13's Turn.run with a fixed thread and turn reply.
// A large ceiling authorizes a start, never a duplicate reservation.
func TestWorkerBudgetWire(t *testing.T) {
	for _, tc := range []struct{ name, limit, detail string }{
		{"one", "1", "Attempt limit reached"},
		{"beyond_int", strings.Repeat("9", vocab.MaxIntegerDigits), "Attempt reservation reused"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			dir := t.TempDir()
			req := runner.NewTurnRequest(t.Context(), dir, dir, "{}")
			req.Role = "worker"
			req.Effort = optional("medium")
			req.SessionID = optional("s")
			b := runner.NewBudgetEnvelope()
			b.AttemptID = "one"
			var err error
			b.MaxAttempts, err = vocab.ParseInteger(tc.limit)
			must(t, err)
			req.Budget = &b
			turn, err := protocol.Request(req)
			must(t, err)
			policy, err := guard.NewTurnSandboxPolicy(guard.TurnSandboxPolicy{
				ProfileName: "worker:p", PolicyID: "w", Role: req.Role, Sandbox: req.Sandbox,
				CWD: dir, Repo: dir, Filesystem: map[string]string{dir: "read"}, GitDirAccess: "none",
			})
			must(t, err)
			turn["sandbox_policy"] = policy.ToDict()
			wire, err := protocol.Encode(turn)
			must(t, err)
			decoded, err := protocol.DecodeFrame(wire)
			must(t, err)
			projected := turn["budget"].(Message)["max_attempts"]
			if tc.name == "one" && projected != 1 || tc.name == "beyond_int" && projected != json.Number(tc.limit) {
				t.Fatalf("incorrect wire type %T", projected)
			}
			a := app()
			var calls []string
			a.call = func(_ context.Context, method string, params Message) (Message, error) {
				calls = append(calls, method)
				switch method {
				case "thread/resume":
					return Message{"thread": Message{"id": "s"}, "cwd": dir, "approvalPolicy": "on-request", "approvalsReviewer": "user",
						"activePermissionProfile": policy.ProfileName, "sandbox": Message{"type": "readOnly", "networkAccess": false}, "model": "fixed"}, nil
				case "turn/start":
					return Message{"turnId": "t"}, a.Dispatch(Message{"method": "turn/completed", "params": Message{
						"threadId": "s", "turnId": "t", "turn": Message{"id": "t", "status": "completed"},
					}})
				default:
					return nil, fmt.Errorf("unexpected RPC %q", method)
				}
			}
			tr, err := New(a, decoded, TurnOptions{ReserveAttempt: func(_ context.Context, previous string) (*string, error) { return &previous, nil }})
			must(t, err)
			ctx, cancel := context.WithTimeout(t.Context(), 3*time.Second)
			defer cancel()
			first := tr.Run(ctx)
			if first["status"] != 0 || !slices.Equal(tr.StartedAttemptIDs(), []string{"one"}) {
				t.Fatalf("first start: %+v", first)
			}
			second := tr.Run(ctx)
			if second["status"] != 64 || second["reason"] != "budget_rejected" || second["detail"] != tc.detail ||
				!slices.Equal(calls, []string{"thread/resume", "turn/start", "thread/resume"}) || !slices.Equal(tr.StartedAttemptIDs(), []string{"one"}) {
				t.Fatalf("reservation replay: %+v, calls=%v", second, calls)
			}
			if got := tr.Budget(); got.MaxAttempts.String() != tc.limit || got.MaxParallel != b.MaxParallel {
				t.Fatal("frozen limits changed")
			}
		})
	}
}
