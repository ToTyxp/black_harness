package worktree_occ

import (
	"reflect"
	"strings"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/primitives/pathrules"
	"bbx-go/vocab"
)

func parseReadPin(entry any) (worktree.ReadPin, error) {
	bad := vocab.NewError("lease", "INVALID_READ_PIN", "Expected a path or read pin")
	var pin worktree.ReadPin
	switch raw := entry.(type) {
	case string:
		pin.Path = raw
	case worktree.ReadPin:
		pin = raw
	case map[string]any:
		oid, provided := raw["blob_oid"]
		if err := DecodeRecord(raw, &pin); err != nil || provided && oid == nil || raw["path"] == nil {
			return pin, bad
		}
	default:
		return pin, bad
	}
	if _, err := pathrules.RepoPath(pin.Path); err != nil {
		return pin, vocab.NewError("lease", "INVALID_READ_PIN", err.Error())
	}
	return pin, nil
}

// ReadPins accepts raw JSON arrays and the port's typed lists. Each lookup is
// literal and pinned to tip, including route names containing brackets.
func ReadPins(repo, tip string, inputs any) ([]worktree.ReadPin, error) {
	values := reflect.ValueOf(inputs)
	if values.Kind() != reflect.Slice && values.Kind() != reflect.Array {
		return nil, vocab.NewError("lease", "INVALID_READ_PIN", "")
	}
	pins := make([]worktree.ReadPin, 0, values.Len())
	for i := 0; i < values.Len(); i++ {
		pin, err := parseReadPin(values.Index(i).Interface())
		if err != nil {
			return nil, err
		}
		data, err := Output(repo, "--literal-pathspecs", "ls-tree", "-z", tip, "--", pin.Path)
		if err != nil {
			return nil, err
		}
		metadata, name, _ := strings.Cut(string(data), "\t")
		if name != pin.Path+"\x00" || !strings.Contains(metadata, " blob ") {
			return nil, vocab.NewError("lease", "API_PIN_DRIFT", pin.Path)
		}
		oid := strings.Fields(metadata)[2]
		if pin.BlobOID != "" && pin.BlobOID != oid {
			return nil, vocab.NewError("lease", "API_PIN_DRIFT", pin.Path)
		}
		pin.BlobOID = oid
		pins = append(pins, pin)
	}
	return pins, nil
}

func DiffSummary(repo, baseSHA, headSHA string) (map[string]any, error) {
	if baseSHA == headSHA {
		return map[string]any{"changed_files": []string{}, "diff_stat": ""}, nil
	}
	names, err := Output(repo, "diff", "--no-ext-diff", "--name-only", "-z", baseSHA, headSHA, "--")
	if err != nil {
		return nil, err
	}
	stat, err := Line(repo, "diff", "--no-ext-diff", "--stat", baseSHA, headSHA, "--")
	return map[string]any{"changed_files": append([]string{}, nulPaths(names)...), "diff_stat": stat}, err
}
