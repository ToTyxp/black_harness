// Package guardpolicy validates the host and RPC authorization configuration.
package guardpolicy

type SandboxMode = string
type SandboxAccess = string
type TurnRole = string

const GuardPolicyVersion = 1

func ValidSandboxModes() []string  { return []string{"readonly", "cow"} }
func ValidTurnRoles() []string     { return []string{"exec", "review", "worker"} }
func ValidSandboxAccess() []string { return []string{"none", "read", "write"} }

type GuardPathsPolicy struct {
	CredentialRoots, CredentialFilenames, CodexSensitivePaths, CodexHomeSensitiveEntries []string
	RunsRoot                                                                             string
	WorkerReadonlyRoots, WorkerDeniedRoots                                               []string
	NonCoordinatorDeniedSubpaths                                                         [][]string
}

type HostConfirmationPolicy struct {
	AskBBX, ForceAskBBX                                                    []string
	ForceAskBBXFlags                                                       map[string][]string
	ReleaseScripts, HostPrograms, GitForceAskSubcommands, ReleaseRuleFiles []string
}

type HostRolesPolicy struct {
	SquadLeadBBX, DeputyBBX, CoordinatorExtraBBX, CodexSubagentBBX, HostSubagentBBX []string
}

type SandboxTemplatePolicy struct {
	Name                      SandboxMode
	RootAccess, CWDAccess     SandboxAccess
	PrivateTmp, NetworkAccess bool
	EnvSet                    map[string]string
}

type RPCRoleSandboxPolicy struct {
	Role                      TurnRole
	Sandbox                   SandboxMode
	GitDirAccess, JJDirAccess SandboxAccess
	AllowGitWrite, AllowJJ    bool
}

func (p RPCRoleSandboxPolicy) PolicyID() string {
	return "guard:rpc_roles." + p.Role + "." + p.Sandbox
}

type GuardLimits struct {
	MaxBlobBytes, NestedShellMaxDepth int
}

type GuardPolicy struct {
	SchemaVersion    int
	Limits           GuardLimits
	Paths            GuardPathsPolicy
	HostConfirmation HostConfirmationPolicy
	HostRoles        HostRolesPolicy
	Sandboxes        map[string]SandboxTemplatePolicy
	RPCRoles         map[string]map[string]RPCRoleSandboxPolicy
}
