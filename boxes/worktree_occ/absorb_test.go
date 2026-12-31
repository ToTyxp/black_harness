package worktree_occ

import (
	"errors"
	"maps"
	"os"
	"path/filepath"
	"reflect"
	"slices"
	"testing"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/ports/worktree/snapshot"
	"bbx-go/contracts/primitives/runtimeenv"
)

func TestAbsorptionContract(t *testing.T) {
	fixture, err := ReadJSON("../../tests/fixtures/occabsorb.json")
	if err != nil {
		t.Fatal(err)
	}
	for _, entry := range fixture["cases"].([]any) {
		c := absorbMap(entry)
		items := map[string]any{}
		run := map[string]any{"run_id": "batch", "target_ref": "refs/heads/feat/task", "slices": items}
		var group []GroupCandidate
		results := map[string]any{}
		for _, sid := range []string{"one", "two"} {
			items[sid] = map[string]any{"lease": map[string]any{"slice_id": sid, "lease_id": "l" + sid, "state": "SUBMITTED"}}
			group = append(group, GroupCandidate{SliceID: sid, LeaseID: "l" + sid, LandedOID: "land-" + sid, SourceOID: "src-" + sid})
			results[sid] = map[string]any{}
		}
		var failure map[string]any
		if c["failure"] == true {
			group = group[:1]
			delete(results, "two")
			failure = (&groupFailure{sid: "two", reason: "BATCH_CONFLICT"}).record(run)
		}
		p := preparedAbsorption(run, "tip", group, results, failure)
		reserveAbsorbGroup(run, p, []string{"one", "two"})
		actual, err := PublicationPrefix(run, p)
		if err != nil {
			t.Fatal(err)
		}
		var rows []any
		for _, row := range actual {
			rows = append(rows, row)
		}
		if !reflect.DeepEqual(rows, c["prefix"]) {
			t.Fatalf("prefix %v want %v", actual, c)
		}
		if absorbMap(absorbSlice(run, "one")["lease"])["state"] != "UNKNOWN" || absorbSlice(run, "two")["lease"] != nil {
			t.Fatal("reservation missing")
		}
	}
}

func readyAbsorption(t *testing.T, names ...string) (absorption, map[string]any) {
	t.Helper()
	repo := candidateRepo(t)
	state := NewState(filepath.Join(repo, ".git"), filepath.Join(runtimeenv.ResolveCanonicalPath(t.TempDir()), "workspace"))
	state.ConfigDir = t.TempDir()
	t.Setenv("BBX_CACHE_DIR", t.TempDir())
	target, err := ChildRef("delivery")
	if err != nil {
		t.Fatal(err)
	}
	child, _, tip, b, err := Child(repo, state, target, snapshot.DefaultBranchContract(), "")
	if err != nil {
		t.Fatal(err)
	}
	items, manifest := map[string]any{}, map[string]any{}
	run := map[string]any{"run_id": "batch", "target_ref": target, "goal": "batch goal", "base_sha": tip, "child_wt": child, "instance_id": b.InstanceID, "contract_version": b.ContractVersion, "protect": []any{}, "slices": items, "manifest": manifest, "planned_slices": names, "partial_landed": nil, "pending_landing": nil, "pending_f3_landing": nil, "landed": nil}
	a := absorption{repo: repo, state: state, drifted: map[string]string{}}
	for _, sid := range names {
		edits := candidateCreate("src/"+sid, sid+"\n")
		_, item, attempt := candidateInputs(t, repo, edits)
		item["slice_id"], item["generation"], item["ready"] = sid, 1, true
		absorbMap(item["spec"])["verify_cmd"] = "git ls-files"
		attempt["spec"] = item["spec"]
		items[sid], manifest[sid] = item, map[string]any{}
		oid, err := Export(repo, run, item, attempt, edits, "")
		if err != nil {
			t.Fatalf("export: %#v", err)
		}
		row := NewLease(run, item, "request-"+sid, "attempt-"+sid, []worktree.ReadPin{})
		digest, err := Digest(absorbMap(attempt["turn"])["deliverables"])
		if err != nil {
			t.Fatal(err)
		}
		Transition(row, "SUBMITTED", "", map[string]any{"candidate_oid": oid, "manifest_sha256": digest})
		item["lease"], item["reported"] = row, false
		attempt["pinned_oid"], attempt["ok"], attempt["lease_id"], attempt["generation"] = oid, true, row["lease_id"], row["generation"]
		attempt["budget"] = map[string]any{"attempt_id": row["attempt_id"]}
		if _, err := AuditCandidate(repo, run, item, attempt); err != nil {
			t.Fatalf("audit: %#v", err)
		}
		if err := PublishRef(repo, ImportedRef("batch", sid), oid); err != nil {
			t.Fatal(err)
		}
		if a.lease.LeaseID == "" {
			a.lease, err = Projected(row)
			if err != nil {
				t.Fatal(err)
			}
		}
	}
	if _, err := SaveRun(state, run); err != nil {
		t.Fatal(err)
	}
	a.claim = func(run map[string]any, selected map[string]bool, persist bool) (*worktree.ScopeLease, error) {
		if !selected[a.lease.SliceID] {
			return nil, nil
		}
		row := absorbMap(absorbSlice(run, a.lease.SliceID)["lease"])
		lease, err := Projected(row)
		return &lease, err
	}
	return a, run
}

func TestAbsorptionPublication(t *testing.T) {
	a, run := readyAbsorption(t, "one", "two")
	got, err := Absorb(a.repo, a.state, a.lease, a.claim)
	if err != nil {
		t.Fatalf("absorb: %#v", err)
	}
	if got["state"] != "ABSORBED" || got["lease_id"] != a.lease.LeaseID {
		t.Fatalf("receipt %+v", got)
	}
	saved, err := a.state.Run("batch", true)
	if err != nil {
		t.Fatal(err)
	}
	oid := gitTestLine(t, a.repo, "rev-parse", run["target_ref"].(string))
	for _, sid := range []string{"one", "two"} {
		item := absorbSlice(saved, sid)
		if absorbMap(item["lease"])["state"] != "ABSORBED" || Latest(item)["group_landed_oid"] != oid || gitTestLine(t, a.repo, "show", oid+":src/"+sid) != sid {
			t.Fatalf("group evidence %v", item)
		}
	}
	again, err := Absorb(a.repo, a.state, a.lease, a.claim)
	if err != nil {
		t.Fatal(err)
	}
	if !reflect.DeepEqual(again, got) {
		t.Errorf("receipt changed after reload: %#v, original %#v", again, got)
	}
}

func TestAbsorptionHistory(t *testing.T) {
	repo, s, run := absorbFixture(t)
	prior := singleJournal(run)
	prior["verified_prior_commands"] = []any{"older"}
	run["partial_landed"] = prior
	item := absorbSlice(run, "a")
	Transition(absorbMap(item["lease"]), "ABSORBED", "", nil)
	attempt := Latest(item)
	attempt["join_verify"] = map[string]any{"ok": true, "command": "extra"}
	obligations, passed := priorObligations(run)
	if !slices.Equal(obligations, []GroupObligation{{"a", "git ls-files"}}) || len(passed) != 3 {
		t.Fatalf("prior: %v %v", obligations, passed)
	}
	copy := maps.Clone(run)
	copy["instance_id"] = "other"
	a := absorption{repo: repo, state: s}
	if _, _, err := a.validate(copy, item, absorbMap(item["lease"])); err == nil {
		t.Error("accepted stale lease")
	}
	if err := importedMatches(filepath.Join(repo, "bad"), "job", "a", absorbMap(item["lease"])); err == nil {
		t.Error("missing repo")
	}
	if _, err := absorbTip(repo, s, run); err != nil {
		t.Fatalf("prior ancestor: %#v", err)
	}
	if _, err := absorbTip(filepath.Join(repo, "missing"), s, run); err == nil {
		t.Fatal("missing repo accepted")
	}
	bad := NewState(filepath.Join(repo, "base.txt"), t.TempDir())
	if _, _, err := lockAbsorption(bad, "job"); err == nil {
		t.Fatal("unexpected lock")
	}
	lockPath, err := s.LockPath("job", nil, true)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.Mkdir(lockPath, 0700); err != nil {
		t.Fatal(err)
	}
	if _, unlock, err := lockAbsorption(s, "job"); err == nil {
		unlock()
		t.Fatal("directory as run lock")
	}
	a.claim = func(map[string]any, map[string]bool, bool) (*worktree.ScopeLease, error) {
		return nil, os.ErrPermission
	}
	if _, _, err := a.claimTarget(run); !errors.Is(err, os.ErrPermission) {
		t.Errorf("claim failure %v", err)
	}
}

func reloadAbsorption(t *testing.T, a absorption) map[string]any {
	t.Helper()
	run, err := a.state.Run(a.lease.RunID, true)
	if err != nil {
		t.Fatal(err)
	}
	return run
}

func saveAbsorption(t *testing.T, a absorption, run map[string]any) {
	t.Helper()
	if err := a.state.SaveRun(run); err != nil {
		t.Fatal(err)
	}
}

func TestAbsorptionValidation(t *testing.T) {
	a, _ := readyAbsorption(t, "one")
	run := reloadAbsorption(t, a)
	item := absorbSlice(run, "one")
	row, attempt := absorbMap(item["lease"]), Latest(item)
	if err := checkAbsorbPins(a.repo, "", nil, nil); err == nil {
		t.Error("invalid read pins accepted")
	}
	if err := checkAbsorbPins(a.repo, "", row, nil); err == nil {
		t.Error("missing dynamic pins accepted")
	}
	attempt["ok"] = false
	_, _, err := a.validate(run, item, row)
	requireAbsorbCode(t, err, "CANDIDATE_MISMATCH")
	attempt["ok"] = true
	turn := absorbMap(attempt["turn"])
	original := turn["deliverables"]
	turn["deliverables"] = make(chan int)
	if err := validateAbsorbCandidate(run, item, row); err == nil {
		t.Error("invalid manifest accepted")
	}
	turn["deliverables"] = []any{}
	requireAbsorbCode(t, validateAbsorbCandidate(run, item, row), "CANDIDATE_MISMATCH")
	turn["deliverables"] = original
	for _, field := range []string{"instance_id", "contract_version", "child_wt"} {
		changed := maps.Clone(run)
		changed[field] = "other"
		changed["request"] = map[string]any{"request_id": "job"}
		if _, _, err := a.validate(changed, item, row); err == nil {
			t.Errorf("changed %s accepted", field)
		}
	}
	changed := maps.Clone(run)
	changed["target_ref"] = "refs/heads/feat/not-found"
	_, err = absorbTip(a.repo, a.state, changed)
	requireAbsorbCode(t, err, "BRANCH_CAS_FAILED")
	changed = maps.Clone(run)
	changed["base_sha"] = "invalid"
	if _, err := absorbTip(a.repo, a.state, changed); err == nil {
		t.Error("invalid base")
	}
	changed["base_sha"] = row["candidate_oid"]
	_, err = absorbTip(a.repo, a.state, changed)
	requireAbsorbCode(t, err, "BRANCH_CAS_FAILED")
	changed["partial_landed"] = map[string]any{"landed_oid": row["candidate_oid"]}
	if _, err := absorbTip(a.repo, a.state, changed); err == nil {
		t.Error("prior not ancestor")
	}
	if _, err := verifyAbsorbCheckout(filepath.Join(a.repo, "bad"), a.state, run, "tip"); err == nil {
		t.Error("missing checkout")
	}
	row["read_pins"] = "bad"
	_, _, err = a.validate(run, item, row)
	requireAbsorbCode(t, err, "INVALID_READ_PIN")
}

func TestAbsorptionPreparation(t *testing.T) {
	a, _ := readyAbsorption(t, "one")
	run := reloadAbsorption(t, a)
	row := absorbMap(absorbSlice(run, "one")["lease"])
	missing := a
	missing.state = NewState(filepath.Join(a.repo, "src", "before"), t.TempDir())
	if _, _, err := missing.prepare(); err == nil {
		t.Error("invalid state lock")
	}
	missing = a
	missing.lease.RunID = "else"
	if _, _, err := missing.prepare(); err == nil {
		t.Error("missing run")
	}
	if _, err := missing.recheck(absorbSnapshot{}, nil); err == nil {
		t.Error("missing run on recheck")
	}
	missing = a
	missing.lease.LeaseID = "other"
	if _, _, err := missing.prepare(); err == nil {
		t.Error("wrong target ticket")
	}
	manual := maps.Clone(run)
	manual["pending_landing"] = map[string]any{"landed_oid": run["base_sha"]}
	saveAbsorption(t, a, manual)
	_, _, err := a.prepare()
	requireAbsorbCode(t, err, "LANDING_PENDING")
	manual["pending_f3_landing"] = manual["pending_landing"]
	saveAbsorption(t, a, manual)
	if _, _, err := a.prepare(); err == nil {
		t.Error("simultaneous journals")
	}
	if _, err := a.recheck(absorbSnapshot{}, nil); err == nil {
		t.Error("simultaneous journals on recheck")
	}
	saveAbsorption(t, a, run)
	a.drifted["one"] = "other"
	if _, _, err := a.prepare(); err == nil {
		t.Fatal("stale drifted claim")
	}
	if _, err := a.recheck(absorbSnapshot{run: run}, []string{"one"}); err == nil {
		t.Fatal("drifted claim accepted")
	}
	delete(a.drifted, "one")
	item := absorbSlice(run, "one")
	lockPath, err := a.state.LockPath("batch", &a.lease.SliceID, true)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.Remove(lockPath); err != nil && !os.IsNotExist(err) {
		t.Fatal(err)
	}
	if err := os.Mkdir(lockPath, 0700); err != nil {
		t.Fatal(err)
	}
	if _, _, err := a.prepare(); err == nil {
		t.Error("blocked slice")
	}
	row["state"] = "ABORTED"
	saveAbsorption(t, a, run)
	if _, _, err := a.prepare(); err == nil {
		t.Error("blocked abort")
	}
	if err := os.Remove(lockPath); err != nil {
		t.Fatal(err)
	}
	_, _, err = a.prepare()
	requireAbsorbCode(t, err, "LEASE_MISMATCH")
	row["generation"] = 2
	saveAbsorption(t, a, run)
	if _, _, err := a.prepare(); err == nil {
		t.Fatal("wrong generation")
	}
	row["state"] = "SUBMITTED"
	saveAbsorption(t, a, run)
	if _, _, err := a.prepare(); err == nil {
		t.Error("wrong submitted generation")
	}
	row["generation"] = 1
	Latest(item)["ok"] = false
	saveAbsorption(t, a, run)
	_, _, err = a.prepare()
	requireAbsorbCode(t, err, "CANDIDATE_MISMATCH")
	Latest(item)["ok"] = true
	row["read_pins"] = []any{map[string]any{"path": "missing", "blob_oid": run["base_sha"]}}
	saveAbsorption(t, a, run)
	snap, receipt, err := a.prepare()
	if err != nil || snap != nil || receipt["state"] != "ESCALATED" || a.drifted["one"] != row["lease_id"] {
		t.Errorf("pin drift: %+v %v %v", snap, receipt, err)
	}
}

func TestAbsorptionRechecks(t *testing.T) {
	a, _ := readyAbsorption(t, "one")
	s, _, err := a.prepare()
	if err != nil {
		t.Fatal(err)
	}
	run := reloadAbsorption(t, a)
	item := absorbSlice(run, "one")
	row := absorbMap(item["lease"])
	if err := s.include("other", "different", s.protect); err == nil {
		t.Error("mixed tips accepted")
	}
	ids := []string{"one"}
	for _, landed := range []any{true, map[string]any{"landed_oid": run["base_sha"]}} {
		run["landed"] = landed
		saveAbsorption(t, a, run)
		_, err = a.recheck(*s, ids)
		requireAbsorbCode(t, err, "LEASE_MISMATCH")
	}
	run["landed"] = nil
	saveAbsorption(t, a, run)
	stale := *s
	stale.run = maps.Clone(s.run)
	stale.run["target_ref"] = "other"
	_, err = a.recheck(stale, ids)
	requireAbsorbCode(t, err, "LEASE_MISMATCH")
	row["state"] = "ABSORBED"
	saveAbsorption(t, a, run)
	if current, err := a.recheck(*s, ids); err != nil || current != nil {
		t.Error("terminal lease rechecked")
	}
	row["state"] = "SUBMITTED"
	row["lease_id"] = "other"
	saveAbsorption(t, a, run)
	if _, err := a.recheck(*s, ids); err == nil {
		t.Fatal("wrong owner accepted")
	}
	row["lease_id"] = a.lease.LeaseID
	item["reported"] = true
	saveAbsorption(t, a, run)
	_, err = a.recheck(*s, ids)
	requireAbsorbCode(t, err, "LEASE_MISMATCH")
	item["reported"] = false
	item["host_released"] = true
	saveAbsorption(t, a, run)
	if current, err := a.recheck(*s, ids); err != nil || current == nil {
		t.Fatalf("host release only: %v", err)
	}
	stale = *s
	stale.tip = "changed"
	_, err = a.recheck(stale, ids)
	requireAbsorbCode(t, err, "BRANCH_CAS_FAILED")
	gitTestLine(t, a.repo, "update-ref", "-d", ImportedRef("batch", "one"))
	_, err = a.recheck(*s, ids)
	requireAbsorbCode(t, err, "CANDIDATE_MISMATCH")
	_, _, err = a.publish(*s)
	requireAbsorbCode(t, err, "CANDIDATE_MISMATCH")
	Latest(item)["ok"] = false
	saveAbsorption(t, a, run)
	s.run = run
	_, err = a.recheck(*s, ids)
	requireAbsorbCode(t, err, "CANDIDATE_MISMATCH")
	Latest(item)["ok"] = true
	row["read_pins"] = []any{"missing"}
	saveAbsorption(t, a, run)
	if current, err := a.recheck(*s, ids); err != nil || current != nil || a.drifted["one"] == "" {
		t.Errorf("invalidated group not rebuilt: %v", err)
	}
}

func TestAbsorptionReplay(t *testing.T) {
	a, _ := readyAbsorption(t, "one", "two")
	snap, _, err := a.prepare()
	if err != nil {
		t.Fatal(err)
	}
	s := *snap
	first := absorbSlice(s.run, "one")
	second := absorbSlice(s.run, "two")
	row := absorbMap(second["lease"])
	row["read_pins"] = []any{"missing"}
	candidates, failure, err := replayAbsorption(a.repo, s)
	if err != nil || len(candidates) != 1 || failure.reason != "API_PIN_DRIFT" {
		t.Fatalf("drift %v %v", failure, err)
	}
	row["read_pins"] = []any{}
	bad := s
	bad.tip = "invalid"
	if _, _, err := replayAbsorption(a.repo, bad); err == nil {
		t.Error("invalid tip accepted")
	}
	protected := s
	protected.protect = []string{"src/**"}
	if _, _, err := evaluateAbsorption(a.repo, protected); err == nil {
		t.Error("protected files accepted")
	}
	firstAttempt := Latest(first)
	firstAttempt["base_sha"] = firstAttempt["pinned_oid"]
	if _, _, err := replayAbsorption(a.repo, s); err == nil {
		t.Fatal("invalid candidate accepted")
	}
}

func TestAbsorptionFailedCommand(t *testing.T) {
	a, _ := readyAbsorption(t, "one")
	run := reloadAbsorption(t, a)
	item := absorbSlice(run, "one")
	for _, v := range []map[string]any{item, Latest(item)} {
		absorbMap(v["spec"])["verify_cmd"] = "git rev-parse --verify refs/heads/missing"
	}
	saveAbsorption(t, a, run)
	receipt, err := Absorb(a.repo, a.state, a.lease, a.claim)
	if err != nil || receipt["state"] != "ESCALATED" || absorbMap(receipt["failure_attribution"])["failure_class"] != "interaction_failure" {
		t.Fatalf("failure evidence: %+v %v", receipt, err)
	}
}

func TestAbsorptionJournalEntry(t *testing.T) {
	repo, s, run := absorbFixture(t)
	a := absorption{repo: repo, state: s, lease: worktree.ScopeLease{RunID: "job", SliceID: "b"}}
	pending := singleJournal(run)
	run["pending_f3_landing"] = pending
	saveAbsorption(t, a, run)
	if got, err := a.recheck(absorbSnapshot{}, []string{"a"}); err != nil || got != nil {
		t.Fatalf("rechecked publication journal: %v %v", got, err)
	}
	locks := absorbLocks(t, s)
	run["pending_landing"] = pending
	if _, _, err := a.prepareLocked(run, locks); err == nil {
		t.Error("two journals accepted")
	}
	run["pending_landing"], run["pending_f3_landing"] = nil, nil
	run["partial_landed"] = pending
	Transition(absorbMap(absorbSlice(run, "a")["lease"]), "ABSORBED", "", nil)
	if snap, receipt, err := a.prepareLocked(run, locks); err != nil || snap != nil || receipt != nil {
		t.Fatalf("outstanding journal: %+v %v %v", snap, receipt, err)
	}
	if absorbMap(absorbSlice(run, "b")["lease"])["state"] != "ESCALATED" {
		t.Error("lost outstanding verdict")
	}
}

func TestAbsorptionPreparedAdvance(t *testing.T) {
	a, _ := readyAbsorption(t, "one", "two")
	snap, _, err := a.prepare()
	if err != nil {
		t.Fatal(err)
	}
	s := *snap
	s.validated = []string{"one"}
	outcome, failed, err := evaluateAbsorption(a.repo, s)
	if err != nil || failed != nil || len(outcome.Healthy) != 1 {
		t.Fatalf("probe: %+v %+v %v", outcome, failed, err)
	}
	ids := []string{"one"}
	bad := a
	bad.state = NewState(filepath.Join(a.repo, "src", "before"), t.TempDir())
	if _, _, err := bad.publishEvaluated(s, outcome, nil); err == nil {
		t.Error("bad publication lock accepted")
	}
	lock, err := a.state.LockPath("batch", &a.lease.SliceID, true)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.Remove(lock); err != nil {
		t.Fatal(err)
	}
	if err := os.Mkdir(lock, 0700); err != nil {
		t.Fatal(err)
	}
	if _, _, err := a.publishEvaluated(s, outcome, nil); err == nil {
		t.Error("bad slice lock accepted")
	}
	if err := os.Remove(lock); err != nil {
		t.Fatal(err)
	}
	changed := s
	changed.run = maps.Clone(s.run)
	changed.run["target_ref"] = "other"
	if retry, _, err := a.publishEvaluated(changed, outcome, nil); retry || err == nil {
		t.Errorf("mismatch %v %v", retry, err)
	}
	changed = s
	changed.protect = []string{"src/**"}
	if _, err := a.advance(s.run, changed, outcome, ids, nil); err == nil {
		t.Error("publication allowed protected edits")
	}
	outcome.VerifiedPriorCommands = []string{"git ls-files"}
	stale := s
	stale.tip = s.run["instance_id"].(string)
	if _, err := a.advance(s.run, stale, outcome, ids, nil); err == nil {
		t.Error("stale tip accepted")
	}
	run := reloadAbsorption(t, a)
	pending := map[string]any{"mode": "absorb_group", "anchor_lease": absorbMap(absorbSlice(run, "one")["lease"])}
	run["publication_leases"] = []any{absorbSlice(run, "two")["lease"]}
	run["pending_f3_landing"] = pending
	if _, err := a.settlePublished(run, pending, outcome.Healthy, nil); err == nil {
		t.Error("duplicate reservation accepted")
	}
	got, err := a.advance(s.run, s, outcome, ids, nil)
	if err != nil || got["state"] != "ABSORBED" {
		t.Fatalf("single commit: %v %v", got, err)
	}
}

func TestAbsorptionStagedObligations(t *testing.T) {
	run := map[string]any{"planned_slices": []any{"one"}, "partial_landed": map[string]any{"slice_heads": map[string]any{"one": "tip"}}}
	attempt := map[string]any{"round_id": "r1", "state": "finished", "pinned_oid": "tip", "spec": map[string]any{"verify_cmd": "prior"}}
	item := map[string]any{"staged_round_id": "r1", "staged_oid": "tip", "rounds": []any{attempt}}
	run["slices"] = map[string]any{"one": item}
	if StagedRound(item) == nil {
		t.Fatal("missing staged round")
	}
	prior, passed := priorObligations(run)
	if len(prior) != 1 || prior[0].Command != "prior" || len(passed) != 0 {
		t.Errorf("staged obligations %v %v", prior, passed)
	}
}
