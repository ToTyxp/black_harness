package securityguard

import (
	"bufio"
	"io"
	"os"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"syscall"
	"unicode"

	"bbx-go/contracts/ports/guard"
	"bbx-go/contracts/primitives/jsonstrict"
	"bbx-go/vocab"
)

const (
	invalidTranscript = "Session transcript is unreadable or malformed."
	invalidLock       = "Invalid subagent lock binding."
	missingLock       = "Subagent message lacks a valid lock."
	unknownEnvelope   = "Unrecognized system message."
	lockStart         = "[SUBAGENT_LOCK"
	systemPreamble    = "The following is a <SYSTEM_MESSAGE> not actually sent by the user. It is provided by the system as important information to pay attention to."
	spaceChars        = `\s\v\pZ\x{85}\x{1c}-\x{1f}`
	space             = "[" + spaceChars + "]"
	quotedPath        = `(?:"[^"\r\n]+"|'[^'\r\n]+')`
	lockPath          = "(" + quotedPath + "|[^" + spaceChars + `\]"']+)`
)

var (
	lockPrefix = regexp.MustCompile(`^\[SUBAGENT_LOCK` + space + `+role=(squad_lead|deputy)` +
		space + `+branch=` + lockPath +
		`(?:` + space + `+parent=` + lockPath + space + `+delegation=([^` + spaceChars + `\]]+)` + space + `+gen=([1-9][0-9]*))?` +
		space + `+repo=` + lockPath + `(` + space + `+protect=)?`)
	quotedPattern   = regexp.MustCompile("^" + quotedPath)
	deputyName      = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9_-]*$`)
	lockEnd         = regexp.MustCompile(`^\](?:` + space + `|<|$)`)
	envelope        = regexp.MustCompile("(?:" + regexp.QuoteMeta(systemPreamble) + space + `*)?<SYSTEM_MESSAGE>` + space + `*\[Message\][^\r\n]*?\bsender=[^` + spaceChars + `]+`)
	envelopeContent = regexp.MustCompile(`^[^\r\n]*?\bcontent=`)
)

func untrusted(reason string) guard.SessionIdentity {
	return guard.SessionIdentity{Kind: guard.AuthUntrusted, Reason: reason}
}

func unquotePath(s string) string {
	if s[0] == '\'' || s[0] == '"' {
		return s[1 : len(s)-1]
	}
	return s
}

func hostSpace(r rune) bool { return unicode.IsSpace(r) || r >= 0x1c && r <= 0x1f }

// The outer closing bracket follows any balanced brackets in an unquoted glob.
func protectionEnd(s string) int {
	depth := 0
	for i, r := range s {
		switch {
		case hostSpace(r) || r == '\'' || r == '"':
			return -1
		case r == '[':
			depth++
		case r == ']':
			if depth == 0 {
				return i
			}
			depth--
		}
	}
	return -1
}

func lockProtection(text string, provided bool) ([]string, bool) {
	if !provided {
		return []string{}, lockEnd.MatchString(text)
	}
	value := quotedPattern.FindString(text)
	if value != "" {
		text = text[len(value):]
		value = unquotePath(value)
	} else {
		end := protectionEnd(text)
		if end < 0 {
			return nil, false
		}
		value, text = text[:end], text[end:]
	}
	if !lockEnd.MatchString(text) {
		return nil, false
	}
	protect, err := NormalizeProtectedGlobs(strings.Split(value, ","))
	return protect, err == nil
}

func validLockRepo(repo string) bool {
	if !filepath.IsAbs(repo) || strings.ContainsRune(repo, 0) {
		return false
	}
	forms, err := PathForms(repo)
	for _, form := range forms {
		if form == filepath.Dir(form) {
			return false
		}
	}
	return err == nil && len(forms) > 0
}

func parseLockIdentity(text string) guard.SessionIdentity {
	fields := lockPrefix.FindStringSubmatch(text)
	if fields == nil {
		return untrusted(missingLock)
	}
	protect, ok := lockProtection(text[len(fields[0]):], fields[7] != "")
	ref, err := vocab.ParseBranchRef(unquotePath(fields[2]), true, "vocab")
	branch := vocab.ShortBranchName(ref)
	repo := unquotePath(fields[6])
	if !ok || err != nil || !strings.HasPrefix(branch, "feat/") || !validLockRepo(repo) {
		return untrusted(invalidLock)
	}
	lock := guard.SubagentLock{Role: guard.SubagentRole(fields[1]), Branch: branch, Repo: repo, Protect: protect}
	if lock.Role == guard.RoleSquadLead {
		if fields[3] != "" || !vocab.IsOrdinaryBranch(branch) {
			return untrusted(invalidLock)
		}
	} else {
		if fields[3] == "" || strings.ContainsRune(fields[4], 0) {
			return untrusted(invalidLock)
		}
		parent, err := vocab.ParseOrdinaryBranchRef(unquotePath(fields[3]), "vocab")
		lock.ParentBranch = vocab.ShortBranchName(parent)
		deputy, found := strings.CutPrefix(branch, lock.ParentBranch+vocab.DelegationBranchSep)
		if err != nil || !found || !vocab.IsOrdinaryBranch(deputy) || !deputyName.MatchString(deputy) {
			return untrusted(invalidLock)
		}
		gen, err := strconv.Atoi(fields[5])
		if err != nil {
			return untrusted(invalidLock)
		}
		lock.Generation, lock.DelegationID = gen, fields[4]
	}
	return guard.SessionIdentity{Kind: guard.AuthLocked, Lock: &lock}
}

// Empty Kind means this record contains no new identity evidence.
func identityFromInput(text string, user, subagent bool) guard.SessionIdentity {
	text = strings.TrimLeftFunc(text, hostSpace)
	if strings.HasPrefix(text, lockStart) {
		return parseLockIdentity(text)
	}
	match := envelope.FindStringIndex(text)
	if match != nil && match[0] == 0 {
		tail := text[match[1]:]
		content := envelopeContent.FindString(tail)
		if content == "" {
			return untrusted(unknownEnvelope)
		}
		body := strings.TrimLeftFunc(tail[len(content):], hostSpace)
		if strings.HasPrefix(body, lockStart) {
			return parseLockIdentity(body)
		}
		if user {
			return untrusted(missingLock)
		}
		if strings.TrimSpace(strings.TrimSuffix(strings.TrimSpace(body), "</SYSTEM_MESSAGE>")) == "" {
			return untrusted("Subagent message lacks content.")
		}
		return guard.SessionIdentity{Kind: guard.AuthSubagent}
	}
	if match != nil || strings.HasPrefix(text, "<SYSTEM_MESSAGE>") && (user || strings.Contains(text, "[Message]")) || !user && strings.Contains(text, lockStart) {
		return untrusted(unknownEnvelope)
	}
	if user && text != "" {
		if subagent {
			return guard.SessionIdentity{Kind: guard.AuthSubagent}
		}
		return guard.SessionIdentity{Kind: guard.AuthCoordinator}
	}
	return guard.SessionIdentity{}
}

// Authenticate classifies host evidence. Binding a locked session to a live
// branch remains the responsibility of the host-tool decision.
func Authenticate(req guard.HostToolRequest) guard.SessionIdentity {
	if req.TranscriptPath == "" {
		id := identityFromInput(req.LastUserInput, true, req.Subagent)
		if id.Kind == "" {
			return untrusted("Session identity is missing.")
		}
		return id
	}
	file, err := os.OpenFile(req.TranscriptPath, os.O_RDONLY|syscall.O_NOFOLLOW|syscall.O_NONBLOCK, 0)
	if err != nil {
		return untrusted(invalidTranscript)
	}
	defer file.Close()
	info, err := file.Stat()
	if err != nil || !info.Mode().IsRegular() {
		return untrusted(invalidTranscript)
	}
	return transcriptIdentity(file, req)
}

func transcriptIdentity(src io.Reader, req guard.HostToolRequest) guard.SessionIdentity {
	reader := bufio.NewReaderSize(src, TranscriptMaxRecordBytes+1)
	var ordinary, system guard.SessionIdentity
	for range TranscriptMaxLines {
		line, err := reader.ReadSlice('\n')
		if err == io.EOF && len(line) == 0 {
			break
		}
		if len(line) > TranscriptMaxRecordBytes || (err != nil && err != io.EOF) {
			return untrusted(invalidTranscript)
		}
		raw, err := jsonstrict.Decode(line)
		record, ok := raw.(map[string]any)
		if !ok || err != nil {
			return untrusted(invalidTranscript)
		}
		kind, _ := record["type"].(string)
		if kind == "PLANNER_RESPONSE" {
			break
		}
		if kind != "USER_INPUT" && kind != "SYSTEM_MESSAGE" {
			continue
		}
		content, ok := record["content"].(string)
		if !ok {
			return untrusted(invalidTranscript)
		}
		id := identityFromInput(content, kind == "USER_INPUT", req.Subagent)
		switch id.Kind {
		case "":
			continue
		case guard.AuthLocked, guard.AuthUntrusted:
			return id
		}
		if kind == "SYSTEM_MESSAGE" {
			system = id
		} else {
			ordinary = id
		}
	}
	if system.Kind != "" {
		return system
	}
	if ordinary.Kind == "" {
		return untrusted("Session transcript lacks positive authentication.")
	}
	if latest := identityFromInput(req.LastUserInput, true, req.Subagent); latest.Kind != "" {
		return latest
	}
	return ordinary
}
