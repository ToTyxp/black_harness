package worktree_occ

import (
	"errors"
	"maps"
	"reflect"
	"slices"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

type absorption struct {
	repo    string
	state   *State
	lease   worktree.ScopeLease
	claim   AbsorbClaim
	drifted map[string]string
}

type absorbSnapshot struct {
	run       map[string]any
	validated []string
	tip       string
	protect   []string
}

func checkAbsorbPins(repo, tip string, row, attempt map[string]any) error {
	fixed, ok := row["read_pins"].([]any)
	if !ok {
		return vocab.NewError("lease", "INVALID_READ_PIN", "Expected read pins")
	}
	dynamic, err := RequirePins(attempt)
	if err != nil {
		return err
	}
	_, err = ReadPins(repo, tip, slices.Concat(fixed, dynamic))
	return err
}

func candidateMatches(run, item, row, attempt map[string]any) bool {
	return attempt["ok"] == true && attempt["lease_id"] == row["lease_id"] && attempt["generation"] == row["generation"] &&
		reflect.DeepEqual(attempt["spec"], item["spec"]) && absorbMap(attempt["budget"])["attempt_id"] == row["attempt_id"] &&
		attempt["base_sha"] == run["base_sha"] && attempt["pinned_oid"] == row["candidate_oid"]
}

func validateAbsorbCandidate(run, item, row map[string]any) error {
	attempt := Latest(item)
	mismatch := vocab.NewError("lease", "CANDIDATE_MISMATCH", item["slice_id"].(string))
	if !candidateMatches(run, item, row, attempt) {
		return mismatch
	}
	digest, err := Digest(absorbMap(attempt["turn"])["deliverables"])
	if err != nil {
		return err
	}
	if digest != row["manifest_sha256"] {
		return mismatch
	}
	return nil
}

func absorbTip(repo string, state *State, run map[string]any) (string, error) {
	target := run["target_ref"].(string)
	tip, err := RefOID(repo, target)
	if err != nil {
		return "", err
	}
	if tip == "" {
		return "", vocab.NewError("lease", "BRANCH_CAS_FAILED", target)
	}
	if prior := absorbMap(run["partial_landed"]); len(prior) > 0 {
		if err := RequireLandingAncestor(repo, prior["landed_oid"].(string), tip); err != nil {
			return "", err
		}
	} else {
		ok, err := Ancestor(repo, run["base_sha"].(string), tip)
		if err != nil {
			return "", err
		}
		if !ok {
			return "", vocab.NewError("lease", "BRANCH_CAS_FAILED", target)
		}
	}
	return verifyAbsorbCheckout(repo, state, run, tip)
}

func verifyAbsorbCheckout(repo string, state *State, run map[string]any, tip string) (string, error) {
	target := run["target_ref"].(string)
	child, err := RegisteredChild(repo, state, target)
	if err != nil {
		return "", err
	}
	if child == "" || child != run["child_wt"] {
		return "", vocab.NewError("lease", "WORKTREE_MISMATCH", target)
	}
	return tip, nil
}

// Validation may settle a drifted lease immediately. Such a slice must not
// be published with the prefix verified before it drifted.
func (a absorption) validate(run, item, row map[string]any) (string, []string, error) {
	sid := item["slice_id"].(string)
	if row["state"] != "SUBMITTED" {
		return "", nil, absorbMismatch(sid)
	}
	b, err := CheckInstance(a.state, run["target_ref"].(string), run["instance_id"].(string))
	if err != nil {
		return "", nil, err
	}
	protect, err := PublicationProtection(run, b)
	if err != nil {
		return "", nil, err
	}
	if err := validateAbsorbCandidate(run, item, row); err != nil {
		return "", nil, err
	}
	tip, err := absorbTip(a.repo, a.state, run)
	if err != nil {
		return "", nil, err
	}
	attempt := Latest(item)
	if _, err = Owner(item, attempt, run); err == nil {
		err = checkAbsorbPins(a.repo, tip, row, attempt)
	}
	if err != nil {
		var problem *vocab.BbxError
		if !errors.As(err, &problem) || problem.Code != "API_PIN_DRIFT" && problem.Code != "CANDIDATE_REBUILD_REQUIRED" {
			return "", nil, err
		}
		Transition(row, "ESCALATED", problem.Code, nil)
		item["reported"] = false
		_, err = SaveRun(a.state, run)
		a.drifted[sid] = row["lease_id"].(string)
		return "", nil, err
	}
	return tip, protect, nil
}

func priorObligations(run map[string]any) ([]GroupObligation, map[GroupProof]bool) {
	prior := absorbMap(run["partial_landed"])
	heads := absorbMap(prior["slice_heads"])
	var obligations []GroupObligation
	passed := map[GroupProof]bool{}
	for _, cmd := range publicationIDs(prior["verified_prior_commands"]) {
		passed[GroupProof{prior["landed_oid"].(string), cmd}] = true
	}
	if check := absorbMap(prior["verify"]); check["ok"] == true {
		passed[GroupProof{prior["landed_oid"].(string), check["command"].(string)}] = true
	}
	for _, sid := range publicationIDs(run["planned_slices"]) {
		head, found := heads[sid]
		if !found {
			continue
		}
		item := absorbSlice(run, sid)
		var attempt map[string]any
		if absorbMap(item["lease"])["state"] == "ABSORBED" {
			attempt = Latest(item)
		} else {
			attempt = StagedRound(item)
		}
		obligations = append(obligations, GroupObligation{sid, absorbMap(attempt["spec"])["verify_cmd"].(string)})
		if check := absorbMap(attempt["join_verify"]); check["ok"] == true {
			oid, ok := attempt["group_landed_oid"].(string)
			if !ok {
				oid = head.(string)
			}
			passed[GroupProof{oid, check["command"].(string)}] = true
		}
	}
	return obligations, passed
}

func preparedAbsorption(run map[string]any, tip string, group []GroupCandidate, results, failure map[string]any) map[string]any {
	prior := absorbMap(run["partial_landed"])
	heads := map[string]any{}
	maps.Copy(heads, absorbMap(prior["slice_heads"]))
	previous, _ := prior["commit_map"].([]any)
	commits := slices.Clone(previous)
	ids := make([]any, 0, len(group))
	for _, c := range group {
		heads[c.SliceID] = c.LandedOID
		ids = append(ids, c.LeaseID)
		commits = append(commits, map[string]any{"slice_id": c.SliceID, "source_oid": c.SourceOID, "landed_oid": c.LandedOID})
	}
	last := group[len(group)-1]
	record := map[string]any{"current_tip": tip, "target_ref": run["target_ref"], "landed_oid": last.LandedOID,
		"slice_heads": heads, "partial": len(heads) < len(absorbMap(run["slices"])), "advanced": true, "commit_map": commits, "verify": results[last.SliceID]}
	if failure != nil {
		record["first_failure"] = failure
	} else if len(group) == 1 {
		record["lease_id"] = last.LeaseID
		return record
	}
	record["mode"], record["lease_ids"], record["group_verifies"] = "absorb_group", ids, results
	return record
}

type groupFailure struct {
	sid, reason         string
	verify, attribution map[string]any
}

func importedMatches(repo, runID, sid string, row map[string]any) error {
	oid, err := RefOID(repo, ImportedRef(runID, sid))
	if err != nil {
		return err
	}
	if oid != row["candidate_oid"] {
		return vocab.NewError("lease", "CANDIDATE_MISMATCH", sid)
	}
	return nil
}

func replayAbsorption(repo string, s absorbSnapshot) ([]GroupCandidate, *groupFailure, error) {
	run := s.run
	id := run["run_id"].(string)
	for _, sid := range s.validated {
		item := absorbSlice(run, sid)
		if err := importedMatches(repo, id, sid, absorbMap(item["lease"])); err != nil {
			return nil, nil, err
		}
		if _, err := AuditCandidate(repo, run, item, Latest(item)); err != nil {
			return nil, nil, err
		}
	}
	tip := s.tip
	var replayed []GroupCandidate
	for _, sid := range s.validated {
		candidate, err := replayAbsorbMember(repo, s, tip, sid)
		if err != nil {
			var failure *vocab.BbxError
			if !errors.As(err, &failure) || !slices.Contains([]string{"BATCH_CONFLICT", "EMPTY_DELTA", "API_PIN_DRIFT"}, failure.Code) {
				return nil, nil, err
			}
			return replayed, &groupFailure{sid: sid, reason: failure.Code}, nil
		}
		tip = candidate.LandedOID
		replayed = append(replayed, candidate)
	}
	return replayed, nil, nil
}

func replayAbsorbMember(repo string, s absorbSnapshot, tip, sid string) (GroupCandidate, error) {
	item := absorbSlice(s.run, sid)
	row, attempt := absorbMap(item["lease"]), Latest(item)
	if tip != s.tip {
		if err := checkAbsorbPins(repo, tip, row, attempt); err != nil {
			return GroupCandidate{}, err
		}
	}
	source := row["candidate_oid"].(string)
	spec := absorbMap(attempt["spec"])
	scope := absorbMap(spec["scope"])
	merged, err := Replay(repo, tip, s.run["base_sha"].(string), source, scope)
	if err != nil {
		return GroupCandidate{}, err
	}
	return GroupCandidate{SliceID: sid, LeaseID: row["lease_id"].(string), SourceOID: source, Ref: ImportedRef(s.run["run_id"].(string), sid),
		VerifyCmd: spec["verify_cmd"].(string), Scope: scope, LandedOID: merged, LocalOK: absorbMap(attempt["local_verify"])["ok"] == true}, nil
}
