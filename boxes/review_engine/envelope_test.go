package reviewengine

import (
	"testing"

	"bbx-go/contracts/policies/reviewpolicy"
	"bbx-go/contracts/ports/review"
)

func TestReviewEnvelope(t *testing.T) {
	type sample struct {
		Name   string
		Result map[string]any
	}
	policy := reviewpolicy.GetReviewPolicy()
	checks := review.NewReviewPreflightResult(true, map[string]any{"head_verified": true}, 0, nil)
	for _, tc := range samples[sample](t, "review_envelope") {
		r, opts := routeCase(tc.Name)
		route, err := ChooseRoute(r, policy, opts)
		if err != nil {
			t.Fatal(err)
		}
		env := BuildEnvelope(r, route, checks, "/plan", "/prior", opts.Focus, route.MultiAgent(nil, len(r.ChangedFiles)))
		r.ChangedFiles[0] = "after"
		if len(r.MergedChildren) > 0 {
			r.MergedChildren[0].ChangedFiles[0] = "after"
		}
		env.Objective()["plan"] = "other"
		env.Scope()["changed_files"].([]string)[0] = "other"
		equalWire(t, env.ToDict(), tc.Result)
	}
	r, opts := routeCase("fresh")
	r.Contract.Goal = " \t"
	route, err := ChooseRoute(r, policy, opts)
	if err != nil {
		t.Fatal(err)
	}
	env := BuildEnvelope(r, route, checks, "", "", "", false)
	if len(env.Objective()) != 1 || env.Scope()["prior_review"] != nil {
		t.Fatalf("unexpected optional inputs: %v", env.ToDict())
	}
}
