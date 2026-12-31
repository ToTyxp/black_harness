package worktree_occ

import (
	"crypto/sha256"
	"fmt"
	"math"
	"path/filepath"
	"slices"
	"strings"
	"time"

	"bbx-go/contracts/policies/modelpolicy"
	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/primitives/pathrules"
	"bbx-go/vocab"
)

const childInstancePrefix = "inst_dep_"

func UTCNow() string {
	return time.Now().UTC().Format("2006-01-02T15:04:05.000000-07:00")
}

func DelegationID(identity string) string {
	return fmt.Sprintf("%.16x", sha256.Sum256([]byte(identity)))
}

func ChildRef(branch string) (string, error) {
	if !strings.Contains(branch, "/") && branch != "HEAD" && !strings.EqualFold(branch, vocab.ShortBranchName(vocab.MainRef)) {
		branch = "feat/" + branch
	}
	target, err := vocab.ParseBranchRef(branch, true, "child")
	if err != nil {
		return "", err
	}
	if !strings.HasPrefix(string(target), vocab.HeadsPrefix+"feat/") {
		return "", vocab.NewError("child", "BAD_CHILD_BRANCH", "Child branches use feat/*")
	}
	return string(target), nil
}

func NormalizeBaseRef(base string) (string, error) {
	ref, err := vocab.ParseBranchRef(base, false, "child")
	if err != nil {
		return "", err
	}
	if ref != vocab.MainRef && !strings.HasPrefix(string(ref), vocab.HeadsPrefix+"feat/") {
		return "", vocab.NewError("child", "BAD_BASE_BRANCH", "Base branches use main or feat/*")
	}
	return string(ref), nil
}

func InstancePath(state *State, target string, create bool) (string, error) {
	name := vocab.InstancesSubdir
	if !vocab.IsOrdinaryBranch(target) {
		name = vocab.DelegationBranchesSubdir
	}
	dir, err := state.Subdir(name, create)
	if err != nil {
		return "", err
	}
	return filepath.Join(dir, fmt.Sprintf("%.12x.json", sha256.Sum256([]byte(target)))), nil
}

func DelegationPath(state *State, key string, create bool) (string, error) {
	if _, err := vocab.ParseSliceID(key, "vocab"); err != nil {
		return "", err
	}
	if !create {
		return state.RecordPath(vocab.DelegationsSubdir, key)
	}
	dir, err := state.Subdir(vocab.DelegationsSubdir, true)
	if err != nil {
		return "", err
	}
	return filepath.Join(dir, key+".json"), nil
}

func CoversDelegationScope(scope, allowed []string) (bool, error) {
	if len(scope) == 0 {
		return false, nil
	}
	outer, err := pathrules.CompileScope(allowed, false)
	if err != nil {
		return false, vocab.NewError("delegate", "INVALID_SCOPE", err.Error())
	}
	inner, err := pathrules.CompileScope(scope, false)
	if err != nil {
		return false, vocab.NewError("delegate", "INVALID_SCOPE", err.Error())
	}
	return pathrules.ScopeContains(outer, inner)
}

func ValidateContract(contract worktree.BranchContract) error {
	worker, err := modelpolicy.ResolveRoleTurnPolicy("worker", modelpolicy.Overrides{Model: contract.FrozenModel})
	if err != nil {
		return err
	}
	if contract.MaxEffort != nil && !slices.Contains(worker.AllowedEfforts, *contract.MaxEffort) {
		return fmt.Errorf("Invalid max_effort")
	}
	for _, limit := range []*vocab.Integer{contract.MaxAttempts, contract.MaxParallel} {
		if limit != nil && limit.Compare(vocab.IntegerOf(1)) < 0 {
			return fmt.Errorf("Attempt and parallel limits must be positive integers")
		}
	}
	deadline := contract.DeadlineTS
	if deadline != nil && (math.IsNaN(*deadline) || math.IsInf(*deadline, 0) || *deadline <= 0) {
		return fmt.Errorf("Invalid deadline_ts")
	}
	return nil
}
