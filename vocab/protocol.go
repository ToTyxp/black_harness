// Package vocab defines BBX's shared value types, validation and protocol names.
// It does not access the repository or the operating system.
package vocab

const (
	ColdArchiveRetentionSec = 14 * 86400
	TurnTimeoutExitCode     = 124
	TempFailureExitCode     = 75
	ApprovalPolicyFilename  = "approval_policy.json"

	WorkspaceIDFile          = "workspace_id"
	WorkspaceBindingFile     = ".bbx-workspace.json"
	WorkerCWDDir             = ".worker-cwd"
	ArchiveSubdir            = "archive"
	RunNamesSubdir           = "run-names"
	PolicyLockFile           = ".policy.lock"
	LocksSubdir              = "locks"
	RunLocksSubdir           = "runs"
	SliceLocksSubdir         = "slices"
	JJLocksSubdir            = "jj-locks"
	GateSlotsSubdir          = "gate-slots"
	LeasesSubdir             = "leases"
	JJSubdir                 = "jj"
	JobsSubdir               = "jobs"
	RequestsSubdir           = "requests"
	MergesSubdir             = "merges"
	InstancesSubdir          = "instances"
	DelegationsSubdir        = "delegations"
	DelegationBranchesSubdir = "delegation_branches"
	DelegationWorktreesDir   = "delegations"
)
