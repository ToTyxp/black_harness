package mcp

import (
	"bytes"
	"fmt"
	"io"
	"maps"
	"os"
	"path/filepath"
	"strings"
	"syscall"
	"time"
	"unicode/utf8"

	"bbx-go/contracts/cli/receipt"
	"bbx-go/contracts/primitives/jsonstrict"
	"bbx-go/contracts/primitives/runtimeenv"
	"bbx-go/vocab"
)

const inputChunk = 4096

type frame struct {
	pending  []byte
	draining bool
}

func (b *bridge) frameError(code, message string) {
	response := rpcError(nil, -32700, message)
	if event := b.record(code); event != "" {
		response["error"].(object)["data"] = object{"preflight_event_id": event}
	}
	b.send(response)
}

func (b *bridge) line(line []byte) {
	if !utf8.Valid(line) {
		b.frameError("INVALID_UTF8", "Parse error")
		return
	}
	value, err := jsonstrict.Load(line, "mcp")
	if err != nil {
		code := err.(*vocab.BbxError).Code
		b.frameError(code, fmt.Sprintf("Parse error (%s)", code))
		return
	}
	b.receive(value)
}

func (f *frame) consume(b *bridge, chunk []byte) {
	for len(chunk) > 0 && !b.stopped.Load() {
		part, rest, newline := bytes.Cut(chunk, []byte{'\n'})
		chunk = rest
		if !f.draining {
			if len(f.pending)+len(part) > receipt.MCPOutputLimitBytes {
				f.pending = nil
				f.draining = true
				b.frameError("MCP_FRAME_TOO_LARGE", "MCP input frame exceeds the byte limit")
			} else {
				f.pending = append(f.pending, part...)
				if newline {
					b.line(f.pending)
					f.pending = f.pending[:0]
				}
			}
		}
		if newline {
			f.draining = false
		}
	}
}

// Poll the Darwin descriptor without a buffered reader or a goroutine that
// could pull the next request out of the kernel before an exec handover.
func readable(in *os.File, interval float64) (bool, error) {
	fd := int(in.Fd())
	var set syscall.FdSet
	if fd < 0 || fd >= 32*len(set.Bits) {
		return false, syscall.EBADF
	}
	set.Bits[fd/32] = 1 << (fd % 32)
	tv := syscall.NsecToTimeval(int64(interval * float64(time.Second)))
	err := syscall.Select(fd+1, &set, nil, nil, &tv)
	return set.Bits[fd/32] != 0, err
}

func (b *bridge) serve(in *os.File) error {
	var f frame
	var chunk [inputChunk]byte
	for !b.stopped.Load() {
		ready, err := readable(in, b.timeout.IOPollSec)
		if err != nil && err != syscall.EINTR {
			return err
		}
		if !f.draining && len(f.pending) == 0 {
			b.handover()
		}
		if !ready || err != nil {
			continue
		}
		n, err := in.Read(chunk[:])
		if err == io.EOF {
			if len(f.pending) > 0 {
				b.line(f.pending)
			}
			return nil
		}
		if err != nil {
			return err
		}
		f.consume(b, chunk[:n])
	}
	return nil
}

func inside(dir, base string) bool {
	return dir == base || strings.HasPrefix(dir, base+string(filepath.Separator))
}

func (config *Config) detachSnapshot(anchor func(map[string]string) error) error {
	root := filepath.Dir(filepath.Dir(config.Entry))
	snapshot := filepath.Dir(root)
	releases := filepath.Dir(snapshot)
	if filepath.Base(root) == "bbx-runtime" && inside(config.Workspace, snapshot) {
		anchored := map[string]string{}
		maps.Copy(anchored, config.Env)
		config.Env = anchored
		if err := anchor(config.Env); err != nil {
			return err
		}
		if err := os.Chdir(releases); err != nil {
			return err
		}
	}
	if installed(root) && inside(config.Workspace, releases) {
		config.Workspace = ""
	}
	return nil
}

// Serve runs one stdio session. Relative launch settings are anchored before
// changing away from a release directory so that the old release can be GC’d.
func Serve(config Config, in *os.File, out, diagnostics io.Writer) error {
	if err := config.detachSnapshot(runtimeenv.AnchorRuntimePaths); err != nil {
		return err
	}
	b := newBridge(config, out, diagnostics)
	defer b.finish()
	return b.serve(in)
}
