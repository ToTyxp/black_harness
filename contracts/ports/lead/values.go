// Package lead defines the public relay contract used by the launcher and guard.
package lead

const (
	RelayAgent  = "bbx-relay"
	SquadAgent  = "bbx-squad-lead"
	DeputyAgent = "bbx-deputy-lead"
)

func LeadTiers() []string { return []string{"flash", "inherit"} }

const (
	syncAction   = "sync"
	repairAction = "repair"
)

// RelayResumeActions preserves the CLI's choice order.
func RelayResumeActions() []string { return []string{syncAction, repairAction} }

func RelayResume() map[string]string {
	return map[string]string{
		syncAction:   "同步冻结基准并复验交卷，保留已用修复额度。",
		repairAction: "主控批准在原边界内续批一个修复窗口，按原规程复审交卷。",
	}
}
