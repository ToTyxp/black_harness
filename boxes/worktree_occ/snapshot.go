package worktree_occ

import (
	"slices"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/ports/worktree/snapshot"
	"bbx-go/vocab"
)

type SaveSnapshotOptions struct {
	ReviewStartedAt, EndedAt, Replaces string
	PreflightGateMS, ReviewLLMMS       *int
}

func LoadBranchSnapshot(state *State, target string) (*worktree.BranchInstanceSnapshot, error) {
	path, err := InstancePath(state, target, false)
	if err != nil {
		return nil, err
	}
	return readSnapshot(state, path)
}

func BranchSnapshots(state *State) ([]worktree.BranchInstanceSnapshot, error) {
	var snapshots []worktree.BranchInstanceSnapshot
	for _, name := range []string{vocab.InstancesSubdir, vocab.DelegationBranchesSubdir} {
		dir, err := state.Subdir(name, false)
		if err != nil {
			return nil, err
		}
		files, err := Scan(dir, "*.json", false)
		if err != nil {
			return nil, err
		}
		slices.Sort(files)
		for _, path := range files {
			b, err := readSnapshot(state, path)
			if err != nil {
				return nil, err
			}
			if b != nil {
				snapshots = append(snapshots, *b)
			}
		}
	}
	return snapshots, nil
}

func readSnapshot(state *State, path string) (*worktree.BranchInstanceSnapshot, error) {
	data, err := ReadInstance(state, path, false)
	if err != nil || data == nil {
		return nil, err
	}
	b, ok := restoreSnapshot(state, data)
	if !ok {
		return nil, vocab.NewError("state", "BAD_BRANCH_SNAPSHOT", path)
	}
	return b, nil
}

func restoreSnapshot(state *State, data *InstanceRecord) (*worktree.BranchInstanceSnapshot, bool) {
	row := data.Record
	target, ok := row["target_ref"].(string)
	identity, hasID := row["instance_id"].(string)
	if !ok || !hasID {
		return nil, false
	}
	b := snapshot.NewBranchInstanceSnapshot(vocab.BranchRef(target), identity)
	b.Contract = data.Contract
	if version, exists := row["contract_version"]; exists {
		if b.ContractVersion, ok = version.(int); !ok {
			return nil, false
		}
	}
	if coordinator, exists := row["coordinator"]; exists {
		if b.Coordinator, ok = coordinator.(string); !ok {
			return nil, false
		}
	}
	if merged, ok := row["merged_verified_sha"].(string); ok {
		oid := vocab.CommitOID(merged)
		b.MergedVerifiedSHA = &oid
	}
	if b.MergedChildren, ok = snapshotChildren(row); !ok {
		return nil, false
	}
	if b.Reviews, ok = snapshotReviews(row, len(b.MergedChildren)); !ok {
		return nil, false
	}
	gate, _ := row["gate_evidence"].(map[string]any)
	if validGate(gate, b) {
		oid, err := RefOID(state.Common, target)
		if err != nil {
			return nil, false
		}
		if oid == gate["verified_sha"] {
			sha, version := vocab.CommitOID(oid), b.ContractVersion
			b.GateVerifiedSHA, b.GateVerifiedContractVersion = &sha, &version
		}
	}
	return &b, true
}

func validGate(gate map[string]any, b worktree.BranchInstanceSnapshot) bool {
	sha, _ := gate["verified_sha"].(string)
	return sha != "" && gate["instance_id"] == b.InstanceID && gate["gate"] == b.Contract.Gate && gate["contract_version"] == b.ContractVersion
}

// Only the delegation lease authorizes the current scope. Never persist its
// mutable projection as part of the branch contract.
func StoredContract(contract worktree.BranchContract) (map[string]any, error) {
	row, err := RecordMap(contract)
	if err == nil {
		removeDelegationFields(row)
	}
	return row, err
}

func removeDelegationFields(row map[string]any) {
	for _, key := range DelegationFields() {
		delete(row, key)
	}
	if row["protect"] == nil {
		row["protect"] = []any{}
	}
}

// InstanceHistory reads timing facts for the selected instance only.
func InstanceHistory(state *State, b worktree.BranchInstanceSnapshot) (map[string]any, error) {
	return instanceHistory(state, b, SaveSnapshotOptions{})
}

// ReviewInterval keeps deterministic gate time separate from model latency.
func ReviewInterval(values map[string]any) (map[string]any, error) {
	for _, key := range []string{"started_at", "ended_at"} {
		if _, ok := values[key]; !ok {
			return nil, vocab.NewError("state", "BAD_BRANCH_SNAPSHOT", key)
		}
	}
	return reviewTiming(values), nil
}

func reviewTiming(values map[string]any) map[string]any {
	interval := map[string]any{"started_at": values["started_at"], "ended_at": values["ended_at"]}
	for _, key := range []string{"preflight_gate_ms", "review_llm_ms"} {
		if ms, ok := values[key].(int); ok && ms >= 0 {
			interval[key] = ms
		}
	}
	return interval
}

func instanceHistory(state *State, b worktree.BranchInstanceSnapshot, opts SaveSnapshotOptions) (map[string]any, error) {
	path, err := InstancePath(state, string(b.TargetRef), false)
	if err != nil {
		return nil, err
	}
	previous, err := ReadJSON(path)
	if err != nil {
		return nil, err
	}
	if opts.Replaces != "" && (previous["instance_id"] != opts.Replaces || previous["target_ref"] != string(b.TargetRef)) {
		return nil, vocab.NewError("child", "BRANCH_INSTANCE_MISMATCH", string(b.TargetRef))
	}
	times := map[string]any{}
	if previous["instance_id"] != b.InstanceID {
		times["created_at"] = UTCNow()
	} else if old, _ := previous["gate_evidence"].(map[string]any); old["instance_id"] == b.InstanceID {
		for _, key := range []string{"created_at", "ended_at", "review_times"} {
			if v, ok := old[key]; ok {
				times[key] = v
			}
		}
	}
	if opts.ReviewStartedAt != "" {
		if len(b.Reviews) == 0 {
			return nil, vocab.NewError("state", "BAD_BRANCH_SNAPSHOT", string(b.TargetRef))
		}
		interval := map[string]any{"started_at": opts.ReviewStartedAt, "ended_at": UTCNow()}
		for key, n := range map[string]*int{"preflight_gate_ms": opts.PreflightGateMS, "review_llm_ms": opts.ReviewLLMMS} {
			if n != nil {
				interval[key] = *n
			}
		}
		reviews, _ := times["review_times"].(map[string]any)
		if reviews == nil {
			reviews = map[string]any{}
		}
		reviews[b.Reviews[len(b.Reviews)-1].OutPath] = reviewTiming(interval)
		times["review_times"] = reviews
	}
	if opts.EndedAt != "" {
		times["ended_at"] = opts.EndedAt
	}
	return times, nil
}

func SaveBranchSnapshot(state *State, b worktree.BranchInstanceSnapshot, opts SaveSnapshotOptions) error {
	target := string(b.TargetRef)
	gate, err := instanceHistory(state, b, opts)
	if err != nil {
		return err
	}
	if b.Reviews == nil {
		b.Reviews = []worktree.BranchReviewRecord{}
	}
	if b.MergedChildren == nil {
		b.MergedChildren = []worktree.MergedChildRecord{}
	}
	row, err := RecordMap(b)
	if err != nil {
		return err
	}
	removeDelegationFields(row["contract"].(map[string]any))
	if b.GateVerifiedSHA != nil && *b.GateVerifiedSHA != "" {
		gate["gate"] = b.Contract.Gate
		gate["verified_sha"] = row["gate_verified_sha"]
		gate["contract_version"] = row["gate_verified_contract_version"]
	}
	delete(row, "gate_verified_sha")
	delete(row, "gate_verified_contract_version")
	gate["instance_id"] = b.InstanceID
	gate["child_wt"] = ChildPath(state, target)
	row["gate_evidence"] = gate
	path, err := InstancePath(state, target, true)
	if err != nil {
		return err
	}
	return WriteJSON(path, row)
}
