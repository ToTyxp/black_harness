package pathrules

// IsLiteralTarget reports one explicitly named file. Root patterns preserve
// their literal spelling even when they contain '*' or '?'.
func (atom ScopeAtom) IsLiteralTarget() bool { return atom.leaf != "" && !atom.wildcard() }
