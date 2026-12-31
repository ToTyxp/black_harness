package securityguard

import (
	"slices"

	"bbx-go/contracts/policies/guardpolicy"
)

const (
	TranscriptMaxLines             = 15
	TranscriptMaxRecordBytes       = 1024 * 1024
	ApprovalPolicyMaxBytes         = 1024 * 1024
	SliceWorktreeScanMaxDepth      = 2
	GitMutationProbeTimeoutSeconds = 5
	ShellMaxBindingStates          = 32
	ShellMaxWorkingDirectories     = 32
)

func ReleaseRuleFiles() []string {
	return slices.Clone(guardpolicy.GetGuardPolicy().HostConfirmation.ReleaseRuleFiles)
}
