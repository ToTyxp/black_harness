package worktree_occ

import (
	"maps"
	"os"
	"path/filepath"
	"slices"
	"strings"

	"bbx-go/contracts/policies/modelpolicy"
	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/primitives/jsonstrict"
	"bbx-go/vocab"
)

const WorkerHarnessInstructions = `Work only from the frozen JSON context. Follow root AGENTS.md or CLAUDE.md. No tools or shell. Read documents.plan and documents.prior_review as read-only sources and resolve all P0/P1 blocking issues. For plan_role background_only follow branch_goal. Otherwise follow the primary plan or branch_goal. Use intent to narrow the task. Edit only scope.allowed and respect scope.protected at both rename endpoints. Return need_context with reads for more one-based inclusive base lines. Line number prefixes are annotations. Return completed with all edits relative to base_sha, including prior rounds. For rebase_conflicts, return edit operations only for every conflicted path against target. The host keeps clean changes. Use create only for missing paths. Use replace with full new text for existing 0-byte files or whole-file rewrites of small text files. For edit, use either a short unique nonempty old anchor or a 1-based inclusive start_line..end_line range with old=null for large or repetitive blocks. Ranges replace whole base lines. Use new="" to delete them. Keep edits non-overlapping and avoid no-ops. Use null for unused fields. Blocked or failed requires empty edits and reads. Start summary with SCOPE_BLOCKED: if scope prevents a sound fix. The host runs verification.`

func workerIdentity(run, item, attempt map[string]any) jsonstrict.Object {
	return jsonstrict.Object{
		contextField("instance_id", run["instance_id"]),
		contextField("run_id", run["run_id"]),
		contextField("slice_id", item["slice_id"]),
		contextField("round_id", attempt["round_id"]),
		contextField("base_sha", attempt["base_sha"]),
	}
}

func workerPrompt(repo string, state *State, run, item, attempt map[string]any, policy modelpolicy.WorkerContextPolicy) (string, error) {
	spec := roundObject(attempt["spec"])
	fields, err := SpecFields(spec)
	if err != nil {
		return "", err
	}
	if roundText(fields["intent"]) == "" {
		delete(fields, "intent")
	}
	contract := roundObject(run["branch_contract"])
	if strings.TrimSpace(roundText(contract["goal"])) != "" {
		delete(fields, "goal")
		fields["branch_goal"] = contract["goal"]
	}
	if roundText(fields["plan"]) != "" {
		role := "primary"
		if contract["base_ref"] != vocab.MainRef && fields["branch_goal"] != nil {
			role = "background_only"
		}
		fields["plan_role"] = role
	}
	staged := maps.Clone(attempt)
	pins, _ := attempt["dynamic_read_pins"].([]any)
	staged["dynamic_read_pins"] = slices.Clone(pins)
	packed, err := InitialContext(repo, state, run, staged, policy)
	if err != nil {
		return "", err
	}
	if _, conflicted := attempt["rebase_conflicts"]; conflicted {
		delete(fields, "edits")
	}
	// Keep the shared prefix ahead of all run- and slice-specific fields.
	payload := jsonstrict.Object{contextField("instance_id", run["instance_id"]), contextField("base_sha", attempt["base_sha"])}
	for _, key := range []string{"branch_goal", "plan_role"} {
		if value, ok := fields[key]; ok {
			payload = append(payload, contextField(key, value))
		}
	}
	payload = append(payload, contextField("documents", packed["documents"]))
	payload = append(payload, workerIdentity(run, item, attempt)[1:4]...)
	payload = append(payload, contextField("expected_head_sha", attempt["expected_head_sha"]), contextField("spec_version", attempt["spec_version"]))
	for _, key := range worktree.SliceSpecFields() {
		if value, ok := fields[key]; ok {
			payload = append(payload, contextField(key, value))
		}
	}
	payload = append(payload, contextField("findings", roundText(attempt["findings"])), contextField("note", attempt["note"]))
	if goal := roundText(run["goal"]); goal != "" && roundText(spec["plan"]) == "" && roundText(spec["goal"]) == "" && goal != spec["intent"] {
		payload = append(payload, contextField("goal", goal))
	}
	for _, key := range []string{"context", "omitted_non_text", "missing_context_refs"} {
		payload = append(payload, contextField(key, packed[key]))
	}
	if conflicts, ok := attempt["rebase_conflicts"]; ok {
		payload = append(payload, contextField("rebase_conflicts", conflicts))
	}
	prompt, err := EncodeContext(payload, policy.MaxInitialBytes)
	if err != nil {
		return "", err
	}
	attempt["dynamic_read_pins"] = staged["dynamic_read_pins"]
	attempt["missing_context_refs"] = staged["missing_context_refs"]
	return prompt, nil
}

func workerDirectory(state *State) (string, error) {
	cwd, err := Directory(filepath.Join(state.WorkspaceRoot, vocab.WorkerCWDDir), true)
	if err != nil {
		return "", err
	}
	resolved, resolveErr := filepath.EvalSymlinks(cwd)
	info, statErr := os.Stat(cwd)
	files, readErr := os.ReadDir(cwd)
	if resolveErr != nil || statErr != nil || readErr != nil || resolved != cwd || info.Mode().Perm() != 0700 || len(files) > 0 {
		return "", vocab.NewError("worktree", "WORKER_PATH_DENY", cwd)
	}
	return cwd, nil
}
