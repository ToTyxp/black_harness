package atomicio

import (
	"errors"
	"io/fs"
	"os"
	"strings"
	"testing"
)

func TestPhysicalParent(t *testing.T) {
	if parentDir("name") != "." || parentDir("/name") != "/" {
		t.Fatal("incorrect parent")
	}
	base := t.TempDir()
	check(t, os.MkdirAll(base+"/target/inner", 0700))
	check(t, os.Symlink("target/inner", base+"/alias"))
	check(t, os.Mkdir(base+"/work", 0700))
	check(t, os.Mkdir(base+"/target/work", 0700))
	check(t, RemoveTreeOwned(base+"/alias/../work"))
	if _, err := os.Stat(base + "/target/work"); !errors.Is(err, fs.ErrNotExist) {
		t.Fatal(err)
	}
	if _, err := os.Stat(base + "/work"); err != nil {
		t.Fatal(err)
	}
}

func TestOwnedCleanup(t *testing.T) {
	base := t.TempDir()
	root, other := base+"/work", base+"/keep"
	cache := root + "/mod"
	check(t, os.MkdirAll(cache, 0700))
	check(t, os.Mkdir(other, 0700))
	check(t, os.WriteFile(other+"/important", []byte("untouched"), 0600))
	check(t, os.WriteFile(cache+"/data", nil, 0600))
	check(t, os.Symlink(other, cache+"/link"))
	check(t, os.Symlink("missing", cache+"/broken"))
	check(t, os.Chmod(cache, 0555))
	check(t, os.Chmod(root, 0555))
	check(t, RemoveTreeOwned(root))
	if _, err := os.Lstat(root); !errors.Is(err, fs.ErrNotExist) {
		t.Fatal(root, err)
	}
	check(t, os.Symlink("keep", root))
	for _, path := range []string{"", ".", "..", "/", root, root + "/sub", base + "/missing", base + "/missing/sub"} {
		if err := RemoveTreeOwned(path); err == nil {
			t.Errorf("accepted %q", path)
		}
	}
	requireContent(t, other+"/important", "untouched", 0600)
}

func TestOwnershipAndReplacement(t *testing.T) {
	base := t.TempDir()
	parent, err := os.OpenRoot(base)
	check(t, err)
	defer parent.Close()
	check(t, parent.Mkdir("work", 0700))
	check(t, parent.WriteFile("work/keep", nil, 0600))
	check(t, parent.Chmod("work", 0555))
	uid := uint32(os.Getuid())
	if err := removeDirectory(parent, "work", uid+1); !errors.Is(err, fs.ErrPermission) {
		t.Fatal(err)
	}
	info, err := parent.Stat("work")
	check(t, err)
	if info.Mode().Perm() != 0555 {
		t.Fatal("foreign mode changed")
	}
	requireContent(t, base+"/work/keep", "", 0600)
	dir, err := parent.OpenRoot("work")
	check(t, err)
	check(t, parent.Rename("work", "moved"))
	if err := unlinkDirectory(parent, "work", dir); !errors.Is(err, fs.ErrNotExist) {
		t.Fatal("missing entry", err)
	}
	check(t, parent.Mkdir("work", 0700))
	if err := unlinkDirectory(parent, "work", dir); err == nil || !strings.Contains(err.Error(), "replaced") {
		t.Fatal(err)
	}
	writable, err := parent.Stat("work")
	check(t, err)
	check(t, dir.Close())
	if _, err := sameDirectory(dir, parent.Lstat, "work"); err == nil {
		t.Fatal("read closed directory")
	}
	for _, mode := range []fs.FileInfo{info, writable} {
		if err := clearDirectory(dir, mode, uid); err == nil {
			t.Fatal("cleared closed directory")
		}
	}
	check(t, parent.Chmod("moved", 0700))
}

func TestUnreadableChild(t *testing.T) {
	root := t.TempDir() + "/cache"
	check(t, os.MkdirAll(root+"/locked", 0700))
	check(t, os.Chmod(root+"/locked", 0))
	if err := RemoveTreeOwned(root); !errors.Is(err, fs.ErrPermission) {
		t.Fatalf("missing child failure %v", err)
	}
	check(t, os.Chmod(root+"/locked", 0700))
}
