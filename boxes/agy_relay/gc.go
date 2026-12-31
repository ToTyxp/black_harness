package agyrelay

import (
	"errors"
	"maps"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strings"
	"time"

	"bbx-go/contracts/primitives/atomicio"
	"bbx-go/vocab"
)

var bindingKey = regexp.MustCompile("^[0-9a-f]{64}$")

// GC considers only sealed keys and mirrors that can prove their relationship
// to a sealed primary. A dry run may inspect existing locks but never creates one.
func (r *AgyRelay) GC(apply bool, sealedKeys, primaryKeys []string) (map[string]any, error) {
	collected := []string{}
	result := func() map[string]any { return map[string]any{"applied": apply, "bindings": collected} }
	info, err := os.Lstat(r.directory)
	if err != nil || !info.IsDir() {
		return result(), nil
	}
	known, primaries := map[string]bool{}, map[string]bool{}
	for _, key := range sealedKeys {
		known[key] = true
	}
	for _, key := range primaryKeys {
		if !known[key] {
			return nil, errors.New("Unsealed primary binding key")
		}
		primaries[key] = true
	}
	for key := range known {
		if !bindingKey.MatchString(key) {
			return nil, errors.New("Invalid sealed binding key")
		}
	}
	if len(known) == 0 {
		return result(), nil
	}
	cutoff := time.Now().Add(-vocab.ColdArchiveRetentionSec * time.Second)
	entries, err := os.ReadDir(r.directory)
	if err != nil {
		return nil, err
	}
	candidates := make(map[string]bool)
	for _, entry := range entries {
		key := strings.TrimSuffix(entry.Name(), ".lock")
		if known[key] || (len(primaries) > 0 && bindingKey.MatchString(entry.Name())) {
			candidates[key] = true
		}
	}
	for _, key := range slices.Sorted(maps.Keys(candidates)) {
		var proof map[string]bool
		if !known[key] {
			proof = primaries
		}
		removed, err := collectBinding(filepath.Join(r.directory, key), cutoff, apply, proof, atomicio.TryLockExisting)
		if err != nil {
			return nil, err
		}
		if removed {
			collected = append(collected, key)
		}
	}
	return result(), nil
}

func ownedMirror(path string, primaries map[string]bool) bool {
	if primaries == nil {
		return true
	}
	record, err := readBinding(path)
	if err != nil {
		return false
	}
	primary, _ := record["primary_key"].(string)
	keys, _ := record["binding_keys"].([]any)
	if !primaries[primary] || !slices.Contains(keys, any(primary)) || !slices.Contains(keys, any(filepath.Base(path))) {
		return false
	}
	for _, k := range keys {
		s, _ := k.(string)
		if !bindingKey.MatchString(s) {
			return false
		}
	}
	return true
}

type coldPair struct{ binding, lock bool }

func coldFiles(path string, cutoff time.Time, includeLock bool) (coldPair, error) {
	var pair coldPair
	for _, lock := range []bool{false, true} {
		name := path
		if lock {
			if !includeLock {
				break
			}
			name += ".lock"
		}
		info, err := os.Lstat(name)
		if os.IsNotExist(err) {
			continue
		}
		if err != nil {
			return coldPair{}, err
		}
		if !info.Mode().IsRegular() || info.ModTime().After(cutoff) {
			return coldPair{}, nil
		}
		if lock {
			pair.lock = true
		} else {
			pair.binding = true
		}
	}
	return pair, nil
}

type lockProbe func(string) (*os.File, string, error)

func collectBinding(path string, cutoff time.Time, apply bool, proof map[string]bool, probe lockProbe) (bool, error) {
	files, err := coldFiles(path, cutoff, true)
	if err != nil || files == (coldPair{}) || !ownedMirror(path, proof) {
		return false, err
	}
	return collectColdPair(path, files, cutoff, apply, proof, probe)
}

func collectColdPair(path string, files coldPair, cutoff time.Time, apply bool, proof map[string]bool, probe lockProbe) (bool, error) {
	lock := path + ".lock"
	// An exclusive birth distinguishes our fresh sidecar from a concurrent dispatch.
	created := apply && !files.lock
	var born *os.File
	var err error
	if created {
		born, err = os.OpenFile(lock, os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0600)
		if os.IsExist(err) {
			return false, nil
		}
		if err != nil {
			return false, err
		}
		defer born.Close()
	}
	f, state, err := probe(lock)
	if f != nil {
		defer f.Close()
	}
	if err != nil || state == "busy" || (apply && state != "acquired") {
		return false, err
	}
	if created {
		before, _ := born.Stat()
		after, _ := os.Lstat(lock)
		if !os.SameFile(before, after) {
			return false, nil
		}
	}
	current, err := coldFiles(path, cutoff, !created)
	if err != nil || current != files || !ownedMirror(path, proof) {
		return false, err
	}
	if !apply {
		return true, nil
	}
	if files.binding {
		if err := os.Remove(path); err != nil {
			return false, err
		}
	}
	err = os.Remove(lock)
	return err == nil, err
}
