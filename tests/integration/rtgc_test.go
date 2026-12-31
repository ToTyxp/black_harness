package integration

import "testing"

func TestRuntimeGCHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/assembly/container", "TestRuntimeGCContract")
}
