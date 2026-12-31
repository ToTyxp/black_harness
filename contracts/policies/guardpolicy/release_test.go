package guardpolicy

import "testing"

func TestReleaseProgram(t *testing.T) {
	policy := Default().HostConfirmation
	for _, program := range []string{"bbx-release", "publish-release.sh", "publish-plugin-release.sh"} {
		if !policy.ReleaseProgram(program) {
			t.Errorf("missing confirmation for %q", program)
		}
	}
	for _, name := range []string{"", "bbx", "bbx-release-notes", "release"} {
		if policy.ReleaseProgram(name) {
			t.Errorf("unexpected release program %q", name)
		}
	}
	custom := HostConfirmationPolicy{ReleaseScripts: []string{"approved-publisher"}}
	if !custom.ReleaseProgram("approved-publisher") || custom.ReleaseProgram("publish-release.sh") || !custom.ReleaseProgram(ReleaseBinary) {
		t.Fatal("release classification ignored supplied policy")
	}
}
