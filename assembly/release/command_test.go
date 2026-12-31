package release

import (
	"bytes"
	"encoding/json"
	"io"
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

func TestReleaseCommittedBeforeReceiptFailure(t *testing.T) {
	base := workspace(t)
	o := options(base)
	snapshot := existing(t, o, peer(t, base))
	reader, writer := io.Pipe()
	check(t, reader.Close())
	defer writer.Close()
	var stderr bytes.Buffer
	drains := 0
	status := Run(t.Context(), []string{"--target-sha", o.TargetSHA, "--config-dir", o.ConfigDir,
		"--releases-dir", o.ReleasesDir, "--plugins-dir", o.PluginsDir}, writer, &stderr,
		func(_ string, swap func() error, _ int) error { drains++; return swap() })
	if status != 1 || drains != 1 || !strings.Contains(stderr.String(), "Release "+o.TargetSHA+" published at "+o.links().current) ||
		!strings.Contains(stderr.String(), "Writing the receipt failed") || strings.Contains(stderr.String(), "transaction failed") {
		t.Fatalf("status=%d drains=%d diagnostic=%q", status, drains, stderr.String())
	}
	if current, err := os.Readlink(o.links().current); err != nil || current != snapshot {
		t.Fatalf("lost committed release %q, %v", current, err)
	}
}
