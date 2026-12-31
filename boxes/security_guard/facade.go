package securityguard

import "bbx-go/contracts/ports/guard"

// SecurityGuard is stateless. Each operation receives only the host evidence,
// lookup port or frozen turn required by its public contract.
type SecurityGuard struct{}

func New() guard.SecurityGuardPort { return SecurityGuard{} }

func (SecurityGuard) Authenticate(req guard.HostToolRequest) (guard.SessionIdentity, error) {
	return Authenticate(req), nil
}

func (SecurityGuard) EvaluateHostTool(req guard.HostToolRequest, binding guard.BranchBindingLookup) (guard.GuardVerdict, error) {
	return EvaluateHostTool(req, binding)
}

func (SecurityGuard) InspectCodexTool(req guard.HostToolRequest, subagent bool, binding guard.BranchBindingLookup) (guard.GuardVerdict, error) {
	return InspectCodexTool(req, subagent, binding)
}

func (SecurityGuard) ValidateVerifyCommand(command, cwd string) (*string, error) {
	return ValidateVerifyCommand(command, cwd), nil
}

func (SecurityGuard) ValidateBBXPaths(command string, args map[string]any, cwd string, childWT *string, reviewArchive bool) (*string, error) {
	return ValidateBBXPaths(command, args, cwd, childWT, reviewArchive), nil
}

func (SecurityGuard) ClassifyBBXCommand(command, cwd string) (*guard.ExtractedBbxCommand, error) {
	return ClassifyBBXCommand(command, cwd), nil
}

func (SecurityGuard) EvaluateRPCApproval(req guard.RPCApprovalRequest) (guard.RPCApprovalDecision, error) {
	return EvaluateRPCApproval(req), nil
}

func (SecurityGuard) CheckGitFence(repoGit string) error { return CheckGitFence(repoGit) }

func (SecurityGuard) WorkerSeatbeltDeniedPaths(configDir, home *string) (map[string]struct{}, error) {
	return WorkerSeatbeltDeniedPaths(configDir, home)
}

func (SecurityGuard) ResolveTurnSandbox(req guard.TurnSandboxRequest) (guard.TurnSandboxPolicy, error) {
	return ResolveTurnSandbox(req)
}
