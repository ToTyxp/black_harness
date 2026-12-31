package cli

import (
	"crypto/rand"
	"errors"
	"fmt"
	"maps"
	"os/exec"
	"path/filepath"
	"strings"
	"syscall"
	"time"

	"bbx-go/assembly/container"
	"bbx-go/assembly/egress"
	"bbx-go/contracts/cli/grammar"
	"bbx-go/contracts/cli/receipt"
	"bbx-go/contracts/ports/runner"
	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/primitives/runtimeenv"
	"bbx-go/contracts/primitives/textbudget"
	"bbx-go/vocab"
)

func repoHead(repo, phase string) (string, error) {
	cmd := exec.Command("git", "--no-replace-objects", "-C", repo, "rev-parse", "--verify", "HEAD^{commit}")
	cmd.Env = []string{"GIT_CONFIG_NOSYSTEM=1", "GIT_CONFIG_GLOBAL=/dev/null", "GIT_OPTIONAL_LOCKS=0"}
	data, err := cmd.Output()
	if err != nil {
		detail := err.Error()
		var failure *exec.ExitError
		if errors.As(err, &failure) {
			detail = gitFailureDetail(failure.Stderr, failure.ExitCode())
		}
		return "", cliInputError(phase, "REPO_HEAD_UNAVAILABLE", repo+": "+detail)
	}
	oid, err := vocab.ParseCommitOID(strings.TrimSpace(string(data)), phase)
	return string(oid), err
}

func gitFailureDetail(stderr []byte, status int) string {
	if detail := strings.TrimSpace(string(stderr)); detail != "" {
		return detail
	}
	return fmt.Sprintf("git rev-parse exited with status %d", status)
}

func turnReceipt(turn runner.TurnResult, event, sandbox, head string, drifted bool) map[string]any {
	metrics := make(map[string]any)
	maps.Copy(metrics, turn.Metrics)
	result := map[string]any{
		"ok": turn.OK, "exit_code": turn.ExitCode, "sandbox": sandbox, "repo_head_sha": head,
		"session_id": nil, "reason": turn.Reason, "detail": turn.Detail, "metrics": metrics,
		"preflight_event_id": nil, "out": nil,
	}
	if turn.SessionID != nil {
		result["session_id"] = *turn.SessionID
	}
	if turn.PreflightEventID != nil && *turn.PreflightEventID != "" {
		event = *turn.PreflightEventID
	}
	if event != "" {
		result["preflight_event_id"] = event
	}
	if !turn.OK {
		for _, key := range []string{"partial_output_bytes", "idle_for_sec"} {
			if value, present := metrics[key]; present {
				result[key] = value
			}
		}
	}
	if drifted {
		result["head_drifted"] = true
		result["repo_head_sha"] = nil
	}
	return result
}

func archiveConsult(payload map[string]any, text, subdir string) error {
	payload["raw_text"] = textbudget.ClipUTF8(text, receipt.ConsultInlineTextBytes)
	payload["raw_text_truncated"] = len(text) > receipt.ConsultInlineTextBytes
	ok := payload["ok"].(bool)
	if !ok && text == "" {
		return nil
	}
	dir, err := runtimeenv.ResolveCacheDir(subdir, nil)
	if err != nil {
		return err
	}
	var id [16]byte
	rand.Read(id[:])
	id[6] = (id[6] & 0x0f) | 0x40
	id[8] = (id[8] & 0x3f) | 0x80
	name := fmt.Sprintf("consult_%s_%x.md", time.Now().UTC().Format("20060102"), id)
	if !ok {
		name += ".partial"
	}
	path := filepath.Join(dir, name)
	if err := egress.WriteOutputFile(path, text, "consult"); err != nil {
		return err
	}
	if ok {
		payload["out"] = path
	} else {
		payload["partial_out"] = path
		payload["partial_output_bytes"] = len(text)
	}
	return nil
}

func saveExecOutput(rt *container.RuntimeContainer, out string, payload map[string]any, text string) error {
	ok := payload["ok"].(bool)
	if !ok {
		payload["partial_out"] = nil
	}
	if out == "" || !ok && text == "" {
		return nil
	}
	if err := CheckHostPaths(rt, "exec", map[string]any{"out": out}); err != nil {
		return err
	}
	partial := runtimeenv.ExpandHostPath(out+".partial", nil, "")
	if !ok {
		if err := egress.WriteOutputFile(partial, text, "exec"); err != nil {
			return err
		}
		payload["partial_out"] = partial
		payload["partial_output_bytes"] = len(text)
		return nil
	}
	path := runtimeenv.ExpandHostPath(out, nil, "")
	if err := egress.WriteOutputFile(path, text, "exec"); err != nil {
		return err
	}
	payload["out"] = path
	// Unlink refuses directories, including empty ones.
	if err := syscall.Unlink(partial); err != nil && !errors.Is(err, syscall.ENOENT) {
		return vocab.NewError("exec", "PARTIAL_CLEANUP_FAILED", partial+": "+err.Error())
	}
	return nil
}

func finishTurn(rt *container.RuntimeContainer, args grammar.Namespace, turn runner.TurnResult, started time.Time, sandbox, head string) (map[string]any, int, error) {
	branch := "exec:" + sandbox
	if args.Command == "consult" {
		branch = "consult"
	}
	repo := args.Values["repo"].(string)
	event := container.RecordCodexTurnEvent(rt.Ledger, repo, turn, started, nil, branch)
	var err error
	var failure *vocab.BbxError
	drifted := false
	if sandbox == "readonly" {
		current, err := repoHead(repo, args.Command)
		if err != nil {
			errors.As(err, &failure)
		} else {
			drifted = current != head
		}
	}
	payload := turnReceipt(turn, event, sandbox, head, drifted)
	if failure != nil {
		payload["ok"] = false
		payload["repo_head_sha"] = nil
	}
	text := turn.RawText
	if text == "" {
		text = turn.Summary
	}
	if args.Command == "consult" {
		err = archiveConsult(payload, text, worktree.ConsultArchiveDir)
	} else {
		payload["summary"] = turn.Summary
		payload["raw_text"] = turn.RawText
		out, _ := args.Values["out"].(string)
		err = saveExecOutput(rt, out, payload, text)
	}
	if err != nil {
		var output *vocab.BbxError
		if !errors.As(err, &output) {
			return nil, 1, err
		}
		if failure == nil {
			failure = output
		} else {
			payload["output_error"] = output.Payload()
		}
	}
	if failure != nil {
		// A downstream CLI failure must not deduplicate the successful turn.
		delete(payload, "preflight_event_id")
		payload["ok"] = false
		payload["exit_code"] = failure.ExitCode
		maps.Copy(failure.Details, payload)
		return nil, failure.ExitCode, failure
	}
	if turn.OK {
		return payload, 0, nil
	}
	if turn.ExitCode == 0 {
		return payload, 1, nil
	}
	return payload, turn.ExitCode, nil
}
