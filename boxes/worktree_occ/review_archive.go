package worktree_occ

import (
	"errors"
	"fmt"
	"maps"
	"os"
	"path/filepath"
	"reflect"
	"slices"
	"strings"
	"syscall"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/primitives/atomicio"
	"bbx-go/contracts/primitives/jsonstrict"
	"bbx-go/contracts/primitives/runtimeenv"
	"bbx-go/vocab"
)

func reviewStaging(archive string) string {
	return filepath.Join(filepath.Dir(archive), "."+filepath.Base(archive)+".pending")
}

func recoverReviewLinks(b worktree.BranchInstanceSnapshot) error {
	for _, record := range b.Reviews {
		path := record.OutPath
		dir := filepath.Dir(path)
		if filepath.Base(path) != fmt.Sprintf("r%d.json", record.Round) || filepath.Base(dir) != b.InstanceID || filepath.Base(filepath.Dir(dir)) != worktree.ReviewArchiveDir || runtimeenv.ResolvePath(dir) != dir {
			continue
		}
		pending := reviewStaging(path)
		staged, linked, err := reviewLinks(path)
		if err != nil {
			return err
		}
		if linked && staged.Mode().IsRegular() && staged.Sys().(*syscall.Stat_t).Nlink == 2 {
			if err := unlinkReviewStage(pending); err != nil {
				return err
			}
		}
	}
	return nil
}

func reviewLinks(archive string) (os.FileInfo, bool, error) {
	pending, err := os.Lstat(reviewStaging(archive))
	if os.IsNotExist(err) {
		return nil, false, nil
	}
	if err != nil {
		return nil, false, err
	}
	existing, err := os.Lstat(archive)
	if os.IsNotExist(err) {
		return pending, false, nil
	}
	return pending, os.SameFile(pending, existing), err
}

func unlinkReviewStage(path string) error {
	if err := syscall.Unlink(path); err != nil {
		return err
	}
	return atomicio.SyncDirectory(filepath.Dir(path))
}

func discardReviewStaging(archive string, committed bool) error {
	stage := reviewStaging(archive)
	pending, linked, err := reviewLinks(archive)
	if err != nil || pending == nil {
		return err
	}
	if !committed && linked {
		if err := syscall.Unlink(archive); err != nil {
			return err
		}
	}
	return unlinkReviewStage(stage)
}

func validReviewReport(r worktree.BranchReviewSnapshot, report map[string]any, opts worktree.CommitBranchReviewOptions) error {
	if strings.TrimSpace(r.StartedAt) == "" {
		return reviewFailure("INVALID_REVIEW_HANDLE", "Expected a review snapshot with a start time")
	}
	if report == nil {
		return reviewFailure("INVALID_REVIEW_REPORT", "Expected a JSON object")
	}
	verdict, _ := report["verdict"].(string)
	aligned, ok := report["intent_aligned"].(bool)
	if !ok || (verdict != "PASS" && verdict != "ISSUES_FOUND") {
		return reviewFailure("INVALID_REVIEW_REPORT", "Expected verdict and boolean intent_aligned")
	}
	if opts.GateOnlyRefresh && (opts.ReviewMode == nil || *opts.ReviewMode == "" || verdict != "PASS" || !aligned) {
		return reviewFailure("INVALID_REVIEW_REPORT", "Refresh requires a review mode and aligned PASS")
	}
	return nil
}

func sameReviewVersion(b *worktree.BranchInstanceSnapshot, r worktree.BranchReviewSnapshot, opts worktree.CommitBranchReviewOptions) bool {
	return b != nil && b.InstanceID == r.InstanceID && b.MergedVerifiedSHA == nil && (b.Contract.DelegationID == nil || *b.Contract.DelegationID == "") &&
		b.ContractVersion == r.ContractVersion && reflect.DeepEqual(b.Reviews, r.Reviews) &&
		(opts.PriorReviewedSHA == nil || reflect.DeepEqual(opts.PriorReviewedSHA, r.PriorReviewedSHA))
}

func compareReview(repo string, state *State, r worktree.BranchReviewSnapshot, b *worktree.BranchInstanceSnapshot, opts worktree.CommitBranchReviewOptions) error {
	target := string(r.TargetRef)
	if r.BaseRef != vocab.MainRef || (b != nil && b.Contract.BaseRef != vocab.MainRef) {
		return reviewFailure("SUBBRANCH_REVIEW_DISALLOWED", target)
	}
	conflict := reviewFailure("BRANCH_REVIEW_CAS_FAILED", target)
	if !sameReviewVersion(b, r, opts) {
		return conflict
	}
	head, headErr := RefOID(repo, target)
	base, baseErr := RefOID(repo, string(r.BaseRef))
	if err := errors.Join(headErr, baseErr); err != nil {
		return err
	}
	if head != string(r.HeadSHA) || base != string(r.MainBaseSHA) {
		return conflict
	}
	children := b.MergedChildren
	if !slices.EqualFunc(children, r.MergedChildren, sameReviewChild) {
		g := newReviewGit(repo)
		children = slices.Clone(children)
		for i, row := range children {
			children[i], _ = g.childFacts(row)
		}
		if g.err != nil {
			return g.err
		}
		if !slices.EqualFunc(children, r.MergedChildren, sameReviewChild) {
			return conflict
		}
	}
	direct, err := directBranchRuns(repo, state, *b, head)
	if err != nil {
		return err
	}
	if direct != r.HasDirectBranchRuns {
		return conflict
	}
	return nil
}

func sameReviewChild(a, b worktree.MergedChildRecord) bool {
	return a.ChildRef == b.ChildRef && a.InstanceID == b.InstanceID && a.VerifiedSHA == b.VerifiedSHA && a.ParentBefore == b.ParentBefore && a.ParentAfter == b.ParentAfter &&
		slices.Equal(a.ChangedFiles, b.ChangedFiles) && slices.Equal(a.MergeParents, b.MergeParents)
}

func archiveLocations(r worktree.BranchReviewSnapshot, opts worktree.CommitBranchReviewOptions) (string, bool, error) {
	session := r.Contract.AgySessionDir
	if session == nil || *session == "" {
		session = opts.AgySessionDir
	}
	if session != nil && *session != "" {
		return filepath.Join(*session, "scratch", worktree.ReviewArchiveDir), true, nil
	}
	path, err := runtimeenv.ResolveCacheDir(worktree.ReviewArchiveDir, nil)
	return path, false, err
}

func reviewOutputAllowed(path, archives string, history []worktree.BranchReviewRecord) bool {
	root := runtimeenv.ResolvePath(archives)
	if path == root || strings.HasPrefix(path, root+"/") {
		return false
	}
	for _, r := range history {
		if path == runtimeenv.ResolvePath(r.OutPath) {
			return false
		}
	}
	return true
}

func prepareReviewArchive(state *State, b worktree.BranchInstanceSnapshot, r worktree.BranchReviewSnapshot, opts worktree.CommitBranchReviewOptions) (path string, err error) {
	archives, session, err := archiveLocations(r, opts)
	if err == nil {
		path, err = reserveReviewArchive(state, b, r, opts, archives, session)
	}
	return path, err
}

func reserveReviewArchive(state *State, b worktree.BranchInstanceSnapshot, r worktree.BranchReviewSnapshot, opts worktree.CommitBranchReviewOptions, archives string, session bool) (string, error) {
	dir := filepath.Join(archives, b.InstanceID)
	path := filepath.Join(dir, fmt.Sprintf("r%d.json", len(b.Reviews)+1))
	var out string
	if opts.Out != nil {
		out = runtimeenv.ResolvePath(*opts.Out)
		if !reviewOutputAllowed(out, archives, b.Reviews) {
			return "", reviewFailure("REVIEW_ARCHIVE_OUTPUT_DENY", out)
		}
	}
	if opts.ValidateOutput != nil {
		if err := opts.ValidateOutput(path, true); err != nil {
			return "", err
		}
		if opts.Out != nil {
			if err := opts.ValidateOutput(out, false); err != nil {
				return "", err
			}
		}
	}
	if err := RequireClear(state, string(r.TargetRef), "review", nil); err != nil {
		return "", err
	}
	if err := reviewDirectories(archives, dir, session); err != nil {
		return "", err
	}
	if err := recoverReviewLinks(b); err != nil {
		return "", err
	}
	return path, discardReviewStaging(path, false)
}

func reviewDirectories(archives, dir string, session bool) error {
	parent := filepath.Dir(archives)
	var err error
	if session {
		_, err = Directory(parent, true)
	} else {
		err = os.MkdirAll(parent, 0700)
	}
	if err != nil {
		return err
	}
	if _, err := Directory(archives, true); err != nil {
		return err
	}
	_, err = Directory(dir, true)
	return err
}

func recordReview(r worktree.BranchReviewSnapshot, report map[string]any, path string, opts worktree.CommitBranchReviewOptions) worktree.BranchReviewRecord {
	return worktree.BranchReviewRecord{
		Round: len(r.Reviews) + 1, ContractVersion: r.ContractVersion, ReviewedSHA: r.HeadSHA, MainBaseSHA: r.MainBaseSHA, DiffStat: r.DiffStat,
		OutPath: path, Verdict: report["verdict"].(string), IntentAligned: report["intent_aligned"].(bool), BaseRefreshOnly: r.BaseRefreshOnly,
		GateOnlyRefresh: opts.GateOnlyRefresh, FrozenObjectiveReviewed: opts.GateOnlyRefresh || opts.FrozenObjectiveReviewed,
		PlanSHA256: opts.PlanSHA256, BaseRef: r.BaseRef, PriorReviewedSHA: opts.PriorReviewedSHA, ReviewMode: opts.ReviewMode, MergedChildCount: len(r.MergedChildren),
	}
}

type ReviewOutputWriter func(path, content, phase string) error

// CommitBranchReview publishes a read-only hard link and the matching record
// under one branch lock. Only remove the archive if the snapshot did not move.
func CommitBranchReview(repo string, state *State, r worktree.BranchReviewSnapshot, report map[string]any, opts worktree.CommitBranchReviewOptions, writeUserOutput ReviewOutputWriter) (record worktree.BranchReviewRecord, err error) {
	if err := validReviewReport(r, report, opts); err != nil {
		return record, err
	}
	report = maps.Clone(report)
	target := string(r.TargetRef)
	b, unlock, err := beginReview(repo, state, target)
	if err != nil {
		return record, err
	}
	defer unlock()
	if err := compareReview(repo, state, r, b, opts); err != nil {
		return record, err
	}
	archive, err := prepareReviewArchive(state, *b, r, opts)
	if err != nil {
		return record, err
	}
	result := recordReview(r, report, archive, opts)
	if err := publishReview(state, *b, r, report, result, opts, writeUserOutput); err != nil {
		current, readErr := LoadBranchSnapshot(state, target)
		if readErr != nil {
			return record, errors.Join(err, readErr)
		}
		return record, errors.Join(err, discardReviewStaging(archive, !reflect.DeepEqual(current, b)))
	}
	return result, discardReviewStaging(archive, true)
}

func planStillCurrent(plan, opening *string, opts worktree.CommitBranchReviewOptions) bool {
	return plan == nil || *plan == "" || (opts.PlanSHA256 != nil && *opts.PlanSHA256 != "" &&
		(!opts.GateOnlyRefresh || reflect.DeepEqual(opts.PlanSHA256, opening)) && reflect.DeepEqual(opts.PlanSHA256, planSHA256(plan)))
}

func publishReview(state *State, b worktree.BranchInstanceSnapshot, r worktree.BranchReviewSnapshot, report map[string]any, record worktree.BranchReviewRecord, opts worktree.CommitBranchReviewOptions, write ReviewOutputWriter) error {
	staged := reviewStaging(record.OutPath)
	if err := WriteJSON(staged, report); err != nil {
		return err
	}
	return commitStagedReview(state, b, r, report, record, opts, write)
}

func commitStagedReview(state *State, b worktree.BranchInstanceSnapshot, r worktree.BranchReviewSnapshot, report map[string]any, record worktree.BranchReviewRecord, opts worktree.CommitBranchReviewOptions, write ReviewOutputWriter) error {
	staged := reviewStaging(record.OutPath)
	if err := os.Chmod(staged, 0400); err != nil {
		return err
	}
	if !planStillCurrent(b.Contract.Plan, r.PlanSHA256, opts) {
		return reviewFailure("BRANCH_REVIEW_PLAN_CHANGED", string(r.TargetRef))
	}
	if err := os.Link(staged, record.OutPath); err != nil {
		return err
	}
	if err := atomicio.SyncDirectory(filepath.Dir(record.OutPath)); err != nil {
		return err
	}
	if opts.Out != nil {
		if err := userReviewOutput(*opts.Out, report, write); err != nil {
			return err
		}
	}
	b.Reviews = append(slices.Clone(b.Reviews), record)
	return SaveBranchSnapshot(state, b, SaveSnapshotOptions{ReviewStartedAt: r.StartedAt, PreflightGateMS: opts.PreflightGateMS, ReviewLLMMS: opts.ReviewLLMMS})
}

func userReviewOutput(path string, report map[string]any, write ReviewOutputWriter) error {
	if write == nil {
		if err := os.MkdirAll(filepath.Dir(path), 0755); err != nil {
			return err
		}
		return WriteJSON(path, report)
	}
	data, err := jsonstrict.MarshalWith(report, jsonstrict.Options{SortKeys: true, EnsureASCII: true})
	if err != nil {
		return err
	}
	return write(path, string(data)+"\n", "review")
}
