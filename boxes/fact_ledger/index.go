package fact_ledger

import (
	"bytes"
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"io"
	"os"
	"regexp"
	"slices"
	"strings"
	"syscall"

	"bbx-go/contracts/primitives/jsonstrict"
)

const (
	indexVersion = 2
	anchorBytes  = 256
)

var mergeSession = regexp.MustCompile("^merge_sess_.+_[0-9a-fA-F]{12}$")

func referenceKey(ref string) string {
	if mergeSession.MatchString(ref) {
		return ref[:len(ref)-12] + strings.ToLower(ref[len(ref)-12:])
	}
	return ref
}

func synthetic(ref string) bool {
	for _, prefix := range []string{"merge_cli_", "merge_sess_", "sess_ptr_", "plan_sess_", "post_error_"} {
		if strings.HasPrefix(ref, prefix) {
			return true
		}
	}
	return false
}

type dayKeys struct {
	device, inode, size, modified, changed, offset int
	anchor                                         string
	keys, refs                                     map[string]string
}

func emptyDay() *dayKeys {
	return &dayKeys{keys: make(map[string]string), refs: make(map[string]string)}
}

func remember(domain, other map[string]string, token, id string) {
	if synthetic(token) && other[token] != "" {
		id = other[token]
	}
	if domain[token] == "" {
		domain[token] = id
	}
}

func (d *dayKeys) reference(ref string) string {
	if synthetic(ref) && d.keys[ref] != "" {
		return d.keys[ref]
	}
	return d.refs[ref]
}

func (d *dayKeys) include(record map[string]any) error {
	id, _ := record["event_id"].(string)
	key, keyed := record["idempotency_key"].(string)
	if id == "" {
		if keyed {
			return errors.New("Missing event ID for ledger key")
		}
		return nil
	}
	if keyed {
		remember(d.keys, d.refs, referenceKey(key), id)
	}
	remember(d.refs, d.keys, id, id)
	if ref, ok := record["preflight_event_id"].(string); ok {
		remember(d.refs, d.keys, referenceKey(ref), id)
	}
	return nil
}

func digest(data []byte) string {
	sum := sha256.Sum256(data)
	return hex.EncodeToString(sum[:])
}

func snapshotName(name string) string { return "." + name + ".keys-v2" }

func domain(raw any) map[string]string {
	values, ok := raw.(map[string]any)
	if !ok {
		return nil
	}
	out := make(map[string]string, len(values))
	for key, v := range values {
		id, _ := v.(string)
		if id == "" || key != referenceKey(key) {
			return nil
		}
		out[key] = id
	}
	return out
}

// A snapshot is disposable. A bad checksum, incompatible schema or split
// receipt requires rebuilding from the journal in original append order.
func loadDay(dir *os.Root, name string) *dayKeys {
	data, err := readRegular(dir, snapshotName(name))
	checksum, payload, ok := bytes.Cut(data, []byte{'\n'})
	if err != nil || !ok || string(checksum) != digest(payload) {
		return nil
	}
	raw, err := jsonstrict.Decode(payload)
	fields, _ := raw.(map[string]any)
	if err != nil || len(fields) != 10 || fields["version"] != indexVersion {
		return nil
	}
	d := &dayKeys{}
	for key, dest := range map[string]*int{
		"device": &d.device, "inode": &d.inode, "size": &d.size, "modified": &d.modified, "changed": &d.changed, "offset": &d.offset,
	} {
		n, ok := fields[key].(int)
		if !ok {
			return nil
		}
		*dest = n
	}
	d.anchor, ok = fields["anchor"].(string)
	d.keys, d.refs = domain(fields["keys"]), domain(fields["refs"])
	if !ok || d.offset < 0 || d.offset > d.size || d.keys == nil || d.refs == nil {
		return nil
	}
	for key, id := range d.keys {
		if synthetic(key) && d.refs[key] != "" && d.refs[key] != id {
			return nil
		}
	}
	return d
}

func (d *dayKeys) fields() map[string]any {
	return map[string]any{"version": indexVersion, "device": d.device, "inode": d.inode,
		"size": d.size, "modified": d.modified, "changed": d.changed, "offset": d.offset,
		"anchor": d.anchor, "keys": d.keys, "refs": d.refs}
}

func saveDay(dir *os.Root, name string, d *dayKeys) error {
	data, err := encodeRecord(d.fields())
	if err != nil {
		return err
	}
	tmp := ".keys-" + rand.Text() + ".tmp"
	file, err := openRegular(dir, tmp, os.O_WRONLY|os.O_CREATE|os.O_EXCL)
	if err != nil {
		return err
	}
	defer file.Close()
	err = publishDay(dir, file, tmp, snapshotName(name), data)
	if err != nil {
		return errors.Join(err, dir.Remove(tmp))
	}
	return syncDir(dir)
}

func publishDay(dir *os.Root, file *os.File, tmp, target string, payload []byte) error {
	if err := writeSynced(file, append([]byte(digest(payload)+"\n"), payload...)); err != nil {
		return err
	}
	return dir.Rename(tmp, target)
}

func anchor(file *os.File, offset int) (string, error) {
	part := make([]byte, min(anchorBytes, offset))
	_, err := file.ReadAt(part, int64(offset-len(part)))
	return digest(part), err
}

func refreshDay(dir *os.Root, name string, d *dayKeys) (*dayKeys, bool, error) {
	if d == nil {
		d = loadDay(dir, name)
	}
	file, err := openRegular(dir, name, os.O_RDONLY)
	if err != nil {
		return nil, false, err
	}
	defer file.Close()
	return refreshFile(file, d)
}

func refreshFile(file *os.File, d *dayKeys) (*dayKeys, bool, error) {
	info, err := file.Stat()
	if err != nil {
		return nil, false, err
	}
	stat := info.Sys().(*syscall.Stat_t)
	device, inode := int(stat.Dev), int(stat.Ino)
	size, modified, changed := int(info.Size()), int(info.ModTime().UnixNano()), int(stat.Ctimespec.Nano())
	if d != nil && d.device == device && d.inode == inode {
		if d.size == size && d.modified == modified && d.changed == changed {
			return d, false, nil
		}
		if size > d.offset {
			prefix, err := anchor(file, d.offset)
			if err != nil {
				return nil, false, err
			}
			if prefix == d.anchor {
				return scanSuffix(file, d, size, modified, changed)
			}
		}
	}
	d = emptyDay()
	d.device, d.inode = device, inode
	return scanSuffix(file, d, size, modified, changed)
}

func scanSuffix(file *os.File, d *dayKeys, size, modified, changed int) (*dayKeys, bool, error) {
	start := d.offset
	section := io.NewSectionReader(file, int64(start), int64(size-start))
	var invalid error
	err := readRecords(section, nil, func(record map[string]any, offset int64) bool {
		invalid = d.include(record)
		d.offset = start + int(offset)
		return invalid == nil
	})
	if err != nil || invalid != nil {
		return nil, false, errors.Join(err, invalid)
	}
	d.size, d.modified, d.changed = size, modified, changed
	d.anchor, err = anchor(file, d.offset)
	return d, true, err
}

// Each index lives for exactly one locked append. Receipt lookup uses the
// newest ordinary key, but the earliest reservation or synthetic reference.
type writeIndex struct {
	dir             *os.Root
	single          bool
	names           []string
	days            map[string]*dayKeys
	dirty, replayed map[string]bool
	pending         *dayKeys
}

func newWriteIndex(dir *os.Root, single bool) *writeIndex {
	return &writeIndex{dir: dir, single: single, days: map[string]*dayKeys{}, dirty: map[string]bool{}, replayed: map[string]bool{}, pending: emptyDay()}
}

func (idx *writeIndex) day(name string) (*dayKeys, error) {
	if d := idx.days[name]; d != nil {
		return d, nil
	}
	d, changed, err := refreshDay(idx.dir, name, nil)
	idx.days[name] = d
	if changed {
		idx.dirty[name] = true
	}
	return d, err
}

func (idx *writeIndex) find(token string, keyed, reservation bool) (string, error) {
	if keyed && synthetic(token) {
		keyed, reservation = false, true
	}
	if keyed && idx.pending.keys[token] != "" {
		return idx.pending.keys[token], nil
	}
	if idx.names == nil {
		names, err := dailyFiles(idx.dir)
		if err != nil {
			return "", err
		}
		idx.names = append([]string{}, names...)
	}
	for i := range idx.names {
		if keyed {
			i = len(idx.names) - 1 - i
		}
		name := idx.names[i]
		d, err := idx.day(name)
		if err != nil {
			return "", err
		}
		id := d.reference(token)
		if keyed {
			id = d.keys[token]
		}
		if id != "" {
			if keyed || !idx.single || reservation || d.refs[token] == "" {
				idx.replayed[name] = true
			}
			return id, nil
		}
	}
	if keyed {
		return "", nil
	}
	return idx.pending.reference(token), nil
}

func (idx *writeIndex) stage(name string, record map[string]any) {
	// Records created by the ledger already carry the new event ID.
	_ = idx.pending.include(record)
	if record["idempotency_key"] != nil || record["preflight_event_id"] != nil || record["action"] == "turn_preflight" {
		idx.dirty[name] = true
	}
}

func (idx *writeIndex) publish() error {
	for name := range idx.replayed {
		if err := syncRecordFile(idx.dir, name); err != nil {
			return err
		}
	}
	for name := range idx.dirty {
		d, _, err := refreshDay(idx.dir, name, idx.days[name])
		if err != nil {
			return err
		}
		if err := saveDay(idx.dir, name, d); err != nil {
			return err
		}
	}
	return nil
}

func hasReference(dir *os.Root, ref string) (bool, error) {
	ref = referenceKey(ref)
	target := ""
	if eventPattern.MatchString(ref) {
		target = ref[4:8] + "-" + ref[8:10] + "-" + ref[10:12] + ".jsonl"
		if isDailyFile(dir, target) {
			d, _, err := refreshDay(dir, target, nil)
			if err != nil || d.refs[ref] != "" {
				return err == nil, err
			}
		}
	}
	names, err := dailyFiles(dir)
	if err != nil {
		return false, err
	}
	for _, name := range slices.Backward(names) {
		if name == target {
			continue
		}
		d, _, err := refreshDay(dir, name, nil)
		if err != nil || d.reference(ref) != "" {
			return err == nil, err
		}
	}
	return false, nil
}
