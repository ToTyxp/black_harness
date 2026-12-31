package hooks

import (
	"errors"
	"fmt"
	"maps"
	"path"
	"slices"
	"strconv"
	"strings"
	"unicode/utf8"

	"bbx-go/contracts/policies/guardpolicy"
	"bbx-go/contracts/primitives/pathrules"
)

const (
	maxLinkHops   = 40
	maxLinkTarget = 4096
	mib           = 1 << 20
)

type Change struct{ Path, Mode, OID string }
type Git func(input []byte, args ...string) ([]byte, error)

func MaxBlobBytes() int { return guardpolicy.GetGuardPolicy().Limits.MaxBlobBytes }

func BlobLimit() string { return limitText(MaxBlobBytes()) }
func limitText(limit int) string {
	if limit%mib == 0 {
		return fmt.Sprintf("%d MiB", limit/mib)
	}
	return fmt.Sprintf("%d bytes", limit)
}

func RawChanges(data []byte) ([]Change, error) {
	if len(data) == 0 {
		return nil, nil
	}
	fields := strings.Split(strings.TrimSuffix(string(data), "\x00"), "\x00")
	out := make([]Change, 0, len(fields)/2)
	for len(fields) > 0 {
		meta := strings.Fields(fields[0])
		if len(fields) < 2 || len(meta) != 5 {
			return nil, errors.New("Malformed Git change")
		}
		out = append(out, Change{fields[1], meta[1], meta[3]})
		fields = fields[2:]
	}
	return out, nil
}

func ReadBlobSizes(blobs map[string]string, git Git) (map[string]int, error) {
	sizes := map[string]int{}
	if len(blobs) == 0 {
		return sizes, nil
	}
	request := strings.Join(slices.Sorted(maps.Keys(blobs)), "\n") + "\n"
	res, err := git([]byte(request), "cat-file", "--batch-check=%(objectname) %(objecttype) %(objectsize)")
	if err != nil {
		return nil, err
	}
	for row := range strings.SplitSeq(strings.TrimSuffix(string(res), "\n"), "\n") {
		if row == "" {
			continue
		}
		fields := strings.Fields(row)
		if len(fields) != 3 || fields[1] != "blob" || blobs[fields[0]] == "" {
			return nil, fmt.Errorf("Unexpected staged Git object: b'%s'", row)
		}
		size, err := strconv.Atoi(fields[2])
		if err != nil {
			return nil, err
		}
		sizes[fields[0]] = size
	}
	if len(sizes) != len(blobs) {
		return nil, errors.New("Missing staged Git objects")
	}
	return sizes, nil
}

// CheckChanges resolves staged links against the index and committed links
// against the named tree, never a mix of the two.
func CheckChanges(changes []Change, scope map[string]any, git Git, treeOID string) error {
	blobs := map[string]string{}
	var links []Change
	for _, c := range changes {
		if err := CheckPath(c.Path, scope); err != nil {
			return err
		}
		if c.Mode == "160000" {
			return fmt.Errorf("Gitlinks cannot be introduced or updated: %s", c.Path)
		}
		if c.Mode != "000000" {
			blobs[c.OID] = c.Path
		}
		if c.Mode == "120000" {
			links = append(links, c)
		}
	}
	sizes, err := ReadBlobSizes(blobs, git)
	if err != nil {
		return err
	}
	limit := MaxBlobBytes()
	for _, oid := range slices.Sorted(maps.Keys(sizes)) {
		if sizes[oid] > limit {
			return fmt.Errorf("Git blob exceeds %s: %s", BlobLimit(), blobs[oid])
		}
	}
	if len(links) == 0 {
		return nil
	}
	entries, err := linkEntries(git, treeOID)
	if err != nil {
		return err
	}
	for _, link := range links {
		if err := checkLink(link, entries, scope, git, treeOID == ""); err != nil {
			return err
		}
	}
	return nil
}

func linkEntries(git Git, treeOID string) (map[string]Change, error) {
	args := []string{"ls-tree", "-r", "--full-tree", "-z", treeOID}
	if treeOID == "" {
		args = []string{"ls-files", "--stage", "--full-name", "-z", "--", ":/"}
	}
	out, err := git(nil, args...)
	if err != nil {
		return nil, err
	}
	entries := map[string]Change{}
	for row := range strings.SplitSeq(string(out), "\x00") {
		if row == "" {
			continue
		}
		header, name, ok := strings.Cut(row, "\t")
		fields := strings.Fields(header)
		if !ok || len(fields) != 3 || path.IsAbs(name) {
			return nil, errors.New("Malformed Git tree entry")
		}
		oid := fields[2]
		if treeOID == "" {
			if fields[2] != "0" {
				return nil, errors.New("Unmerged index entry")
			}
			oid = fields[1]
		}
		key := pathrules.Fold(name)
		if _, ok := entries[key]; ok {
			return nil, fmt.Errorf("Ambiguous symlink resolution: %s", name)
		}
		entries[key] = Change{name, fields[0], oid}
		for dir := path.Dir(key); dir != "."; dir = path.Dir(dir) {
			if existing, ok := entries[dir]; ok {
				if existing.Mode != "040000" {
					return nil, fmt.Errorf("Ambiguous symlink resolution: %s", name)
				}
				break
			}
			entries[dir] = Change{Path: dir, Mode: "040000"}
		}
	}
	return entries, nil
}

func invalidTarget(target string) bool {
	return target == "" || utf8.RuneCountInString(target) > maxLinkTarget || strings.ContainsRune(target, 0) || strings.HasPrefix(target, "/") || strings.HasPrefix(target, "~")
}

func checkLink(link Change, entries map[string]Change, scope map[string]any, git Git, staged bool) error {
	parts := strings.Split(link.Path, "/")
	parts = parts[:len(parts)-1]
	oid := link.OID
	var pending []string
	escape := fmt.Errorf("Symlink escapes the checkout: %s", link.Path)
	for range maxLinkHops {
		raw, err := git(nil, "cat-file", "blob", oid)
		if err != nil {
			return err
		}
		target := string(raw)
		if invalidTarget(target) {
			return escape
		}
		pending = append(strings.Split(target, "/"), pending...)
		joined := path.Clean(strings.Join(append(parts, pending...), "/"))
		if joined == ".." || strings.HasPrefix(joined, "../") {
			return escape
		}
		if err := CheckPath(joined, scope); err != nil {
			return err
		}
		follow := false
		for len(pending) > 0 {
			part := pending[0]
			pending = pending[1:]
			switch part {
			case "", ".":
				continue
			case "..":
				parts = parts[:len(parts)-1]
				continue
			}
			current, err := pathrules.RepoPath(strings.Join(append(parts, part), "/"))
			if err != nil {
				return err
			}
			blocked, err := protected(current, scope)
			if err != nil || blocked || pathrules.IsMetadataPath(current) {
				return fmt.Errorf("Protected path: %s", current)
			}
			entry, ok := entries[pathrules.Fold(current)]
			if !ok {
				if !staged || len(pending) > 0 {
					return fmt.Errorf("Unresolved symlink target: %s", current)
				}
			} else if entry.Mode == "120000" {
				oid, follow = entry.OID, true
				break
			} else if entry.Mode == "160000" || len(pending) > 0 && entry.Mode != "040000" {
				return fmt.Errorf("Invalid symlink traversal: %s", current)
			}
			parts = append(parts, part)
		}
		if !follow {
			return CheckPath(strings.Join(parts, "/"), scope)
		}
	}
	return fmt.Errorf("Symlink cycle or too many links: %s", link.Path)
}
