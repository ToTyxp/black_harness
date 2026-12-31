package worktree_occ

import (
	"bufio"
	"bytes"
	"errors"
	"io"
	"maps"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strings"
	"unicode/utf8"

	"bbx-go/contracts/primitives/textbudget"
)

const (
	logChunk        = 64 * 1024
	maxLogPathRunes = 4096
	// Both quotes and the byte preceding a maximum-length UTF-8 path.
	logOverlap = maxLogPathRunes*utf8.UTFMax + 3
)

var (
	logPath         = regexp.MustCompile(`"([^"\n]*)"|'([^'\n]*)'|[\p{L}\p{N}_./@+~\[\]-]+|["']`)
	zeroSummary     = regexp.MustCompile(`\b(?:collected 0 items|no tests ran|No test files found|Ran 0 tests?)\b`)
	positiveSummary = regexp.MustCompile(`\b(?:[1-9]\d* passed|Ran [1-9]\d* tests?)\b`)
	goPackageOK     = regexp.MustCompile(`^\s*ok\s+\S+`)
	rustEmpty       = regexp.MustCompile(`^running 0 tests?$`)
	rustPositive    = regexp.MustCompile(`^running [1-9]\d* tests?$`)
	ansiColors      = regexp.MustCompile(`\x1b\[[0-9;]*m`)
)

type verifyLog struct {
	empty   bool
	paths   []string
	preview *textbudget.HeadTailBytesBuffer
}

type logEvidence struct {
	zero, positive, goOK, goEmpty bool
	overlap                       []byte
	quote                         byte
	paths, roots                  map[string]bool
}

func verifyRoots(checkout string) (map[string]bool, error) {
	roots := map[string]bool{}
	if info, err := os.Lstat(checkout); err != nil || !info.IsDir() {
		return roots, nil
	}
	entries, err := os.ReadDir(checkout)
	for _, entry := range entries {
		if entry.Name() != ".git" && entry.Name() != ".jj" {
			roots[entry.Name()] = true
		}
	}
	return roots, err
}

// collectLog keeps only one bounded window and the clipped preview. Go's
// package verdict is final only after the entire line has been observed.
func collectLog(in io.Reader, checkout string, limit int) (verifyLog, error) {
	preview, err := textbudget.NewHeadTailBytesBuffer(limit)
	if err != nil {
		return verifyLog{}, err
	}
	roots, rootErr := verifyRoots(checkout)
	facts := logEvidence{roots: roots, paths: map[string]bool{}}
	r := bufio.NewReaderSize(in, logChunk)
	for {
		raw, err := r.ReadSlice('\n')
		if len(raw) != 0 {
			preview.Feed(raw)
			window := append(facts.overlap, raw...)
			more := false
			if errors.Is(err, bufio.ErrBufferFull) {
				_, nextErr := r.Peek(1)
				more = nextErr == nil
			}
			facts.observe(window, checkout, more)
		}
		if err == nil || errors.Is(err, bufio.ErrBufferFull) {
			continue
		}
		if err == io.EOF {
			err = nil
		}
		paths := slices.AppendSeq([]string{}, maps.Keys(facts.paths))
		slices.Sort(paths)
		return verifyLog{facts.zero && !facts.positive, paths, preview}, errors.Join(rootErr, err)
	}
}

func (e *logEvidence) observe(window []byte, checkout string, more bool) {
	line := ansiColors.ReplaceAll(window, nil)
	continued := len(e.overlap) > 0
	e.matchPaths(line, checkout, continued, more)
	e.zero = e.zero || bytes.Contains(line, []byte("[no test files]")) || completeSummary(zeroSummary, line, continued, more)
	e.positive = e.positive || completeSummary(positiveSummary, line, continued, more)
	if !continued {
		e.goOK = goPackageOK.Match(line)
		if !more {
			stripped := bytes.TrimSpace(line)
			e.zero = e.zero || rustEmpty.Match(stripped)
			e.positive = e.positive || rustPositive.Match(stripped)
		}
	}
	e.goEmpty = e.goEmpty || bytes.Contains(line, []byte("[no tests to run]"))
	if !more {
		e.zero = e.zero || (e.goOK && e.goEmpty)
		e.positive = e.positive || (e.goOK && !e.goEmpty)
		e.goOK, e.goEmpty = false, false
		e.quote, e.overlap = 0, nil
		return
	}
	// Retained bytes will be scanned again. Advance the quote state only
	// through bytes which leave this window.
	for _, b := range window[:len(window)-logOverlap] {
		if b == '"' || b == '\'' {
			if e.quote == 0 {
				e.quote = b
			} else if e.quote == b {
				e.quote = 0
			}
		}
	}
	e.overlap = window[len(window)-logOverlap:]
}

func completeSummary(pattern *regexp.Regexp, line []byte, continued, more bool) bool {
	for _, span := range pattern.FindAllIndex(line, -1) {
		if (!continued || span[0] > 0) && (!more || span[1] < len(line)) {
			return true
		}
	}
	return false
}

func (e *logEvidence) matchPaths(line []byte, checkout string, continued, more bool) {
	if e.quote != 0 {
		_, line, _ = bytes.Cut(line, []byte{e.quote})
		continued = false
	}
	for _, match := range logPath.FindAllSubmatchIndex(line, -1) {
		token := string(line[match[0]:match[1]])
		if token == "\"" || token == "'" {
			if more {
				break
			}
			continue
		}
		if match[2] != -1 || match[4] != -1 {
			token = token[1 : len(token)-1]
		} else {
			if (continued && match[0] == 0) || (more && match[1] == len(line)) {
				continue
			}
			token = strings.TrimRight(token, ".")
		}
		if path := e.existingPath(checkout, strings.TrimPrefix(token, "./")); path != "" {
			e.paths[path] = true
		}
	}
}

func (e *logEvidence) existingPath(checkout, token string) string {
	root, _, _ := strings.Cut(token, "/")
	if token == "" || utf8.RuneCountInString(token) > maxLogPathRunes || strings.ContainsRune(token, 0) || (!filepath.IsAbs(token) && !e.roots[root]) {
		return ""
	}
	if filepath.IsAbs(token) {
		if !strings.HasPrefix(token, checkout+"/") {
			return ""
		}
		token = strings.TrimPrefix(token, checkout+"/")
	}
	for _, part := range strings.Split(token, "/") {
		if part == ".." || part == ".git" || part == ".jj" {
			return ""
		}
	}
	path := filepath.Join(checkout, token)
	if info, err := os.Stat(path); err != nil || !info.Mode().IsRegular() {
		return ""
	}
	resolved, err := filepath.EvalSymlinks(path)
	if err != nil || !strings.HasPrefix(resolved, checkout+"/") {
		return ""
	}
	return filepath.Clean(token)
}
