package integration

import (
	"bytes"
	"context"
	"encoding/json"
	"io"
	"os"
	"path/filepath"
	"syscall"
	"testing"

	"bbx-go/assembly/cli"
	"bbx-go/assembly/container"
	"bbx-go/assembly/defaults"
	"bbx-go/contracts/cli/grammar"
)

func TestCLIWriterLifetime(t *testing.T) {
	root := t.TempDir()
	snapshot := filepath.Join(root, "releases", "revision", "bbx-runtime")
	if err := os.MkdirAll(snapshot, 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink("revision", filepath.Join(root, "releases", "current")); err != nil {
		t.Fatal(err)
	}
	runtime := &container.RuntimeContainer{RuntimeOptions: container.RuntimeOptions{ConfigDir: root, SnapshotRoot: snapshot}}
	gate := func() error {
		lock, err := os.OpenFile(filepath.Join(root, defaults.OCCWritersLock), os.O_RDWR, 0600)
		if err != nil {
			return err
		}
		defer lock.Close()
		return syscall.Flock(int(lock.Fd()), syscall.LOCK_EX|syscall.LOCK_NB)
	}
	t.Setenv("BBX_OUTPUT_PROFILE", "cli")
	var output bytes.Buffer
	code := cli.Run(t.Context(), []string{"bbx", "gc", root, "--apply"}, nil, &output, func(context.Context, grammar.Namespace) (*container.RuntimeContainer, error) { return runtime, nil },
		func(_ context.Context, rt *container.RuntimeContainer, args grammar.Namespace, _ io.Reader) (map[string]any, int, error) {
			if rt != runtime || args.Values["apply"] != true || gate() != syscall.EWOULDBLOCK {
				t.Fatal("missing writer ownership in handler")
			}
			return map[string]any{"ok": true}, 0, nil
		})
	var result map[string]any
	if err := json.Unmarshal(output.Bytes(), &result); err != nil || result["ok"] != true || code != 0 {
		t.Fatal(code, output.String(), err)
	}
	if err := gate(); err != nil {
		t.Fatal("writer ownership survived handler", err)
	}
}
