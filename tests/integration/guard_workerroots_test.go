package integration

import "testing"

func TestWorkerRootsHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/security_guard", "TestWorkerRootsHandoff")
}
