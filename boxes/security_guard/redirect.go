package securityguard

import "strings"

func redirectDenial(segment ShellCommand, cwd string, paths ProtectedPaths, boundary string, worker, readonly bool, mode BranchLeadMode, scope BranchWriteScope) (string, error) {
	for _, redirect := range segment.Redirects {
		op, word := redirect[0], redirect[1]
		heredoc := strings.Contains(op, "<<")
		if mode != "" && (heredoc || word == "") {
			return "Branch locks require literal redirect paths.", nil
		}
		if heredoc && segment.HeredocQuoted {
			continue
		}
		output := strings.Contains(op, ">")
		if readonly && (output || word == "") {
			return "Read-only approvals cannot redirect output.", nil
		}
		candidates, err := PathCandidates(word, cwd, paths.Home)
		if err != nil {
			return "", err
		}
		for _, path := range candidates {
			if reason, err := pathDenial(path, paths, boundary, worker, output, true, false); reason != "" || err != nil {
				return reason, err
			}
			if output {
				if protected, err := paths.TouchesSliceWorktree(path, true); protected || err != nil {
					return SliceWorktreeWriteDeny, err
				}
				if mode == "child_wt" {
					if reason, err := branchWriteDenial(path, boundary, paths, scope, false); reason != "" || err != nil {
						return reason, err
					}
				}
			}
		}
	}
	return "", nil
}
