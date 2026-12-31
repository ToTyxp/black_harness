package release

import (
	"context"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"syscall"
	"testing"

	"bbx-go/assembly/defaults"
	"bbx-go/contracts/primitives/atomicio"
)

func options(base string) ReleaseOptions {
	return ReleaseOptions{RepoRoot: base + "/repo", ReleasesDir: base + "/releases", PluginsDir: base + "/plugins", ConfigDir: base + "/cfg", TargetSHA: strings.Repeat("a", 40)}
}

func immediateDrain(_ string, swap func() error, _ int) error { return swap() }

func existing(t *testing.T, o ReleaseOptions, executable string) string {
	t.Helper()
	root := o.ReleasesDir + "/" + o.TargetSHA
	rt := root + "/" + runtimeBundle
	check(t, os.CopyFS(root+"/"+conductorBundle, os.DirFS("../../boxes/conductor")))
	out := t.TempDir()
	for _, name := range append(binaries(), "bbx-git-hook") {
		check(t, os.Link(executable, filepath.Join(out, name)))
	}
	check(t, installCommands(out, rt))
	check(t, ExportPolicies(rt))
	check(t, writeMetadata(rt))
	check(t, filepath.WalkDir(root, freeze(root)))
	return root
}

func TestPublishCutover(t *testing.T) {
	root := workspace(t)
	o := options(root)
	bin := peer(t, root)
	first := existing(t, o, bin)
	paths := o.links()
	calls := 0
	drain := func(config string, swap func() error, timeout int) error {
		calls++
		if config != o.ConfigDir || timeout <= 0 {
			t.Fatal(config, timeout)
		}
		for _, path := range []string{o.ReleasesDir + "/.publish.lock", config + "/" + defaults.OCCWritersLock} {
			if file, state, err := atomicio.TryLockExisting(path); file != nil || state != "busy" || err != nil {
				t.Fatal("not drained", path, file, state, err)
			}
		}
		return swap()
	}
	receipt, err := Publish(t.Context(), o, drain)
	check(t, err)
	if calls != 1 || receipt != (Receipt{true, "publish", o.TargetSHA, paths.current}) {
		t.Fatal(calls, receipt)
	}
	previous := pair{first, paths.current + "/" + runtimeBundle, paths.current + "/" + conductorBundle}
	check(t, paths.verify(previous))

	o.TargetSHA = strings.Repeat("b", 40)
	second := existing(t, o, bin)
	// A failed smoke drains the replacement before restoring exactly the
	// original (including relative) links.
	previous.current = filepath.Base(first)
	previous.runtime = first + "/" + runtimeBundle
	check(t, paths.apply(previous))
	write(t, root+"/no-smoke", "not a directory")
	t.Setenv("BBX_SMOKE_TMPDIR", root+"/no-smoke")
	_, err = Publish(t.Context(), o, drain)
	rejected(t, err, "cutover")
	if calls != 3 {
		t.Fatal("missing second drain", calls)
	}
	check(t, paths.verify(previous))
	t.Setenv("BBX_SMOKE_TMPDIR", root)
	stale := o.ReleasesDir + "/" + strings.Repeat("c", 40)
	check(t, os.Mkdir(stale, 0555))
	_, err = Publish(t.Context(), o, drain)
	check(t, err)
	check(t, paths.verify(pair{second, paths.current + "/" + runtimeBundle, paths.current + "/" + conductorBundle}))
	if _, err := os.Stat(first); err != nil {
		t.Fatal("lost previous snapshot", err)
	}
	if _, err := os.Stat(stale); !os.IsNotExist(err) {
		t.Fatal("retained obsolete snapshot", err)
	}
	check(t, os.MkdirAll(stale+"/private", 0700))
	check(t, os.Chmod(stale+"/private", 0))
	receipt, err = Publish(t.Context(), o, drain)
	check(t, err)
	if !receipt.OK {
		t.Fatal("cleanup concealed successful cutover")
	}
	trash, _ := filepath.Glob(o.ReleasesDir + "/.trash-*/private")
	if len(trash) != 1 {
		t.Fatal("missing retained diagnostic", trash)
	}
	check(t, os.Chmod(trash[0], 0700))
}

func TestResolveTarget(t *testing.T) {
	base := workspace(t)
	o := options(base)
	if got := (ReleaseOptions{}).resolved(); got.ConfigDir != o.ConfigDir || !filepath.IsAbs(got.PluginsDir) || !filepath.IsAbs(got.ReleasesDir) {
		t.Fatal(got)
	}
	o.TargetSHA = ""
	repo, sha := sourceFixture(t, base)
	if actual, err := o.target(); err != nil || actual != sha {
		t.Fatal(actual, err)
	}
	write(t, repo+"/dirty", "dirty")
	_, err := o.target()
	rejected(t, err, "dirty")
	fixtureGit(t, base, "init", "--bare", "-qb", "main", base+"/empty.git")
	o.RepoRoot = base + "/empty.git"
	_, err = o.target()
	rejected(t, err, "git")
	o.RepoRoot = repo
	fixtureGit(t, repo, "symbolic-ref", "HEAD", "refs/heads/test")
	_, err = o.prepare(t.Context())
	rejected(t, err, "outside main")
	o.TargetSHA = "invalid"
	_, err = o.prepare(t.Context())
	rejected(t, err, "")
}

func TestPrepareErrors(t *testing.T) {
	base := workspace(t)
	o := options(base)
	existing(t, o, peer(t, base))
	o.ConfigDir = base + "/other"
	_, err := o.prepare(t.Context())
	rejected(t, err, "BBX_CONFIG_DIR")
	o.ConfigDir = base + "/cfg"
	current := o.links().current
	write(t, current, "user file")
	_, err = o.prepare(t.Context())
	rejected(t, err, "current")
	check(t, os.Remove(current))
	check(t, os.Symlink("missing", current))
	_, err = o.prepare(t.Context())
	rejected(t, err, "Current snapshot")
	check(t, os.Remove(current))
	check(t, os.Mkdir(o.ConfigDir, 0700))
	lock, err := atomicio.FileLock(o.ConfigDir+"/"+defaults.OCCWritersLock, false)
	check(t, err)
	defer lock.Close()
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	_, err = Publish(ctx, o, immediateDrain)
	rejected(t, err, "OCC writers")
}

func TestPublisherErrors(t *testing.T) {
	base := workspace(t)
	o := options(base)
	_, err := Publish(t.Context(), o, nil)
	rejected(t, err, "drain capability")
	_, err = Publish(t.Context(), o, immediateDrain)
	rejected(t, err, "preparation")
	check(t, os.Remove(o.ReleasesDir+"/.publish.lock"))
	check(t, os.Symlink("elsewhere", o.ReleasesDir+"/.publish.lock"))
	_, err = Publish(t.Context(), o, immediateDrain)
	rejected(t, err, "publish.lock")
	o.PluginsDir = base + "/file"
	write(t, o.PluginsDir, "block")
	_, err = Publish(t.Context(), o, immediateDrain)
	rejected(t, err, "")
	_, err = writerLock(t.Context(), o.PluginsDir)
	rejected(t, err, "")
}

func TestSwitchFailures(t *testing.T) {
	base := workspace(t)
	o := options(base)
	check(t, os.Mkdir(o.ReleasesDir, 0700))
	check(t, os.Mkdir(o.PluginsDir, 0700))
	paths := o.links()
	previous := pair{current: "relative"}
	check(t, paths.apply(previous))
	rejected(t, paths.verify(pair{}), "mismatch")
	rejected(t, setLink(base+"/absent/name", "target"), "")
	rejected(t, setLink(base+"/link", "bad\x00value"), "")
	write(t, paths.conductor, "host file")
	rejected(t, paths.verify(previous), "")
	_, err := o.cutover(t.Context(), "next", immediateDrain)
	rejected(t, err, "")
	check(t, os.Remove(paths.conductor))

	_, err = o.cutover(t.Context(), "next", func(string, func() error, int) error { return nil })
	rejected(t, err, "did not switch")
	_, err = o.cutover(t.Context(), "next", func(_ string, swap func() error, _ int) error {
		write(t, paths.conductor, "appeared during drain")
		return swap()
	})
	rejected(t, err, "")
	check(t, os.Remove(paths.conductor))
	check(t, paths.verify(previous))

	for _, failure := range []string{"二次排空未完成", "指针恢复失败"} {
		calls := 0
		_, err = o.cutover(t.Context(), "next", func(_ string, swap func() error, _ int) error {
			calls++
			if calls == 1 {
				return swap()
			}
			if failure == "二次排空未完成" {
				return errors.New("busy")
			}
			check(t, os.Remove(paths.current))
			write(t, paths.current, "not a symlink")
			return swap()
		})
		rejected(t, err, failure)
		if calls != 2 {
			t.Fatal(calls)
		}
		if failure == "二次排空未完成" {
			if got, err := readLink(paths.current); err != nil || got != "next" {
				t.Fatal(got, err)
			}
		} else {
			check(t, os.Remove(paths.current))
		}
		check(t, paths.apply(previous))
	}
}

func TestRetireLockedAndUnowned(t *testing.T) {
	base := workspace(t)
	if retired := retire(base+"/absent", "", ""); len(retired) > 0 {
		t.Fatal(retired)
	}
	oid := strings.Repeat("d", 40)
	locked := base + "/" + oid
	check(t, os.Mkdir(locked, 0555))
	handle, err := buildLock(base, oid, true)
	check(t, err)
	defer handle.Close()
	if again, err := buildLock(base, oid, false); again != nil || !errors.Is(err, syscall.EWOULDBLOCK) {
		t.Fatal(again, err)
	}
	bad := strings.Repeat("e", 40)
	check(t, os.Mkdir(base+"/"+bad, 0555))
	check(t, os.Symlink("missing", base+"/.build-"+bad+".lock"))
	check(t, os.Symlink(locked, base+"/"+strings.Repeat("f", 64)))
	if retired := retire(base, "", ""); len(retired) > 0 {
		t.Fatal(retired)
	}
	if _, err := os.Stat(locked); err != nil {
		t.Fatal(err)
	}
}
