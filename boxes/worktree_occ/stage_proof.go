package worktree_occ

import (
	"cmp"
	"reflect"

	"bbx-go/vocab"
)

func stagedValues(item map[string]any) (staged, pending string) {
	staged, _ = item["staged_oid"].(string)
	pending, _ = item["pending_stage"].(string)
	return
}

func stageMismatch(ref string) error {
	return vocab.NewError("stage", "STAGE_SHA_MISMATCH", ref)
}

// CheckedStage verifies the journal first. Only an unpublished pending stage
// or an interrupted retirement may be missing its corresponding Git ref.
func CheckedStage(repo string, run, item map[string]any, retiring bool) (string, error) {
	staged, pending := stagedValues(item)
	ref := StagedRef(run["run_id"].(string), item["slice_id"].(string))
	actual, err := RefOID(repo, ref)
	if err != nil {
		return "", err
	}
	expected := cmp.Or(staged, pending)
	missingAllowed := pending != "" || retiring
	if staged != "" && pending != "" || (actual != expected && !(missingAllowed && actual == "")) || (expected != "" && item["head_sha"] != expected) {
		return "", stageMismatch(ref)
	}
	return expected, nil
}

// Retire clears the ledger only after the named reference is proven absent or
// its old value was removed by compare-and-swap.
func Retire(repo string, run, item map[string]any, expected string) error {
	ref := StagedRef(run["run_id"].(string), item["slice_id"].(string))
	actual, err := RefOID(repo, ref)
	if err != nil {
		return err
	}
	staged, pending := stagedValues(item)
	if expected != cmp.Or(staged, pending) || (actual != "" && actual != expected) {
		return stageMismatch(ref)
	}
	if actual != "" {
		if _, err := Git(repo, "update-ref", "--no-deref", "-d", ref, actual); err != nil {
			return err
		}
	}
	item["staged_oid"], item["staged_round_id"], item["pending_stage"] = nil, nil, nil
	return nil
}

// SpecFollows requires a monotone version within the same instance. Reusing
// the version binds the entire specification, not only its branch identity.
func SpecFollows(previous, row map[string]any) bool {
	before, _ := previous["spec_version"].(int)
	version, _ := row["spec_version"].(int)
	old, ok := previous["spec"].(map[string]any)
	next, valid := row["spec"].(map[string]any)
	return ok && valid && before > 0 && version >= before && next["instance_id"] == old["instance_id"] &&
		(version > before || reflect.DeepEqual(next, old))
}

func MatchesRebaseSpec(pending, row map[string]any) (bool, error) {
	if row["spec_version"] != pending["spec_version"] {
		return false, nil
	}
	digest, err := Digest(row["spec"])
	return err == nil && digest == pending["spec_sha256"], err
}

func MatchesRebaseRound(pending, row map[string]any) (bool, error) {
	_, recorded := pending["old_staged_oid"]
	if !recorded || row["generation"] != pending["generation"] || row["dispatch_kind"] != "worker" || row["base_sha"] != pending["target_tip"] || row["expected_head_sha"] != row["base_sha"] {
		return false, nil
	}
	return MatchesRebaseSpec(pending, row)
}
