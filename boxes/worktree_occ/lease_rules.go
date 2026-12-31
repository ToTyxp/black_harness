package worktree_occ

import (
	"crypto/sha256"
	"fmt"

	"bbx-go/contracts/primitives/jsonstrict"
	"bbx-go/contracts/primitives/pathrules"
	"bbx-go/vocab"
)

// Digest hashes the wire representation. Convert live SliceSpec values with
// SpecDict before constructing a request fingerprint.
func Digest(value any) (string, error) {
	data, err := jsonstrict.MarshalWith(value, jsonstrict.Options{SortKeys: true, EnsureASCII: true, Separators: &[2]string{",", ":"}})
	if err != nil {
		return "", err
	}
	return fmt.Sprintf("%x", sha256.Sum256(data)), nil
}

func compileLeaseScope(patterns []string) (pathrules.Scope, error) {
	scope, err := pathrules.CompileScope(patterns, true)
	if err != nil {
		return nil, vocab.NewError("lease", "INVALID_SCOPE", err.Error())
	}
	return scope, nil
}

func leaseOverlap(left, right pathrules.Scope) (string, error) {
	witness, err := pathrules.WriteScopesOverlap(left, right)
	if err != nil {
		return "", vocab.NewError("lease", "INVALID_SCOPE", err.Error())
	}
	return witness, nil
}

func ScopeConflict(left, right []string) (string, error) {
	a, err := compileLeaseScope(left)
	if err != nil {
		return "", err
	}
	b, err := compileLeaseScope(right)
	if err != nil {
		return "", err
	}
	return leaseOverlap(a, b)
}

// CheckScope compares one lease at a time so product budgets remain local.
func CheckScope(patterns []string, occupied []pathrules.Scope) (pathrules.Scope, error) {
	scope, err := compileLeaseScope(patterns)
	if err != nil {
		return nil, err
	}
	for _, other := range occupied {
		witness, err := leaseOverlap(scope, other)
		if err != nil {
			return nil, err
		}
		if witness != "" {
			return nil, vocab.NewError("lease", "SCOPE_CONFLICT", witness)
		}
	}
	return scope, nil
}
