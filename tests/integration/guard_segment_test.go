package integration

import "testing"

func TestGuardSegmentHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/security_guard", "TestGuardSegmentHandoff")
}
