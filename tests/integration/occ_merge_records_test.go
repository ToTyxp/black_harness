package integration

import "testing"

func TestMergeRecordsContractHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestRecordedRunDisposition")
}
