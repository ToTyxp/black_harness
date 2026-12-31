package worktree_occ

import (
	"errors"
	"maps"
	"path"
	"slices"

	"bbx-go/contracts/primitives/pathrules"
	"bbx-go/vocab"
)

type landedPath struct {
	name      string
	directory bool
}

func addPathGroup(used map[string]landedPath, paths []string) error {
	files, dirs := map[string]landedPath{}, map[string]landedPath{}
	for _, name := range paths {
		files[pathrules.Fold(name)] = landedPath{name, false}
		for parent := path.Dir(name); parent != "." && parent != "/"; parent = path.Dir(parent) {
			dirs[pathrules.Fold(parent)] = landedPath{parent, true}
		}
	}
	for key, file := range files {
		if previous := used[key]; previous.directory {
			return vocab.NewError("land", "BATCH_CONFLICT", file.name+" overlaps "+previous.name)
		}
	}
	for key, dir := range dirs {
		if previous, ok := used[key]; ok && previous != dir {
			return vocab.NewError("land", "BATCH_CONFLICT", dir.name+" overlaps "+previous.name)
		}
	}
	maps.Copy(used, dirs)
	maps.Copy(used, files)
	return nil
}

func landingAttempt(item map[string]any) (map[string]any, error) {
	lease, _ := item["lease"].(map[string]any)
	if lease["state"] == "ABSORBED" {
		return Latest(item), nil
	}
	row := StagedRound(item)
	if row == nil {
		return nil, vocab.NewError("land", "STAGED_CHAIN_MISMATCH", item["slice_id"].(string))
	}
	return row, nil
}

type replayedSlice struct {
	ref, pinned, oid string
	paths            []string
	used             map[string]landedPath
}

func replaySlice(repo, tip string, run, item map[string]any, used map[string]landedPath) (replayedSlice, error) {
	var result replayedSlice
	sid := item["slice_id"].(string)
	result.ref = StagedRef(run["run_id"].(string), sid)
	result.pinned, _ = item["staged_oid"].(string)
	actual, err := RefOID(repo, result.ref)
	if err != nil {
		return result, err
	}
	if actual != result.pinned {
		return result, vocab.NewError("land", "STAGE_SHA_MISMATCH", result.ref)
	}
	row, err := landingAttempt(item)
	if err != nil {
		return result, err
	}
	if row["pinned_oid"] != result.pinned || !slices.Equal(publicationIDs(row["full_commits"]), []string{result.pinned}) || row["base_sha"] != item["base_sha"] || row["ok"] != true {
		return result, vocab.NewError("land", "STAGED_CHAIN_MISMATCH", sid)
	}
	evidence, err := AuditCandidate(repo, run, item, row)
	if err != nil {
		return result, err
	}
	if err := CheckPins(repo, tip, item, row); err != nil {
		return result, err
	}
	result.paths = publicationIDs(evidence["touched_paths"])
	result.used = maps.Clone(used)
	if err := addPathGroup(result.used, result.paths); err != nil {
		return result, err
	}
	scope := row["spec"].(map[string]any)["scope"].(map[string]any)
	result.oid, err = Replay(repo, tip, item["base_sha"].(string), result.pinned, scope)
	return result, err
}

type pathOwners map[string]map[string]bool

func (owners pathOwners) add(file, sid string) {
	key := pathrules.Fold(file)
	if owners[key] == nil {
		owners[key] = map[string]bool{}
	}
	owners[key][sid] = true
}

func (owners pathOwners) forPaths(paths map[string]bool) map[string]bool {
	sids := map[string]bool{}
	for file := range paths {
		maps.Copy(sids, owners[pathrules.Fold(file)])
	}
	return sids
}

func priorPaths(repo, base, current string, commits []map[string]any, used map[string]landedPath, owners pathOwners) error {
	if base != current {
		changes, err := Changes(repo, base, current)
		if err != nil {
			return err
		}
		names := make([]string, len(changes))
		for i, ch := range changes {
			names[i] = ch.Path
		}
		if err := addPathGroup(used, names); err != nil {
			return err
		}
	}
	for _, row := range commits {
		source := row["source_oid"].(string)
		changes, err := Changes(repo, source+"^", source)
		if err != nil {
			return err
		}
		for _, entry := range changes {
			owners.add(entry.Path, row["slice_id"].(string))
		}
	}
	return nil
}

func handoffConflict(err error, handoff bool) map[string]any {
	var b *vocab.BbxError
	if handoff && errors.As(err, &b) && (b.Code == "BATCH_CONFLICT" || b.Code == "API_PIN_DRIFT" || b.Code == "EMPTY_DELTA") {
		return b.Payload()
	}
	return nil
}

func (owners pathOwners) incrementalOwners(paths []string, known map[string]bool, heads map[string]any, sid string, submitted bool) (overlap, verify, discovered map[string]bool) {
	overlap = map[string]bool{}
	for _, file := range paths {
		if len(owners[pathrules.Fold(file)]) > 0 {
			overlap[file] = true
		}
	}
	if known == nil {
		return
	}
	if submitted {
		verify = map[string]bool{sid: true}
		for id := range heads {
			verify[id] = true
		}
		return
	}
	discovered = map[string]bool{}
	for file := range overlap {
		if key := pathrules.Fold(file); !known[key] {
			discovered[key] = true
		}
	}
	verify = owners.forPaths(known)
	for _, file := range paths {
		if known[pathrules.Fold(file)] {
			verify[sid] = true
		}
	}
	return
}
