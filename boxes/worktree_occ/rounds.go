package worktree_occ

// Run binds each Git, verification and recovery operation to its owning
// module. No process-wide controller or mutable callback registry is used.
func (s *SliceRounds) Run(request RoundRequest) (map[string]any, error) {
	execution := roundExecution{
		SliceRounds: s, RoundRequest: request,
		ops: roundOps{
			checkInstance:   CheckInstance,
			settleImport:    SettleImport,
			rebasePrepare:   RebasePrepare,
			rebaseFinish:    RebaseFinish,
			recastReady:     RecastReady,
			stage:           Stage,
			receipt:         StageReceipt,
			pendingExport:   PendingExport,
			importCandidate: ImportCandidate,
			export:          Export,
			reuse:           Reuse,
			inheritPins:     InheritPins,
			poolLost:        PoolLost,
			verify:          Verify,
		},
	}
	return execution.execute()
}
