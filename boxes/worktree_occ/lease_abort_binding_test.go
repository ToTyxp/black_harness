package worktree_occ

import (
	"testing"

	"bbx-go/contracts/ports/runner"
	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/ports/worktree/snapshot"
)

// Frozen against 34b70c13, using the worker callback to place the same binding
// on either side of the stop request. No clocks or pool polling decide order.
func TestOCCAbortBindingOrder(t *testing.T) {
	for _, tc := range []struct {
		timing, state, hostPhase, hostCode string
	}{
		{"before_abort", "ABORTED", "round", "ROUND_CONFLICT"},
		{"during_confirmation", "UNKNOWN", "lease", "LEASE_MISMATCH"},
	} {
		t.Run(tc.timing, func(t *testing.T) {
			repo, git := delegationRepo(t)
			if git("branch", "--show-current") != "main" {
				git("branch", "-m", "main")
			}
			const branch = "feat/cancel"
			runID, sliceID := "cancel", "s1"
			pool, thread, turn := "P", "s1", "t1"
			late := tc.timing == "during_confirmation"
			var engine *WorktreeOccEngine
			var response, stopTicket map[string]any
			var abortErr, bindErr error
			confirmations := 0
			worker := func(req runner.TurnRequest) (runner.TurnResult, error) {
				binding := runner.PoolBinding{
					LeaseID: *req.LeaseID, Generation: *req.Generation,
					PoolInstanceID: pool, ThreadID: &thread, TurnID: &turn,
				}
				if !late {
					bindErr = req.OnPoolBinding(binding)
					if bindErr != nil {
						return runner.TurnResult{}, bindErr
					}
					if err := req.ConfirmStart(req.Budget.AttemptID); err != nil {
						return runner.TurnResult{}, err
					}
				}
				confirm := func(ticket map[string]any) (runner.StopConfirmation, error) {
					confirmations++
					stopTicket = ticket
					if late {
						bindErr = req.OnPoolBinding(binding)
						if bindErr != nil {
							return runner.StopConfirmation{}, bindErr
						}
					}
					return runner.StopConfirmation{Confirmed: true, Reason: "stopped", PoolInstanceID: &pool, ThreadID: &thread, TurnID: &turn}, nil
				}
				response, abortErr = engine.AbortLease(repo, worktree.AbortLeaseOptions{Branch: branch, LeaseID: binding.LeaseID, Reason: "signal-test", ConfirmStopped: confirm})
				return runner.NewTurnResult(runner.TurnResult{ExitCode: 130, Reason: "turn_cancelled", PoolInstanceID: &pool, SessionID: &thread, TurnID: &turn})
			}
			engine = NewWorktreeOccEngine(worker, EngineOptions{ConfigDir: t.TempDir()})
			contract := snapshot.DefaultBranchContract()
			contract.Goal, contract.Gate = "hold", "true"
			_, err := engine.BranchConfigure(repo, branch, contract, worktree.BranchConfigureOptions{})
			leaseOK(t, err)
			result, err := engine.Submit(repo, worktree.SubmitOptions{Branch: branch, RequestID: runID, RunID: &runID, Slices: []map[string]any{
				{"slice_id": sliceID, "intent": "hold", "scope": map[string]any{"allowed": []any{"result"}}, "verify_cmd": "git status --porcelain"},
			}})
			leaseOK(t, err)
			ticket := result.Tickets[0]
			_, hostErr := engine.RunJob(repo, ticket.LeaseID, ticket.Generation)
			leaseOK(t, bindErr)
			if confirmations != 1 || stopTicket["lease_id"] != ticket.LeaseID || stopTicket["generation"] != ticket.Generation || stopTicket["attempt_id"] != ticket.AttemptID {
				t.Fatalf("stop request lost the authorized ticket: count %d, %+v", confirmations, stopTicket)
			}
			if failure := leaseCode(t, hostErr, tc.hostCode); failure.Phase != tc.hostPhase || failure.Message != sliceID {
				t.Fatal(failure)
			}
			if late {
				failure := leaseCode(t, abortErr, "LEASE_MISMATCH")
				if response != nil || failure.Phase != "lease" || failure.Message != sliceID || stopTicket["pool_instance_id"] != nil || stopTicket["thread_id"] != nil || stopTicket["turn_id"] != nil {
					t.Fatalf("changed authorization was accepted: %v, %v, %v", stopTicket, response, failure)
				}
			} else {
				leaseOK(t, abortErr)
				if response["ok"] != true || response["state"] != tc.state || stopTicket["pool_instance_id"] != pool || stopTicket["thread_id"] != thread || stopTicket["turn_id"] != turn {
					t.Fatalf("registered turn was not stopped: %v %v", stopTicket, response)
				}
			}
			view, err := engine.Status(repo, worktree.StatusOptions{RunID: &runID, SliceID: &sliceID})
			leaseOK(t, err)
			item := leaseObject(leaseObject(leaseObject(view["run"])["slices"])[sliceID])
			row := leaseObject(item["lease"])
			if item["host_released"] != true || item["attempts_used"] != 1 || row["lease_id"] != ticket.LeaseID || row["generation"] != ticket.Generation ||
				row["state"] != tc.state || row["detail"] != "signal-test" || row["pool_instance_id"] != pool || row["thread_id"] != thread || row["turn_id"] != turn || row["candidate_oid"] != nil {
				t.Fatalf("unexpected terminal state: %+v", item)
			}
		})
	}
}
