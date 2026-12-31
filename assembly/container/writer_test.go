package container

import (
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"syscall"
	"testing"

	"bbx-go/assembly/defaults"
)

func TestRuntimeWriterContract(t *testing.T) {
	raw, err := os.ReadFile("../../tests/fixtures/rtwriter.json")
	if err != nil {
		t.Fatal(err)
	}
	var frozen struct {
		Cases []struct {
			Runtime, File string
			Created, Held bool
			Mode          os.FileMode
		}
	}
	if err := json.Unmarshal(raw, &frozen); err != nil {
		t.Fatal(err)
	}
	for _, c := range frozen.Cases {
		t.Run(c.Runtime, func(t *testing.T) {
			base := t.TempDir()
			cfg := filepath.Join(base, "cfg")
			releases := filepath.Join(base, "releases")
			commit := strings.Repeat("a", 40)
			root := filepath.Join(releases, commit, c.Runtime)
			if err := os.MkdirAll(root, 0700); err != nil {
				t.Fatal(err)
			}
			if err := os.Symlink(commit, filepath.Join(releases, "current")); err != nil {
				t.Fatal(err)
			}
			file, err := OpenOCCWriter(cfg, root)
			if err != nil || (file != nil) != c.Held {
				t.Fatalf("writer held=%t error=%v", file != nil, err)
			}
			if file != nil {
				defer file.Close()
			}
			_, statErr := os.Stat(cfg)
			if (statErr == nil) != c.Created || statErr != nil && !os.IsNotExist(statErr) {
				t.Fatalf("config dir: %v", statErr)
			}
			if file != nil {
				info, err := file.Stat()
				if err != nil || info.Name() != c.File || info.Mode().Perm() != c.Mode {
					t.Fatalf("lock %v: %v", info, err)
				}
			}
		})
	}
}

func TestRuntimeWriterFailures(t *testing.T) {
	base := t.TempDir()
	cfg := filepath.Join(base, "cfg")
	runtime := filepath.Join(base, "releases", strings.Repeat("b", 40), "bbx-runtime")
	if err := os.MkdirAll(runtime, 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(cfg, nil, 0600); err != nil {
		t.Fatal(err)
	}
	if file, err := OpenOCCWriter(cfg, runtime); file != nil || err == nil {
		t.Fatal("accepted invalid config")
	}
	if err := os.Remove(cfg); err != nil {
		t.Fatal(err)
	}
	if err := os.Mkdir(cfg, 0700); err != nil {
		t.Fatal(err)
	}
	path := filepath.Join(cfg, defaults.OCCWritersLock)
	if err := os.Symlink(filepath.Join(base, "other"), path); err != nil {
		t.Fatal(err)
	}
	if file, err := OpenOCCWriter(cfg, runtime); file != nil || !errors.Is(err, syscall.ELOOP) {
		t.Fatalf("symlink: %v", err)
	}
	if err := os.Remove(path); err != nil {
		t.Fatal(err)
	}
	if file, err := OpenOCCWriter(cfg, runtime); file != nil || err == nil {
		t.Fatal("missing current accepted")
	}
	checker, err := os.OpenFile(path, os.O_RDWR, 0)
	if err != nil {
		t.Fatal(err)
	}
	if err := syscall.Flock(int(checker.Fd()), syscall.LOCK_EX|syscall.LOCK_NB); err != nil {
		t.Fatalf("stale lock leaked: %v", err)
	}
	if err := checker.Close(); err != nil {
		t.Fatal(err)
	}
	if err := lockCurrent(checker, runtime); !errors.Is(err, syscall.EBADF) {
		t.Fatalf("closed descriptor: %v", err)
	}
}
