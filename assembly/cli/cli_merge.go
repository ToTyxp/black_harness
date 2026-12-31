package cli

import (
	"time"

	"bbx-go/assembly/container"
	"bbx-go/contracts/cli/grammar"
	"bbx-go/contracts/ports/worktree"
)

// Preserve nested dispositions and distinguish false or zero from absent.
func mergePayload(receipt worktree.MergeReceipt) map[string]any {
	r := receipt.Frozen()
	data := map[string]any{
		"target_ref": string(r.TargetRef), "instance_id": r.InstanceID,
		"main_before": string(r.MainBefore), "main_after": string(r.MainAfter), "verified_sha": string(r.VerifiedSHA),
		"run_ids": append([]string{}, r.RunIDs...), "slice_dispositions": r.SliceDispositions,
		"dest_ref": string(r.DestRef), "merge_record": r.MergeRecord,
		"hotspot_advisories": append([]string{}, r.HotspotAdvisories...),
	}
	if r.ParentInstanceID != nil {
		data["parent_instance_id"] = *r.ParentInstanceID
	}
	if r.MergedChild != nil {
		data["merged_child"] = *r.MergedChild
	}
	if r.Timing != nil {
		data["timing"] = *r.Timing
	}
	if r.DelegationID != nil {
		data["delegation_id"] = *r.DelegationID
	}
	if r.DelegationGeneration != nil {
		data["delegation_generation"] = *r.DelegationGeneration
	}
	if r.Takeover != nil {
		data["takeover"] = *r.Takeover
	}
	return data
}

func HandleMergeMain(rt *container.RuntimeContainer, args grammar.Namespace) (map[string]any, int, error) {
	started := time.Now()
	v := args.Values
	repo, branch, sha := v["repo"].(string), v["branch"].(string), v["verified_sha"].(string)
	receipt, err := rt.MergeMain(repo, branch, sha, v["cleanup"].(bool), rt.ConfirmMerge)
	if err != nil {
		return nil, 0, err
	}
	data := mergePayload(receipt)
	key := container.MergeReceiptKey(repo, branch, sha)
	event := deliveryEvent("merge_main", repo, started)
	if key != "" {
		event.IdempotencyKey = &key
	}
	event.MergeTelemetry = map[string]any{"verified_sha": sha, "branch": branch}
	return deliveryResult(rt, data, event), 0, nil
}

func HandleMergeBranch(rt *container.RuntimeContainer, args grammar.Namespace) (map[string]any, int, error) {
	started := time.Now()
	v := args.Values
	repo := v["repo"].(string)
	receipt, err := rt.OCC.MergeBranch(repo, v["branch"].(string), v["verified_sha"].(string), v["cleanup"].(bool))
	if err != nil {
		return nil, 0, err
	}
	data := mergePayload(receipt)
	if receipt.MergedChild != nil {
		data["parent_after"] = string(receipt.MergedChild.ParentAfter)
	}
	return deliveryResult(rt, data, deliveryEvent("merge_branch", repo, started)), 0, nil
}
