package integration

import (
	"errors"
	"testing"

	"bbx-go/contracts/ports/lead"
	"bbx-go/contracts/ports/worktree/snapshot"
	"bbx-go/vocab"
)

type fixedLead struct{ bound bool }

func (f *fixedLead) Dispatch(repo string, branch snapshot.BranchInstanceSnapshot, tier string, conversation, action *string, onBound func() error) (lead.LeadReply, error) {
	if repo != "/test" || branch.InstanceID != "i" || tier != lead.LeadTiers()[0] || conversation == nil || action == nil || lead.RelayResume()[*action] == "" {
		return lead.LeadReply{}, errors.New("unexpected binding")
	}
	f.bound = true
	if onBound != nil {
		if err := onBound(); err != nil {
			return lead.LeadReply{}, err
		}
	}
	return lead.LeadReply{Conversation: *conversation, Recipient: lead.SquadAgent, ReportJSON: "{}"}, nil
}

func (f *fixedLead) GC(apply bool, sealedKeys, primaryKeys []string) (map[string]any, error) {
	return map[string]any{"applied": apply, "sealed": len(sealedKeys), "primary": len(primaryKeys)}, nil
}

func TestLeadPortHandoff(t *testing.T) {
	ref, err := vocab.ParseBranchRef("refs/heads/demo", true, "branch")
	if err != nil {
		t.Fatal(err)
	}
	branch := snapshot.NewBranchInstanceSnapshot(ref, "i")
	f := &fixedLead{}
	var port lead.LeadPort = f
	conversation, action := "c", "sync"
	count := 0
	result, err := port.Dispatch("/test", branch, "flash", &conversation, &action, func() error {
		if !f.bound {
			t.Fatal("called before binding")
		}
		count++
		return nil
	})
	if err != nil || count != 1 || result.Conversation != conversation || result.Recipient != lead.SquadAgent {
		t.Fatalf("reply %+v, callbacks %d, err %v", result, count, err)
	}
	stopped := errors.New("stopped")
	if got, err := port.Dispatch("/test", branch, "flash", &conversation, &action, func() error { return stopped }); !errors.Is(err, stopped) || got.ReportJSON != "" {
		t.Fatalf("reply after stop: %+v, %v", got, err)
	}
	if gc, err := port.GC(false, []string{conversation}, nil); err != nil || gc["applied"] != false || gc["sealed"] != 1 || gc["primary"] != 0 {
		t.Fatalf("GC %v, %v", gc, err)
	}
}
