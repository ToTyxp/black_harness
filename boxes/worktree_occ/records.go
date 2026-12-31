package worktree_occ

import (
	"errors"
	"io/fs"
	"maps"
	"os"
	"path/filepath"
	"slices"
	"strings"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/ports/worktree/snapshot"
	"bbx-go/contracts/primitives/pathrules"
	"bbx-go/vocab"
)

type InstanceRecord struct {
	Record   map[string]any
	Contract worktree.BranchContract
	Lease    *worktree.DelegationLease
}

func validDelegationGeneration(lease worktree.DelegationLease) bool {
	switch lease.State {
	case worktree.DelegationActive, worktree.DelegationAbsorbed:
		return lease.Generation == 1
	case worktree.DelegationEscalated, worktree.DelegationAborted:
		return lease.Generation == 2
	}
	return false
}

func DecodeDelegation(record map[string]any) (worktree.DelegationLease, error) {
	var lease worktree.DelegationLease
	for _, key := range []string{"delegation_id", "parent_branch", "parent_instance_id", "parent_contract_version", "child_branch", "child_instance_id", "base_sha", "generation", "state", "write_scope", "protect", "dirty_paths", "read_pins"} {
		if record[key] == nil {
			return lease, vocab.NewError("state", "BAD_DELEGATION", "Missing "+key)
		}
	}
	if err := DecodeRecord(record, &lease); err != nil || len(lease.WriteScope) == 0 || !validDelegationGeneration(lease) {
		return worktree.DelegationLease{}, vocab.NewError("state", "BAD_DELEGATION", "Invalid delegation")
	}
	if _, err := pathrules.CompileScope(lease.WriteScope, false); err != nil {
		return worktree.DelegationLease{}, vocab.NewError("state", "BAD_DELEGATION", err.Error())
	}
	if _, err := pathrules.ScopePatterns(lease.Protect); err != nil {
		return worktree.DelegationLease{}, vocab.NewError("state", "BAD_DELEGATION", err.Error())
	}
	return lease, nil
}

func ReadDelegation(state *State, key string) (worktree.DelegationLease, error) {
	path, err := DelegationPath(state, key, false)
	if err != nil {
		return worktree.DelegationLease{}, err
	}
	record, err := ReadJSON(path)
	if err != nil {
		return worktree.DelegationLease{}, err
	}
	if record == nil {
		return worktree.DelegationLease{}, vocab.NewError("delegate", "DELEGATION_NOT_FOUND", key)
	}
	lease, err := DecodeDelegation(record)
	if err == nil && lease.DelegationID != key {
		return worktree.DelegationLease{}, vocab.NewError("delegate", "DELEGATION_MISMATCH", key)
	}
	return lease, err
}

func EffectiveDelegations(state *State) ([]worktree.DelegationLease, error) {
	keys, err := state.EffectiveKeys(vocab.DelegationsSubdir)
	if err != nil {
		return nil, err
	}
	leases := make([]worktree.DelegationLease, 0, len(keys))
	for _, key := range keys {
		lease, err := ReadDelegation(state, key)
		if err != nil {
			return nil, err
		}
		leases = append(leases, lease)
	}
	return leases, nil
}

func ForParent(state *State, target string) ([]worktree.DelegationLease, error) {
	leases, err := EffectiveDelegations(state)
	branch := vocab.ShortBranchName(target)
	return slices.DeleteFunc(leases, func(lease worktree.DelegationLease) bool {
		return lease.ParentBranch != branch
	}), err
}

// ArchivedBinding recognizes only a hard link to the exact sealed snapshot.
func ArchivedBinding(path, archive string) (bool, error) {
	sealed, err := os.Lstat(archive)
	if errors.Is(err, fs.ErrNotExist) {
		return false, nil
	}
	if err != nil || !sealed.Mode().IsRegular() {
		return false, err
	}
	current, err := os.Lstat(path)
	if errors.Is(err, fs.ErrNotExist) {
		return false, nil
	}
	return err == nil && os.SameFile(sealed, current), err
}

func boundLease(state *State, target, identity string, contract worktree.BranchContract) (worktree.DelegationLease, error) {
	lease, err := ReadDelegation(state, DelegationID(identity))
	if err != nil {
		return worktree.DelegationLease{}, err
	}
	if !vocab.IsOrdinaryBranch(lease.ParentBranch) || lease.ChildInstanceID != identity ||
		vocab.HeadsPrefix+lease.ChildBranch != target || vocab.HeadsPrefix+lease.ParentBranch != contract.BaseRef ||
		!strings.HasPrefix(lease.ChildBranch, lease.ParentBranch+vocab.DelegationBranchSep) ||
		lease.Gate != contract.Gate || !slices.Equal(lease.Protect, contract.Protect) {
		return worktree.DelegationLease{}, vocab.NewError("delegate", "DELEGATION_MISMATCH", target)
	}
	return lease, nil
}

func InstanceLease(state *State, target, identity string, contract worktree.BranchContract) (*worktree.DelegationLease, error) {
	delegated := !vocab.IsOrdinaryBranch(target)
	if delegated != strings.HasPrefix(identity, childInstancePrefix) {
		return nil, vocab.NewError("delegate", "DELEGATION_MISMATCH", target)
	}
	if !delegated {
		return nil, nil
	}
	lease, err := boundLease(state, target, identity, contract)
	if err != nil {
		return nil, err
	}
	return &lease, nil
}

func RestoreContract(contract worktree.BranchContract, lease *worktree.DelegationLease) worktree.BranchContract {
	if lease != nil {
		id := lease.DelegationID
		contract.DelegationID = &id
		contract.DelegationDepth = 1
		contract.AllowedScope = slices.Clone(lease.WriteScope)
	}
	return contract
}

func ForChild(state *State, snapshot worktree.BranchInstanceSnapshot) (worktree.DelegationLease, error) {
	target := string(snapshot.TargetRef)
	contract := snapshot.Contract
	if contract.DelegationID == nil || *contract.DelegationID == "" {
		return worktree.DelegationLease{}, vocab.NewError("delegate", "DELEGATION_NOT_FOUND", target)
	}
	lease, err := boundLease(state, target, snapshot.InstanceID, contract)
	if err == nil && (contract.DelegationDepth != 1 || *contract.DelegationID != lease.DelegationID) {
		return worktree.DelegationLease{}, vocab.NewError("delegate", "DELEGATION_MISMATCH", target)
	}
	return lease, err
}

func DelegationFields() []string {
	return []string{"delegation_id", "delegation_depth", "allowed_scope"}
}

func storedBranchContract(record map[string]any, target string) (worktree.BranchContract, error) {
	contract := snapshot.DefaultBranchContract()
	raw, _ := record["contract"].(map[string]any)
	if raw == nil && record["contract"] != nil || !vocab.IsOrdinaryBranch(target) && len(raw) == 0 {
		return contract, errors.New("Invalid branch contract")
	}
	for _, key := range DelegationFields() {
		_, nested := raw[key]
		if _, outer := record[key]; outer || nested {
			return contract, errors.New("Invalid delegation snapshot")
		}
	}
	if err := DecodeRecord(raw, &contract); err != nil {
		return contract, err
	}
	base, err := NormalizeBaseRef(contract.BaseRef)
	if err != nil || base != contract.BaseRef {
		return contract, errors.New("Invalid branch instance base")
	}
	contract.Protect, err = pathrules.ScopePatterns(contract.Protect)
	if err != nil {
		return contract, err
	}
	return contract, ValidateContract(contract)
}

func validInstanceID(id string) bool {
	return id != "" && id != "." && id != ".." && filepath.Base(id) == id && !strings.ContainsRune(id, 0)
}

// ReadInstance reads only branch identity and lease facts. It never consults Git
// or evaluates the review evidence owned by the snapshot reader.
func ReadInstance(state *State, path string, unsealedOnly bool) (*InstanceRecord, error) {
	record, err := ReadJSON(path)
	if err != nil || record == nil || unsealedOnly && record["merged_verified_sha"] != nil && record["merged_verified_sha"] != "" {
		return nil, err
	}
	bad := vocab.NewError("state", "BAD_BRANCH_SNAPSHOT", path)
	branch, _ := record["target_ref"].(string)
	target, err := ChildRef(branch)
	identity, _ := record["instance_id"].(string)
	if err != nil || branch != target || !validInstanceID(identity) {
		return nil, bad
	}
	if value, exists := record["coordinator"]; exists && !validCoordinator(value) {
		return nil, bad
	}
	contract, err := storedBranchContract(record, target)
	if err != nil {
		return nil, bad
	}
	expected, err := InstancePath(state, target, false)
	if err != nil || path != expected {
		return nil, bad
	}
	lease, err := InstanceLease(state, target, identity, contract)
	if err != nil {
		return nil, bad
	}
	return &InstanceRecord{record, RestoreContract(contract, lease), lease}, nil
}

func instanceRecord(state *State, target string, unsealedOnly bool) (*InstanceRecord, error) {
	path, err := InstancePath(state, target, false)
	if err != nil {
		return nil, err
	}
	return ReadInstance(state, path, unsealedOnly)
}

func Instance(state *State, target string) (string, error) {
	data, err := instanceRecord(state, target, false)
	if data == nil {
		return "", err
	}
	return data.Record["instance_id"].(string), nil
}

func Lookup(state *State, target string) (*worktree.DelegationLease, error) {
	data, err := instanceRecord(state, target, false)
	if err != nil {
		return nil, err
	}
	if data == nil || data.Lease == nil {
		return nil, vocab.NewError("delegate", "DELEGATION_NOT_FOUND", target)
	}
	return data.Lease, nil
}

func RequireActiveBranch(state *State, target string, run map[string]any, scope []string) (*worktree.DelegationLease, error) {
	if _, delegated := run["delegation_generation"]; vocab.IsOrdinaryBranch(target) && !delegated {
		return nil, nil
	}
	lease, err := Lookup(state, target)
	if err != nil {
		return nil, err
	}
	if lease.State != worktree.DelegationActive || run != nil && (run["instance_id"] != lease.ChildInstanceID || run["delegation_generation"] != lease.Generation) {
		return nil, vocab.NewError("delegate", "DELEGATION_REVOKED", target)
	}
	if scope != nil {
		covers, err := CoversDelegationScope(scope, lease.WriteScope)
		if err != nil {
			return nil, err
		}
		if !covers {
			return nil, vocab.NewError("delegate", "OUTSIDE_DELEGATION_SCOPE", target)
		}
	}
	return lease, nil
}

func deputyBindings(state *State, target string) (map[string]worktree.DelegationLease, error) {
	bindings := map[string]worktree.DelegationLease{}
	dir, err := state.Subdir(vocab.DelegationBranchesSubdir, false)
	if err != nil {
		return nil, err
	}
	if _, err = os.Stat(dir); errors.Is(err, fs.ErrNotExist) {
		return bindings, nil
	}
	parent, err := instanceRecord(state, target, true)
	if parent == nil {
		return bindings, err
	}
	archive, err := state.Archive(vocab.DelegationBranchesSubdir, false)
	if err != nil {
		return nil, err
	}
	refs, err := Line(state.Common, "for-each-ref", "--format=%(refname)", "--", target+vocab.DelegationBranchSep+"*")
	if err != nil {
		return nil, err
	}
	return loadDeputies(state, archive, strings.Fields(refs))
}

func loadDeputies(state *State, archive string, refs []string) (map[string]worktree.DelegationLease, error) {
	bindings := map[string]worktree.DelegationLease{}
	for _, ref := range refs {
		path, err := InstancePath(state, ref, false)
		if err != nil {
			return nil, err
		}
		sealed, err := ArchivedBinding(path, filepath.Join(archive, filepath.Base(path)))
		if err != nil {
			return nil, err
		}
		if sealed {
			continue
		}
		child, err := ReadInstance(state, path, true)
		if err != nil {
			return nil, err
		}
		if child != nil && child.Lease != nil {
			bindings[child.Lease.DelegationID] = *child.Lease
		}
	}
	return bindings, nil
}

func ActiveScopes(state *State, target string) ([][]string, error) {
	if !vocab.IsOrdinaryBranch(target) {
		return nil, nil
	}
	leases, err := deputyBindings(state, target)
	if err != nil {
		return nil, err
	}
	files, err := state.files(vocab.DelegationsSubdir, false)
	if err != nil {
		return nil, err
	}
	for key := range files {
		if _, ok := leases[key]; !ok {
			lease, err := ReadDelegation(state, key)
			if err != nil {
				return nil, err
			}
			leases[key] = lease
		}
	}
	var scopes [][]string
	for _, key := range slices.Sorted(maps.Keys(leases)) {
		lease := leases[key]
		if lease.ParentBranch == vocab.ShortBranchName(target) && lease.State == worktree.DelegationActive {
			scopes = append(scopes, lease.WriteScope)
		}
	}
	return scopes, nil
}

func validCoordinator(value any) bool {
	name, ok := value.(string)
	return ok && slices.Contains(worktree.BranchCoordinators(), name)
}
