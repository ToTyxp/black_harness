package worktree

import (
	"strings"
	"unicode"

	"bbx-go/vocab"
)

type DelegationState string
type LeaseState string

const (
	DelegationActive    DelegationState = "ACTIVE"
	DelegationAbsorbed  DelegationState = "ABSORBED"
	DelegationEscalated DelegationState = "ESCALATED"
	DelegationAborted   DelegationState = "ABORTED"

	LeaseActive    LeaseState = "ACTIVE"
	LeaseSubmitted LeaseState = "SUBMITTED"
	LeaseEscalated LeaseState = "ESCALATED"
	LeaseAbsorbed  LeaseState = "ABSORBED"
	LeaseUnknown   LeaseState = "UNKNOWN"
	LeaseAborted   LeaseState = "ABORTED"
)

func (state LeaseState) Open() bool {
	return state == LeaseActive || state == LeaseSubmitted || state == LeaseUnknown
}

func (state LeaseState) Valid() bool {
	return state.Open() || state == LeaseEscalated || state == LeaseAbsorbed || state == LeaseAborted
}

type ReadPin struct {
	Path    string `json:"path"`
	BlobOID string `json:"blob_oid"`
}

type DelegationLease struct {
	DelegationID          string          `json:"delegation_id"`
	ParentBranch          string          `json:"parent_branch"`
	ParentInstanceID      string          `json:"parent_instance_id"`
	ParentContractVersion int             `json:"parent_contract_version"`
	ChildBranch           string          `json:"child_branch"`
	ChildInstanceID       string          `json:"child_instance_id"`
	BaseSHA               string          `json:"base_sha"`
	Generation            int             `json:"generation"`
	State                 DelegationState `json:"state"`
	WriteScope            []string        `json:"write_scope"`
	ReadPins              []ReadPin       `json:"read_pins"`
	Protect               []string        `json:"protect"`
	Gate                  string          `json:"gate"`
	Goal                  string          `json:"goal"`
	CreatedTS             float64         `json:"created_ts"`
	UpdatedTS             float64         `json:"updated_ts"`
	FrozenDraftSHA        *string         `json:"frozen_draft_sha"`
	DirtyPaths            []string        `json:"dirty_paths"`
	MergedOID             *string         `json:"merged_oid"`
	TakeoverOID           *string         `json:"takeover_oid"`
	Reason                string          `json:"reason"`
}

type ScopeLease struct {
	LeaseID        string     `json:"lease_id"`
	RequestID      string     `json:"request_id"`
	Branch         string     `json:"branch"`
	InstanceID     string     `json:"instance_id"`
	RunID          string     `json:"run_id"`
	SliceID        string     `json:"slice_id"`
	Generation     int        `json:"generation"`
	State          LeaseState `json:"state"`
	WriteScope     []string   `json:"write_scope"`
	ReadPins       []ReadPin  `json:"read_pins"`
	AttemptID      string     `json:"attempt_id"`
	CreatedTS      float64    `json:"created_ts"`
	UpdatedTS      float64    `json:"updated_ts"`
	CandidateOID   *string    `json:"candidate_oid"`
	ManifestSHA256 *string    `json:"manifest_sha256"`
	JobPID         *int       `json:"job_pid"`
	PoolInstanceID *string    `json:"pool_instance_id"`
	ThreadID       *string    `json:"thread_id"`
	TurnID         *string    `json:"turn_id"`
	Detail         string     `json:"detail"`
}

type TicketBinding struct {
	RequestID      string  `json:"request_id"`
	LeaseID        string  `json:"lease_id"`
	Generation     int     `json:"generation"`
	InstanceID     string  `json:"instance_id"`
	RunID          string  `json:"run_id"`
	SliceID        string  `json:"slice_id"`
	AttemptID      string  `json:"attempt_id"`
	PoolInstanceID *string `json:"pool_instance_id"`
	ThreadID       *string `json:"thread_id"`
	TurnID         *string `json:"turn_id"`
}

func invalidJobReceipt() error {
	return vocab.NewError("submit", "INVALID_JOB_RECEIPT", "")
}

func blankTicketID(id string) bool {
	// Python str.strip also recognizes the four ASCII information separators.
	return strings.TrimFunc(id, func(r rune) bool {
		return unicode.IsSpace(r) || r >= '\x1c' && r <= '\x1f'
	}) == ""
}

func (b TicketBinding) Validate() error {
	if b.Generation < 1 {
		return invalidJobReceipt()
	}
	for _, id := range []string{b.RequestID, b.LeaseID, b.InstanceID, b.RunID, b.SliceID, b.AttemptID} {
		if blankTicketID(id) {
			return invalidJobReceipt()
		}
	}
	return nil
}

type LeaseTicket struct {
	LeaseID    string        `json:"lease_id"`
	RequestID  string        `json:"request_id"`
	Branch     string        `json:"branch"`
	InstanceID string        `json:"instance_id"`
	RunID      string        `json:"run_id"`
	SliceID    string        `json:"slice_id"`
	Generation int           `json:"generation"`
	State      LeaseState    `json:"state"`
	AttemptID  string        `json:"attempt_id"`
	Binding    TicketBinding `json:"binding"`
}

func (t LeaseTicket) matchesBinding() bool {
	b := t.Binding
	return t.RequestID == b.RequestID && t.LeaseID == b.LeaseID && t.Generation == b.Generation &&
		t.InstanceID == b.InstanceID && t.RunID == b.RunID && t.SliceID == b.SliceID && t.AttemptID == b.AttemptID
}

func (t LeaseTicket) Validate() error {
	if blankTicketID(t.Branch) || !t.State.Valid() || !t.matchesBinding() {
		return invalidJobReceipt()
	}
	return t.Binding.Validate()
}

type SubmitResult struct {
	RequestID         string        `json:"request_id"`
	RunID             string        `json:"run_id"`
	Tickets           []LeaseTicket `json:"tickets"`
	Replayed          bool          `json:"replayed"`
	LeaseIndexWarning *string       `json:"lease_index_warning"`
	OK                bool          `json:"ok"`
}

func (r SubmitResult) Validate() error {
	if !r.OK || len(r.Tickets) == 0 {
		return invalidJobReceipt()
	}
	seen := make(map[string]bool, len(r.Tickets))
	for _, ticket := range r.Tickets {
		if ticket.RequestID != r.RequestID || ticket.RunID != r.RunID || seen[ticket.LeaseID] {
			return invalidJobReceipt()
		}
		if err := ticket.Validate(); err != nil {
			return err
		}
		seen[ticket.LeaseID] = true
	}
	return nil
}
