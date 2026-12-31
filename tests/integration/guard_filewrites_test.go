package integration

import "testing"

func TestFileWritesHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/security_guard", "TestFileWritesHandoff")
}
