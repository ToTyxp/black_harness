package integration

import "testing"

func TestReviewEnvelopePort(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/review_engine", "TestReviewEnvelope")
}
