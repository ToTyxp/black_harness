package fact_ledger

import (
	"bufio"
	"crypto/rand"
	"encoding/hex"
	"fmt"
	"io"
	"os"
	"regexp"
	"strings"
	"syscall"

	"bbx-go/contracts/primitives/jsonstrict"
)

func openRegular(dir *os.Root, name string, flags int) (*os.File, error) {
	// os.Root may follow an in-root relative link despite O_NOFOLLOW.
	// Reject it before creation, then verify the opened inode against the name.
	if entry, err := dir.Lstat(name); err == nil && entry.Mode()&os.ModeSymlink != 0 {
		return nil, fmt.Errorf("unexpected ledger symlink: %s", name)
	}
	file, err := dir.OpenFile(name, flags|syscall.O_NOFOLLOW|syscall.O_NONBLOCK, 0600)
	if err != nil {
		return nil, err
	}
	if err := checkRegular(dir, name, file, flags&syscall.O_ACCMODE != os.O_RDONLY); err != nil {
		file.Close()
		return nil, err
	}
	return file, nil
}

func checkRegular(dir *os.Root, name string, file *os.File, write bool) error {
	info, err := file.Stat()
	if err != nil {
		return err
	}
	entry, err := dir.Lstat(name)
	if err != nil || !os.SameFile(info, entry) || !info.Mode().IsRegular() || info.Sys().(*syscall.Stat_t).Nlink != 1 {
		return fmt.Errorf("Expected a regular ledger file with one link: %s", file.Name())
	}
	if write && info.Mode().Perm() != 0600 {
		return file.Chmod(0600)
	}
	return nil
}

// Legacy journals encoded non-UTF8 file names with Python surrogateescape.
// Match surrogate pairs and escaped backslashes first so they remain intact.
var jsonEscape = regexp.MustCompile(`\\u[dD][89aAbB][0-9a-fA-F]{2}\\u[dD][c-fC-F][0-9a-fA-F]{2}|\\u[dD][cC][89a-fA-F][0-9a-fA-F]|\\.`)

func legacyRecord(line []byte) map[string]any {
	marker := "__bbx_fs_" + rand.Text() + "__"
	count := 0
	rewritten := jsonEscape.ReplaceAllStringFunc(string(line), func(token string) string {
		if len(token) != 6 {
			return token
		}
		count++
		return marker + token[4:]
	})
	if count == 0 {
		return nil
	}
	raw, err := jsonstrict.Decode([]byte(rewritten))
	if err != nil {
		return nil
	}
	record, _ := raw.(map[string]any)
	local, _ := record["local_only"].(map[string]any)
	for _, field := range []string{"workspace", "repo", "transcript_path"} {
		value, _ := local[field].(string)
		parts := strings.Split(value, marker)
		if len(parts) == 1 {
			continue
		}
		var decoded strings.Builder
		decoded.WriteString(parts[0])
		for _, part := range parts[1:] {
			// Each marker is followed by exactly two verified hex digits.
			b, _ := hex.DecodeString(part[:2])
			decoded.Write(b)
			decoded.WriteString(part[2:])
			count--
		}
		local[field] = map[string]any{"fs_bytes_hex": hex.EncodeToString([]byte(decoded.String()))}
	}
	if count != 0 {
		return nil
	}
	return record
}

// readRecords visits only complete JSONL entries. Offset is relative to the
// supplied stream. Stopping early does not report a partial corruption count.
func readRecords(in io.Reader, onCorrupt func(int), visit func(map[string]any, int64) bool) error {
	r := bufio.NewReader(in)
	var offset int64
	corrupt := 0
	for {
		line, err := r.ReadBytes('\n')
		if err == io.EOF {
			if corrupt > 0 && onCorrupt != nil {
				onCorrupt(corrupt)
			}
			return nil
		}
		if err != nil {
			return err
		}
		offset += int64(len(line))
		raw, err := jsonstrict.Decode(line)
		record, _ := raw.(map[string]any)
		if err != nil {
			record = legacyRecord(line)
		}
		if record == nil {
			corrupt++
			continue
		}
		if !visit(record, offset) {
			return nil
		}
	}
}
