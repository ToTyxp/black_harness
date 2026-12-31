package mcp

import (
	"fmt"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

// Tool and option text is part of the host-visible 16.0 contract.
const (
	verifyDescription = "Runs in a clean temporary checkout with a minimal private .git containing only the candidate commit, " +
		"its trees and blobs. The detached HEAD and index are pinned to the candidate. " +
		"No parent history, host refs, .git/info/exclude or untracked .env files are copied. " +
		"Use focused offline unit tests, contract tests, or syntax checks. " +
		"Changes to tracked files, HEAD or the index fail verification."
	branchDescription  = "Delivery branch name (feat/<slug>)."
	contextDescription = "Repository-relative paths, globs or path:start-end (inclusive, one-based lines in the base tree). " +
		"Never pass host brain/ or absolute paths."
	inheritSession = "Omit by default (inherited from the branch snapshot or inferred from plan)."
	inheritPlan    = "Omit when initialized via bbx_branch (inherited from the branch snapshot)."
	mainRepo       = "Absolute host main repository path."
)

func toolDescriptions() map[string]string {
	return map[string]string{
		"delegate":   "Open, shrink, escalate, take over or abort a single-level deputy delegation.",
		"branch":     "Initialize or update a delivery branch worktree and its deterministic branch contract snapshot (coordinator only).",
		"submit":     "Register an idempotent async slice job (write scope X and optional R-pin read set), launch its detached job host, and immediately return tickets.",
		"wait":       "Wait with bounded timeout for any active lease on a branch, verify candidate and R-pin, run verify_cmd lock-free, and CAS-absorb into child_wt.",
		"abort":      "Explicitly cancel an in-flight lease after pool-side stop confirmation, or verify external binding to release an UNKNOWN sealed lease.",
		"review":     "Run an isolated CoW convergence review on a clean delivery branch using the branch contract snapshot.",
		"exec":       "Run a model turn with a prompt in a read-only or copy-on-write sandbox.",
		"consult":    "Ask a read-only repository question as an unlocked host subagent. The out path holds the full answer.",
		"merge-main": "Merge a verified Plan trunk into main after AGY force_ask or Codex desktop confirmation.",
		"merge-branch": "Merge a verified child branch into the feat/* parent frozen in its snapshot without force_ask. " +
			"The coordinator may merge child branches. A squad lead may merge only ACTIVE delegated " +
			"children directly under their own branch.",
		"status":      "Inspect a repository, run, slice, or worker pool.",
		"run":         "Run or continue a slice.",
		"land-batch":  "Land verified slices on the batch delivery branch.",
		"update-spec": "Apply a patch to a slice specification.",
		"reverify":    "Verify a slice again.",
	}
}

func optionDescriptions() map[string]map[string]string {
	return map[string]map[string]string{
		"status": {
			"branch":  "Filter active branches by delivery branch name. Requires repo and excludes run_id, probe and stats.",
			"history": `Set "history" to true to include run and merge history, earlier slice rounds or extended stats. Defaults to false. Requires repo or stats.`,
		},
		"delegate": {
			"branch":    fmt.Sprintf("Ordinary parent feat/<slug> without %[1]s for open, delegated child feat/<slug>%[1]s<id> for all other actions.", vocab.DelegationBranchSep),
			"deputy_id": "Short deputy slug required for open.",
			"allow":     "Nonempty write scope for open or a strict subset of the current scope for shrink.",
			"read_pins": "Paths to pin at the parent HEAD on open.",
			"protect":   "Additional protected globs unioned with the parent protections on open.",
			"goal":      "Focused child objective required for open.",
			"gate":      "Deterministic child verification command required for open.",
			"draft_sha": "Exact frozen draft SHA required for takeover.",
			"reason":    "Optional explanation for escalation or abort.",
		},
		"branch": {
			"repo":        mainRepo,
			"branch":      "Plan trunk (feat/<plan>) or child branch (feat/<plan>--<sub*>).",
			"coordinator": "Set codex for Codex orchestration. Omit to retain the instance or inherit the parent.",
			"base":        "Use main or a feat/* parent branch. Omit to use main for a new branch or retain the frozen base on update.",
			"plan": "Absolute host file path to the primary-source plan markdown outside worktrees " +
				"(auto-infers agy_session when under ~/.gemini/antigravity/brain/<cid>/).",
			"goal":    "Omit by default when plan is set. Short branch objective and acceptance criteria for unplanned routine tasks.",
			"gate":    "Deterministic branch verification gate command executed inside CoW review sandboxes (e.g. 'make check').",
			"protect": "Protected repository-relative globs locked for the branch lifecycle.",
			"agy_session": "Omit by default when plan points inside ~/.gemini/antigravity/brain/<cid>/ (inferred automatically). " +
				"Pass coordinator AGY conversation ID only when plan is omitted.",
			"frozen_model": "Optional model ceiling frozen for worker execution on this branch.",
			"max_effort":   "Optional worker reasoning effort ceiling frozen for this branch.",
			"max_attempts": "Optional per-slice attempt ceiling frozen for this branch.",
			"max_parallel": "Optional parallel worker slot ceiling frozen for this branch.",
			"deadline_ts":  "Optional Unix epoch deadline timestamp frozen for this branch.",
			"reset":        "Omit by default (false). Set true only to force-rotate a fresh branch instance_id and clear prior review history.",
		},
		"submit": {
			"branch":     branchDescription,
			"request_id": "Unique idempotency key per dispatch request; same-parameter retries return the persisted ticket.",
			"intent": "Omit by default when the branch snapshot already has plan or goal (or on single-slice repairs). " +
				"Pass <=300 chars only to note a multi-wave step boundary, or as the task objective on standalone unplanned calls. " +
				"Never restate plan prose, file lists, or lint rules.",
			"read_pins":    "Optional repository-relative file paths whose Git blob OIDs are verified unchanged before wait absorption.",
			"protect":      "Omit when initialized via bbx_branch (unioned automatically with the locked branch snapshot protect globs).",
			"context_refs": contextDescription,
			"plan":         "Omit when initialized via bbx_branch (inherited automatically from the branch snapshot).",
			"prior_review": "Omit by default (the latest blocking ISSUES_FOUND review report from the branch snapshot is " +
				"attached automatically on repair runs).",
			"agy_session":  inheritSession,
			"max_attempts": "Optional positive integer attempt limit per slice (bounded by branch budget ceiling).",
			"run_id":       "Omit to generate a run ID. Reuse an existing ID with the same slice manifest to retry submission.",
			"verify_cmd":   verifyDescription,
			"slices": "Omit for single-slice runs. Each slice holds an exclusive write lease (X) " +
				"on its path patterns. Parallel slices require disjoint write scopes, including new " +
				"files. For edits to different sections of the same file, use bbx_wait to absorb " +
				"one edit before submitting the next. " +
				"Slices inherit branch snapshot plan/goal, blocking prior_review, protect, and " +
				"top-level verify_cmd.",
		},
		"wait": {
			"branch":      branchDescription,
			"lease_ids":   "Optional subset of lease IDs to wait on; omit to wait on any open lease for the branch.",
			"timeout_sec": fmt.Sprintf("Bounded wait timeout in seconds (default %gs to stay below MCP call timeout).", float64(worktree.DefaultWaitTimeoutSec)),
		},
		"abort": {
			"branch":   branchDescription,
			"lease_id": "Target lease ID to interrupt or unseal after pool-side stop / external binding verification.",
			"reason":   "Concise operator reason recorded in lease audit history.",
		},
		"review": {
			"repo":   mainRepo,
			"branch": branchDescription,
			"focus": "Omit by default. Pass <=300 chars only for handoff thin-wiring notes or unspoken watchpoints " +
				"(required only on standalone calls without a branch snapshot or plan). Never restate plan prose, file lists, or lint rules.",
			"multi_agent":  "Omit for automatic selection by review scope and size. Set true to enable or false to disable.",
			"gate":         "Omit when initialized via bbx_branch (inherited from the branch snapshot). Deterministic branch verification gate command.",
			"plan":         inheritPlan,
			"prior_review": "Omit by default (latest review report from the branch snapshot is attached automatically on re-review).",
			"protect":      inheritPlan,
			"out": "Omit by default (runtime writes an immutable archive report in scratch/ or temp outside worktrees and records " +
				"it in the branch snapshot; pass an explicit path outside child_wt only to export an extra copy).",
			"agy_session": inheritSession,
		},
		"consult": {
			"repo":        "Absolute host repository path. Omit or pass '.' to use the host workspace.",
			"prompt":      "Absolute host path to the question file. Supply this or prompt_text.",
			"prompt_text": "Inline question to investigate in the repository. Supply this or prompt.",
			"effort":      "Reasoning effort for the read-only investigation.",
			"multi_agent": "Enable parallel exploration for broad questions. Defaults to false.",
		},
		"exec": {
			"repo":         "Absolute host repository or registered child worktree path.",
			"prompt":       "Absolute host file path outside branch and slice worktrees.",
			"prompt_text":  "Exploration question or ad-hoc CoW diagnostic prompt. Use bbx_review for branch convergence reviews.",
			"instructions": "Trusted absolute host file path outside branch and slice worktrees.",
			"schema":       "Trusted absolute host JSON Schema path outside branch and slice worktrees.",
			"out":          "Absolute host output path; parent directories are created automatically.",
			"agy_session":  "Coordinator AGY conversation ID granting zero-copy read-only access to ~/.gemini/antigravity/brain/<cid>/.",
			"multi_agent":  "Omit by default (false). Set true only for broad multi-module exploration.",
		},
	}
}
