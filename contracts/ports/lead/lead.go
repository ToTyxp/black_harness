package lead

import (
	"encoding/json"
	"errors"

	"bbx-go/contracts/ports/worktree/snapshot"
)

// UsageEntry preserves order and repeated metric names in the original pairs.
type UsageEntry struct {
	Name  string
	Count int
}

func (u UsageEntry) MarshalJSON() ([]byte, error) {
	return json.Marshal([2]any{u.Name, u.Count})
}

func (u *UsageEntry) UnmarshalJSON(data []byte) error {
	var pair []*json.RawMessage
	if err := json.Unmarshal(data, &pair); err != nil {
		return err
	}
	if len(pair) != 2 || pair[0] == nil || pair[1] == nil {
		return errors.New("usage entry must be a name and count pair")
	}
	var value UsageEntry
	if err := json.Unmarshal(*pair[0], &value.Name); err != nil {
		return err
	}
	if err := json.Unmarshal(*pair[1], &value.Count); err != nil {
		return err
	}
	*u = value
	return nil
}

type LeadReply struct {
	Conversation string       `json:"conversation"`
	Recipient    string       `json:"recipient"`
	ReportJSON   string       `json:"report_json"`
	Usage        []UsageEntry `json:"usage"`
	DurationMS   int          `json:"duration_ms"`
}

type LeadPort interface {
	// Dispatch calls onBound once after persisting all bindings, before awaiting the report.
	Dispatch(repo string, branch snapshot.BranchInstanceSnapshot, tier string, conversation, action *string, onBound func() error) (LeadReply, error)
	GC(apply bool, sealedKeys, primaryKeys []string) (map[string]any, error)
}
