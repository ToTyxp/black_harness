package reviewengine

import (
	"slices"
	"strings"
	"testing"

	"bbx-go/contracts/policies/reviewpolicy"
	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

func pinnedHistory(r worktree.BranchReviewSnapshot) worktree.BranchReviewSnapshot {
	prior := vocab.CommitOID(strings.Repeat("b", 40))
	row := worktree.BranchReviewRecord{Round: 1, ReviewedSHA: prior, MainBaseSHA: r.MainBaseSHA, ContractVersion: r.ContractVersion, BaseRef: r.BaseRef,
		ReviewMode: ptr(trunkFinal), IntentAligned: true, FrozenObjectiveReviewed: true, Verdict: "PASS"}
	r.Reviews = []worktree.BranchReviewRecord{row}
	r.IncrementalAncestorValid = true
	r.IncrementalChangedFiles = []string{"a.py"}
	r.PriorReviewedSHA = &prior
	r.MergeBaseSHA = ptr(r.MainBaseSHA)
	r.PriorMergeBaseSHA = ptr(r.MainBaseSHA)
	return r
}

func synchronized(r worktree.BranchReviewSnapshot) worktree.BranchReviewSnapshot {
	r.MainBaseSHA = vocab.CommitOID(strings.Repeat("d", 40))
	r.MergeBaseSHA = ptr(r.MainBaseSHA)
	r.ZeroOverlapSyncProven = true
	return r
}

func routeCase(name string) (worktree.BranchReviewSnapshot, RouteOptions) {
	r := pinnedHistory(reviewSnapshot("/repo"))
	opts := RouteOptions{Frozen: true, FullSuiteVerified: true, Prior: map[string]any{"verdict": "PASS", "intent_aligned": true, "open_items": []any{"check docs"}}}
	child := mergedChild("a", "a.py")
	switch name {
	case "fresh":
		r.Reviews = nil
	case "child":
		r.Reviews = nil
		r.MergedChildren = []worktree.MergedChildRecord{child, mergedChild("b", "b.py")}
	case "missing_base":
		r.MergeBaseSHA = nil
	case "sync", "focus", "fast", "protect", "child_missing", "child_sync":
		r = synchronized(r)
		switch name {
		case "focus":
			opts.Focus = "全量复审"
		case "fast":
			opts.FullSuiteVerified = false
		case "protect":
			opts.ExtraProtect = []string{"other"}
		case "child_missing", "child_sync":
			child.ParentAfter = *r.PriorReviewedSHA
			r.MergedChildren = []worktree.MergedChildRecord{child}
			r.MergedChildrenChainValid = true
			r.PriorCoveredLandings = []vocab.CommitOID{child.ParentAfter}
			if name == "child_sync" {
				r.Reviews[0].MergedChildCount = 1
			}
		}
	}
	return r, opts
}

func TestReviewModes(t *testing.T) {
	type sample struct {
		Name, Mode string
		Prior      *vocab.CommitOID
		Multi      bool
	}
	p := reviewpolicy.GetReviewPolicy()
	for _, tc := range samples[sample](t, "review_modes") {
		r, opts := routeCase(tc.Name)
		route, err := ChooseRoute(r, p, opts)
		if err != nil || route.Mode.Name != tc.Mode || route.MultiAgent(nil, len(r.ChangedFiles)) != tc.Multi ||
			(route.PriorSHA == nil) != (tc.Prior == nil) || tc.Prior != nil && *route.PriorSHA != *tc.Prior {
			t.Errorf("%s: %+v %v", tc.Name, route, err)
		}
		if tc.Mode == gateOnly && !slices.Equal(route.CarriedItems, []string{"check docs"}) {
			t.Errorf("lost open items: %v", route.CarriedItems)
		}
	}
}

func TestReviewRoutingEvidence(t *testing.T) {
	p := reviewpolicy.GetReviewPolicy()
	check := func(r worktree.BranchReviewSnapshot, opts RouteOptions, want string) {
		t.Helper()
		route, err := ChooseRoute(r, p, opts)
		if err != nil || route.Mode.Name != want {
			t.Fatalf("got %v %v, want %s", route.Mode.Name, err, want)
		}
	}
	for _, change := range []func(*worktree.BranchReviewSnapshot, *RouteOptions){
		func(r *worktree.BranchReviewSnapshot, o *RouteOptions) { o.ForceFull = true },
		func(r *worktree.BranchReviewSnapshot, o *RouteOptions) { o.Frozen = false },
		func(r *worktree.BranchReviewSnapshot, o *RouteOptions) { o.Prior = nil },
		func(r *worktree.BranchReviewSnapshot, o *RouteOptions) { o.Prior["verdict"] = "ISSUES_FOUND" },
		func(r *worktree.BranchReviewSnapshot, o *RouteOptions) { o.Prior["intent_aligned"] = false },
		func(r *worktree.BranchReviewSnapshot, o *RouteOptions) { r.Reviews[0].ReviewMode = ptr("retired") },
		func(r *worktree.BranchReviewSnapshot, o *RouteOptions) { r.ContractVersion++ },
		func(r *worktree.BranchReviewSnapshot, o *RouteOptions) { r.Reviews[0].BaseRef = "refs/heads/other" },
		func(r *worktree.BranchReviewSnapshot, o *RouteOptions) { r.Reviews[0].PlanSHA256 = ptr("changed") },
		func(r *worktree.BranchReviewSnapshot, o *RouteOptions) { r.PlanSHA256 = ptr("changed") },
		func(r *worktree.BranchReviewSnapshot, o *RouteOptions) { r.IncrementalAncestorValid = false },
		func(r *worktree.BranchReviewSnapshot, o *RouteOptions) { r.PriorReviewedSHA = nil },
		func(r *worktree.BranchReviewSnapshot, o *RouteOptions) { r.PriorMergeBaseSHA = nil },
		func(r *worktree.BranchReviewSnapshot, o *RouteOptions) { r.PriorMergeBaseSHA = ptr(r.HeadSHA) },
	} {
		r, o := routeCase("delta")
		change(&r, &o)
		check(r, o, trunkFinal)
	}
	r, o := routeCase("child_sync")
	o.ExtraProtect = r.Contract.Protect
	r.PriorCoveredLandings = nil
	check(r, o, trunkFinal)
	r, o = routeCase("sync")
	r.ZeroOverlapSyncProven = false
	check(r, o, trunkFinal)
	r, o = routeCase("sync")
	r.Contract.BaseRef = "refs/heads/other"
	_, err := ChooseRoute(r, p, o)
	requireDomain(t, err, "SUBBRANCH_REVIEW_DISALLOWED", 2)
	r, o = routeCase("child")
	route, err := ChooseRoute(r, p, o)
	if err != nil || route.MultiAgent(ptr(false), 100) || !route.MultiAgent(ptr(true), 1) {
		t.Fatal("explicit multi-agent selection lost")
	}
	route.Children = nil
	threshold := *route.Mode.AutoMultiAgentMinFiles
	if !route.MultiAgent(nil, threshold) || route.MultiAgent(nil, threshold-1) {
		t.Fatal("file threshold drifted")
	}
}

func TestReviewInheritance(t *testing.T) {
	p := reviewpolicy.GetReviewPolicy()
	r, o := routeCase("child_sync")
	root := r.Reviews[0]
	delta := root
	delta.Round = 2
	delta.ReviewMode = ptr(incremental)
	delta.PriorReviewedSHA = ptr(root.ReviewedSHA)
	r.Reviews = append(r.Reviews, delta)
	check := func(want string) {
		t.Helper()
		route, err := ChooseRoute(r, p, o)
		if err != nil || route.Mode.Name != want {
			t.Fatalf("got %v %v, want %s", route.Mode.Name, err, want)
		}
	}
	check(gateOnly)
	r.Reviews[0].Verdict = "ISSUES_FOUND"
	check(incremental)
	r.Reviews[0].IntentAligned = false
	check(trunkFinal)
	r.Reviews[0] = root
	r.MergedChildren = append(r.MergedChildren, r.MergedChildren[0])
	check(trunkFinal)
	r, o = routeCase("sync")
	blocked := r.Reviews[0]
	blocked.ReviewedSHA = r.HeadSHA
	blocked.Verdict = "ISSUES_FOUND"
	latest := r.Reviews[0]
	latest.Round = 2
	r.Reviews = []worktree.BranchReviewRecord{blocked, latest}
	check(incremental)
	r.Reviews[0].ContractVersion--
	check(gateOnly)
	r.Reviews[1].ReviewedSHA = r.HeadSHA
	check(gateOnly)
}
