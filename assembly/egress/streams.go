// Package egress emits complete runtime frames to the writer supplied by the
// process owner. The bridge serializes concurrent writes outside this package.
package egress

import (
	"errors"
	"io"
	"maps"
	"strings"
	"syscall"

	"bbx-go/contracts/cli/receipt"
	"bbx-go/contracts/primitives/jsonstrict"
)

func flush(w io.Writer) error {
	if f, ok := w.(interface{ Flush() error }); ok {
		return f.Flush()
	}
	return nil
}

func write(w io.Writer, frame []byte, immediate bool) error {
	n, err := w.Write(frame)
	if err != nil {
		return err
	}
	if n != len(frame) {
		return io.ErrShortWrite
	}
	if immediate {
		return flush(w)
	}
	return nil
}

// EmitCLIReceipt returns false without an error when the reader has gone away.
// A nonzero process exit code takes precedence over a nested tool's raw status.
func EmitCLIReceipt(out io.Writer, payload map[string]any, profile, command string, exitCode int) (bool, error) {
	if exitCode != 0 && payload["exit_code"] != exitCode {
		copy := map[string]any{}
		maps.Copy(copy, payload)
		copy["exit_code"] = exitCode
		payload = copy
	}
	frame, err := receipt.EncodeCLIReceipt(payload, profile, command)
	if err != nil {
		return false, err
	}
	err = write(out, frame, true)
	if errors.Is(err, syscall.EPIPE) || errors.Is(err, io.ErrClosedPipe) {
		return false, nil
	}
	return err == nil, err
}

// EncodeMCPError returns the bounded inner frame without emitting a response.
func EncodeMCPError(payload map[string]any) (string, error) {
	frame, err := receipt.EncodeCLIReceipt(payload, "mcp", "error")
	return string(frame), err
}

// EmitMCPFrame writes a JSON-RPC response or batch in one write.
func EmitMCPFrame(out io.Writer, response any) error {
	data, err := jsonstrict.Marshal(response)
	if err != nil {
		return err
	}
	return write(out, append(data, '\n'), true)
}

func line(out io.Writer, payload any, ascii, immediate bool) error {
	if text, ok := payload.(string); ok {
		return write(out, []byte(strings.TrimSuffix(text, "\n")+"\n"), immediate)
	}
	data, err := jsonstrict.MarshalWith(payload, jsonstrict.Options{EnsureASCII: ascii})
	if err != nil {
		return err
	}
	return write(out, append(data, '\n'), immediate)
}

// EmitHookJSON accepts a hook payload or a pre-encoded line.
func EmitHookJSON(out io.Writer, payload any, ensureASCII bool) error {
	return line(out, payload, ensureASCII, true)
}

func EmitDiagStderr(stderr io.Writer, diag any, immediate bool) error {
	return line(stderr, diag, true, immediate)
}

func FlushStdio(stdout, stderr io.Writer) error {
	if err := flush(stdout); err != nil {
		return err
	}
	return flush(stderr)
}
