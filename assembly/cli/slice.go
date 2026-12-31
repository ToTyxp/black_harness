package cli

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"maps"
	"strings"
	"unicode"

	"bbx-go/assembly/container"
	"bbx-go/contracts/cli/grammar"
	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/ports/worktree/snapshot"
	"bbx-go/vocab"
)

func sliceArgumentError(code, message string) error {
	failure := vocab.NewError("cli", code, message)
	failure.ExitCode = 2
	return failure
}

func cliWhitespace(c rune) bool { return unicode.IsSpace(c) || c >= 0x1c && c <= 0x1f }

func decimalRound(s string) bool {
	for _, c := range s {
		if c < '0' || c > '9' {
			return false
		}
	}
	return s != ""
}

// ParseExpectRound counts every supplied digit before removing leading zeros.
// An oversized machine integer is still a valid round expectation.
func ParseExpectRound(raw any) (*json.Number, error) {
	if raw == nil || raw == "" {
		return nil, nil
	}
	text, _ := raw.(string)
	digits := strings.TrimPrefix(strings.TrimFunc(text, cliWhitespace), "r")
	if decimalRound(digits) {
		if len(digits) > vocab.MaxIntegerDigits {
			return nil, sliceArgumentError("INVALID_EXPECT_ROUND", fmt.Sprintf("Exceeds the limit (%d digits) for integer string conversion: value has %d digits; use sys.set_int_max_str_digits() to increase the limit", vocab.MaxIntegerDigits, len(digits)))
		}
		digits = strings.TrimLeft(digits, "0")
		if digits == "" {
			digits = "0"
		}
		n := json.Number(digits)
		return &n, nil
	}
	return nil, sliceArgumentError("INVALID_EXPECT_ROUND", "Invalid --expect-round value: "+vocab.QuoteDiagnostic(text))
}

func statusContract(status map[string]any) (worktree.BranchContract, error) {
	run, _ := status["run"].(map[string]any)
	contract := snapshot.DefaultBranchContract()
	if run["branch_contract"] == nil {
		return contract, errors.New("Missing branch_contract in run status")
	}
	raw, err := json.Marshal(run["branch_contract"])
	if err != nil {
		return contract, err
	}
	decoder := json.NewDecoder(bytes.NewReader(raw))
	decoder.DisallowUnknownFields()
	err = decoder.Decode(&contract)
	return contract, err
}

func recordMatchingPreflight(result map[string]any, ok bool) {
	turn, _ := result["turn"].(map[string]any)
	event, _ := turn["preflight_event_id"].(string)
	workerOK, _ := turn["ok"].(bool)
	if _, exists := result["preflight_event_id"]; event != "" && !exists && ok == workerOK {
		result["preflight_event_id"] = event
	}
}

func sliceReceipt(result map[string]any) (map[string]any, int) {
	payload := map[string]any{"ok": false}
	maps.Copy(payload, result)
	if payload["ok"] == true {
		return payload, 0
	}
	return payload, 1
}

func HandleRun(rt *container.RuntimeContainer, args grammar.Namespace) (map[string]any, int, error) {
	round, err := ParseExpectRound(args.Values["expect_round"])
	if err != nil {
		return nil, 0, err
	}
	requested, err := PositiveLimit(args.Values["max_attempts"], "--max-attempts")
	if err != nil {
		return nil, 0, err
	}
	repo, id := Text(args, "repo"), Text(args, "run_id")
	status, err := rt.OCC.Status(repo, worktree.StatusOptions{RunID: &id})
	if err != nil {
		return nil, 0, err
	}
	contract, err := statusContract(status)
	if err != nil {
		return nil, 0, err
	}
	attempts, err := AttemptLimit(rt, args, contract, requested, worktree.DefaultSliceMaxAttempts)
	if err != nil {
		return nil, 0, err
	}
	result, err := rt.OCC.RunSlice(repo, id, Text(args, "slice_id"), worktree.RunSliceOptions{
		Model: OptionalText(args, "model"), Effort: OptionalText(args, "effort"),
		AutoStage: Flag(args, "auto_stage"), ContinueTurn: Flag(args, "continue_turn"),
		Note: Text(args, "note"), Findings: OptionalText(args, "findings"),
		ExpectRound: round, MaxAttempts: &attempts, FreshSession: Flag(args, "fresh_session"),
		RebaseTarget: Flag(args, "rebase_target"),
	})
	if err != nil {
		return nil, 0, err
	}
	payload, code := sliceReceipt(result)
	container.RecordWorkerAudit(rt.Ledger, repo, payload)
	recordMatchingPreflight(payload, code == 0)
	return payload, code, nil
}

func HandleReverify(rt *container.RuntimeContainer, args grammar.Namespace) (map[string]any, int, error) {
	round, err := ParseExpectRound(args.Values["expect_round"])
	if err != nil {
		return nil, 0, err
	}
	result, err := rt.OCC.ReverifySlice(Text(args, "repo"), Text(args, "run_id"), Text(args, "slice_id"), worktree.ReverifySliceOptions{
		AutoStage: Flag(args, "auto_stage"), ExpectRound: round, Note: Text(args, "note"),
	})
	if err != nil {
		return nil, 0, err
	}
	payload, code := sliceReceipt(result)
	return payload, code, nil
}
