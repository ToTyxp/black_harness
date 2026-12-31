// Package guard defines the public boundary for host, turn and Git policy decisions.
package guard

import (
	"slices"

	"bbx-go/contracts/policies/guardpolicy"
	"bbx-go/contracts/ports/worktree/snapshot"
	"bbx-go/vocab"
)

type AuthKind string
type SubagentRole string
type VerdictAction string

const (
	AuthCoordinator        AuthKind      = "coordinator"
	AuthLocked             AuthKind      = "locked"
	AuthSubagent           AuthKind      = "subagent"
	AuthUntrusted          AuthKind      = "untrusted"
	RoleSquadLead          SubagentRole  = "squad_lead"
	RoleDeputy             SubagentRole  = "deputy"
	VerdictAllow           VerdictAction = "allow"
	VerdictAbstain         VerdictAction = "abstain"
	VerdictDeny            VerdictAction = "deny"
	VerdictAsk             VerdictAction = "ask"
	VerdictForceAsk        VerdictAction = "force_ask"
	RPCCommandApproval                   = "item/commandExecution/requestApproval"
	RPCFileChangeApproval                = "item/fileChange/requestApproval"
	RPCPermissionsApproval               = "item/permissions/requestApproval"
)

func RPCApprovalMethods() []string {
	return []string{RPCCommandApproval, RPCFileChangeApproval, RPCPermissionsApproval}
}

func IsRPCApprovalMethod(method string) bool { return slices.Contains(RPCApprovalMethods(), method) }

type SubagentLock struct {
	Role         SubagentRole `json:"role"`
	Repo         string       `json:"repo"`
	Branch       string       `json:"branch"`
	Protect      []string     `json:"protect"`
	DelegationID string       `json:"delegation_id"`
	Generation   int          `json:"generation"`
	ParentBranch string       `json:"parent_branch"`
}

func NewSubagentLock(role SubagentRole) SubagentLock {
	return SubagentLock{Role: role, Protect: []string{}}
}

type BranchWorktreeStatus struct {
	ChildWT              string   `json:"child_wt"`
	Registered           bool     `json:"registered"`
	Protect              []string `json:"protect"`
	BaseRef              string   `json:"base_ref"`
	DelegationID         string   `json:"delegation_id"`
	DelegationGeneration int      `json:"delegation_generation"`
	DelegationState      string   `json:"delegation_state"`
	DelegationParentRef  string   `json:"delegation_parent_ref"`
	AllowedScope         []string `json:"allowed_scope"`
	// Preserve each lease's scope independently, including submitted and unknown workers.
	ActiveDelegationScopes [][]string `json:"active_delegation_scopes"`
	ActiveWorkerScopes     [][]string `json:"active_worker_scopes"`
}

func NewBranchWorktreeStatus(childWT string, registered bool) BranchWorktreeStatus {
	return BranchWorktreeStatus{ChildWT: childWT, Registered: registered, BaseRef: vocab.MainRef,
		Protect: []string{}, AllowedScope: []string{}, ActiveDelegationScopes: [][]string{}, ActiveWorkerScopes: [][]string{}}
}

type SlicePatch struct {
	SliceID string
	Patch   map[string]any
}

type BranchBindingLookup interface {
	ActiveBranch(repo, branch string) (snapshot.BranchInstanceSnapshot, error)
	ResolveChildWorktree(repo, branch string) (*BranchWorktreeStatus, error)
	RunMatchesBranch(repo, runID, branch string, requiredProtect []string, slicePatch *SlicePatch) (bool, error)
}

type SessionIdentity struct {
	Kind   AuthKind      `json:"kind"`
	Lock   *SubagentLock `json:"lock"`
	Reason string        `json:"reason"`
}

type HostToolRequest struct {
	ToolName       string         `json:"tool_name"`
	Args           map[string]any `json:"args"`
	CWD            string         `json:"cwd"`
	Workspace      string         `json:"workspace"`
	TranscriptPath string         `json:"transcript_path"`
	LastUserInput  string         `json:"last_user_input"`
	ConversationID string         `json:"conversation_id"`
	Subagent       bool           `json:"subagent"`
}

func NewHostToolRequest(toolName string) HostToolRequest {
	return HostToolRequest{ToolName: toolName, Args: map[string]any{}}
}

type GuardVerdict struct {
	Action   VerdictAction    `json:"action"`
	Reason   string           `json:"reason"`
	Identity *SessionIdentity `json:"identity"`
	Rule     string           `json:"rule"`
}

type ExtractedBbxCommand struct {
	Subcommand  string            `json:"subcommand"`
	Options     map[string]string `json:"options"`
	Positionals []string          `json:"positionals"`
	RepoPath    string            `json:"repo_path"`
}

func NewExtractedBbxCommand(subcommand string) ExtractedBbxCommand {
	return ExtractedBbxCommand{Subcommand: subcommand, Options: map[string]string{}, Positionals: []string{}}
}

type RPCApprovalRequest struct {
	Method        string                  `json:"method"`
	Params        map[string]any          `json:"params"`
	CWD           string                  `json:"cwd"`
	Repo          string                  `json:"repo"`
	Readonly      bool                    `json:"readonly"`
	ConfigDir     string                  `json:"config_dir"`
	Role          guardpolicy.TurnRole    `json:"role"`
	Sandbox       guardpolicy.SandboxMode `json:"sandbox"`
	TurnTmp       string                  `json:"turn_tmp"`
	SandboxPolicy *TurnSandboxPolicy      `json:"sandbox_policy"`
}

func NewRPCApprovalRequest(method string) RPCApprovalRequest {
	return RPCApprovalRequest{Method: method, Params: map[string]any{}, Readonly: true, Role: "exec", Sandbox: "readonly"}
}

type RPCApprovalDecision struct {
	Accept bool   `json:"accept"`
	Reason string `json:"reason"`
	Rule   string `json:"rule"`
}

type SecurityGuardPort interface {
	Authenticate(req HostToolRequest) (SessionIdentity, error)
	EvaluateHostTool(req HostToolRequest, branchBinding BranchBindingLookup) (GuardVerdict, error)
	// InspectCodexTool can only impose restrictions; it never grants access.
	InspectCodexTool(req HostToolRequest, subagent bool, branchBinding BranchBindingLookup) (GuardVerdict, error)
	ValidateVerifyCommand(command, cwd string) (*string, error)
	ValidateBBXPaths(subcommand string, args map[string]any, cwd string, childWT *string, reviewArchive bool) (*string, error)
	ClassifyBBXCommand(command, cwd string) (*ExtractedBbxCommand, error)
	EvaluateRPCApproval(req RPCApprovalRequest) (RPCApprovalDecision, error)
	CheckGitFence(repoGit string) error
	WorkerSeatbeltDeniedPaths(configDir, home *string) (map[string]struct{}, error)
	ResolveTurnSandbox(req TurnSandboxRequest) (TurnSandboxPolicy, error)
}
