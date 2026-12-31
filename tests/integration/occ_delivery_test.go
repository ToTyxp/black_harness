package integration

import "testing"

func TestVerifiedDeliveryContractHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/worktree_occ", "TestDeliveryNewReview")
}
