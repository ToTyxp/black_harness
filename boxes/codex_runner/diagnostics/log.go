// Package diagnostics owns bounded private pool and app-server stderr logs.
package diagnostics

import (
	"errors"
	"io"
	"os"
	"syscall"

	"bbx-go/contracts/primitives/atomicio"
	"bbx-go/contracts/primitives/textbudget"
)

const (
	LogLimit  = 1024 * 1024
	DaemonLog = "pool-daemon.stderr.log"
)

func privateLog(info os.FileInfo) bool {
	stat := info.Sys().(*syscall.Stat_t)
	return info.Mode().IsRegular() && stat.Uid == uint32(os.Getuid()) && stat.Nlink == 1
}

func OpenLog(path string, initial []byte) (*os.File, error) {
	info, err := os.Lstat(path)
	if err != nil && !os.IsNotExist(err) {
		return nil, err
	}
	if info != nil && !privateLog(info) {
		return nil, errors.New("Invalid diagnostic file")
	}
	if err := atomicio.WriteBytesAtomic(path, initial, 0600); err != nil {
		return nil, err
	}
	return openPublished(path)
}

func openPublished(path string) (*os.File, error) {
	stream, err := os.OpenFile(path, os.O_WRONLY|os.O_APPEND|syscall.O_NOFOLLOW|syscall.O_NONBLOCK, 0)
	if err != nil {
		return nil, err
	}
	info, statErr := stream.Stat()
	current, pathErr := os.Lstat(path)
	if statErr != nil || pathErr != nil || !privateLog(info) || info.Mode().Perm() != 0600 || !os.SameFile(info, current) {
		return nil, errors.Join(errors.New("Diagnostic file replaced or permissions changed"), statErr, pathErr, stream.Close())
	}
	return stream, nil
}

type RollingLog struct {
	stream *os.File
	path   string
	buf    *textbudget.HeadTailBytesBuffer
	size   int
}

func NewRollingLog(stream *os.File, path string) *RollingLog {
	buf, _ := textbudget.NewHeadTailBytesBuffer(LogLimit / 2) // fixed positive limit
	return &RollingLog{stream: stream, path: path, buf: buf}
}

// Keep the descriptor inherited as stderr, including its inheritance flag.
func replaceFile(original, replacement *os.File) error {
	fd := original.Fd()
	flags, _, errno := syscall.Syscall(syscall.SYS_FCNTL, fd, syscall.F_GETFD, 0)
	if errno != 0 {
		return errno
	}
	if err := syscall.Dup2(int(replacement.Fd()), int(fd)); err != nil {
		return err
	}
	if flags&syscall.FD_CLOEXEC != 0 {
		syscall.CloseOnExec(int(fd))
	}
	return nil
}

func (l *RollingLog) Write(chunk []byte) (int, error) {
	l.buf.Feed(chunk)
	if l.size+len(chunk) <= LogLimit {
		n, err := l.stream.Write(chunk)
		l.size += n
		return n, err
	}
	preview := []byte(l.buf.Text())
	replacement, err := OpenLog(l.path, preview)
	if err != nil {
		return 0, err
	}
	if err := errors.Join(replaceFile(l.stream, replacement), replacement.Close()); err != nil {
		return 0, err
	}
	l.size = len(preview)
	return len(chunk), nil
}

// DrainStderr consumes the remaining input even on a sink failure, so a
// diagnostics problem cannot leave the subprocess blocked on stderr.
func DrainStderr(source io.Reader, path string) error {
	stream, err := OpenLog(path, nil)
	if err == nil {
		_, copyErr := io.CopyBuffer(NewRollingLog(stream, path), source, make([]byte, 65536))
		err = errors.Join(copyErr, stream.Close())
	}
	if err != nil {
		_, drainErr := io.Copy(io.Discard, source)
		return errors.Join(err, drainErr)
	}
	return nil
}
