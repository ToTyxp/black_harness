package vocab

import (
	"fmt"
	"regexp"
	"strings"
)

type (
	RunID     string
	SliceID   string
	CommitOID string
	EventID   string
	BranchRef string
)

const (
	HeadsPrefix         = "refs/heads/"
	MainRef             = HeadsPrefix + "main"
	DelegationBranchSep = "--dep-"
	WorktreeRootPrefix  = ".bbx-worktrees-"
	ChildWorktreesDir   = "children"
)

var (
	RunIDRE        = regexp.MustCompile("^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
	SliceIDRE      = RunIDRE
	CommitOIDRE    = regexp.MustCompile("^([0-9a-fA-F]{40}|[0-9a-fA-F]{64})$")
	safeRefSegment = regexp.MustCompile("^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")
)

// Python's NewType identifiers retain string semantics when validated again.
func textValue(raw any) (string, bool) {
	switch value := raw.(type) {
	case string:
		return value, true
	case RunID:
		return string(value), true
	case SliceID:
		return string(value), true
	case CommitOID:
		return string(value), true
	case BranchRef:
		return string(value), true
	case EventID:
		return string(value), true
	}
	return "", false
}

func identifier(raw any, kind string, pattern *regexp.Regexp, phase string) (string, error) {
	s, ok := textValue(raw)
	if !ok || !pattern.MatchString(s) || strings.Contains(s, "..") || strings.HasSuffix(s, ".lock") {
		return "", NewError(phase, "BAD_"+strings.ToUpper(kind), fmt.Sprintf("Invalid %s: %s", kind, repr(raw)))
	}
	return s, nil
}

func ParseRunID(raw any, phase string) (RunID, error) {
	s, err := identifier(raw, "run_id", RunIDRE, phase)
	if strings.EqualFold(s, ChildWorktreesDir) {
		return "", NewError(phase, "BAD_RUN_ID", "Run ID collides with the managed children directory")
	}
	return RunID(s), err
}

func ParseSliceID(raw any, phase string) (SliceID, error) {
	s, err := identifier(raw, "slice_id", SliceIDRE, phase)
	return SliceID(s), err
}

func ParseCommitOID(raw any, phase string) (CommitOID, error) {
	s, ok := textValue(raw)
	if !ok || !CommitOIDRE.MatchString(s) {
		return "", NewError(phase, "BAD_COMMIT_OID", "Invalid commit OID: "+repr(raw))
	}
	return CommitOID(strings.ToLower(s)), nil
}

func ShortBranchName[S ~string](ref S) string {
	return strings.TrimPrefix(string(ref), HeadsPrefix)
}

// IsOrdinaryBranch tests only the reserved delegation syntax.
func IsOrdinaryBranch[S ~string](ref S) bool {
	return !strings.Contains(strings.ToLower(ShortBranchName(ref)), DelegationBranchSep)
}

func validBranch(short string) bool {
	if short == "HEAD" || strings.HasPrefix(short, "refs/") || strings.HasSuffix(short, ".") || strings.Contains(short, "..") {
		return false
	}
	for _, part := range strings.Split(short, "/") {
		if !safeRefSegment.MatchString(part) || strings.HasSuffix(part, ".lock") {
			return false
		}
	}
	return true
}

func ParseBranchRef(raw any, forbidMain bool, phase string) (BranchRef, error) {
	name, ok := textValue(raw)
	short := ShortBranchName(name)
	if forbidMain && strings.EqualFold(short, "main") {
		return "", NewError(phase, "MAIN_BRANCH_DENY", "Target branch must not be main")
	}
	if !ok || !validBranch(short) {
		return "", NewError(phase, "BAD_BRANCH", "Invalid branch name: "+repr(raw))
	}
	return BranchRef(HeadsPrefix + short), nil
}

func ParseOrdinaryBranchRef(raw any, phase string) (BranchRef, error) {
	ref, err := ParseBranchRef(raw, true, phase)
	if err != nil {
		return "", err
	}
	if !IsOrdinaryBranch(ref) {
		return "", NewError(phase, "BAD_BRANCH", "Reserved delegation branch: "+repr(raw))
	}
	return ref, nil
}
