package worktree_occ

import (
	"maps"
	"strings"
	"unicode"

	"bbx-go/contracts/ports/runner"
	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/primitives/jsonstrict"
	"bbx-go/contracts/primitives/pathrules"
	"bbx-go/vocab"
)

func leaseOptional[T any](v *T) any {
	if v == nil {
		return nil
	}
	return *v
}

// The reference's str.strip also recognizes the four ASCII separators.
func blankLeaseField(value string) bool {
	return strings.TrimFunc(value, func(r rune) bool { return unicode.IsSpace(r) || r >= 0x1c && r <= 0x1f }) == ""
}

// An omitted limit and an explicit default have different request identities.
func requestedAttempts(limit *vocab.Integer) any {
	if limit == nil {
		return nil
	}
	return jsonstrict.WireInteger(*limit)
}

func submitFingerprint(target string, options worktree.SubmitOptions) (string, error) {
	if blankLeaseField(options.RequestID) {
		return "", vocab.NewError("lease", "BAD_REQUEST_ID", "")
	}
	for _, row := range options.Slices {
		if row == nil {
			return "", vocab.NewError("lease", "INVALID_SLICES", "")
		}
	}
	digest, err := Digest([]any{target, leaseOptional(options.RunID), options.Slices, leaseOptional(options.Model), leaseOptional(options.Effort), requestedAttempts(options.MaxAttempts), leaseOptional(options.DefaultVerifyCmd), leaseOptional(options.AgySessionDir)})
	if err != nil {
		return "", vocab.NewError("lease", "INVALID_REQUEST", err.Error())
	}
	return digest, nil
}

func submitInputs(repo, runID string, options worktree.SubmitOptions) (SliceManifest, map[string]any, error) {
	specs := make([]map[string]any, len(options.Slices))
	pins := make([]any, len(specs))
	for i, row := range options.Slices {
		specs[i] = maps.Clone(row)
		pins[i] = []any{}
		if refs, ok := row["read_pins"]; ok {
			pins[i] = refs
			delete(specs[i], "read_pins")
		}
	}
	resolved, err := WorkSlices(specs, options.DefaultVerifyCmd, options.AgySessionDir)
	if err != nil {
		return SliceManifest{}, nil, err
	}
	manifest, err := BuildManifest(repo, resolved, runID)
	if err != nil {
		return SliceManifest{}, nil, err
	}
	inputs := make(map[string]any)
	for i, sid := range manifest.Order {
		inputs[sid] = pins[i]
	}
	return manifest, inputs, nil
}

func reservationRecord(b runner.BudgetEnvelope) map[string]any {
	return map[string]any{
		"frozen_model": leaseOptional(b.FrozenModel), "max_effort": b.MaxEffort, "max_attempts": jsonstrict.WireInteger(b.MaxAttempts),
		"max_parallel": b.MaxParallel, "deadline_ts": leaseOptional(b.DeadlineTS), "attempt_id": b.AttemptID,
	}
}

func newTicket(row map[string]any) worktree.LeaseTicket {
	binding := worktree.TicketBinding{
		RequestID: row["request_id"].(string), LeaseID: row["lease_id"].(string), Generation: row["generation"].(int),
		InstanceID: row["instance_id"].(string), RunID: row["run_id"].(string), SliceID: row["slice_id"].(string),
		AttemptID: row["attempt_id"].(string),
	}
	return worktree.LeaseTicket{Binding: binding, LeaseID: binding.LeaseID, RequestID: binding.RequestID, Branch: row["branch"].(string),
		InstanceID: binding.InstanceID, RunID: binding.RunID, SliceID: binding.SliceID, Generation: binding.Generation, State: worktree.LeaseActive, AttemptID: binding.AttemptID}
}

func reserveTicket(request RoundRequest, run, item map[string]any, pins any, contract worktree.BranchContract, requestID string, maximum vocab.Integer) (worktree.LeaseTicket, error) {
	readPins, err := ReadPins(request.Repo, leaseText(run["base_sha"]), pins)
	if err != nil {
		return worktree.LeaseTicket{}, err
	}
	policy, err := workerPolicy(request, run, item)
	if err != nil {
		return worktree.LeaseTicket{}, err
	}
	if err := CheckBudget(contract, policy.Model, policy.Effort, maximum); err != nil {
		return worktree.LeaseTicket{}, err
	}
	budget, err := Envelope(run, item, policy.Model, policy.Effort, maximum, contract, leaseHas(leaseObject(item["spec"]), "edits"))
	if err != nil {
		return worktree.LeaseTicket{}, err
	}
	row := NewLease(run, item, requestID, budget.AttemptID, readPins)
	item["reservation"] = reservationRecord(budget)
	item["reserved_effort"] = leaseOptional(policy.Effort)
	return newTicket(row), nil
}

func initialScopes(s *State, run map[string]any, count int) ([]pathrules.Scope, error) {
	reached, err := ParallelLimitReached(s, run, count)
	if err != nil {
		return nil, err
	}
	if reached {
		return nil, vocab.NewError("budget", "BUDGET_PARALLEL_EXCEEDED", "")
	}
	return OccupiedScopes(s, leaseText(run["target_ref"]), nil)
}

func (e *WorktreeOccEngine) register(repo string, s *State, run map[string]any, inputs map[string]any, options worktree.SubmitOptions, maximum vocab.Integer) ([]worktree.LeaseTicket, error) {
	instance, err := CheckInstance(s, leaseText(run["target_ref"]), leaseText(run["instance_id"]))
	if err != nil {
		return nil, err
	}
	occupied, err := initialScopes(s, run, len(inputs))
	if err != nil {
		return nil, err
	}
	items := leaseObject(run["slices"])
	tickets := make([]worktree.LeaseTicket, 0, len(inputs))
	for _, sid := range leaseScope(run["planned_slices"]) {
		item := leaseObject(items[sid])
		if missing := MissingSpec(run, item); len(missing) > 0 {
			return nil, vocab.NewError("spec", "SPEC_INCOMPLETE", strings.Join(missing, ", "))
		}
		scope := leaseScope(leaseObject(leaseObject(item["spec"])["scope"])["allowed"])
		compiled, err := CheckScope(scope, occupied)
		if err != nil {
			return nil, err
		}
		occupied = append(occupied, compiled)
		request := RoundRequest{Repo: repo, State: s, RunID: leaseText(run["run_id"]), SID: sid, Model: options.Model, Effort: options.Effort}
		ticket, err := reserveTicket(request, run, item, inputs[sid], instance.Contract, options.RequestID, maximum)
		if err != nil {
			return nil, err
		}
		tickets = append(tickets, ticket)
	}
	for _, ticket := range tickets {
		item := leaseObject(items[ticket.SliceID])
		events := e.Rounds.workerEvents
		if leaseHas(leaseObject(item["spec"]), "edits") {
			events = nil
		}
		if err := Preflight(events, repo, ticket.AttemptID); err != nil {
			return nil, err
		}
		item["preflight_reserved"] = events != nil
	}
	return tickets, nil
}

func submitReceipt(run map[string]any, result worktree.SubmitResult, fingerprint string) {
	items := leaseObject(run["slices"])
	tickets := make([]any, len(result.Tickets))
	for i, ticket := range result.Tickets {
		row := leaseObject(leaseObject(items[ticket.SliceID])["lease"])
		tickets[i] = map[string]any{
			"lease_id": ticket.LeaseID, "request_id": ticket.RequestID, "branch": ticket.Branch,
			"instance_id": ticket.InstanceID, "run_id": ticket.RunID, "slice_id": ticket.SliceID,
			"generation": ticket.Generation, "state": string(ticket.State), "attempt_id": ticket.AttemptID,
			"binding": LeaseBinding(row),
		}
	}
	receipt := map[string]any{"ok": result.OK, "request_id": result.RequestID, "run_id": result.RunID, "tickets": tickets}
	run["request"] = map[string]any{"request_id": result.RequestID, "sha256": fingerprint, "receipt": receipt}
}

func (e *WorktreeOccEngine) Submit(repo string, options worktree.SubmitOptions) (worktree.SubmitResult, error) {
	repo, s, err := e.repository(repo)
	if err != nil {
		return worktree.SubmitResult{}, err
	}
	target, err := ChildRef(options.Branch)
	if err != nil {
		return worktree.SubmitResult{}, err
	}
	fingerprint, err := submitFingerprint(target, options)
	if err != nil {
		return worktree.SubmitResult{}, err
	}
	id := options.RunID
	if id == nil {
		generated := UUID4Hex()
		id = &generated
	}
	parsed, err := vocab.ParseRunID(*id, "submit")
	if err != nil {
		return worktree.SubmitResult{}, err
	}
	runID := string(parsed)
	locks := s.Locks()
	release, err := BranchPolicyWithLocks(repo, s, target, runID, locks)
	if err != nil {
		return worktree.SubmitResult{}, err
	}
	defer release()
	if _, err := RequireActiveBranch(s, target, nil, nil); err != nil {
		return worktree.SubmitResult{}, err
	}
	replay, err := replayRequest(locks, target, options.RequestID, fingerprint)
	if err != nil {
		return worktree.SubmitResult{}, err
	}
	if replay != nil {
		return *replay, nil
	}
	maximum := vocab.IntegerOf(worktree.DefaultSliceMaxAttempts)
	if options.MaxAttempts != nil {
		maximum = *options.MaxAttempts
	}
	if maximum.Compare(vocab.Integer{}) <= 0 {
		return worktree.SubmitResult{}, vocab.NewError("lease", "INVALID_MAX_ATTEMPTS", "")
	}
	manifest, inputs, err := submitInputs(repo, runID, options)
	if err != nil {
		return worktree.SubmitResult{}, err
	}
	run, err := e.initRun(repo, s, runID, target, "", manifest, false)
	if err != nil {
		return worktree.SubmitResult{}, err
	}
	tickets, err := e.register(repo, s, run, inputs, options, maximum)
	if err != nil {
		return worktree.SubmitResult{}, err
	}
	result := worktree.SubmitResult{RequestID: options.RequestID, RunID: runID, Tickets: tickets, OK: true}
	submitReceipt(run, result, fingerprint)
	published, err := publishSubmit(locks, run, result, false)
	if err != nil {
		return worktree.SubmitResult{}, err
	}
	return *published, nil
}
