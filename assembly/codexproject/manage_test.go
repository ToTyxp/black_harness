package codexproject

import (
	"bytes"
	"encoding/json"
	"errors"
	"io/fs"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
	"time"

	"bbx-go/contracts/primitives/atomicio"
	"bbx-go/contracts/primitives/runtimeenv"
)

func project(t *testing.T) (string, string) {
	t.Helper()
	home := t.TempDir()
	t.Setenv("HOME", home)
	t.Setenv("BBX_RELEASES_DIR", filepath.Join(home, ".gemini-codex-runs", "releases"))
	repo := filepath.Join(home, "repo")
	must(t, os.Mkdir(repo, 0700))
	_, err := git(repo, false, "init", "-q", "-b", "main")
	must(t, err)
	return runtimeenv.ResolveCanonicalPath(repo), filepath.Join(runtimeenv.ResolveReleasesDir(nil), "current")
}

func prepareAssets(t *testing.T, current string) {
	t.Helper()
	for _, asset := range []string{Entry, Prompt} {
		file := filepath.Join(current, asset)
		must(t, os.MkdirAll(filepath.Dir(file), 0700))
		mode := fs.FileMode(0444)
		if asset == Entry {
			mode = 0555
		}
		must(t, os.WriteFile(file, []byte("test asset"), mode))
	}
}

func TestCodexManageContract(t *testing.T) {
	repo, current := project(t)
	exclude := filepath.Join(repo, ".git/info/exclude")
	file := filepath.Join(repo, Hooks)
	must(t, os.WriteFile(exclude, []byte("local"), 0600))
	for i, raw := range projectCases(t, "codexmanage") {
		c := raw.(map[string]any)
		switch i {
		case 2:
			prepareAssets(t, current)
		case 5:
			f, err := os.OpenFile(exclude, os.O_WRONLY|os.O_APPEND, 0)
			must(t, err)
			_, err = f.WriteString("other\n")
			must(t, err)
			must(t, f.Close())
		case 7:
			must(t, os.WriteFile(file, []byte(`{"description":"mine","hooks":{"PreToolUse":[{"hooks":[{"type":"command","command":"custom"}]}]}}`), 0600))
		}
		result, err := Manage(c["action"].(string), repo)
		status := 0
		if err != nil {
			status = 1
			result = map[string]any{"ok": false, "error": err.Error()}
		}
		want := c["result"].(map[string]any)
		for key, value := range want {
			if s, ok := value.(string); ok {
				want[key] = strings.ReplaceAll(s, "$ROOT", filepath.Dir(repo))
			}
		}
		if status != c["status"] || !reflect.DeepEqual(result, want) {
			t.Fatalf("case %d got %v status %d want %v", i, result, status, want)
		}
		data, err := readLocal(exclude)
		must(t, err)
		if string(data) != c["ignored"] {
			t.Errorf("exclude %q want %q", data, c["ignored"])
		}
		data, err = readLocal(file)
		must(t, err)
		cfg, err := ParseConfig(data)
		must(t, err)
		groups := map[string]any{}
		hooks, _ := cfg["hooks"].(map[string]any)
		for k, v := range hooks {
			groups[k] = len(v.([]any))
		}
		if !reflect.DeepEqual(groups, c["groups"]) || cfg["description"] != c["description"] {
			t.Fatalf("case %d hook groups %v want %v", i, cfg, c)
		}
	}
}

func TestIgnoreRoundTrip(t *testing.T) {
	for _, tc := range []struct{ before, extra, want []byte }{
		{nil, nil, nil}, {[]byte{}, nil, []byte{}}, {nil, []byte("x\n"), []byte("x\n")},
		{[]byte("x\n"), []byte("y\n"), []byte("x\ny\n")},
		{[]byte("x"), []byte("y\n"), []byte("x\ny\n")},
		{[]byte("x"), []byte("\ny"), []byte("x\ny")},
	} {
		enabled, err := updateExclude(tc.before, true)
		must(t, err)
		disabled, err := updateExclude(append(enabled, tc.extra...), false)
		must(t, err)
		if !reflect.DeepEqual(tc.want, disabled) {
			t.Errorf("got %#v want %#v", disabled, tc.want)
		}
	}
	_, err := updateExclude([]byte("x"+excludeBlock), false)
	reject(t, err)
}

func TestProjectRecovery(t *testing.T) {
	repo, current := project(t)
	prepareAssets(t, current)
	path := filepath.Join(repo, Hooks)
	exclude := filepath.Join(repo, ".git/info/exclude")
	must(t, os.Remove(exclude))
	fault := errors.New("directory sync failed")
	for _, old := range [][]byte{nil, []byte("{}")} {
		must(t, os.MkdirAll(filepath.Dir(path), 0700))
		if old != nil {
			must(t, os.WriteFile(path, old, 0640))
		}
		for _, target := range []string{exclude, path} {
			write := func(name string, data []byte, mode fs.FileMode) error {
				must(t, atomicio.WriteBytesAtomic(name, data, mode))
				if name == target && !bytes.Equal(old, data) {
					return fault
				}
				return nil
			}
			_, err := manage(repo, current, "enable", write)
			if !errors.Is(err, fault) {
				t.Fatalf("expected sync failure: %v", err)
			}
			restored, err := readLocal(path)
			must(t, err)
			if !reflect.DeepEqual(old, restored) {
				t.Fatalf("lost old content %q", restored)
			}
			if _, err := os.Stat(exclude); !os.IsNotExist(err) {
				t.Fatal("ignore rollback failed")
			}
		}
	}
	write := func(name string, data []byte, mode fs.FileMode) error {
		if name == path {
			must(t, os.WriteFile(name, []byte("edited"), mode))
			return fault
		}
		return atomicio.WriteBytesAtomic(name, data, mode)
	}
	_, err := manage(repo, current, "enable", write)
	reject(t, err)
	edited, err := readLocal(path)
	must(t, err)
	if string(edited) != "edited" {
		t.Fatal("concurrent edit lost")
	}
	ignored, err := readLocal(exclude)
	must(t, err)
	if !bytes.Contains(ignored, []byte(excludeBlock)) {
		t.Fatal("unexpected local hooks left visible")
	}
	reject(t, replace(path, []byte("stale"), nil, write))
}

func TestConflictsAndPrimaryRoot(t *testing.T) {
	repo, current := project(t)
	prepareAssets(t, current)
	file := filepath.Join(repo, Hooks)
	exclude := filepath.Join(repo, ".git/info/exclude")
	fail := func(action, target string) {
		t.Helper()
		_, err := Manage(action, target)
		reject(t, err)
	}
	fail("unknown", repo)
	fail("status", filepath.Join(repo, "missing"))
	fail("status", filepath.Dir(repo))
	must(t, os.Mkdir(filepath.Dir(file), 0700))
	fail("status", filepath.Dir(file))
	must(t, os.Symlink("missing", file))
	fail("enable", repo)
	must(t, os.Remove(file))
	must(t, os.Remove(exclude))
	must(t, os.Symlink("missing", exclude))
	fail("enable", repo)
	must(t, os.Remove(exclude))
	for _, raw := range []string{"bad", `{"hooks":{"X":0}}`, `{"hooks":{"PreToolUse":[{"hooks":[{"command":"/old/bbx-runtime/assembly/codex_hook.py"}]}]}}`} {
		must(t, os.WriteFile(file, []byte(raw), 0600))
		fail("enable", repo)
		data, err := os.ReadFile(file)
		must(t, err)
		if string(data) != raw {
			t.Fatal("damaged config was changed")
		}
	}
	must(t, os.Remove(file))
	must(t, os.WriteFile(exclude, []byte(excludeBlock+excludeBlock), 0600))
	fail("enable", repo)
	must(t, os.Remove(exclude))
	must(t, os.WriteFile(filepath.Join(repo, ".gitignore"), []byte("!/.codex/hooks.json\n"), 0600))
	fail("enable", repo)
	if _, err := os.Stat(file); !os.IsNotExist(err) {
		t.Fatal("installed exposed hooks")
	}
	must(t, os.WriteFile(file, []byte("{}"), 0600))
	_, err := git(repo, false, "add", "-f", "--", Hooks)
	must(t, err)
	fail("enable", repo)
	_, err = git(repo, false, "-c", "user.name=Local", "-c", "user.email=local@example.invalid", "commit", "-qm", "fixture")
	must(t, err)
	_, err = git(repo, false, "rm", "--cached", "--", Hooks)
	must(t, err)
	fail("enable", repo)
	_, err = git(repo, false, "not-a-git-command")
	reject(t, err)
	t.Setenv("PATH", "")
	reject(t, apply(repo, true, nil, nil, nil, nil))
}

func TestLockAndRepair(t *testing.T) {
	repo, current := project(t)
	prepareAssets(t, current)
	lock, err := os.Open(filepath.Join(repo, ".git"))
	must(t, err)
	defer lock.Close()
	must(t, lockProject(lock, 0))
	_, err = manageCheckout("enable", repo, time.Millisecond)
	if err == nil || !strings.Contains(err.Error(), "Timed out") {
		t.Fatalf("project lock not enforced: %v", err)
	}
	_, err = manageCheckout("enable", t.TempDir(), 0)
	reject(t, err)
	must(t, lock.Close())
	_, err = Manage("enable", repo)
	must(t, err)
	path := filepath.Join(repo, Hooks)
	installed, err := os.ReadFile(path)
	must(t, err)
	must(t, os.WriteFile(path, bytes.ReplaceAll(installed, []byte("/current/"), []byte("/previous/")), 0600))
	if IsEnabled(repo, current) {
		t.Fatal("stale registration")
	}
	_, err = Manage("enable", repo)
	must(t, err)
	got, err := os.ReadFile(path)
	must(t, err)
	if !bytes.Equal(installed, got) {
		t.Fatal("moved hooks differ after repair")
	}
	must(t, os.Remove(path))
	result, err := Manage("disable", repo)
	must(t, err)
	if result["changed"] != true {
		t.Fatal("orphan exclusion not removed")
	}
	var obj map[string]any
	must(t, json.Unmarshal(installed, &obj))
}

func TestInstallationErrorsPreserveInputs(t *testing.T) {
	repo := t.TempDir()
	path := filepath.Join(repo, "file")
	reject(t, publish(path, []byte("removed"), []byte("replacement"), atomicio.WriteBytesAtomic))
	must(t, os.WriteFile(path, []byte("pinned"), 0600))
	reject(t, publish(filepath.Join(path, "child"), nil, []byte("new"), atomicio.WriteBytesAtomic))
	invalid := map[string]any{"hooks": map[string]any{"PreToolUse": "\xff"}}
	reject(t, apply(repo, true, nil, nil, invalid, atomicio.WriteBytesAtomic))
	data, err := os.ReadFile(path)
	must(t, err)
	if string(data) != "pinned" {
		t.Fatal("original changed")
	}
}

func TestCodexEntryMustBeExecutable(t *testing.T) {
	repo, current := project(t)
	prepareAssets(t, current)
	entry := filepath.Join(current, Entry)
	for _, mode := range []fs.FileMode{0444, 0401, 0450, 0555} {
		must(t, os.Chmod(entry, mode))
		status, err := Manage("status", repo)
		must(t, err)
		allowed := mode == 0555
		t.Logf("entry %04o, release ready %v, want %v", mode, status["release_ready"], allowed)
		if status["release_ready"] != allowed {
			t.Errorf("mode %04o does not reflect caller access", mode)
			continue
		}
		if !allowed {
			_, err = Manage("enable", repo)
			if err == nil {
				t.Fatalf("installed an unusable hook with mode %04o", mode)
			}
			if _, err := os.Stat(filepath.Join(repo, Hooks)); !os.IsNotExist(err) {
				t.Fatal("created hooks after access check failed")
			}
		}
	}
}
