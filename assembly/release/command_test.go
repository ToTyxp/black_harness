package release

import (
	"bytes"
	"encoding/json"
	"os"
	"strings"
	"testing"
)

func TestPublisherCommand(t *testing.T) {
	base := workspace(t)
	o := options(base)
	var stdout, stderr bytes.Buffer
	run := func(drain Drain, args ...string) int {
		stdout.Reset()
		stderr.Reset()
		return Run(t.Context(), args, &stdout, &stderr, drain)
	}
	if run(nil, "--help") != 0 || !strings.Contains(stderr.String(), "target-sha") {
		t.Fatal(stderr.String())
	}
	for _, args := range [][]string{{"--rollback", o.TargetSHA}, {"extra"}, {"--write-policy-dir", ""}, {"--write-policy-dir", base, "--target-sha", o.TargetSHA}} {
		if run(nil, args...) != 2 || stderr.Len() == 0 {
			t.Fatal(args, stderr.String())
		}
	}
	if run(nil) != 1 || !strings.Contains(stderr.String(), "drain capability") {
		t.Fatal(stderr.String())
	}
	if run(nil, "--write-policy-dir", base) != 0 || stdout.Len() != 0 {
		t.Fatal(stdout.String(), stderr.String())
	}
	if _, err := os.Stat(base + "/guard-policy.json"); err != nil {
		t.Fatal(err)
	}
	existing(t, o, peer(t, base))
	if run(immediateDrain, "--target-sha", o.TargetSHA, "--config-dir", o.ConfigDir, "--releases-dir", o.ReleasesDir, "--plugins-dir", o.PluginsDir) != 0 {
		t.Fatal(stderr.String())
	}
	var receipt Receipt
	check(t, json.Unmarshal(stdout.Bytes(), &receipt))
	if !receipt.OK || receipt.Mode != "publish" || receipt.TargetSHA != o.TargetSHA || receipt.Current != o.links().current {
		t.Fatal(receipt)
	}
}
