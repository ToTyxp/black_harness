package securityguard

import (
	"errors"

	"bbx-go/contracts/policies/guardpolicy"
	"bbx-go/contracts/ports/guard"
)

func ProtectedPathsForHost(home, role string) (ProtectedPaths, error) {
	p := ProtectedPaths{Home: home, Host: true, ProtectSliceWorktrees: true}
	var err error
	switch role {
	case "coordinator":
		p.Roots, err = pathSet(append(CredentialRoots(), CodexSensitivePaths()...), home)
	case "subagent", "locked":
		p.RequireDirectBBX = role == "subagent"
		p.DeniedSubpaths = guardpolicy.GetGuardPolicy().Paths.NonCoordinatorDeniedSubpaths
		p.Roots, err = WorkerSeatbeltDeniedPaths(nil, &home)
		if err == nil {
			p.ReadonlyRoots, err = WorkerReadonlyPaths(home)
		}
	default:
		return ProtectedPaths{}, errors.New("Invalid host role")
	}
	if err != nil {
		return ProtectedPaths{}, err
	}
	return p, nil
}

// ProtectedPathsForTurn detaches the policy from its issuer. Changes to a
// caller's buffers or the original approval file cannot broaden this turn.
func ProtectedPathsForTurn(home string, policy guard.TurnSandboxPolicy) (ProtectedPaths, error) {
	frozen, err := guard.NewTurnSandboxPolicy(policy)
	if err != nil {
		return ProtectedPaths{}, err
	}
	readonly, err := WorkerReadonlyPaths(home)
	if err != nil {
		return ProtectedPaths{}, err
	}
	roots := flagSet(frozen.DeniedRoots...)
	for path, access := range frozen.Filesystem {
		if access == "none" {
			roots[path] = struct{}{}
		}
		if access == "read" && Within(path, frozen.CWD) {
			readonly[path] = struct{}{}
		}
	}
	return ProtectedPaths{Home: home, Roots: roots, Checkout: frozen.CWD, ReadonlyRoots: readonly, Turn: &frozen, DeniedSubpaths: guardpolicy.GetGuardPolicy().Paths.NonCoordinatorDeniedSubpaths}, nil
}
