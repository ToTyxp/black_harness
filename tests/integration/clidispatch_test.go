package integration

import (
	"bytes"
	"context"
	"encoding/json"
	"path/filepath"
	"testing"

	"bbx-go/assembly/cli"
	"bbx-go/assembly/container"
	"bbx-go/contracts/cli/grammar"
)

func TestDispatchInactivePool(t *testing.T) {
	root := t.TempDir()
	t.Setenv("HOME", root)
	t.Setenv("BBX_LOG_DIR", filepath.Join(root, "logs"))
	t.Setenv("BBX_CONFIG_DIR", filepath.Join(root, "config"))
	t.Setenv("BBX_OUTPUT_PROFILE", "cli")
	t.Setenv("CODEX_BIN", filepath.Join(root, "missing"))
	t.Setenv("CODEX_HOME", filepath.Join(root, "empty"))
	var output bytes.Buffer
	build := func(ctx context.Context, ns grammar.Namespace) (*container.RuntimeContainer, error) {
		return container.BuildRuntime(container.RuntimeOptions{SnapshotRoot: root})
	}
	code := cli.Run(context.Background(), []string{"bbx", "status", "--pool"}, nil, &output, build, cli.Dispatch)
	var reply struct {
		OK      bool
		Version string `json:"contract_version"`
		Pool    *struct{ Running bool }
	}
	if err := json.Unmarshal(output.Bytes(), &reply); err != nil || code != 0 || !reply.OK || reply.Version != "16.0" || reply.Pool == nil || reply.Pool.Running {
		t.Fatal(code, output.String(), err)
	}
}
