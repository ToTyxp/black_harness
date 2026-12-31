// Package turn owns one routed app-server turn and its in-memory telemetry.
package turn

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"maps"
	"path/filepath"
	"slices"
	"sync"
	"time"

	"bbx-go/boxes/codex_runner/appserver"
	"bbx-go/boxes/codex_runner/detach"
	"bbx-go/boxes/codex_runner/protocol"
	"bbx-go/contracts/policies/modelpolicy"
	"bbx-go/contracts/ports/guard"
	"bbx-go/contracts/ports/runner"
	"bbx-go/contracts/primitives/jsonstrict"
	"bbx-go/vocab"
)

type Message = protocol.Message

type RPC interface {
	detach.RPC
	Route(string, *appserver.TurnRoute) bool
}

type TurnOptions struct {
	Approve               func(context.Context, string, Message) (Message, bool, string, error)
	DefaultEffort         *string
	PersistStart          func(*Turn, string) error
	FinishAttempt         func(*Turn) error
	PoolInstanceID        string
	TierCandidates        []string
	ModelKey              string
	ReserveAttempt        func(context.Context, string) (*string, error)
	ConfirmStart          func(context.Context, string, *runner.PoolBinding) error
	RecordUnsupportedTier func(string, string)
}

// Only the turn loop changes telemetry. Concurrent supervisor queries obtain
// a snapshot, never a mutable pointer to the running usage record.
type Turn struct {
	app         RPC
	options     TurnOptions
	request     Message
	policy      guard.TurnSandboxPolicy
	budget      *runner.BudgetEnvelope
	identifiers Message
	route       *appserver.TurnRoute
	settled     chan struct{}

	mu                       sync.Mutex
	usage                    *protocol.TurnUsage
	sid, tid, attemptID      string
	prepared                 *runner.PoolBinding
	started                  []string
	poolExited, startUnknown bool
	output                   outputState
	lastLiveness             time.Time
	progress                 bool
	resolved                 string
	start                    *startCall
	previous                 map[appserver.TurnKey]bool
	fileChanges              map[[3]string][]any
	completedSteps           map[[2]string]bool
	denials                  int
}

func text(v any) string { s, _ := v.(string); return s }

func optional(s string) *string {
	if s == "" {
		return nil
	}
	return &s
}
func scalar[T any](p *T) any {
	if p == nil {
		return nil
	}
	return *p
}

func envelopeIDs(role, prompt string) Message {
	ids := Message{}
	if role != "worker" && role != "review" {
		return ids
	}
	raw, _ := jsonstrict.Decode([]byte(prompt))
	row, _ := raw.(Message)
	if role == "review" {
		if branch, err := vocab.ParseBranchRef(row["branch"], false, "turn"); err == nil {
			ids["branch"] = vocab.ShortBranchName(branch)
		}
		return ids
	}
	if slice, err := vocab.ParseSliceID(row["slice_id"], "turn"); err == nil {
		ids["slice_id"] = string(slice)
		for _, name := range []string{"instance_id", "run_id"} {
			if v, err := vocab.ParseRunID(row[name], "turn"); err == nil {
				ids[name] = string(v)
			}
		}
	}
	return ids
}

func New(app RPC, request Message, options TurnOptions) (*Turn, error) {
	policy, err := guard.TurnSandboxPolicyFromDict(request["sandbox_policy"])
	if err != nil {
		return nil, err
	}
	if !agreesWithPolicy(request, policy) {
		return nil, errors.New("Inconsistent Codex sandbox policy")
	}
	if options.TierCandidates == nil {
		options.TierCandidates = modelpolicy.Default().Roles["worker"].ServiceTierPreference
	}
	t := &Turn{app: app, request: request, policy: policy, options: options, route: appserver.NewTurnRoute(),
		identifiers: envelopeIDs(policy.Role, text(request["prompt"])), sid: text(request["session_id"]), settled: make(chan struct{}), started: []string{}}
	if raw := request["budget"]; raw != nil {
		body, err := jsonstrict.Marshal(raw)
		if err != nil {
			return nil, err
		}
		budget := runner.NewBudgetEnvelope()
		decoder := json.NewDecoder(bytes.NewReader(body))
		decoder.DisallowUnknownFields()
		if err := decoder.Decode(&budget); err != nil {
			return nil, err
		}
		t.budget = &budget
		t.attemptID = budget.AttemptID
	}
	effort := optional(text(request["effort"]))
	if effort == nil {
		effort = options.DefaultEffort
	}
	var tier *string
	if len(options.TierCandidates) > 0 {
		tier = &options.TierCandidates[0]
	}
	model := options.ModelKey
	if model == "" {
		model = text(request["model"])
	}
	t.usage = protocol.NewTurnUsage(effort, func() map[string]bool { return t.route.Snapshot().Children }, tier, optional(model), &policy.Sandbox, policy.PolicyID)
	t.output.meta = make(map[string]messageInfo)
	t.fileChanges = map[[3]string][]any{}
	t.completedSteps = map[[2]string]bool{}
	t.lastLiveness = t.usage.Started
	return t, nil
}

func agreesWithPolicy(request Message, p guard.TurnSandboxPolicy) bool {
	tmp, has := p.EnvSet["TMPDIR"]
	return request["role"] == p.Role && request["sandbox"] == p.Sandbox && request["cwd"] == p.CWD && request["repo"] == p.Repo &&
		!p.NetworkAccess && has == (p.TurnTmp != nil) && (!has || tmp == *p.TurnTmp)
}

func (t *Turn) Request() Message                  { return maps.Clone(t.request) }
func (t *Turn) SessionID() string                 { t.mu.Lock(); defer t.mu.Unlock(); return t.sid }
func (t *Turn) TurnID() string                    { t.mu.Lock(); defer t.mu.Unlock(); return t.tid }
func (t *Turn) Prepared() *runner.PoolBinding     { t.mu.Lock(); defer t.mu.Unlock(); return t.prepared }
func (t *Turn) SetPrepared(b *runner.PoolBinding) { t.mu.Lock(); defer t.mu.Unlock(); t.prepared = b }
func (t *Turn) AttemptID() string                 { t.mu.Lock(); defer t.mu.Unlock(); return t.attemptID }
func (t *Turn) StartedAttemptIDs() []string {
	t.mu.Lock()
	defer t.mu.Unlock()
	return slices.Clone(t.started)
}
func (t *Turn) StartUnknown() bool            { t.mu.Lock(); defer t.mu.Unlock(); return t.startUnknown }
func (t *Turn) SetStartUnknown(v bool)        { t.mu.Lock(); defer t.mu.Unlock(); t.startUnknown = v }
func (t *Turn) PoolExited() bool              { t.mu.Lock(); defer t.mu.Unlock(); return t.poolExited }
func (t *Turn) SetPoolExited(v bool)          { t.mu.Lock(); defer t.mu.Unlock(); t.poolExited = v }
func (t *Turn) FinalSettled() <-chan struct{} { return t.settled }
func (t *Turn) MarkSettled() {
	t.mu.Lock()
	defer t.mu.Unlock()
	select {
	case <-t.settled:
	default:
		close(t.settled)
	}
}
func (t *Turn) QueueWait(ms float64) { t.mu.Lock(); defer t.mu.Unlock(); t.usage.QueueWaitMS = ms }

func (t *Turn) UsageSnapshot() (time.Time, Message) {
	t.mu.Lock()
	defer t.mu.Unlock()
	return t.usage.LastUpdated, t.usage.Snapshot(false)
}

func (t *Turn) Binding() runner.PoolBinding {
	t.mu.Lock()
	defer t.mu.Unlock()
	generation, _ := t.request["generation"].(int)
	return runner.PoolBinding{PoolInstanceID: t.options.PoolInstanceID, ThreadID: optional(t.sid), TurnID: optional(t.tid), LeaseID: text(t.request["lease_id"]), Generation: generation}
}

func (t *Turn) Snapshot(public bool) Message {
	t.mu.Lock()
	defer t.mu.Unlock()
	row := Message{"role": t.policy.Role, "is_worker": t.policy.Role == "worker", "repo": t.policy.Repo, "repo_name": filepath.Base(t.policy.Repo),
		"branch": nil, "slice_id": nil, "lease_id": t.request["lease_id"], "generation": t.request["generation"]}
	maps.Copy(row, t.identifiers)
	usage := t.usage.Snapshot(false)
	usage["session_id"], usage["turn_id"] = scalar(optional(t.sid)), scalar(optional(t.tid))
	if public {
		row["sandbox"] = t.policy.Sandbox
		p := runner.LiveTurnFromMapping(usage)
		if p != nil {
			row["session_id"], row["turn_id"] = scalar(p.SessionID), scalar(p.TurnID)
			row["step_count"], row["elapsed_sec"] = scalar(p.StepCount), scalar(p.ElapsedSec)
			row["last_tool_kind"], row["effort"] = scalar(p.LastToolKind), scalar(p.Effort)
			row["subagent_spawns"], row["tok_per_sec"] = scalar(p.SubagentSpawns), scalar(p.TokPerSec)
		}
		return row
	}
	row["pool_instance_id"] = t.options.PoolInstanceID
	maps.Copy(row, usage)
	return row
}

// Budget returns the original reservation limits without sharing mutable fields.
func (t *Turn) Budget() *runner.BudgetEnvelope {
	if t.budget == nil {
		return nil
	}
	copy := *t.budget
	if copy.DeadlineTS != nil {
		deadline := *copy.DeadlineTS
		copy.DeadlineTS = &deadline
	}
	if copy.FrozenModel != nil {
		model := *copy.FrozenModel
		copy.FrozenModel = &model
	}
	return &copy
}
