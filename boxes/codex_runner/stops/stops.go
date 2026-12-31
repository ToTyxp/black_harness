// Package stops persists private, lease-bound evidence independent of pool lifetime.
package stops

import (
	"crypto/sha256"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"syscall"

	"bbx-go/boxes/codex_runner/home"
	"bbx-go/boxes/codex_runner/protocol"
	"bbx-go/contracts/ports/runner"
	"bbx-go/contracts/primitives/atomicio"
	"bbx-go/contracts/primitives/jsonstrict"
)

type files struct{ start, stop string }

func paths(config string, id runner.AttemptIdentity) (files, error) {
	// The digest covers the Python dataclass's declaration order and trailing LF.
	wire, err := jsonstrict.Marshal(jsonstrict.Object{
		{Key: "request_id", Value: id.RequestID}, {Key: "attempt_id", Value: id.AttemptID},
		{Key: "lease_id", Value: id.LeaseID}, {Key: "generation", Value: id.Generation},
	})
	if err != nil {
		return files{}, err
	}
	name := fmt.Sprintf("%x.json", sha256.Sum256(append(wire, '\n')))
	return files{filepath.Join(config, "turn-starts", name), filepath.Join(config, "turn-stops", name)}, id.Validate()
}

func present(path string) (bool, error) {
	_, err := os.Lstat(path)
	if os.IsNotExist(err) {
		return false, nil
	}
	return err == nil, err
}

func HasRecord(config string, id runner.AttemptIdentity) (bool, error) {
	pair, err := paths(config, id)
	if err != nil {
		return false, err
	}
	if found, err := present(pair.stop); err != nil || found {
		return found, err
	}
	return present(pair.start)
}

func record(id runner.AttemptIdentity, pool string) protocol.Message {
	return protocol.Message{"request_id": id.RequestID, "attempt_id": id.AttemptID, "lease_id": id.LeaseID, "generation": id.Generation, "pool_instance_id": pool}
}
func unstarted(id runner.AttemptIdentity, pool string) protocol.Message {
	msg := record(id, pool)
	msg["not_started"] = true
	return msg
}

func write(path string, msg protocol.Message) error {
	if err := home.PrivateDirectory(filepath.Dir(path)); err != nil {
		return err
	}
	data, err := protocol.Encode(msg)
	if err != nil {
		return err
	}
	return home.WritePrivate(path, data)
}

func field(s *string) any {
	if s == nil {
		return nil
	}
	return *s
}

func boundRecord(config, requestID, attemptID string, b runner.PoolBinding, appPID *int) error {
	id := runner.AttemptIdentity{RequestID: requestID, AttemptID: attemptID, LeaseID: b.LeaseID, Generation: b.Generation}
	pair, err := paths(config, id)
	if err != nil {
		return err
	}
	data := record(id, b.PoolInstanceID)
	data["thread_id"], data["turn_id"] = field(b.ThreadID), field(b.TurnID)
	if appPID == nil {
		return write(pair.stop, data)
	}
	return writeStart(pair.start, data, *appPID)
}

func RecordStart(config, requestID, attemptID string, binding runner.PoolBinding, appPID int) error {
	return boundRecord(config, requestID, attemptID, binding, &appPID)
}

func RecordStop(config, requestID, attemptID string, binding runner.PoolBinding) error {
	return boundRecord(config, requestID, attemptID, binding, nil)
}

func writeStart(path string, data protocol.Message, pid int) error {
	data["pool_pid"], data["app_pid"] = os.Getpid(), pid
	return write(path, data)
}

func RecordDetachingUnstarted(config string, id runner.AttemptIdentity, pool string, appPID int) error {
	found, err := HasRecord(config, id)
	if err != nil {
		return err
	}
	if found {
		return errors.New("Conflicting attempt receipt")
	}
	pair, _ := paths(config, id)
	return writeStart(pair.start, unstarted(id, pool), appPID)
}

func RecordUnstarted(config string, id runner.AttemptIdentity, pool string) (runner.StopConfirmation, error) {
	var empty runner.StopConfirmation
	pair, err := paths(config, id)
	if err != nil {
		return empty, err
	}
	found, err := present(pair.stop)
	if err != nil {
		return empty, err
	}
	if found {
		binding := runner.PoolBinding{PoolInstanceID: pool, LeaseID: id.LeaseID, Generation: id.Generation}
		proof := ReadStop(config, id.RequestID, id.AttemptID, binding, nil)
		if !proof.ProvesUnstarted(id) {
			return empty, errors.New("Conflicting stop receipt")
		}
		return proof, atomicio.SyncDirectory(filepath.Dir(pair.stop))
	}
	if !compatibleStart(pair.start, id, pool) {
		return empty, errors.New("Conflicting start receipt")
	}
	if err = write(pair.stop, unstarted(id, pool)); err != nil {
		return empty, err
	}
	return notStarted(id, pool), nil
}

func removeStart(path string) error {
	err := syscall.Unlink(path)
	if os.IsNotExist(err) {
		return nil
	}
	if err != nil {
		return err
	}
	return atomicio.SyncDirectory(filepath.Dir(path))
}

func RemoveStart(config string, id runner.AttemptIdentity) error {
	pair, err := paths(config, id)
	if err != nil {
		return err
	}
	return removeStart(pair.start)
}

func owned(info os.FileInfo, mode os.FileMode) bool {
	return info != nil && info.Mode() == mode && info.Sys().(*syscall.Stat_t).Uid == uint32(os.Getuid())
}

// ReadPrivate accepts only an owned regular file under a private directory.
// The check on the open handle binds the size and permissions to the bytes read.
func ReadPrivate(path string) (protocol.Message, error) {
	parent, err := os.Lstat(filepath.Dir(path))
	if err != nil {
		return nil, err
	}
	if !owned(parent, os.ModeDir|0700) {
		return nil, errors.New("Invalid receipt directory")
	}
	f, err := os.OpenFile(path, os.O_RDONLY|syscall.O_NOFOLLOW|syscall.O_NONBLOCK, 0)
	if err != nil {
		return nil, err
	}
	defer f.Close()
	info, err := f.Stat()
	if err != nil || !owned(info, 0600) || info.Size() > protocol.MessageLimit {
		return nil, errors.New("Invalid receipt file")
	}
	return decodePrivate(f)
}

func decodePrivate(f io.Reader) (protocol.Message, error) {
	data, err := io.ReadAll(io.LimitReader(f, protocol.MessageLimit+1))
	if err != nil || len(data) > protocol.MessageLimit {
		return nil, errors.New("Invalid receipt data")
	}
	value, err := jsonstrict.Decode(data)
	obj, ok := value.(map[string]any)
	if !ok || err != nil {
		return nil, errors.New("Invalid receipt")
	}
	return obj, nil
}

type pids struct{ pool, app int }

func readStart(path string) (protocol.Message, pids, error) {
	data, err := ReadPrivate(path)
	if err != nil {
		return nil, pids{}, err
	}
	pool, _ := data["pool_pid"].(int)
	app, _ := data["app_pid"].(int)
	if pool <= 0 || app <= 0 {
		return nil, pids{}, errors.New("Invalid process")
	}
	delete(data, "pool_pid")
	delete(data, "app_pid")
	return data, pids{pool, app}, nil
}

func startBinding(data protocol.Message) (runner.AttemptIdentity, runner.PoolBinding, bool) {
	req, _ := data["request_id"].(string)
	attempt, _ := data["attempt_id"].(string)
	lease, _ := data["lease_id"].(string)
	generation, _ := data["generation"].(int)
	pool, _ := data["pool_instance_id"].(string)
	thread, _ := data["thread_id"].(string)
	turn, _ := data["turn_id"].(string)
	id, err := runner.NewAttemptIdentity(req, attempt, lease, generation)
	binding := runner.PoolBinding{PoolInstanceID: pool, ThreadID: &thread, TurnID: &turn, LeaseID: lease, Generation: generation}
	return id, binding, err == nil && len(data) == 7 && strings.TrimSpace(pool) != "" && strings.TrimSpace(thread) != "" && strings.TrimSpace(turn) != ""
}

func compatibleStart(path string, id runner.AttemptIdentity, pool string) bool {
	data, _, err := readStart(path)
	if err != nil {
		return os.IsNotExist(err)
	}
	if data["not_started"] == true {
		return reflect.DeepEqual(data, unstarted(id, pool))
	}
	other, binding, valid := startBinding(data)
	return valid && other == id && binding.PoolInstanceID == pool && strings.HasPrefix(*binding.TurnID, "pending-")
}

// CoveredStarts removes only a start with a matching, durable stop.
func CoveredStarts(config string, apply bool) ([]string, error) {
	var covered []string
	dir := filepath.Join(config, "turn-starts")
	info, err := os.Lstat(dir)
	if err != nil || !info.IsDir() {
		return covered, nil
	}
	entries, err := os.ReadDir(dir)
	if err != nil {
		return nil, err
	}
	for _, entry := range entries {
		if !strings.HasSuffix(entry.Name(), ".json") {
			continue
		}
		path := filepath.Join(dir, entry.Name())
		data, _, _ := readStart(path)
		id, _, valid := startBinding(data)
		if !valid {
			continue
		}
		pair, _ := paths(config, id)
		if pair.start != path {
			continue
		}
		stop, _ := ReadPrivate(pair.stop)
		if !reflect.DeepEqual(stop, data) {
			continue
		}
		covered = append(covered, path)
	}
	if apply {
		return removeCovered(covered)
	}
	return covered, nil
}

func removeCovered(paths []string) ([]string, error) {
	for i, path := range paths {
		if err := removeStart(path); err != nil {
			return paths[:i], err
		}
	}
	return paths, nil
}

// The stop is renamed into place before the start is unlinked. If neither
// was found in that order, sample the stop once after the possible handoff.
func evidence(pair files) (protocol.Message, pids, error) {
	data, err := ReadPrivate(pair.stop)
	if !os.IsNotExist(err) {
		return data, pids{}, err
	}
	data, owners, err := readStart(pair.start)
	if os.IsNotExist(err) {
		data, err = ReadPrivate(pair.stop)
	}
	return data, owners, err
}

func exited(pid int) bool {
	return pid <= 1<<31-1 && syscall.Kill(pid, 0) == syscall.ESRCH
}

func notStarted(id runner.AttemptIdentity, pool string) runner.StopConfirmation {
	return runner.StopConfirmation{Confirmed: true, Reason: "not_started", PoolInstanceID: &pool, Unstarted: &id}
}

func matches(want, got *string) bool { return want == nil || *want == *got }

// ReadStop returns binding_unknown on missing or ambiguous evidence. A start
// alone never suffices without proof of both exits and original pool release.
func ReadStop(config, requestID, attemptID string, b runner.PoolBinding, released func(string) bool) runner.StopConfirmation {
	unknown := runner.StopConfirmation{Reason: "binding_unknown"}
	id := runner.AttemptIdentity{RequestID: requestID, AttemptID: attemptID, LeaseID: b.LeaseID, Generation: b.Generation}
	pair, err := paths(config, id)
	if err != nil {
		return unknown
	}
	data, owners, err := evidence(pair)
	if err != nil || !protocol.ValidLease(data["lease_id"], data["generation"]) {
		return unknown
	}
	pool, _ := data["pool_instance_id"].(string)
	if strings.TrimSpace(pool) == "" || b.PoolInstanceID != "" && b.PoolInstanceID != pool {
		return unknown
	}
	var proof runner.StopConfirmation
	if data["not_started"] == true {
		if b.ThreadID != nil || b.TurnID != nil || !reflect.DeepEqual(data, unstarted(id, pool)) {
			return unknown
		}
		if owners.pool == 0 && !compatibleStart(pair.start, id, pool) {
			return unknown
		}
		proof = notStarted(id, pool)
	} else {
		other, actual, valid := startBinding(data)
		if !valid || other != id || !matches(b.ThreadID, actual.ThreadID) || !matches(b.TurnID, actual.TurnID) {
			return unknown
		}
		proof = runner.StopConfirmation{Confirmed: true, Reason: "stopped", PoolInstanceID: &pool, ThreadID: actual.ThreadID, TurnID: actual.TurnID}
		if owners.pool != 0 {
			proof.Reason = "pool_exited"
		}
	}
	if owners.pool != 0 && (!exited(owners.pool) || !exited(owners.app) || released == nil || !released(pool)) {
		return unknown
	}
	return proof
}
