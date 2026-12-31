package fact_ledger

import (
	"bytes"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"os"
	"strings"
	"syscall"
	"time"

	"bbx-go/contracts/primitives/jsonstrict"
)

const (
	eventsName = "events"
	lockName   = ".events.lock"
	tailBlock  = 64 << 10
)

func syncDir(dir *os.Root) error {
	f, err := dir.Open(".")
	if err != nil {
		return err
	}
	defer f.Close()
	return f.Sync()
}

func checkDirectory(dir *os.Root, write bool) error {
	entry, err := os.Lstat(dir.Name())
	info, statErr := dir.Stat(".")
	if err != nil || statErr != nil || !os.SameFile(info, entry) {
		return fmt.Errorf("expected ledger directory without symlink: %s", dir.Name())
	}
	if write && info.Mode().Perm() != 0700 {
		return dir.Chmod(".", 0700)
	}
	return nil
}

// Writers hold a single lock over discovery, deduplication, journal sync and
// publication. Read-only requests never create a missing directory or lock.
func withEvents(path string, write bool, visit func(*os.Root) error) error {
	if write {
		if err := os.MkdirAll(path, 0700); err != nil {
			return err
		}
	}
	dir, err := os.OpenRoot(path)
	if !write && os.IsNotExist(err) {
		return nil
	}
	if err != nil {
		return err
	}
	defer dir.Close()
	if err := checkDirectory(dir, write); err != nil {
		return err
	}
	var lock *os.File
	if write {
		lock, err = openRegular(dir, lockName, os.O_CREATE|os.O_RDWR)
		if err != nil {
			return err
		}
		defer lock.Close()
	}
	return visitEvents(dir, lock, visit)
}

func visitEvents(dir *os.Root, lock *os.File, visit func(*os.Root) error) error {
	write := lock != nil
	if write {
		if err := lockLedger(lock, dir); err != nil {
			return err
		}
	}
	events, err := dir.OpenRoot(eventsName)
	if !write && os.IsNotExist(err) {
		return nil
	}
	if err != nil {
		return err
	}
	defer events.Close()
	if err := checkDirectory(events, write); err != nil {
		return err
	}
	return visit(events)
}

func lockLedger(lock *os.File, dir *os.Root) error {
	if err := syscall.Flock(int(lock.Fd()), syscall.LOCK_EX); err != nil {
		return err
	}
	err := dir.Mkdir(eventsName, 0700)
	if err == nil {
		return syncDir(dir)
	}
	if os.IsExist(err) {
		return nil
	}
	return err
}

func isDailyFile(dir *os.Root, name string) bool {
	stem, ok := strings.CutSuffix(name, ".jsonl")
	if !ok {
		return false
	}
	day, err := time.Parse(time.DateOnly, stem)
	if err != nil || day.Year() == 0 {
		return false
	}
	info, err := dir.Lstat(name)
	return err == nil && info.Mode().IsRegular() && info.Sys().(*syscall.Stat_t).Nlink == 1
}

func dailyFiles(dir *os.Root) ([]string, error) {
	entries, err := fs.ReadDir(dir.FS(), ".")
	var names []string
	for _, entry := range entries {
		if isDailyFile(dir, entry.Name()) {
			names = append(names, entry.Name())
		}
	}
	return names, err
}

// A complete record is a single LF-terminated JSON object. Only a torn final
// line may be discarded. Do not rewrite or repair malformed complete lines.
func truncateTail(file *os.File) error {
	info, err := file.Stat()
	if err != nil {
		return err
	}
	end := info.Size()
	for end > 0 {
		start := max(0, end-tailBlock)
		data := make([]byte, end-start)
		if _, err := file.ReadAt(data, start); err != nil {
			return err
		}
		if last := bytes.LastIndexByte(data, '\n'); last >= 0 {
			end = start + int64(last) + 1
			break
		}
		end = start
	}
	if end == info.Size() {
		return nil
	}
	return file.Truncate(end)
}

func writeSynced(file *os.File, data []byte) error {
	if _, err := file.Write(data); err != nil {
		return err
	}
	return file.Sync()
}

func encodeRecord(record map[string]any) ([]byte, error) {
	return jsonstrict.MarshalWith(record, jsonstrict.Options{Separators: &[2]string{",", ":"}})
}

func appendRecords(dir *os.Root, name string, records []map[string]any) error {
	var buf bytes.Buffer
	for _, record := range records {
		data, err := encodeRecord(record)
		if err != nil {
			return err
		}
		buf.Write(data)
		buf.WriteByte('\n')
	}
	f, err := openRegular(dir, name, os.O_CREATE|os.O_APPEND|os.O_RDWR)
	if err != nil {
		return err
	}
	defer f.Close()
	return appendPayload(dir, f, buf.Bytes())
}

func appendPayload(dir *os.Root, f *os.File, data []byte) error {
	if err := truncateTail(f); err != nil {
		return err
	}
	if err := writeSynced(f, data); err != nil {
		return err
	}
	return syncDir(dir)
}

func syncRecordFile(dir *os.Root, name string) error {
	f, err := openRegular(dir, name, os.O_RDWR)
	if err != nil {
		return err
	}
	defer f.Close()
	return errors.Join(f.Sync(), syncDir(dir))
}

func visitDay(dir *os.Root, name string, visit func(map[string]any, int64) bool) error {
	file, err := openRegular(dir, name, os.O_RDONLY)
	if err != nil {
		return err
	}
	defer file.Close()
	return readRecords(file, nil, visit)
}

func readRegular(dir *os.Root, name string) ([]byte, error) {
	file, err := openRegular(dir, name, os.O_RDONLY)
	if err != nil {
		return nil, err
	}
	defer file.Close()
	return io.ReadAll(file)
}
