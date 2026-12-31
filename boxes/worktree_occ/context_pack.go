package worktree_occ

import (
	"io"
	"maps"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"unicode/utf8"

	"bbx-go/contracts/policies/modelpolicy"
	"bbx-go/contracts/primitives/batchedits"
	"bbx-go/contracts/primitives/jsonstrict"
	"bbx-go/contracts/primitives/pathrules"
	"bbx-go/vocab"
)

type contextItem struct {
	ref   batchedits.ContextRef
	entry Entry
	broad bool
}

func contextRules() []string { return []string{"AGENTS.md", "CLAUDE.md"} }

func contextReferences(repo, base string, refs []batchedits.ContextRef, files map[string]Entry) ([]contextItem, error) {
	items := []contextItem{}
	seen := make(map[contextKey]bool)
	add := func(ref batchedits.ContextRef, entry Entry, broad bool) {
		key := contextKey{path: ref.Path}
		if broad {
			key.kind = "broad"
		}
		if ref.StartLine != nil {
			key.first, key.last = *ref.StartLine, *ref.EndLine
		}
		if !seen[key] {
			items = append(items, contextItem{ref, entry, broad})
			seen[key] = true
		}
	}
	for _, name := range contextRules() {
		if e, ok := files[name]; ok {
			add(batchedits.ContextRef{Path: name}, e, false)
		}
	}
	var tree map[string]Entry
	var names []string
	for _, ref := range refs {
		if e, ok := files[ref.Path]; ok {
			add(ref, e, false)
		} else if ref.StartLine != nil {
			return nil, vocab.NewError("context", "CONTEXT_NOT_FOUND", ref.Path)
		} else if strings.ContainsAny(ref.Path, "*?[") {
			if tree == nil {
				var err error
				tree, err = Entries(repo, base, nil)
				if err != nil {
					return nil, err
				}
				names = slices.Sorted(maps.Keys(tree))
			}
			for _, path := range names {
				if pathrules.Matches(path, ref.Path, false) {
					add(batchedits.ContextRef{Path: path}, tree[path], true)
				}
			}
		} else {
			add(ref, Entry{}, false)
		}
	}
	return items, nil
}

type objectiveSource struct{ key, path string }

func underContextRoot(path, root string) (string, bool) {
	relative, err := filepath.Rel(root, path)
	return relative, err == nil && relative != ".." && !strings.HasPrefix(relative, ".."+string(filepath.Separator))
}

func objectiveSources(spec map[string]any, child, repo string) []objectiveSource {
	var sources []objectiveSource
	for _, key := range []string{"plan", "prior_review"} {
		path, ok := spec[key].(string)
		if !ok {
			continue
		}
		for _, root := range []string{child, repo} {
			if rel, inside := underContextRoot(path, root); inside {
				path = rel
				break
			}
		}
		sources = append(sources, objectiveSource{key, path})
	}
	return sources
}

func externalObjective(source objectiveSource, repo, workspace string, limit int) (string, error) {
	path := source.path
	info, err := os.Lstat(path)
	resolved, resolveErr := filepath.EvalSymlinks(path)
	if err != nil || !info.Mode().IsRegular() || resolveErr != nil {
		return "", vocab.NewError("context", "INVALID_CONTEXT_SOURCE", path)
	}
	_, inRepo := underContextRoot(resolved, repo)
	_, inWorkspace := underContextRoot(resolved, workspace)
	if inRepo || inWorkspace {
		return "", vocab.NewError("context", "INVALID_CONTEXT_SOURCE", path)
	}
	return readExternalObjective(source, limit)
}

func readExternalObjective(source objectiveSource, limit int) (string, error) {
	f, err := os.Open(source.path)
	if err != nil {
		return "", err
	}
	defer f.Close()
	return readObjective(f, source, limit)
}

func readObjective(f io.Reader, source objectiveSource, limit int) (string, error) {
	data, err := io.ReadAll(io.LimitReader(f, int64(limit)+1))
	if err != nil {
		return "", err
	}
	if len(data) > limit {
		return "", vocab.NewError("context", "CONTEXT_ROUNDS_EXCEEDED", source.key)
	}
	if !utf8.Valid(data) {
		return "", vocab.NewError("context", "INVALID_CONTEXT_SOURCE", source.path)
	}
	return string(data), nil
}

type initialContext struct {
	blocks, omitted        []jsonstrict.Object
	documents              jsonstrict.Object
	missing                []string
	pins                   []contextPin
	seen                   map[contextKey]bool
	remaining, inlineLimit int
}

func (c *initialContext) add(item contextItem, read readContextBlob) error {
	ref, e := item.ref, item.entry
	if e.Mode == "" {
		c.missing = append(c.missing, ref.Path)
		return nil
	}
	text, err := read(e)
	if err != nil {
		return err
	}
	if e.Mode != "160000" {
		c.pins = append(c.pins, contextPin{ref.Path, e.OID})
	}
	var record jsonstrict.Object
	var key contextKey
	records := &c.blocks
	if text == nil {
		kind := map[string]string{"120000": "symlink", "160000": "gitlink"}[e.Mode]
		if kind == "" {
			kind = "binary"
		}
		record = jsonstrict.Object{contextField("path", ref.Path), contextField("kind", kind), contextField("size", e.Size)}
		key = contextKey{path: ref.Path, kind: kind}
		records = &c.omitted
	} else {
		inline := ref.StartLine != nil || !item.broad && e.Size <= c.inlineLimit
		record, key, err = contextBlock(ref, *text, inline, false)
		if err != nil {
			return err
		}
		if ref.StartLine != nil && len(record[len(record)-1].Value.(string)) > c.inlineLimit {
			return vocab.NewError("context", "CONTEXT_ROUNDS_EXCEEDED", ref.Path)
		}
	}
	if !c.seen[key] {
		encoded, err := EncodeContext(record, c.remaining)
		if err != nil {
			return err
		}
		c.remaining -= len(encoded)
		c.seen[key] = true
		*records = append(*records, record)
	}
	return nil
}

func (c *initialContext) document(source objectiveSource, files map[string]Entry, read readContextBlob, repo, workspace string, limit int) error {
	var text string
	if filepath.IsAbs(source.path) {
		data, err := externalObjective(source, repo, workspace, limit)
		if err != nil {
			return err
		}
		text = data
	} else {
		entry := files[source.path]
		data, err := read(entry)
		if err != nil {
			return err
		}
		if data == nil {
			return vocab.NewError("context", "INVALID_CONTEXT_SOURCE", source.path)
		}
		text = *data
		c.pins = append(c.pins, contextPin{source.path, entry.OID})
	}
	c.documents = append(c.documents, contextField(source.key, text))
	return nil
}

// InitialContext builds immutable references from the given base, then
// publishes dynamic pins and missing paths together after all reads succeed.
func InitialContext(repo string, state *State, run, attempt map[string]any, policy modelpolicy.WorkerContextPolicy) (map[string]any, error) {
	spec := attempt["spec"].(map[string]any)
	base := attempt["base_sha"].(string)
	paths := contextRules()
	refs := []batchedits.ContextRef{}
	rawRefs, _ := spec["context_refs"].([]any)
	for _, raw := range rawRefs {
		ref, err := batchedits.ParseContextRef(raw)
		if err != nil {
			return nil, err
		}
		refs = append(refs, ref)
		paths = append(paths, ref.Path)
	}
	conflicts, _ := attempt["rebase_conflicts"].([]any)
	for _, row := range conflicts {
		paths = append(paths, row.(map[string]any)["path"].(string))
	}
	sources := objectiveSources(spec, run["child_wt"].(string), repo)
	for _, source := range sources {
		if !filepath.IsAbs(source.path) {
			paths = append(paths, source.path)
		}
	}
	slices.Sort(paths)
	files, err := Entries(repo, base, slices.Compact(paths))
	if err != nil {
		return nil, err
	}
	items, err := contextReferences(repo, base, refs, files)
	if err != nil {
		return nil, err
	}
	count := 0
	for _, item := range items {
		if IsRegular(item.entry.Mode) {
			count++
		}
	}
	for _, source := range sources {
		if IsRegular(files[source.path].Mode) {
			count++
		}
	}
	ctx := initialContext{blocks: []jsonstrict.Object{}, omitted: []jsonstrict.Object{}, missing: []string{}, documents: jsonstrict.Object{}, seen: make(map[contextKey]bool), remaining: policy.MaxInitialBytes, inlineLimit: policy.MaxInlineBytes}
	for _, row := range conflicts {
		path := row.(map[string]any)["path"].(string)
		entry, ok := files[path]
		if !ok {
			return nil, vocab.NewError("context", "CONTEXT_NOT_FOUND", path)
		}
		ctx.pins = append(ctx.pins, contextPin{path, entry.OID})
	}
	err = withContextBlobs(repo, count, func(read readContextBlob) error {
		for _, item := range items {
			if err := ctx.add(item, read); err != nil {
				return err
			}
		}
		for _, source := range sources {
			if err := ctx.document(source, files, read, repo, state.WorkspaceRoot, policy.MaxInitialBytes); err != nil {
				return err
			}
		}
		return nil
	})
	if err != nil {
		return nil, err
	}
	publishContextPins(attempt, ctx.pins)
	attempt["missing_context_refs"] = ctx.missing
	return map[string]any{"context": ctx.blocks, "omitted_non_text": ctx.omitted, "missing_context_refs": ctx.missing, "documents": ctx.documents}, nil
}
