package lead_test

import (
	"encoding/json"
	"maps"
	"os"
	"reflect"
	"slices"
	"testing"

	"bbx-go/contracts/ports/lead"
)

func TestLeadPortContract(t *testing.T) {
	data, err := os.ReadFile("../../../tests/fixtures/leadport.json")
	if err != nil {
		t.Fatal(err)
	}
	var fixture struct {
		Cases []struct {
			Agents, Tiers []string
			Actions       []string `json:"resume_actions"`
			Resume        map[string]string
			Reply         json.RawMessage
		}
	}
	if err := json.Unmarshal(data, &fixture); err != nil {
		t.Fatal(err)
	}
	f := fixture.Cases[0]
	if !slices.Equal(f.Agents, []string{lead.RelayAgent, lead.SquadAgent, lead.DeputyAgent}) || !slices.Equal(f.Tiers, lead.LeadTiers()) || !slices.Equal(f.Actions, lead.RelayResumeActions()) || !maps.Equal(f.Resume, lead.RelayResume()) {
		t.Fatal("lead dispatch choices differ from baseline")
	}
	lead.RelayResume()[f.Actions[0]] = "changed"
	lead.LeadTiers()[0] = "changed"
	if !maps.Equal(f.Resume, lead.RelayResume()) || !slices.Equal(f.Tiers, lead.LeadTiers()) {
		t.Fatal("shared policy mutation")
	}
	want := lead.LeadReply{Conversation: "task-1", Recipient: "lead", ReportJSON: "{}", Usage: []lead.UsageEntry{{Name: "input", Count: 8}, {Name: "output", Count: 3}}, DurationMS: 24}
	var got lead.LeadReply
	if err := json.Unmarshal(f.Reply, &got); err != nil || !reflect.DeepEqual(got, want) {
		t.Fatalf("reply %+v, %v", got, err)
	}
	data, err = json.Marshal(want.Usage)
	if err != nil || string(data) != `[["input",8],["output",3]]` {
		t.Fatalf("usage %s, %v", data, err)
	}
}

func TestRejectMalformedUsage(t *testing.T) {
	original := lead.UsageEntry{Name: "original", Count: 42}
	for _, raw := range []string{`{}`, `[]`, `[null,2]`, `["n",null]`, `[1,2]`, `["name",1.2]`, `["name",2,3]`} {
		got := original
		if err := json.Unmarshal([]byte(raw), &got); err == nil || got != original {
			t.Errorf("%s changed usage to %+v, err %v", raw, got, err)
		}
	}
}
