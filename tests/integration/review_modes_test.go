package integration

import "testing"

func TestReviewModesPort(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/review_engine", "TestReviewModes")
}
