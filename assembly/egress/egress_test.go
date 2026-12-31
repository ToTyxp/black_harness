package egress

import (
	"bufio"
	"bytes"
	"encoding/json"
	"errors"
	"io"
	"math"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"syscall"
	"testing"

	"bbx-go/contracts/primitives/jsonstrict"
	"bbx-go/vocab"
)

func TestEgressContract(t *testing.T) {
	data, err := os.ReadFile("../../tests/fixtures/egress.json")
	if err != nil {
		t.Fatal(err)
	}
	var fixture struct {
		Baseline string
		Cases    []struct {
			Op, Command, Profile, Frame, Error string
			Exit                               int
			ASCII                              bool
			Input                              json.RawMessage
		}
	}
	if err := json.Unmarshal(data, &fixture); err != nil {
		t.Fatal(err)
	}
	if fixture.Baseline != "34b70c13aa33e8052f001f2d97695b91aea87f88" || len(fixture.Cases) == 0 {
		t.Fatal("no frozen output samples")
	}
	for _, tc := range fixture.Cases {
		t.Run(tc.Op, func(t *testing.T) {
			payload, err := jsonstrict.Decode(tc.Input)
			if err != nil {
				t.Fatal(err)
			}
			var buffer bytes.Buffer
			writer := bufio.NewWriter(&buffer)
			switch tc.Op {
			case "cli":
				var sent bool
				sent, err = EmitCLIReceipt(writer, payload.(map[string]any), tc.Profile, tc.Command, tc.Exit)
				before, decodeErr := jsonstrict.Decode(tc.Input)
				if !sent || decodeErr != nil || !reflect.DeepEqual(before, payload) {
					t.Fatalf("write failed or mutated caller input: %v", err)
				}
			case "mcp":
				err = EmitMCPFrame(writer, payload)
			case "error":
				var text string
				text, err = EncodeMCPError(payload.(map[string]any))
				buffer.WriteString(text)
			case "hook":
				err = EmitHookJSON(writer, payload, tc.ASCII)
			case "diag":
				err = EmitDiagStderr(writer, payload, true)
			case "file", "link":
				t.Chdir(t.TempDir())
				const path = "nested/out.txt"
				if tc.Op == "link" {
					if err := os.Mkdir("nested", 0700); err != nil {
						t.Fatal(err)
					}
					if err := os.Symlink("missing", path); err != nil {
						t.Fatal(err)
					}
				}
				err = WriteOutputFile(path, payload.(string), "review")
				if tc.Error != "" {
					var issue *vocab.BbxError
					if !errors.As(err, &issue) || issue.Code != "OUTPUT_WRITE_FAILED" || issue.Phase != "review" || issue.Error() != tc.Error {
						t.Fatalf("unexpected error: %v", err)
					}
					if link, err := os.Readlink(path); err != nil || link != "missing" {
						t.Fatal("changed existing symlink")
					}
					return
				}
				if err == nil {
					var data []byte
					data, err = os.ReadFile(path)
					buffer.Write(data)
				}
			default:
				t.Fatalf("unknown fixture %q", tc.Op)
			}
			if err != nil || buffer.String() != tc.Frame {
				t.Fatalf("got %q, want %q: %v", buffer.String(), tc.Frame, err)
			}
		})
	}
}

type brokenWriter struct{ err error }

func (w brokenWriter) Write([]byte) (int, error) { return 0, w.err }

func TestWriterFailures(t *testing.T) {
	for _, err := range []error{syscall.EPIPE, io.ErrClosedPipe} {
		ok, got := EmitCLIReceipt(brokenWriter{err}, map[string]any{"ok": true}, "cli", "exec", 0)
		if ok || got != nil {
			t.Fatalf("broken pipe: %t %v", ok, got)
		}
		if got := EmitMCPFrame(brokenWriter{err}, map[string]any{"id": 2}); !errors.Is(got, err) {
			t.Fatal("MCP bridge cannot observe closed channel")
		}
	}
	if ok, err := EmitCLIReceipt(io.Discard, nil, "invalid", "exec", 1); ok || err == nil {
		t.Fatal("accepted invalid output profile")
	}
	if ok, err := EmitCLIReceipt(brokenWriter{}, nil, "cli", "exec", 0); ok || !errors.Is(err, io.ErrShortWrite) {
		t.Fatalf("short write: %t %v", ok, err)
	}
	out := bufio.NewWriter(brokenWriter{io.ErrUnexpectedEOF})
	if err := EmitDiagStderr(out, "message", false); err != nil || out.Buffered() == 0 {
		t.Fatalf("unexpected immediate flush: %v", err)
	}
	if err := FlushStdio(out, io.Discard); !errors.Is(err, io.ErrUnexpectedEOF) {
		t.Fatalf("stdout flush failed: %v", err)
	}
	if err := FlushStdio(io.Discard, out); !errors.Is(err, io.ErrUnexpectedEOF) {
		t.Fatalf("stderr flush failed: %v", err)
	}
	var b bytes.Buffer
	bad := map[string]any{"error": math.NaN()}
	if err := EmitMCPFrame(&b, bad); err == nil || b.Len() != 0 {
		t.Fatal("wrote non-finite MCP JSON")
	}
	if err := EmitHookJSON(&b, bad, false); err == nil || b.Len() != 0 {
		t.Fatal("wrote non-finite hook JSON")
	}
}

func TestOutputReplacement(t *testing.T) {
	t.Chdir(t.TempDir())
	if err := WriteOutputFile("out", "initial", "exec"); err != nil {
		t.Fatal(err)
	}
	if err := WriteOutputFile("out", "new\n", "exec"); err != nil {
		t.Fatal(err)
	}
	for _, tc := range []struct{ path, text string }{
		{"out/report", "file as parent"},
		{"out", "invalid\xff"},
		{"broken\x00path", "invalid leaf"},
	} {
		var issue *vocab.BbxError
		if err := WriteOutputFile(tc.path, tc.text, "exec"); !errors.As(err, &issue) || issue.Code != "OUTPUT_WRITE_FAILED" || issue.Phase != "exec" {
			t.Fatalf("want OUTPUT_WRITE_FAILED for %q, got %v", tc.path, err)
		}
	}
	info, err := os.Stat("out")
	if err != nil || info.Mode().Perm() != 0600 {
		t.Fatalf("unexpected file mode: %v %v", info, err)
	}
	if data, err := os.ReadFile("out"); err != nil || string(data) != "new\n" {
		t.Fatal("failure altered original output")
	}
	if names, err := os.ReadDir("."); err != nil || len(names) != 1 {
		t.Fatalf("orphan temporary output: %v %v", names, err)
	}
}

func TestPinnedDirectory(t *testing.T) {
	dir := t.TempDir()
	nested := filepath.Join(dir, "real", "nested")
	if err := os.MkdirAll(nested, 0700); err != nil {
		t.Fatal(err)
	}
	link := filepath.Join(dir, "link")
	if err := os.Symlink(nested, link); err != nil {
		t.Fatal(err)
	}
	if err := WriteOutputFile(link+"/out", "blocked", "exec"); err == nil || !strings.Contains(err.Error(), "symbolic link") {
		t.Fatalf("wrote through symlink: %v", err)
	}
	if err := WriteOutputFile(link+"/../out", "ok", "exec"); err != nil {
		t.Fatal(err)
	}
	if got, err := os.ReadFile(filepath.Join(dir, "real", "out")); err != nil || string(got) != "ok" {
		t.Fatalf("lexically collapsed parent: %v", err)
	}
	missing := filepath.Join(dir, "missing")
	if _, err := openDirectory(missing); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("missing directory: %v", err)
	}
	root, err := openDirectory(dir)
	if err != nil {
		t.Fatal(err)
	}
	if err := verifyDirectory(root, missing); !errors.Is(err, os.ErrNotExist) {
		t.Fatal("accepted missing parent")
	}
	if err := replaceLeaf(root, "real", "denied"); err == nil {
		t.Fatal("replaced a directory")
	}
	if err := root.Close(); err != nil {
		t.Fatal(err)
	}
	if err := verifyDirectory(root, dir); !errors.Is(err, os.ErrClosed) {
		t.Fatalf("verified closed directory: %v", err)
	}
	if err := replaceLeaf(root, "out", "denied"); !errors.Is(err, os.ErrClosed) {
		t.Fatalf("wrote to closed directory: %v", err)
	}
	if names, err := os.ReadDir(dir); err != nil || len(names) != 2 {
		t.Fatalf("temporary file left: %v %v", names, err)
	}
}
