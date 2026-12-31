package worktree_occ

import (
	"slices"

	"bbx-go/contracts/policies/modelpolicy"
	"bbx-go/contracts/primitives/batchedits"
	"bbx-go/contracts/primitives/jsonstrict"
	"bbx-go/vocab"
)

type contextPin struct{ path, oid string }

func publishContextPins(attempt map[string]any, staged []contextPin) {
	pins, _ := attempt["dynamic_read_pins"].([]any)
	seen := make(map[contextPin]bool)
	for _, raw := range pins {
		p := raw.(map[string]any)
		seen[contextPin{p["path"].(string), p["blob_oid"].(string)}] = true
	}
	for _, pin := range staged {
		if !seen[pin] {
			pins = append(pins, map[string]any{"path": pin.path, "blob_oid": pin.oid})
			seen[pin] = true
		}
	}
	attempt["dynamic_read_pins"] = pins
}

func SupplementContext(repo string, attempt map[string]any, reads []batchedits.ContextRead, policy modelpolicy.WorkerContextPolicy, number, total int, identity jsonstrict.Object) (string, error) {
	if number > policy.MaxContextRounds || len(reads) > policy.MaxReadsPerRound {
		return "", vocab.NewError("context", "CONTEXT_ROUNDS_EXCEEDED", "")
	}
	paths := make([]string, 0, len(reads))
	for _, read := range reads {
		if err := read.Validate(); err != nil {
			return "", err
		}
		paths = append(paths, read.Path)
	}
	slices.Sort(paths)
	entries, err := Entries(repo, attempt["base_sha"].(string), slices.Compact(paths))
	if err != nil {
		return "", err
	}
	return supplementEntries(repo, attempt, reads, policy, total, identity, entries)
}

func supplementEntries(repo string, attempt map[string]any, reads []batchedits.ContextRead, policy modelpolicy.WorkerContextPolicy, total int, identity jsonstrict.Object, entries map[string]Entry) (string, error) {
	count := 0
	for _, r := range reads {
		if IsRegular(entries[r.Path].Mode) {
			count++
		}
	}
	blocks := []jsonstrict.Object{}
	var pins []contextPin
	err := withContextBlobs(repo, count, func(read readContextBlob) error {
		for _, r := range reads {
			entry, exists := entries[r.Path]
			if !exists {
				blocks = append(blocks, jsonstrict.Object{contextField("path", r.Path), contextField("missing", true)})
				continue
			}
			text, err := read(entry)
			if err != nil {
				return err
			}
			if text == nil {
				return vocab.NewError("context", "CONTEXT_NOT_TEXT", r.Path)
			}
			ref := batchedits.ContextRef{Path: r.Path, StartLine: &r.StartLine, EndLine: &r.EndLine}
			record, _, err := contextBlock(ref, *text, true, true)
			if err != nil {
				return err
			}
			blocks = append(blocks, record)
			pins = append(pins, contextPin{r.Path, entry.OID})
		}
		return nil
	})
	if err != nil {
		return "", err
	}
	limit := min(policy.MaxReadBytesPerRound, policy.MaxTotalReadBytes-total)
	encoded, err := EncodeContext(append(slices.Clone(identity), contextField("context", blocks)), limit)
	if err != nil {
		return "", err
	}
	publishContextPins(attempt, pins)
	return encoded, nil
}
