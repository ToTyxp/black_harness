package system_test

import (
	"bufio"
	"encoding/json"
	"os"
	"os/exec"
	"path/filepath"
	"reflect"
	"regexp"
	"strings"
	"testing"
	"time"
)

const originalBBX = "34b70c13aa33e8052f001f2d97695b91aea87f88"

type object = map[string]any

func compileBBX(t *testing.T, target, source string) {
	t.Helper()
	cmd := exec.CommandContext(t.Context(), "go", "build", "-o", target, source)
	cmd.Dir = filepath.Join("..", "..")
	cmd.Env = []string{"CGO_ENABLED=0", "GOTOOLCHAIN=local", "GOWORK=off", "GOENV=off", "GOPROXY=off", "GOFLAGS=-mod=readonly -buildvcs=false"}
	for _, k := range []string{"PATH", "HOME", "TMPDIR", "GOCACHE", "GOMODCACHE", "GOPATH"} {
		cmd.Env = append(cmd.Env, k+"="+os.Getenv(k))
	}
	if out, err := cmd.CombinedOutput(); err != nil {
		t.Fatalf("build %s: %v\n%s", source, err, out)
	}
}

func readBaseline(t *testing.T, name string, target any) {
	t.Helper()
	data, err := os.ReadFile(filepath.Join("..", "fixtures", "system", name+".json"))
	if err != nil {
		t.Fatal(err)
	}
	if err = json.Unmarshal(data, target); err != nil {
		t.Fatal(err)
	}
}

func isolatedProcess(dir string) []string {
	return []string{"HOME=" + dir, "TMPDIR=" + dir, "PATH=" + dir, "GIT_CONFIG_NOSYSTEM=1", "LANG=en_US.UTF-8",
		"CODEX_BIN=" + filepath.Join(dir, "disabled-codex"), "CODEX_HOME=" + filepath.Join(dir, "empty-home"),
		"BBX_CONFIG_DIR=" + filepath.Join(dir, "cfg"), "BBX_LOG_DIR=" + filepath.Join(dir, ".gemini-codex-runs", "logs")}
}

// Timing and event IDs belong to each run. Keep a one-to-one correspondence
// from every rejected receipt to the JSONL row produced by that same process.
type eventLinks map[string]string

func compareReceipt(t *testing.T, links eventLinks, actual, original string) {
	t.Helper()
	if !strings.HasSuffix(actual, "\n") {
		t.Fatalf("unterminated receipt: %q", actual)
	}
	var got, want object
	if err := json.Unmarshal([]byte(actual), &got); err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal([]byte(original), &want); err != nil {
		t.Fatal(err)
	}
	if source, ok := want["preflight_event_id"].(string); ok {
		assigned, _ := got["preflight_event_id"].(string)
		if !regexp.MustCompile(`^evt_[0-9]{8}_[a-f0-9]{12}$`).MatchString(assigned) || links[source] != "" {
			t.Fatalf("invalid rejection event: %q", actual)
		}
		links[source] = assigned
		want["preflight_event_id"] = assigned
	}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("got %s want %s", actual, original)
	}
}

func checkEvents(t *testing.T, dir string, links eventLinks, expected []object) {
	t.Helper()
	files, err := filepath.Glob(filepath.Join(dir, ".gemini-codex-runs", "logs", "events", "*.jsonl"))
	if err != nil {
		t.Fatal(err)
	}
	rows := map[string]object{}
	for _, name := range files {
		file, err := os.Open(name)
		if err != nil {
			t.Fatal(err)
		}
		defer file.Close()
		scanner := bufio.NewScanner(file)
		for scanner.Scan() {
			var row object
			if err := json.Unmarshal(scanner.Bytes(), &row); err != nil {
				t.Fatal(err)
			}
			id, _ := row["event_id"].(string)
			stamp, _ := row["ts"].(string)
			instant, err := time.Parse(time.RFC3339Nano, stamp)
			if err != nil || row["ts_minute"] != instant.UTC().Format("2006-01-02T15:04Z") || rows[id] != nil {
				t.Fatalf("invalid or duplicate event: %v", row)
			}
			rows[id] = row
		}
		if err := scanner.Err(); err != nil {
			t.Fatal(err)
		}
	}
	if len(rows) != len(expected) || len(links) != len(expected) {
		t.Fatalf("expected %d rejections, got %d events and %d links", len(expected), len(rows), len(links))
	}
	for _, want := range expected {
		id := links[want["event_id"].(string)]
		got := rows[id]
		if got == nil {
			t.Fatalf("unlinked rejection %s", id)
		}
		delete(rows, id)
		for _, key := range []string{"event_id", "ts", "ts_minute"} {
			delete(got, key)
			delete(want, key)
		}
		if !reflect.DeepEqual(got, want) {
			t.Errorf("event %s: got %v, want %v", id, got, want)
		}
	}
}
