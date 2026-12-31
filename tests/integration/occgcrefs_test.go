package integration

import "testing"

func TestGCRefBucketsPort(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestGCCompareAndDelete")
}
