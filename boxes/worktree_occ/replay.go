package worktree_occ

import (
	"bytes"
	"cmp"
	"errors"
	"fmt"
	"strings"

	"bbx-go/boxes/worktree_occ/hooks"
	"bbx-go/vocab"
)

func CheckPins(repo, tip string, item, attempt map[string]any) error {
	if recovery, ok := item["recovery"].(map[string]any); ok && len(recovery) > 0 {
		if _, err := ReadPins(repo, tip, recovery["read_pins"]); err != nil {
			return err
		}
	}
	pins, err := RequirePins(attempt)
	if err == nil {
		_, err = ReadPins(repo, tip, pins)
	}
	return err
}

func checkDelta(repo, tree string, delta []hooks.Change, scope map[string]any) error {
	return hooks.CheckChanges(delta, scope, func(input []byte, args ...string) ([]byte, error) {
		result, err := RunGit(repo, GitOptions{Input: input}, args...)
		return result.Stdout, err
	}, tree)
}

func landingFenceError(err error, sid string) error {
	var domain *vocab.BbxError
	if errors.As(err, &domain) {
		return err
	}
	message := err.Error()
	if sid != "" {
		message += ". Redispatch slice " + sid + " with current protection."
	}
	return vocab.NewError("land", "GIT_FENCE_DENY", message)
}

func CheckProtection(repo, sid, parent, tree string, protect []string) error {
	if len(protect) == 0 {
		return nil
	}
	delta, err := Changes(repo, parent, tree)
	if err == nil {
		err = checkDelta(repo, tree, delta, map[string]any{"allowed": []string{"**"}, "protected": protect})
	}
	if err != nil {
		return landingFenceError(err, sid)
	}
	return nil
}

func commitRows(value any) []map[string]any {
	if rows, ok := value.([]map[string]any); ok {
		return rows
	}
	list, _ := value.([]any)
	rows := make([]map[string]any, len(list))
	for i, item := range list {
		rows[i] = item.(map[string]any)
	}
	return rows
}

func CheckLandingProtection(repo string, run, prepared map[string]any, protect []string) error {
	prior, _ := run["partial_landed"].(map[string]any)
	n := len(commitRows(prior["commit_map"]))
	for i, row := range commitRows(prepared["commit_map"]) {
		if i < n {
			continue
		}
		sid, source, landed := row["slice_id"].(string), row["source_oid"].(string), row["landed_oid"].(string)
		if err := CheckProtection(repo, sid, source+"^", source, protect); err != nil {
			return err
		}
		if landed != source {
			if err := CheckProtection(repo, sid, landed+"^", landed, protect); err != nil {
				return err
			}
		}
	}
	return nil
}

// CheckReplayTree audits the actual replay delta, including the merged tree.
func CheckReplayTree(repo, tip, commit, tree string, scope map[string]any, rebase bool) error {
	delta, err := Changes(repo, tip, tree)
	if err != nil {
		return err
	}
	if len(delta) == 0 {
		return vocab.NewError("land", "EMPTY_DELTA", commit)
	}
	err = checkDelta(repo, tree, delta, scope)
	if err == nil {
		err = CheckTree(repo, tree)
	}
	if err != nil {
		return landingFenceError(err, "")
	}
	return CheckMergedPython(repo, commit, delta, rebase, nil)
}

// Replay applies one audited linear candidate to the current tip.
func Replay(repo, tip, parent, commit string, scope map[string]any) (string, error) {
	if tip == parent {
		return commit, nil
	}
	merged, err := MergeTree(repo, true, "--merge-base="+parent, tip, commit)
	if err != nil {
		return "", err
	}
	if merged.ReturnCode == 1 {
		detail := cmp.Or(strings.TrimSpace(string(merged.Stderr)), fmt.Sprintf("Replay of %s conflicts with %s", commit, tip))
		return "", vocab.NewError("land", "BATCH_CONFLICT", detail)
	}
	if merged.ReturnCode != 0 {
		return "", gitFailure(merged, "merge-tree")
	}
	tree, _, _ := strings.Cut(string(merged.Stdout), "\n")
	if err := CheckReplayTree(repo, tip, commit, tree, scope, false); err != nil {
		return "", err
	}
	return commitReplay(repo, tip, commit, tree)
}

func commitReplay(repo, tip, commit, tree string) (string, error) {
	raw, err := Output(repo, "cat-file", "commit", commit)
	if err != nil {
		return "", err
	}
	headers, message, _ := bytes.Cut(raw, []byte("\n\n"))
	fields := map[string]string{}
	for line := range strings.SplitSeq(string(headers), "\n") {
		key, value, _ := strings.Cut(line, " ")
		fields[key] = value
	}
	author, committer := fields["author"], fields["committer"]
	nameEnd, emailEnd, dateStart := strings.LastIndex(author, " <"), strings.LastIndex(author, "> "), strings.LastIndex(committer, "> ")
	if nameEnd < 0 || emailEnd < nameEnd+2 || dateStart < 0 {
		return "", vocab.NewError("git", "GIT_FAILED", commit)
	}
	env := map[string]string{"GIT_AUTHOR_NAME": author[:nameEnd], "GIT_AUTHOR_EMAIL": author[nameEnd+2 : emailEnd], "GIT_AUTHOR_DATE": author[emailEnd+2:],
		"GIT_COMMITTER_NAME": WorkerGitName, "GIT_COMMITTER_EMAIL": WorkerGitEmail, "GIT_COMMITTER_DATE": committer[dateStart+2:]}
	encoding := cmp.Or(fields["encoding"], "UTF-8")
	res, err := RunGit(repo, GitOptions{Input: message, Env: env}, "-c", "i18n.commitEncoding="+encoding, "commit-tree", "--no-gpg-sign", tree, "-p", tip)
	return strings.TrimSuffix(string(res.Stdout), "\n"), err
}
