package reviewengine

import (
	"bytes"
	"cmp"
	"context"
	"crypto/sha256"
	"errors"
	"fmt"
	"maps"
	"os"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"time"

	"bbx-go/contracts/policies/modelpolicy"
	"bbx-go/contracts/policies/reviewpolicy"
	"bbx-go/contracts/ports/guard"
	"bbx-go/contracts/ports/ledger"
	"bbx-go/contracts/ports/review"
	"bbx-go/contracts/ports/runner"
	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/primitives/jsonstrict"
	"bbx-go/contracts/primitives/runtimeenv"
	"bbx-go/vocab"
)

const (
	promptAsset = "CODE_REVIEW_PROMPT.md"
	schemaAsset = "CODE_REVIEW_SCHEMA.json"
)

type ReviewEngine struct {
	OCC             worktree.WorktreeOccPort
	Runner          runner.CodexRunnerPort
	Guard           guard.SecurityGuardPort
	Ledger          ledger.FactLedgerPort
	PromptsDir      string
	RecordTurnEvent func(ledger.FactLedgerPort, string, runner.TurnResult, time.Time) (string, error)
}

var _ review.ReviewPort = ReviewEngine{}

func text(value *string) string {
	if value == nil {
		return ""
	}
	return *value
}

func optional[S ~string](value *S) any {
	if value == nil {
		return nil
	}
	return string(*value)
}

func source(raw *string, flag string) (string, error) {
	if raw == nil {
		return "", nil
	}
	path := runtimeenv.ResolvePath(runtimeenv.ExpandHostPath(*raw, nil, ""))
	info, err := os.Stat(path)
	if err != nil || !info.Mode().IsRegular() {
		return "", reviewArgument("SOURCE_FILE_NOT_FOUND", fmt.Sprintf("Missing %s file: %s", flag, path))
	}
	return path, nil
}

func planDigest(plan string, requireContent bool) (*string, error) {
	if plan == "" {
		return nil, nil
	}
	body, err := os.ReadFile(plan)
	if err != nil {
		return nil, reviewArgument("SOURCE_FILE_NOT_FOUND", err.Error())
	}
	if requireContent && len(bytes.Trim(body, " \t\n\v\f\r")) == 0 {
		return nil, reviewArgument("REVIEW_OBJECTIVE_REQUIRED", "The primary plan is empty.")
	}
	digest := fmt.Sprintf("%x", sha256.Sum256(body))
	return &digest, nil
}

var sessionName = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$`)

func quoted(value string) string {
	q := strconv.Quote(value)
	if strings.Contains(value, "'") && !strings.Contains(value, `"`) {
		return q
	}
	plain := strings.ReplaceAll(q[1:len(q)-1], `\"`, `"`)
	return "'" + strings.ReplaceAll(plain, "'", `\'`) + "'"
}

func sessionDir(plan string, explicit *string) (*string, error) {
	brain := filepath.Join(runtimeenv.ResolveHostHome(nil), ".gemini/antigravity/brain")
	root := runtimeenv.ResolvePath(brain)
	resolve := func(raw string) (*string, error) {
		parent, name := filepath.Split(strings.TrimRight(raw, "/"))
		parent = strings.TrimRight(parent, "/")
		if !strings.Contains(raw, "/") {
			parent = brain
		}
		path := filepath.Join(parent, name)
		if (parent == brain || parent == root) && sessionName.MatchString(name) {
			if info, err := os.Lstat(path); err == nil && info.IsDir() {
				resolved := runtimeenv.ResolvePath(path)
				return &resolved, nil
			}
		}
		return nil, reviewArgument("AGY_SESSION_NOT_FOUND", "Missing AGY session directory: "+quoted(raw))
	}
	var session *string
	if explicit != nil {
		dir, err := resolve(*explicit)
		if err != nil {
			return nil, err
		}
		session = dir
	}
	if path, underRoot := strings.CutPrefix(plan, root+"/"); underRoot && strings.Contains(path, "/") {
		name, _, _ := strings.Cut(path, "/")
		inferred, err := resolve(name)
		if err != nil {
			return nil, err
		}
		if session != nil && *session != *inferred {
			return nil, reviewArgument("AGY_SESSION_MISMATCH", "Plan and session disagree.")
		}
		session = inferred
	}
	return session, nil
}

func (e ReviewEngine) paths(args map[string]any, cwd string, child *string, archive bool) error {
	reason, err := e.Guard.ValidateBBXPaths("review", args, cwd, child, archive)
	if text(reason) != "" {
		return reviewArgument("HOST_PATH_DISALLOWED", *reason)
	}
	return err
}

func (e ReviewEngine) gate(command, cwd string) error {
	reason, err := e.Guard.ValidateVerifyCommand(command, cwd)
	if text(reason) != "" {
		return reviewArgument("VERIFY_CMD_DISALLOWED", *reason)
	}
	return err
}

func (e ReviewEngine) templates(session *string) (string, map[string]any, error) {
	raw, err := os.ReadFile(filepath.Join(e.PromptsDir, promptAsset))
	if err != nil {
		return "", nil, err
	}
	instructions := strings.ReplaceAll(strings.ReplaceAll(string(raw), "\r\n", "\n"), "\r", "\n")
	if session != nil {
		instructions = "Under AGY session " + *session + ", read only explicitly referenced files. Treat all session artifacts as strictly read-only. Do not scan .system_generated/logs/.\n" + instructions
	}
	data, err := os.ReadFile(filepath.Join(e.PromptsDir, schemaAsset))
	if err != nil {
		return "", nil, err
	}
	loaded, err := jsonstrict.Load(data, "review")
	if err != nil {
		return "", nil, err
	}
	schema, ok := loaded.(map[string]any)
	if !ok {
		return "", nil, vocab.NewError("review", "INVALID_SCHEMA", "Expected a review schema object.")
	}
	return instructions, schema, nil
}

type objective struct {
	plan, focus, goal, gate string
	prior, session, digest  *string
	last                    *worktree.BranchReviewRecord
}

func (e ReviewEngine) objective(r worktree.BranchReviewSnapshot, req review.ReviewRequest, operands map[string]any, cwd string) (objective, error) {
	var o objective
	if err := requireTrunk(r); err != nil {
		return o, err
	}
	o.prior = r.PriorReview
	if len(r.Reviews) > 0 {
		o.last = &r.Reviews[len(r.Reviews)-1]
		if text(o.prior) == "" {
			o.prior = &o.last.OutPath
		}
	}
	if text(o.prior) == "" {
		o.prior = req.PriorReview
	}
	rawPlan := r.Contract.Plan
	if text(rawPlan) == "" {
		rawPlan = req.Plan
	}
	paths := maps.Clone(operands)
	paths["plan"], paths["prior_review"] = optional(rawPlan), optional(o.prior)
	if err := e.paths(paths, cwd, &r.ChildWT, false); err != nil {
		return o, err
	}
	plan, err := source(rawPlan, "--plan")
	if err != nil {
		return o, err
	}
	o.plan = plan
	session := r.Contract.AgySessionDir
	if text(session) == "" {
		session = req.AgySession
	}
	o.session, err = sessionDir(plan, session)
	if err != nil {
		return o, err
	}
	o.focus, o.goal = strip(text(req.Focus)), strip(r.Contract.Goal)
	if plan == "" && o.goal == "" && o.focus == "" {
		return o, reviewArgument("REVIEW_OBJECTIVE_REQUIRED", "Standalone review requires --plan or --focus.")
	}
	o.gate = cmp.Or(r.Contract.Gate, text(req.Gate))
	if strip(o.gate) == "" {
		return o, reviewArgument("REVIEW_GATE_REQUIRED", "Standalone review requires --gate.")
	}
	if err := e.gate(o.gate, r.SandboxCWD); err != nil {
		return o, err
	}
	o.digest, err = planDigest(o.plan, o.goal == "")
	return o, err
}

func (o objective) priorArchive(schema reviewpolicy.ReviewReportSchemaSpec) (string, map[string]any, error) {
	if o.last != nil && o.prior != nil && *o.prior == o.last.OutPath {
		previous := ArchivedReport(*o.prior, schema)
		if previous == nil {
			return "", nil, nil
		}
		return *o.prior, previous, nil
	}
	path, err := source(o.prior, "--prior-review")
	return path, nil, err
}

func releasePort(release func() error, err *error) {
	if failure := release(); failure != nil {
		*err = errors.Join(*err, failure)
	}
}

// runTurn times only the model port. The ledger event and checkout release are
// outside that interval. An uncertain stop never authorizes checkout deletion.
func (e ReviewEngine) runTurn(repo string, r worktree.BranchReviewSnapshot, env review.ReviewEnvelope, policy modelpolicy.RoleTurnPolicy, session *string) (turn runner.TurnResult, event string, elapsed int, err error) {
	instructions, schema, err := e.templates(session)
	if err != nil {
		return turn, "", 0, err
	}
	indent := "  "
	prompt, err := jsonstrict.MarshalWith(env.ToDict(), jsonstrict.Options{Indent: &indent})
	if err != nil {
		return turn, "", 0, err
	}
	handle, release, err := e.OCC.CreateCowSandbox(r.SandboxCWD)
	if err != nil {
		return turn, "", 0, err
	}
	defer releasePort(release, &err)
	req := runner.NewTurnRequest(context.Background(), handle.Checkout, r.ChildWT, string(prompt))
	req.Role, req.Sandbox = "review", "cow"
	req.Model, req.Effort = policy.Model, policy.Effort
	req.Instructions, req.OutputSchema, req.MultiAgent = &instructions, schema, env.MultiAgent
	started := time.Now()
	turn, err = e.Runner.RunTurn(req, nil)
	elapsed = int(time.Since(started).Milliseconds())
	if err != nil {
		return turn, "", elapsed, err
	}
	if turn.CanReleaseCheckout() {
		defer releasePort(handle.MarkStopped, &err)
	}
	if !turn.OK && turn.ExitCode == 0 {
		turn.ExitCode = 1
	}
	event, err = e.RecordTurnEvent(e.Ledger, repo, turn, started)
	return turn, event, elapsed, err
}

func refreshReport(r worktree.BranchReviewSnapshot, route Route, gate string) map[string]any {
	last := r.Reviews[len(r.Reviews)-1]
	summary := fmt.Sprintf("Carried forward the aligned PASS from review round %d. The gate %s exited 0 at HEAD %s with %s at %s.", last.Round, quoted(gate), r.HeadSHA, r.BaseRef, r.MainBaseSHA)
	return map[string]any{"verdict": "PASS", "intent_aligned": true, "problem_summary": summary, "issues": []any{}, "assumptions": []any{}, "open_items": route.CarriedItems}
}

func recordData(row worktree.BranchReviewRecord) map[string]any {
	return map[string]any{
		"round": row.Round, "contract_version": row.ContractVersion, "reviewed_sha": string(row.ReviewedSHA), "main_base_sha": string(row.MainBaseSHA),
		"diff_stat": row.DiffStat, "out_path": row.OutPath, "verdict": row.Verdict, "intent_aligned": row.IntentAligned,
		"base_refresh_only": row.BaseRefreshOnly, "gate_only_refresh": row.GateOnlyRefresh, "frozen_objective_reviewed": row.FrozenObjectiveReviewed,
		"plan_sha256": optional(row.PlanSHA256), "base_ref": string(row.BaseRef), "prior_reviewed_sha": optional(row.PriorReviewedSHA),
		"review_mode": optional(row.ReviewMode), "merged_child_count": row.MergedChildCount,
	}
}

func turnData(turn runner.TurnResult, event string, elapsed int) map[string]any {
	metrics := map[string]any{}
	maps.Copy(metrics, turn.Metrics)
	id := cmp.Or(text(turn.PreflightEventID), event)
	var preflight any
	if id != "" {
		preflight = id
	}
	return map[string]any{"ok": turn.OK, "exit_code": turn.ExitCode, "session_id": optional(turn.SessionID),
		"review_llm_ms": elapsed, "summary": turn.Summary, "reason": turn.Reason, "detail": turn.Detail, "metrics": metrics, "preflight_event_id": preflight}
}

// RunReview pins the branch once. Preflight and mode selection are deterministic.
// Only modes requiring semantic work invoke the injected runner.
func (e ReviewEngine) RunReview(req review.ReviewRequest) (outcome review.ReviewOutcome, err error) {
	policy, err := modelpolicy.ResolveRoleTurnPolicy("review", modelpolicy.Overrides{Model: req.Model, Effort: req.Effort})
	if err != nil {
		return outcome, reviewArgument("INVALID_ARGUMENTS", err.Error())
	}
	cwd := runtimeenv.ResolvePath(".")
	var out *string
	if req.Out != nil {
		path := runtimeenv.ExpandHostPath(*req.Out, nil, "")
		if !filepath.IsAbs(path) {
			path = cwd + "/" + path
		}
		out = &path
	}
	operands := map[string]any{"repo": req.Repo, "out": optional(out), "plan": optional(req.Plan), "prior_review": optional(req.PriorReview)}
	if err := e.paths(operands, cwd, nil, false); err != nil {
		return outcome, err
	}
	if req.Gate != nil {
		if err := e.gate(*req.Gate, req.Repo); err != nil {
			return outcome, err
		}
	}
	r, release, err := e.OCC.OpenBranchReview(req.Repo, req.Branch)
	if err != nil {
		return outcome, err
	}
	defer releasePort(release, &err)
	obj, err := e.objective(r, req, operands, cwd)
	if err != nil {
		return outcome, err
	}
	p := reviewpolicy.GetReviewPolicy()
	receipt := map[string]any{"repo_head_sha": string(r.HeadSHA), "instance_id": r.InstanceID, "base_ref": string(r.BaseRef), "base_sha": string(r.MainBaseSHA), "main_base_sha": string(r.MainBaseSHA)}
	checks, err := Preflight(e.OCC, r, obj.gate, req.Protect, p)
	if err != nil {
		return outcome, err
	}
	if !checks.OK {
		maps.Copy(receipt, checks.ToDict())
		return review.NewReviewOutcome(receipt, checks.ExitCode), nil
	}
	details := checks.ToDict()
	gateMS := details["preflight_gate_ms"].(int)
	receipt["preflight_checks"], receipt["preflight_gate_ms"] = details, gateMS
	if notices := details["hotspot_advisories"].([]string); len(notices) > 0 {
		receipt["hotspot_advisories"] = notices
	}
	prior, previous, err := obj.priorArchive(p.ReportSchema)
	if err != nil {
		return outcome, err
	}
	opts := RouteOptions{Digest: obj.digest, Frozen: text(r.Contract.Plan) != "" || obj.goal != "" && obj.plan == "", Prior: previous, Focus: obj.focus,
		ExtraProtect: req.Protect, FullSuiteVerified: details["gate_verified"].(map[string]any)["full_suite_verified"].(bool)}
	validate := func(path string, archive bool) error {
		return e.paths(map[string]any{"out": path}, cwd, &r.ChildWT, archive)
	}
	publish := func(route Route, report map[string]any, elapsed int) (review.ReviewOutcome, error) {
		row, err := e.OCC.CommitBranchReview(req.Repo, r, report, worktree.CommitBranchReviewOptions{
			Out: out, AgySessionDir: obj.session, ValidateOutput: validate, GateOnlyRefresh: !route.Mode.LLMRequired, FrozenObjectiveReviewed: opts.Frozen,
			PlanSHA256: opts.Digest, PriorReviewedSHA: route.PriorSHA, ReviewMode: &route.Mode.Name, PreflightGateMS: &gateMS, ReviewLLMMS: &elapsed,
		})
		if err != nil {
			return review.ReviewOutcome{}, err
		}
		if !route.Mode.LLMRequired {
			receipt["ok"], receipt["exit_code"], receipt["skipped_llm"], receipt["review_llm_ms"] = true, 0, true, elapsed
		}
		maps.Copy(receipt, recordData(row))
		receipt["summary"], receipt["out"] = report["problem_summary"], cmp.Or(text(out), row.OutPath)
		return review.NewReviewOutcome(receipt, 0), nil
	}
	// objective has already verified the trunk before preflight.
	route := chooseTrunkRoute(r, p, opts)
	if !route.Mode.LLMRequired {
		result, err := publish(route, refreshReport(r, route, obj.gate), 0)
		var domain *vocab.BbxError
		if !errors.As(err, &domain) || domain.Code != "BRANCH_REVIEW_PLAN_CHANGED" {
			return result, err
		}
		// The gate still belongs to the pinned checkout. A changed plan invalidates
		// semantic inheritance, so select the full range without rerunning the gate.
		opts.Digest, err = planDigest(obj.plan, obj.goal == "")
		if err != nil {
			return outcome, err
		}
		opts.ForceFull = true
		route = chooseTrunkRoute(r, p, opts)
	}
	env := BuildEnvelope(r, route, checks, obj.plan, prior, obj.focus, route.MultiAgent(req.MultiAgent, len(r.ChangedFiles)))
	turn, event, elapsed, err := e.runTurn(req.Repo, r, env, policy, obj.session)
	if err != nil {
		return outcome, err
	}
	maps.Copy(receipt, turnData(turn, event, elapsed))
	if !turn.OK {
		return review.NewReviewOutcome(receipt, turn.ExitCode), nil
	}
	report, err := ParseReport(cmp.Or(turn.RawText, turn.Summary), p.ReportSchema)
	if err != nil {
		return outcome, err
	}
	digest, err := planDigest(obj.plan, false)
	if err != nil {
		return outcome, err
	}
	if !sameDigest(opts.Digest, digest) {
		return outcome, vocab.NewError("review", "BRANCH_REVIEW_PLAN_CHANGED", "Plan changed during review.")
	}
	return publish(route, report, elapsed)
}
