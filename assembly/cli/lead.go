package cli

import (
	"cmp"
	"errors"
	"fmt"
	"maps"
	"sync"

	"bbx-go/assembly/container"
	"bbx-go/contracts/cli/grammar"
	"bbx-go/contracts/ports/lead"
	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/primitives/jsonstrict"
	"bbx-go/vocab"
)

// The binding phase pins the runtime. The relay must be free to wait for a
// report after the writer is closed, even when dispatch later returns an error.
func dispatchLead(rt *container.RuntimeContainer, args grammar.Namespace) (branch worktree.BranchInstanceSnapshot, reply lead.LeadReply, err error) {
	writer, err := container.OpenOCCWriter(rt.ConfigDir, rt.SnapshotRoot)
	if err != nil {
		return branch, reply, err
	}
	closeWriter := sync.OnceValue(func() error {
		if writer == nil {
			return nil
		}
		return writer.Close()
	})
	defer func() { err = cmp.Or(err, closeWriter()) }()
	branch, err = rt.OCC.ActiveBranch(Text(args, "repo"), Text(args, "branch"))
	if err != nil {
		return branch, reply, err
	}
	reply, err = rt.Relay.Dispatch(Text(args, "lead_repo"), branch, Text(args, "tier"), OptionalText(args, "conversation"), OptionalText(args, "action"), closeWriter)
	return branch, reply, err
}

func leadMetadata(b worktree.BranchInstanceSnapshot, reply lead.LeadReply, tier string) map[string]any {
	usage := map[string]any{}
	for _, entry := range reply.Usage {
		usage[entry.Name] = entry.Count
	}
	return map[string]any{
		"branch": vocab.ShortBranchName(b.TargetRef), "instance_id": b.InstanceID, "contract_version": b.ContractVersion,
		"conversation": reply.Conversation, "recipient": reply.Recipient, "tier": tier,
		"relay_usage": usage, "relay_duration_ms": reply.DurationMS,
	}
}

func leadFailure(code, message string, details map[string]any) *vocab.BbxError {
	err := vocab.NewError("lead", code, message)
	err.Details = details
	return err
}

func reportsVerifiedTrunk(report map[string]any, sha string) bool {
	return report["review_verdict"] == "PASS" && report["intent_aligned"] == true && report["reviewed_sha"] == sha
}

func leadReportError(v any) bool {
	switch x := v.(type) {
	case []any:
		return len(x) > 0
	case map[string]any:
		return len(x) > 0
	}
	return v != nil && v != "" && v != false && v != 0 && v != float64(0)
}

// The stored base selects the verification rules. A report cannot opt into
// the child-branch path by claiming a different base.
func checkedLead(rt *container.RuntimeContainer, repo string, b worktree.BranchInstanceSnapshot, metadata, report map[string]any) (map[string]any, error) {
	branch := vocab.ShortBranchName(b.TargetRef)
	details := maps.Clone(metadata)
	details["report"] = report
	if leadReportError(report["error"]) {
		return nil, leadFailure("LEAD_BLOCKED", fmt.Sprint(report["error"]), details)
	}
	if report["branch"] != branch {
		return nil, leadFailure("LEAD_BRANCH_MISMATCH", branch, metadata)
	}
	sha, _ := report["verified_sha"].(string)
	trunk := b.Contract.BaseRef == vocab.MainRef
	if sha == "" || trunk && !reportsVerifiedTrunk(report, sha) {
		return nil, leadFailure("LEAD_NOT_VERIFIED", branch, details)
	}
	if report["base_ref"] != b.Contract.BaseRef {
		return nil, leadFailure("LEAD_BASE_MISMATCH", branch, metadata)
	}
	review, err := rt.OCC.VerifiedDelivery(repo, b, sha)
	if err != nil {
		var domain *vocab.BbxError
		if errors.As(err, &domain) {
			if domain.Details == nil {
				domain.Details = map[string]any{}
			}
			maps.Copy(domain.Details, metadata)
		}
		return nil, err
	}
	if trunk && review == nil {
		return nil, leadFailure("LEAD_NOT_VERIFIED", branch, details)
	}
	details["ok"], details["verified_sha"] = true, sha
	if !trunk {
		return details, nil
	}
	if string(review.BaseRef) != b.Contract.BaseRef || report["base_sha"] != string(review.MainBaseSHA) {
		return nil, leadFailure("LEAD_BASE_MISMATCH", branch, metadata)
	}
	details["verified_sha"] = string(review.ReviewedSHA)
	details["review"], err = AsDict(review)
	return details, err
}

func HandleLead(rt *container.RuntimeContainer, args grammar.Namespace) (map[string]any, int, error) {
	repo := Text(args, "repo")
	if err := CheckHostPaths(rt, "lead", map[string]any{"repo": repo}); err != nil {
		return nil, 1, err
	}
	b, reply, err := dispatchLead(rt, args)
	if err != nil {
		return nil, 1, err
	}
	value, err := jsonstrict.Decode([]byte(reply.ReportJSON))
	if err != nil {
		return nil, 1, err
	}
	report, ok := value.(map[string]any)
	if !ok {
		return nil, 1, errors.New("Expected lead report object")
	}
	payload, err := checkedLead(rt, repo, b, leadMetadata(b, reply, Text(args, "tier")), report)
	if err != nil {
		return nil, 1, err
	}
	return payload, 0, nil
}
