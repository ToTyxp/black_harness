package integration

import "testing"

func TestReviewPreflightPort(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/review_engine", "TestReviewPreflight")
}
