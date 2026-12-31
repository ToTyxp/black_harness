package main

import (
	"bytes"
	"encoding/json"
	"os"
	"path/filepath"
	"testing"
)

func TestReleaseCommand(t *testing.T) {
	dir := t.TempDir()
	args := os.Args
	defer func() { os.Args = args }()
	os.Args = []string{"bbx-release", "--write-policy-dir", dir}
	main()
	input, err := os.ReadFile("../../../tests/fixtures/releasecmd.json")
	if err != nil {
		t.Fatal(err)
	}
	var fixture struct {
		Cases []struct {
			File    string
			Version int
		}
	}
	if err := json.Unmarshal(input, &fixture); err != nil || len(fixture.Cases) == 0 {
		t.Fatal("release command fixture", err)
	}
	for _, tc := range fixture.Cases {
		data, err := os.ReadFile(filepath.Join(dir, tc.File))
		if err != nil {
			t.Fatal(err)
		}
		var policy map[string]any
		if err := json.Unmarshal(data, &policy); err != nil || policy["schema_version"] != float64(tc.Version) {
			t.Fatal(tc.File, err)
		}
	}
	var stdout, stderr bytes.Buffer
	status := 0
	run([]string{"--rollback", "removed"}, &stdout, &stderr, func(code int) { status = code })
	if status != 2 || stderr.Len() == 0 || stdout.Len() != 0 {
		t.Fatal(status, stdout.String(), stderr.String())
	}
}
