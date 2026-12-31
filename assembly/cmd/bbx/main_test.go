package main

import (
	"bytes"
	"context"
	"encoding/json"
	"io"
	"os"
	"path/filepath"
	"reflect"
	"regexp"
	"testing"

	"bbx-go/contracts/cli/grammar"
)

func isolate(t *testing.T) {
	root := t.TempDir()
	for key, value := range map[string]string{"HOME": root, "BBX_LOG_DIR": filepath.Join(root, "logs"), "BBX_CONFIG_DIR": filepath.Join(root, "config"), "CODEX_BIN": filepath.Join(root, "missing"), "CODEX_HOME": filepath.Join(root, "empty"), "BBX_OUTPUT_PROFILE": "cli"} {
		t.Setenv(key, value)
	}
}

func TestMainContract(t *testing.T) {
	isolate(t)
	var ref struct {
		Cases []struct {
			Args     []string
			Code     int
			Out, Err string
		}
	}
	raw, err := os.ReadFile("../../../tests/fixtures/bbxmain.json")
	if err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal(raw, &ref); err != nil || len(ref.Cases) != 4 {
		t.Fatal(err)
	}
	for _, tc := range ref.Cases {
		var out bytes.Buffer
		code := 0
		launch(append([]string{"bbx"}, tc.Args...), nil, &out, func(n int) { code = n })
		if code != tc.Code {
			t.Fatalf("%v: %d, want %d: %s", tc.Args, code, tc.Code, &out)
		}
		if code == 0 {
			if out.String() != tc.Out {
				t.Errorf("%v: %q, want %q", tc.Args, out.String(), tc.Out)
			}
			continue
		}
		var got, want map[string]any
		if err := json.Unmarshal(out.Bytes(), &got); err != nil {
			t.Fatal(err)
		}
		if err := json.Unmarshal([]byte(tc.Out), &want); err != nil {
			t.Fatal(err)
		}
		for _, item := range []map[string]any{got, want} {
			id, ok := item["preflight_event_id"].(string)
			if !ok || !regexp.MustCompile(`^evt_[0-9]{8}_[0-9a-f]{12}$`).MatchString(id) {
				t.Fatalf("missing event id %v", item)
			}
			delete(item, "preflight_event_id")
		}
		if !reflect.DeepEqual(got, want) {
			t.Errorf("got %v, want %v", got, want)
		}
	}
}

func TestProcessHelp(t *testing.T) {
	isolate(t)
	oldArgs, oldOut := os.Args, os.Stdout
	defer func() { os.Args, os.Stdout = oldArgs, oldOut }()
	r, w, err := os.Pipe()
	if err != nil {
		t.Fatal(err)
	}
	defer r.Close()
	os.Args, os.Stdout = []string{"bbx", "--help"}, w
	main()
	w.Close()
	data, err := io.ReadAll(r)
	if err != nil || !bytes.HasPrefix(data, []byte("usage: bbx")) {
		t.Fatal(err, string(data))
	}
}

func TestPerCommandBinding(t *testing.T) {
	isolate(t)
	for _, name := range []string{"status", "review", "lead", "merge-main"} {
		ctx, cancel := context.WithCancel(context.Background())
		rt, err := runtimeFor(ctx, grammar.Namespace{Command: name, Values: map[string]any{"branch": "feat/x"}})
		if err != nil || rt.Done != ctx.Done() {
			cancel()
			t.Fatal(err)
		}
		select {
		case <-rt.Done:
			cancel()
			t.Fatal("cancelled before signal")
		default:
		}
		cancel()
		select {
		case <-rt.Done:
		default:
			t.Fatal("lost cancellation")
		}
		if (rt.Dialog != nil) != (name == "merge-main") {
			t.Fatalf("unexpected confirmation binding for %s", name)
		}
		if (rt.ReviewBranch == "feat/x") != (name == "review") {
			t.Fatal(name, rt.ReviewBranch)
		}
	}
}
