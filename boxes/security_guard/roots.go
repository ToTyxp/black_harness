package securityguard

import (
	"slices"

	"bbx-go/contracts/policies/guardpolicy"
	"bbx-go/contracts/ports/guard"
	"bbx-go/contracts/primitives/pathrules"
)

const SliceWorktreeWriteDeny = "BBX slice worktrees are read-only for the coordinator and squad leads. Use bbx run, bbx recast, or bbx gc, and edit only child_wt (children/)."

func CredentialRoots() []string {
	return slices.Clone(guardpolicy.GetGuardPolicy().Paths.CredentialRoots)
}
func CodexSensitivePaths() []string {
	return slices.Clone(guardpolicy.GetGuardPolicy().Paths.CodexSensitivePaths)
}
func WorkerReadonlyRoots() []string {
	return slices.Clone(guardpolicy.GetGuardPolicy().Paths.WorkerReadonlyRoots)
}

type BranchWriteScope struct {
	Role     guard.SubagentRole
	Protect  []string
	Allowed  pathrules.Scope
	Reserved []pathrules.Scope
}

func DefaultBranchWriteScope() BranchWriteScope {
	return BranchWriteScope{Role: guard.RoleSquadLead}
}

// ProtectedPaths binds a policy to one checkout or host request.
type ProtectedPaths struct {
	Home                  string
	Roots                 map[string]struct{}
	Checkout              string
	ReadonlyRoots         map[string]struct{}
	ProtectSliceWorktrees bool
	Host                  bool
	RequireDirectBBX      bool
	Turn                  *guard.TurnSandboxPolicy
	Scratch               []string
	DeniedSubpaths        [][]string
}
