package integration

import "testing"

func TestReviewReportPort(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/review_engine", "TestReviewReport")
}
