package integration

import "testing"

func TestReviewEnginePort(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/review_engine", "TestReviewEngine")
}
