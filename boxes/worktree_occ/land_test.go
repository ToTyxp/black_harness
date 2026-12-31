package worktree_occ

import (
	"bbx-go/contracts/ports/worktree/snapshot"
	"encoding/json"
	"os"
	"reflect"
	"testing"
)

func landingScenario(t *testing.T, ready bool) (string, *State, map[string]any, map[string]any, map[string]any) {
	t.Helper()
	repo, state, run, item, row := verifiedScenario(t)
	target := "refs/heads/feat/x"
	checkout, _, _, snap, err := Child(repo, state, target, snapshot.DefaultBranchContract(), "agy")
	if err != nil {
		t.Fatal(err)
	}
	run["instance_id"], run["target_ref"], run["child_wt"], run["contract_version"] = snap.InstanceID, target, checkout, snap.ContractVersion
	run["planned_slices"] = []any{"one"}
	item["spec"].(map[string]any)["instance_id"] = snap.InstanceID
	item["spec"].(map[string]any)["verify_cmd"] = "check"
	row["lease_id"], row["budget"] = "L", map[string]any{"attempt_id": "A"}
	if ready {
		item["staged_oid"], item["staged_round_id"] = row["pinned_oid"], "r1"
		journalGit(t, repo, "update-ref", StagedRef("batch", "one"), row["pinned_oid"].(string))
	} else {
		item["rounds"] = []any{}
	}
	if err := state.SaveRun(run); err != nil {
		t.Fatal(err)
	}
	return repo, state, run, item, row
}

func TestLandContract(t *testing.T) {
	raw, err := os.ReadFile("../../tests/fixtures/occ_land.json")
	if err != nil {
		t.Fatal(err)
	}
	var f struct {
		Cases []struct {
			Handoff        bool
			Error, Message string
			Expected       map[string]any
		}
	}
	if err := json.Unmarshal(raw, &f); err != nil || len(f.Cases) == 0 {
		t.Fatal("fixture", err)
	}
	repo, state, run, _, _ := landingScenario(t, false)
	for _, c := range f.Cases {
		result, err := Land(repo, state, "batch", c.Handoff)
		if c.Error != "" {
			journalError(t, err, c.Error)
			if err.Error() != c.Message {
				t.Fatalf("got %s want %s", err, c.Message)
			}
		} else {
			c.Expected["current_tip"] = run["base_sha"]
			if err != nil {
				t.Fatalf("handoff %#v", err)
			}
			got, err := RecordMap(result)
			if err != nil || !reflect.DeepEqual(got, c.Expected) {
				t.Fatalf("receipt %v %#v, want %#v", err, got, c.Expected)
			}
		}
	}
}
func TestPublishStagedBranch(t *testing.T) {
	repo, state, run, _, row := landingScenario(t, true)
	var first map[string]any
	for i := range 2 {
		result, err := Land(repo, state, "batch", false)
		if err != nil || result["landed_oid"] != row["pinned_oid"] {
			t.Fatalf("landing %d: %#v %#v", i, result, err)
		}
		if i == 0 {
			first = result
		} else if !reflect.DeepEqual(first, result) {
			t.Fatalf("receipt drift: %#v %#v", first, result)
		}
	}
	if got := journalGit(t, repo, "rev-parse", run["target_ref"].(string)); got != row["pinned_oid"] {
		t.Fatal(got)
	}
}
