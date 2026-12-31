package jobhost

import (
	"errors"
	"io"
	"os"
	"path/filepath"
	"regexp"
	"syscall"
	"time"

	"bbx-go/assembly/egress"
	"bbx-go/contracts/cli/receipt"
	"bbx-go/contracts/ports/runner"
	"bbx-go/contracts/primitives/jsonstrict"
	"bbx-go/vocab"
)

const (
	redacted      = "REDACTED"
	internalError = "INTERNAL_ERROR"
)

var (
	safeCode  = regexp.MustCompile(`^[A-Z][A-Z0-9_]{0,95}$`)
	safeLease = regexp.MustCompile(`^[a-zA-Z0-9_-]{1,128}$`)
)

func diagnose(out io.Writer, lease, code string) {
	if !safeCode.MatchString(code) {
		code = internalError
	}
	if !safeLease.MatchString(lease) {
		lease = redacted
	}
	_ = egress.EmitDiagStderr(out, map[string]any{"code": code, "lease_id": lease}, true)
}

func failureCode(out io.Writer, key string, err error) int {
	var failure *vocab.BbxError
	if errors.As(err, &failure) {
		diagnose(out, key, failure.Code)
		if failure.ExitCode != 0 {
			return failure.ExitCode
		}
	} else {
		diagnose(out, key, internalError)
	}
	return 1
}

func awaitGO(in *os.File, timeout time.Duration) bool {
	fd := int(in.Fd())
	var ready syscall.FdSet
	if fd < 0 || fd >= len(ready.Bits)*32 {
		return false
	}
	ready.Bits[fd/32] = 1 << (fd % 32)
	tv := syscall.NsecToTimeval(timeout.Nanoseconds())
	if err := syscall.Select(fd+1, &ready, nil, nil, &tv); err != nil || ready.Bits[fd/32] == 0 {
		return false
	}
	var buf [len(authorization)]byte
	n, err := in.Read(buf[:])
	return err == nil && string(buf[:n]) == authorization
}

func run(repo, wire string, build func() (Runtime, error)) (string, error) {
	value, err := jsonstrict.Decode([]byte(wire))
	if err != nil {
		return redacted, err
	}
	data, _ := value.(map[string]any)
	result, err := receipt.RestoreSubmitResult(data)
	if err != nil {
		return redacted, err
	}
	key := redacted
	if len(result.Tickets) == 1 {
		key = result.Tickets[0].LeaseID
	}
	rt, err := build()
	if err != nil {
		return key, err
	}
	lock, err := rt.OpenWriter(rt.ConfigDir, rt.SnapshotRoot)
	if err != nil {
		return key, err
	}
	if lock != nil {
		defer lock.Close()
	}
	return key, rt.OCC.RunCamp(repo, result)
}

// Main accepts an optional CLI argument separator, an absolute repo and a
// compact receipt. The runtime is built only after authorization and decoding.
func Main(args []string, in *os.File, diagnostics io.Writer, build func() (Runtime, error)) int {
	if len(args) > 0 && args[0] == "--" {
		args = args[1:]
	}
	if len(args) != 2 || !filepath.IsAbs(args[0]) {
		diagnose(diagnostics, redacted, "INVALID_ARGUMENTS")
		return 2
	}
	if !awaitGO(in, runner.JobHostGoTimeoutSec*time.Second) {
		return 1
	}
	key, err := run(args[0], args[1], build)
	if err != nil {
		return failureCode(diagnostics, key, err)
	}
	return 0
}
