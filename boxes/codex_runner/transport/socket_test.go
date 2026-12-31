package transport

import (
	"net"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func TestSocketOwnerAndRemoval(t *testing.T) {
	t.Chdir(t.TempDir())
	if err := os.Mkdir("cfg", 0700); err != nil {
		t.Fatal(err)
	}
	socket := "cfg/pool.sock"
	tr := UnixPoolTransport{}
	state := message{"socket_path": socket}
	if _, err := tr.Connect("cfg", state, time.Second); !os.IsNotExist(err) {
		t.Fatalf("missing socket: %v", err)
	}
	if _, err := connect("cfg", "short/bbx-runner-no/pool.sock", "short", time.Second); !os.IsNotExist(err) {
		t.Fatalf("missing short root: %v", err)
	}
	listener, err := net.ListenUnix("unix", &net.UnixAddr{Name: socket, Net: "unix"})
	if err != nil {
		t.Fatal(err)
	}
	defer listener.Close()
	listener.SetUnlinkOnClose(false)
	if err = os.Chmod(socket, 0666); err != nil {
		t.Fatal(err)
	}
	if _, err = tr.Connect("cfg", state, time.Second); err == nil {
		t.Fatal("public socket")
	}
	if err = os.Chmod(socket, 0600); err != nil {
		t.Fatal(err)
	}
	conn, err := tr.Connect("cfg", state, time.Second)
	if err != nil {
		t.Fatal(err)
	}
	conn.Close()
	if err = os.Chmod("cfg", 0500); err != nil {
		t.Fatal(err)
	}
	err = RemoveSocket("cfg", socket)
	if restore := os.Chmod("cfg", 0700); restore != nil {
		t.Fatal(restore)
	}
	if err == nil {
		t.Fatal("removed from read-only directory")
	}
	if err = RemoveSocket("cfg", socket); err != nil {
		t.Fatal(err)
	}
	if _, err = os.Stat(socket); !os.IsNotExist(err) {
		t.Fatal("socket remained")
	}
	if err = RemoveSocket("cfg", socket); err != nil {
		t.Fatal(err)
	}
	if err = RemoveSocket("cfg", "unowned"); err != nil {
		t.Fatal(err)
	}
	if err = os.WriteFile(socket, nil, 0600); err != nil {
		t.Fatal(err)
	}
	if err = RemoveSocket("cfg", socket); err != nil {
		t.Fatal(err)
	}
	if _, err = os.Stat(socket); err != nil {
		t.Fatal("removed regular file")
	}
	if err = RemoveSocket(socket, filepath.Join(socket, SocketName)); err == nil {
		t.Fatal("expected not a directory")
	}
}

func TestLongConfigPrivateSocketDirectory(t *testing.T) {
	root := t.TempDir()
	cfg := filepath.Join(root, strings.Repeat("q", 110))
	if err := os.Mkdir(cfg, 0700); err != nil {
		t.Fatal(err)
	}
	if _, err := newSocketPath(cfg, filepath.Join(root, "absent")); err == nil {
		t.Fatal("created missing parent")
	}
	socket, err := newSocketPath(cfg, root)
	if err != nil {
		t.Fatal(err)
	}
	dir := filepath.Dir(socket)
	if filepath.Dir(dir) != root {
		t.Fatalf("wrong socket root: %s", dir)
	}
	if err := os.Chmod(dir, 0755); err != nil {
		t.Fatal(err)
	}
	if _, err := newSocketPath(cfg, root); err == nil {
		t.Fatal("public directory")
	}
	if err := os.Chmod(dir, 0700); err != nil {
		t.Fatal(err)
	}
	if err := removeSocket(cfg, socket, root); err != nil {
		t.Fatal(err)
	}
	if err := removeSocket(cfg, socket, root); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(cfg, dir); err != nil {
		t.Fatal(err)
	}
	if _, err := newSocketPath(cfg, root); err == nil {
		t.Fatal("symlink accepted")
	}
}
