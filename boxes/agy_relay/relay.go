// Package agyrelay runs one branch-bound squad conversation through the AGY CLI.
package agyrelay

import (
	"context"
	"errors"
	"fmt"
	"maps"
	"os"
	"path/filepath"
	"strings"
	"syscall"

	"bbx-go/contracts/ports/lead"
	"bbx-go/contracts/ports/worktree/snapshot"
	"bbx-go/contracts/primitives/atomicio"
	"bbx-go/contracts/primitives/jsonstrict"
	"bbx-go/contracts/primitives/runtimeenv"
	"bbx-go/vocab"
)

type AgyRelay struct {
	directory string
	done      <-chan struct{}
}

var _ lead.LeadPort = (*AgyRelay)(nil)

func New(configDir string) *AgyRelay {
	return NewWithDone(configDir, nil)
}

// NewWithDone binds cancellation to one invocation. A nil channel disables it.
func NewWithDone(configDir string, done <-chan struct{}) *AgyRelay {
	return &AgyRelay{directory: filepath.Join(configDir, "leads"), done: done}
}

func lockField(value string) (string, error) {
	if strings.ContainsAny(value, "\r\n\x00") {
		return "", vocab.NewError("lead", "INVALID_LOCK_FIELD", "Line breaks are not valid in a branch lock.")
	}
	for _, quote := range []string{"\"", "'"} {
		if !strings.Contains(value, quote) {
			return quote + value + quote, nil
		}
	}
	return "", vocab.NewError("lead", "INVALID_LOCK_FIELD", "Cannot quote this branch lock field.")
}

func branchLock(repo string, branch snapshot.BranchInstanceSnapshot) (string, error) {
	extra := ""
	protect := branch.Contract.Protect
	if len(protect) > 0 {
		for _, pattern := range protect {
			if strings.Contains(pattern, ",") {
				return "", vocab.NewError("lead", "INVALID_LOCK_FIELD", "A comma in a protection pattern is ambiguous.")
			}
		}
		field, err := lockField(strings.Join(protect, ","))
		if err != nil {
			return "", err
		}
		extra = " protect=" + field
	}
	root, err := lockField(repo)
	if err != nil {
		return "", err
	}
	return "[SUBAGENT_LOCK role=squad_lead branch=" + vocab.ShortBranchName(branch.TargetRef) + " repo=" + root + extra + "]", nil
}

func readBinding(path string) (map[string]any, error) {
	f, err := os.OpenFile(path, os.O_RDONLY|syscall.O_NOFOLLOW|syscall.O_NONBLOCK, 0)
	if os.IsNotExist(err) {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	defer f.Close()
	raw, err := jsonstrict.Read(f)
	if err != nil {
		return nil, err
	}
	binding, ok := raw.(map[string]any)
	if !ok {
		return nil, errors.New("Expected a relay binding object.")
	}
	return binding, nil
}

func currentBinding(path string, version int) (map[string]any, error) {
	state, err := readBinding(path)
	binding := make(map[string]any)
	if err != nil || state["contract_version"] != version {
		return binding, err
	}
	for _, key := range []string{"conversation", "recipient", "tier", "contract_version"} {
		if _, ok := state[key]; !ok {
			return nil, fmt.Errorf("'%s'", key)
		}
		binding[key] = state[key]
	}
	return binding, nil
}

func failure(err error, binding map[string]any) error {
	var domain *vocab.BbxError
	if !errors.As(err, &domain) {
		domain = vocab.NewError("lead", "AGY_PROTOCOL_ERROR", err.Error())
	}
	if domain.Details == nil {
		domain.Details = make(map[string]any)
	}
	maps.Copy(domain.Details, binding)
	return domain
}

func (r *AgyRelay) Dispatch(repo string, branch snapshot.BranchInstanceSnapshot, tier string, conversation, action *string, onBound func() error) (lead.LeadReply, error) {
	if branch.Coordinator != "codex" || strings.TrimSpace(branch.Contract.Gate) == "" {
		return lead.LeadReply{}, vocab.NewError("lead", "CODEX_BRANCH_REQUIRED", string(branch.TargetRef))
	}
	repo = runtimeenv.ResolveCanonicalPath(repo)
	lock, err := branchLock(repo, branch)
	if err != nil {
		return lead.LeadReply{}, err
	}
	req := request{action: "start", tier: tier, lock: lock}
	if action != nil && *action != "" {
		req.action = *action
	}
	session := ""
	if conversation != nil {
		session = *conversation
	}
	return r.dispatch(repo, branch, req, session, onBound, r.run)
}

type launch func(repo string, events *stream) (lead.LeadReply, error)

func (r *AgyRelay) dispatch(repo string, branch snapshot.BranchInstanceSnapshot, req request, session string, onBound func() error, execute launch) (reply lead.LeadReply, err error) {
	var binding map[string]any
	defer func() {
		if err != nil {
			reply = lead.LeadReply{}
			if r.done == nil || !errors.Is(err, context.Canceled) {
				err = failure(err, binding)
			}
		}
	}()
	if err = os.MkdirAll(r.directory, 0700); err != nil {
		return reply, err
	}
	primary, err := runtimeenv.ResolvePrimaryWorktree(repo)
	if err != nil {
		return reply, err
	}
	key := runtimeenv.LeadBindingKey(runtimeenv.ResolveCanonicalPath(primary), branch.InstanceID)
	path := filepath.Join(r.directory, key)
	lock, err := atomicio.FileLock(path+".lock", false)
	if errors.Is(err, syscall.EWOULDBLOCK) {
		return reply, vocab.NewError("lead", "LEAD_BUSY", string(branch.TargetRef))
	}
	if err != nil {
		return reply, err
	}
	defer lock.Close()
	binding, err = currentBinding(path, branch.ContractVersion)
	if err != nil {
		return reply, err
	}
	if session != "" {
		if binding["conversation"] != session || binding["tier"] != req.tier {
			return reply, vocab.NewError("lead", "RELAY_SESSION_MISMATCH", string(branch.TargetRef))
		}
		req.recipient, _ = binding["recipient"].(string)
		req.message = lead.RelayResume()[req.action]
		if req.message == "" {
			return reply, fmt.Errorf("'%s'", req.action)
		}
	} else if len(binding) > 0 {
		return reply, vocab.NewError("lead", "LEAD_ALREADY_BOUND", "Resume the existing squad.")
	}
	events := &stream{request: req, expected: session}
	events.bind = func(session, recipient string) error {
		binding = map[string]any{"conversation": session, "recipient": recipient, "tier": req.tier, "contract_version": branch.ContractVersion}
		saved := maps.Clone(binding)
		saved["primary_key"] = key
		if err := atomicio.WriteJSONAtomic(path, saved, nil); err != nil {
			return err
		}
		if onBound != nil {
			return onBound()
		}
		return nil
	}
	return execute(repo, events)
}
