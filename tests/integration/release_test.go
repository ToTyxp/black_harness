package integration

import (
	"os"
	"path/filepath"
	"testing"

	"bbx-go/assembly/release"
	"bbx-go/contracts/policies/guardpolicy"
	"bbx-go/contracts/policies/modelpolicy"
	"bbx-go/contracts/policies/reviewpolicy"
)

func TestReleasePolicyHandoff(t *testing.T) {
	target := t.TempDir()
	if err := release.ExportPolicies(target); err != nil {
		t.Fatal(err)
	}
	for name, want := range map[string]string{"model-policy.json": modelpolicy.DefaultJSON, "guard-policy.json": guardpolicy.DefaultJSON, "review-policy.json": reviewpolicy.DefaultJSON} {
		got, err := os.ReadFile(filepath.Join(target, name))
		if err != nil || string(got) != want {
			t.Fatalf("release projection changed %s: %v", name, err)
		}
	}
}
