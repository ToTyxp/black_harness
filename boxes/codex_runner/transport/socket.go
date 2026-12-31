package transport

import (
	"errors"
	"io"
	"net"
	"os"
	"path/filepath"
	"strings"
	"syscall"
	"time"

	"bbx-go/boxes/codex_runner/protocol"
	"bbx-go/contracts/primitives/runtimeenv"
)

const (
	SocketName      = "pool.sock"
	SocketPrefix    = "bbx-runner-"
	ShortSocketRoot = "/tmp"
)

type UnixPoolTransport struct {
	Daemon string
	Stderr io.Writer
}

func owned(path string, mode uint32) (bool, error) {
	var info syscall.Stat_t
	if err := syscall.Lstat(path, &info); err != nil {
		return false, err
	}
	return int(info.Uid) == os.Getuid() && uint32(info.Mode) == mode, nil
}

func socketPath(config, path, shortRoot string) (bool, error) {
	if path == filepath.Join(config, SocketName) {
		return true, nil
	}
	dir := filepath.Dir(path)
	if filepath.Join(dir, SocketName) != path || !strings.HasPrefix(filepath.Base(dir), SocketPrefix) || filepath.Dir(dir) != shortRoot {
		return false, nil
	}
	return owned(dir, syscall.S_IFDIR|0700)
}

func NewSocketPath(config string) (string, error) { return newSocketPath(config, ShortSocketRoot) }
func newSocketPath(config, root string) (string, error) {
	path := runtimeenv.ResolvePoolSocketPath(config, root)
	dir := filepath.Dir(path)
	if dir == config {
		return path, nil
	}
	if err := os.Mkdir(dir, 0700); err != nil && !errors.Is(err, os.ErrExist) {
		return "", err
	}
	if valid, err := socketPath(config, path, root); err != nil || !valid {
		return "", protocol.PoolProtocolError("Invalid pool socket directory")
	}
	return path, nil
}

func RemoveSocket(config, path string) error { return removeSocket(config, path, ShortSocketRoot) }
func removeSocket(config, path, root string) error {
	valid, err := socketPath(config, path, root)
	if errors.Is(err, os.ErrNotExist) {
		return nil
	}
	if err != nil || !valid {
		return err
	}
	info, err := os.Lstat(path)
	if err != nil && !errors.Is(err, os.ErrNotExist) {
		return err
	}
	if err == nil && info.Mode()&os.ModeSocket != 0 {
		if err := syscall.Unlink(path); err != nil && !errors.Is(err, os.ErrNotExist) {
			return err
		}
	}
	if dir := filepath.Dir(path); dir != config {
		if err := syscall.Rmdir(dir); !errors.Is(err, os.ErrNotExist) {
			return err
		}
	}
	return nil
}

func (UnixPoolTransport) Connect(config string, state protocol.Message, timeout time.Duration) (net.Conn, error) {
	path, _ := state["socket_path"].(string)
	return connect(config, path, ShortSocketRoot, timeout)
}

func connect(config, path, shortRoot string, timeout time.Duration) (net.Conn, error) {
	valid, err := socketPath(config, path, shortRoot)
	if err != nil {
		return nil, err
	}
	if !valid {
		return nil, protocol.PoolProtocolError("Invalid pool socket path")
	}
	valid, err = owned(path, syscall.S_IFSOCK|0600)
	if err != nil {
		return nil, err
	}
	if !valid {
		return nil, protocol.PoolProtocolError("Invalid pool socket permissions")
	}
	dialer := net.Dialer{Deadline: time.Now().Add(timeout)}
	return dialer.Dial("unix", path)
}
