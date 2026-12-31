package cli

import (
	"bbx-go/assembly/container"
	"bbx-go/contracts/cli/grammar"
	"bbx-go/contracts/ports/ledger"
	"bbx-go/contracts/ports/review"
)

func reviewOption[T any](value any) *T {
	if value == nil {
		return nil
	}
	typed := value.(T)
	return &typed
}

func reviewRequest(args grammar.Namespace) review.ReviewRequest {
	fields := args.Values
	protect, _ := fields["protect"].([]string)
	return review.ReviewRequest{
		Repo: fields["repo"].(string), Branch: fields["branch"].(string),
		Gate: reviewOption[string](fields["gate"]), Plan: reviewOption[string](fields["plan"]),
		PriorReview: reviewOption[string](fields["prior_review"]), Focus: reviewOption[string](fields["focus"]),
		Protect: append([]string{}, protect...), Out: reviewOption[string](fields["out"]),
		AgySession: reviewOption[string](fields["agy_session"]), Model: reviewOption[string](fields["model"]),
		Effort: reviewOption[string](fields["effort"]), MultiAgent: reviewOption[bool](fields["multi_agent"]),
	}
}

// HandleReview preserves the gate's raw exit status and nested diagnostics.
// The process boundary is responsible for normalizing the final exit code.
func HandleReview(rt *container.RuntimeContainer, args grammar.Namespace) (map[string]any, int, error) {
	request := reviewRequest(args)
	outcome, err := rt.Review.RunReview(request)
	if err != nil {
		return nil, 0, err
	}
	data := outcome.ToDict()
	if data["reason"] == "REVIEW_GATE_FAILED" {
		gate := data["gate_result"].(map[string]any)
		event := ledger.NewFactEventInput("bbx_cli", "verify_failed", outcome.ExitCode)
		event.IsAnomaly, event.AnomalyType = true, "VERIFY_CMD_FAILED"
		event.Repo, event.Workspace = request.Repo, request.Repo
		event.RawDiag = "REVIEW_GATE_FAILED"
		event.Metrics = map[string]any{"instance_id": data["instance_id"], "gate_reason": gate["reason"]}
		if id, _ := container.SafeAppendEvent(rt.Ledger, event); id != "" {
			data["preflight_event_id"] = id
		}
	}
	return data, outcome.ExitCode, nil
}
