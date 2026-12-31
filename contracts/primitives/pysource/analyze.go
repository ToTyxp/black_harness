package pysource

import (
	"bytes"
	"fmt"
	"maps"
	"slices"
	"strings"
	"unicode/utf8"
)

// CheckPythonSyntaxBatch checks just the supplied .py blobs, in stable path
// order. In addition to structure, check compile-time errors that affect
// candidate edits such as two independent renames colliding in one signature.
func CheckPythonSyntaxBatch(files map[string][]byte) error {
	for _, path := range slices.Sorted(maps.Keys(files)) {
		if !strings.HasSuffix(path, ".py") {
			continue
		}
		if err := checkPythonBytes(files[path]); err != nil {
			if err.Line == unlocatedLine {
				err.Line = 0
			} else {
				err.Filename = path
			}
			return err
		}
	}
	return nil
}

func checkPythonBytes(raw []byte) *SyntaxError {
	// A raw NUL rejects the byte input before any codec or line is selected.
	if bytes.IndexByte(raw, 0) >= 0 {
		return unlocated("source code string cannot contain null bytes")
	}
	source, err := decodeSource(raw)
	if err == nil {
		_, err = analyze(source, true)
	}
	return err
}

// PeakFunctionCC counts decisions in each named function separately. As in
// the source advisory, parse failures leave line counts to the caller.
func PeakFunctionCC(source string) (int, string) {
	p, err := analyze(source, false)
	if err != nil {
		return 0, ""
	}
	var peak function
	for _, fn := range p.functions {
		if fn.cc > peak.cc {
			peak = *fn
		}
	}
	return peak.cc, peak.name
}

type function struct {
	name string
	cc   int
}

type scope struct {
	fn                      *function
	inFunction, loop, async bool
	cases                   bool
	inExceptionGroup        bool
	*bindings
}

type analyzer struct {
	lines                       []statement
	compile                     bool
	functions                   []*function
	symbols                     []declaration
	endLine                     int
	preludeStarted, pastImports bool
	nonlocals                   []freeName
}

func analyze(source string, compile bool) (*analyzer, *SyntaxError) {
	lines, err := scan(source)
	if err != nil {
		return nil, err
	}
	p := analyzer{lines: lines, compile: compile}
	if err = p.block(scope{bindings: &bindings{bound: map[string]bool{}}}, 0, 0, 0); err != nil {
		return nil, err
	}
	for _, name := range p.nonlocals {
		if !name.resolves() {
			return nil, invalid(name.line, "no binding for nonlocal '"+name.text+"' found")
		}
	}
	return &p, nil
}

func atDepth(tokens []token, depth int, text string) int {
	for i, t := range tokens {
		if t.depth == depth && t.text == text {
			return i
		}
	}
	return -1
}

func (p *analyzer) block(s scope, indent, prefixChars, depth int) *SyntaxError {
	previous := ""
	decoratorCC := 0
	groupHandler := false
	bareHandler := 0
	level := depth
	for len(p.lines) > 0 && p.lines[0].indent >= indent {
		stmt := p.lines[0]
		p.lines = p.lines[1:]
		tokens := stmt.tokens
		p.endLine = tokens[len(tokens)-1].line
		line := tokens[0].line
		if stmt.indent != indent {
			return invalid(line, "unexpected indent")
		}
		if stmt.prefixChars != prefixChars {
			return invalid(line, "inconsistent use of tabs and spaces in indentation")
		}
		kind, colon := header(tokens)
		if (kind == "case") != s.cases || kind == "match" && colon+1 != len(tokens) {
			return invalid(line, "invalid syntax")
		}
		if p.compile {
			if kind == "case" {
				if err := s.bindPattern(tokens[1:colon], hasFollowingCase(p.lines, indent)); err != nil {
					return err
				}
			}
			if err := checkCallKeywords(tokens); err != nil {
				return err
			}
			if kind != "" {
				p.pastImports = true
			}
		}
		if !follows(previous, kind) {
			return unexpectedClause(previous, kind, line)
		}
		if kind == "except" {
			group := colon > 1 && tokens[1].text == "*"
			if group && colon == 2 {
				return invalid(line, "expected one or more exception types")
			}
			if previous == "except" && group != groupHandler {
				return invalid(line, "cannot have both 'except' and 'except*' on the same 'try'")
			}
			if p.compile && previous == "except" && bareHandler != 0 {
				return invalid(bareHandler, "default 'except:' must be last")
			}
			groupHandler, bareHandler = group, 0
			if colon == 1 {
				bareHandler = line
			}
		}
		level = declarationLevel(depth, level, previous, kind)
		if kind == "else" && previous == "except" {
			previous = "try-else"
		} else {
			previous = kind
		}
		if kind == "@" {
			if atDepth(tokens, 0, "=") >= 0 && tokens[1].text != "lambda" {
				return invalid(line, "assignment in decorator expression")
			}
			// A nested FunctionDef owns its decorators. A ClassDef is
			// traversed by the enclosing function's complexity walk.
			decorator := s
			decorator.fn = nil
			if err := p.simple(decorator, tokens); err != nil {
				return err
			}
			decoratorCC += expressionCC(tokens)
			continue
		}
		if kind == "class" && s.fn != nil {
			s.fn.cc += decoratorCC
		}
		decoratorCC = 0
		if kind == "" {
			if err := p.simple(s, tokens); err != nil {
				return err
			}
			continue
		}
		if colon < 0 {
			if kind == "def" && atDepth(tokens, 0, "(") == -1 {
				return invalid(line, "expected '('")
			}
			return invalid(line, "expected ':'")
		}
		child, err := p.enter(s, kind, tokens[:colon])
		if err != nil {
			return err
		}
		child.cases = kind == "match"
		index := len(p.symbols)
		if kind == "def" || kind == "class" {
			p.symbols = append(p.symbols, describe(tokens, level, p.endLine))
		}
		if colon+1 < len(tokens) {
			if err := p.simple(child, tokens[colon+1:]); err != nil {
				return err
			}
			continue
		}
		if len(p.lines) == 0 {
			return missingBlock(kind, tokens, p.endLine)
		}
		next := p.lines[0]
		if next.indent <= indent || next.prefixChars <= prefixChars {
			return missingBlock(kind, tokens, next.tokens[0].line)
		}
		if err := p.block(child, next.indent, next.prefixChars, level+1); err != nil {
			return err
		}
		// A child returns only on dedent. An intermediate indentation
		// level therefore cannot start another statement in this block.
		if len(p.lines) > 0 && p.lines[0].indent > indent {
			return invalid(p.lines[0].tokens[0].line, "unindent does not match any outer indentation level")
		}
		if kind == "def" || kind == "class" {
			p.symbols[index].EndLine = p.endLine
		}
	}
	if !follows(previous, "") {
		return unexpectedClause(previous, "", p.endLine)
	}
	return nil
}

func missingBlock(kind string, header []token, line int) *SyntaxError {
	var after string
	switch kind {
	case "def":
		after = "function definition"
	case "class":
		after = "class definition"
	default:
		if kind == "except" && header[1].text == "*" {
			kind = "except*"
		}
		after = "'" + kind + "' statement"
	}
	return invalid(line, fmt.Sprintf("expected an indented block after %s on line %d", after, header[0].line))
}

func unexpectedClause(previous, kind string, line int) *SyntaxError {
	if previous == "try" {
		return invalid(line, "expected 'except' or 'finally' block")
	}
	if previous == "else" && kind == "elif" {
		return invalid(line, "'elif' block follows an 'else' block")
	}
	return invalid(line, "invalid syntax")
}

func follows(previous, kind string) bool {
	switch previous {
	case "try":
		return kind == "except" || kind == "finally"
	case "@":
		return kind == "def" || kind == "class" || kind == "@"
	}
	switch kind {
	case "elif":
		return previous == "if" || previous == "elif"
	case "else":
		return previous == "if" || previous == "elif" || previous == "while" || previous == "for" || previous == "except"
	case "except":
		return previous == "except"
	case "finally":
		return previous == "except" || previous == "try-else"
	}
	return true
}

func header(tokens []token) (string, int) {
	k := tokens[0].text
	if k == "async" && len(tokens) > 1 {
		k = tokens[1].text
	}
	colon := atDepth(tokens, 0, ":")
	switch k {
	case "@":
		return k, 0
	case "def", "class", "if", "elif", "else", "for", "while", "with", "try", "except", "finally":
		return k, colon
	case "match", "case":
		// These are soft keywords. In an assignment, a top-level colon
		// can instead introduce the body of a lambda.
		if colon > 1 && atDepth(tokens[:colon], 0, "=") < 0 {
			return k, colon
		}
	}
	return "", -1
}

func (p *analyzer) enter(s scope, kind string, head []token) (scope, *SyntaxError) {
	line := head[0].line
	async := head[0].text == "async"
	if async {
		if kind != "def" {
			if kind != "for" && kind != "with" {
				return s, invalid(line, "invalid syntax")
			}
			if p.compile && !s.async {
				return s, invalid(line, "'async "+kind+"' outside async function")
			}
		}
		head = head[1:]
	}
	args := head[1:]
	switch kind {
	case "def":
		names := map[string]bool{}
		if err := p.signature(line, args, names); err != nil {
			return s, err
		}
		s.bound[args[0].name] = true
		if p.compile {
			s.recordDefaultReads(args)
		}
		fn := &function{name: args[0].name, cc: 1}
		p.functions = append(p.functions, fn)
		return scope{fn: fn, inFunction: true, async: async, bindings: s.childBindings(names)}, nil
	case "class":
		if len(args) == 0 || !identifier(args[0].text) {
			return s, invalid(line, "invalid syntax")
		}
		s.bound[args[0].name] = true
		if p.compile {
			s.recordClassReads(args)
		}
		s = scope{fn: s.fn, bindings: s.childBindings(map[string]bool{})}
	case "else", "try", "finally":
		if len(args) != 0 {
			return s, invalid(line, "expected ':'")
		}
	case "except":
		if err := checkHandler(args); err != nil {
			return s, err
		}
		if len(args) > 0 && args[0].text == "*" {
			// Control can leave a loop started inside this handler, but
			// may not jump across the handler into an enclosing loop.
			s.inExceptionGroup = true
			s.loop = false
		}
	default:
		if len(args) == 0 {
			return s, invalid(line, "invalid syntax")
		}
	}
	if kind == "for" && (atDepth(args, 0, "in") <= 0 || args[len(args)-1].text == "in") {
		return s, invalid(line, "invalid syntax")
	}
	if kind == "if" || kind == "elif" || kind == "while" {
		if atDepth(args, 0, "=") >= 0 {
			return s, invalid(line, "assignment in condition")
		}
		if err := expression(args); err != nil {
			return s, err
		}
	}
	if kind == "for" || kind == "while" {
		s.loop = true
	}
	if p.compile {
		s.recordTargets(kind, args)
	}
	if s.fn != nil {
		switch kind {
		case "if", "elif", "for", "while", "except":
			s.fn.cc++
		}
		s.fn.cc += expressionCC(args)
	}
	return s, nil
}

// Python 3.14 permits an unparenthesized exception list only without an
// alias. An alias binds one name to the exception, never an attribute.
func checkHandler(args []token) *SyntaxError {
	kind := "except"
	if len(args) > 0 && args[0].text == "*" {
		kind = "except*"
		args = args[1:]
	}
	as := atDepth(args, 0, "as")
	if as < 0 {
		return nil
	}
	alias := args[as+1:]
	if as == 0 || len(alias) == 0 || atDepth(alias, 0, ",") >= 0 {
		return invalid(args[as].line, "invalid syntax")
	}
	if atDepth(args[:as], 0, ",") >= 0 {
		return invalid(args[0].line, "multiple exception types must be parenthesized when using 'as'")
	}
	if len(alias) == 1 && identifier(alias[0].text) {
		return nil
	}
	return invalid(alias[0].line, "cannot use "+kind+" statement with "+targetKind(alias, true))
}

// Comprehension filters and loops are not ast.If or ast.For nodes. Each
// conditional expression contributes its one else; each BoolOp contributes
// one decision per operator regardless of parenthesization.
func expressionCC(tokens []token) int {
	cc := 0
	for _, t := range tokens {
		cc += t.decisions
		switch t.text {
		case "and", "or", "else":
			cc++
		}
	}
	return cc
}

func identifier(s string) bool {
	r, _ := utf8.DecodeRuneInString(s)
	return nameStart(r) && !strings.Contains(" False None True and as assert async await break class continue def del elif else except finally for from global if import in is lambda nonlocal not or pass raise return try while with yield ", " "+s+" ")
}

func (p *analyzer) signature(line int, args []token, names map[string]bool) *SyntaxError {
	open := atDepth(args, 0, "(")
	if len(args) == 0 || !identifier(args[0].text) {
		return invalid(line, "invalid syntax")
	}
	if open < 1 || !validTypeParams(args[1:open]) {
		return invalid(line, "expected '('")
	}
	close := atDepth(args, 0, ")")
	if close+1 < len(args) && (args[close+1].text != "->" || close+2 == len(args)) {
		return invalid(line, "expected ':'")
	}
	return p.parameters(args[open+1:close], names)
}

func validTypeParams(prefix []token) bool {
	return len(prefix) == 0 || len(prefix) >= 3 && prefix[0].text == "[" && prefix[len(prefix)-1].text == "]"
}

// A lambda in a default value may have its own comma-delimited parameters.
func parameterEnd(args []token) int {
	lambdas := 0
	for i, t := range args {
		if t.depth != 1 {
			continue
		}
		switch t.text {
		case "lambda":
			lambdas++
		case ":":
			if lambdas > 0 {
				lambdas--
			}
		case ",":
			if lambdas == 0 {
				return i
			}
		}
	}
	return len(args)
}

func (p *analyzer) parameters(args []token, seen map[string]bool) *SyntaxError {
	var slash, star, kwargs, defaulted bool
	var positionalOnlyDefault bool
	for len(args) > 0 {
		end := parameterEnd(args)
		line := args[0].line
		if end == 0 {
			return invalid(line, "invalid syntax")
		}
		if kwargs {
			return invalid(line, "arguments cannot follow var-keyword argument")
		}
		part := args[:end]
		args = args[min(end+1, len(args)):]
		marker := part[0].text
		switch marker {
		case "/":
			switch {
			case len(seen) == 0:
				return invalid(line, "at least one argument must precede /")
			case slash:
				return invalid(line, "/ may appear only once")
			case star:
				return invalid(line, "/ must be ahead of *")
			case len(part) != 1:
				return invalid(line, "invalid syntax")
			}
			slash = true
			positionalOnlyDefault, defaulted = defaulted, false
			continue
		case "*":
			if star {
				return invalid(line, "* argument may appear only once")
			}
			if len(part) == 1 && (len(args) == 0 || !identifier(args[0].text)) {
				return invalid(line, "named arguments must follow bare *")
			}
			star = true
			if len(part) == 1 {
				continue
			}
			part = part[1:]
		case "**":
			if len(part) == 1 {
				return invalid(line, "invalid syntax")
			}
			kwargs = true
			part = part[1:]
		}
		if !identifier(part[0].text) {
			return invalid(line, "invalid syntax")
		}
		equal := atDepth(part, 1, "=")
		if len(part) > 1 && equal != 1 && (part[1].text != ":" || len(part) == 2 || equal == 2) {
			return invalid(line, "invalid syntax")
		}
		if equal == len(part)-1 {
			return invalid(part[equal].line, "expected default value expression")
		}
		if equal >= 0 {
			switch marker {
			case "*":
				return invalid(line, "var-positional argument cannot have default value")
			case "**":
				return invalid(line, "var-keyword argument cannot have default value")
			}
			defaulted = true
		} else if !star && !kwargs && (defaulted || positionalOnlyDefault) {
			// Once both sides of / contain defaults, another required
			// parameter cannot match either positional parameter group.
			if positionalOnlyDefault && defaulted {
				return invalid(line, "invalid syntax")
			}
			return invalid(line, "parameter without a default follows parameter with a default")
		}
		name := part[0].name
		if p.compile && seen[name] {
			return invalid(line, "duplicate argument '"+name+"' in function definition")
		}
		seen[name] = true
	}
	return nil
}

func (p *analyzer) simple(s scope, tokens []token) *SyntaxError {
	for len(tokens) > 0 {
		n := atDepth(tokens, 0, ";")
		if n < 0 {
			n = len(tokens)
		}
		if n == 0 {
			return invalid(tokens[0].line, "invalid syntax")
		}
		stmt := tokens[:n]
		if err := checkSimple(stmt, s, p.compile); err != nil {
			return err
		}
		if p.compile {
			if err := p.declaration(s, stmt); err != nil {
				return err
			}
		}
		if s.fn != nil {
			s.fn.cc += expressionCC(stmt)
		}
		if n == len(tokens) {
			break
		}
		tokens = tokens[n+1:]
	}
	return nil
}

func checkSimple(stmt []token, s scope, compile bool) *SyntaxError {
	first, last := stmt[0], stmt[len(stmt)-1]
	switch first.text {
	case "=", ":", "async", "if", "def", "class", "else", "for", "while":
		return invalid(first.line, "invalid syntax")
	case "pass", "break", "continue":
		if len(stmt) > 1 {
			return invalid(first.line, "invalid syntax")
		}
	case "from":
		if last.text == "*" {
			return nil
		}
		if last.text == "," {
			return invalid(last.line, "trailing comma not allowed without surrounding parentheses")
		}
	case "import":
		if last.text == "," {
			return invalid(last.line, "invalid syntax")
		}
	}
	// Target and operand syntax errors precede compile-time scope errors.
	if err := checkUnpacking(stmt, compile); err != nil {
		return err
	}
	if err := expression(stmt); err != nil || !compile {
		return err
	}
	return checkStatementScope(stmt, s)
}

func checkStatementScope(stmt []token, s scope) *SyntaxError {
	first := stmt[0]
	if !s.async {
		for _, t := range stmt {
			if t.text == "await" {
				if !s.inFunction {
					return invalid(t.line, "'await' outside function")
				}
				return invalid(t.line, "'await' outside async function")
			}
		}
	}
	if s.inExceptionGroup && (first.text == "return" || !s.loop && (first.text == "break" || first.text == "continue")) {
		return invalid(first.line, "'break', 'continue' and 'return' cannot appear in an except* block")
	}
	switch first.text {
	case "nonlocal":
		if !s.nested {
			return invalid(first.line, "nonlocal declaration not allowed at module level")
		}
	case "return", "yield":
		if !s.inFunction {
			return invalid(first.line, "'"+first.text+"' outside function")
		}
	case "break":
		if !s.loop {
			return invalid(first.line, "'break' outside loop")
		}
	case "continue":
		if !s.loop {
			return invalid(first.line, "'continue' not properly in loop")
		}
	}
	return nil
}

func needsOperand(text string) bool {
	switch text {
	case "=", "+", "-", "/", "*", "**", "//", "and", "or", "not", "if", "else", "in", "is", "==", "!=", ":=", "import", "from", "as", "assert", "@", "->", "%", "^", "&", "|", "~", ">", "<", ">=", "<=", "<<", ">>":
		return true
	}
	return augmentedAssignment(text)
}

func number(text string) bool {
	return text[0] >= '0' && text[0] <= '9'
}

func expression(stmt []token) *SyntaxError {
	last := stmt[len(stmt)-1]
	if needsOperand(last.text) || last.text == ":" || last.text == "." {
		return missingOperand(stmt, last.line)
	}
	for i := 1; i < len(stmt); i++ {
		t, prev := stmt[i], stmt[i-1]
		if statementInExpression(prev.text, t.text) {
			if prev.text == "else" {
				return invalid(t.line, missingElseValue)
			}
			return invalid(t.line, "invalid syntax")
		}
		if badPair(prev.text, t.text) || stmt[0].text != "from" && brokenAttribute(prev.text, t.text) {
			return missingOperand(stmt[:i], t.line)
		}
		if identifier(t.text) && identifier(prev.text) && prev.text != "match" && prev.text != "type" {
			return invalid(t.line, "invalid syntax")
		}
		if t.text == "=" && invalidTarget(i, prev.text, t.depth) {
			return invalid(t.line, "invalid assignment")
		}
	}
	if err := conditionalError(stmt); err != nil {
		return err
	}
	return nestedElements(stmt)
}

func statementInExpression(prev, next string) bool {
	switch next {
	case "return", "pass", "break", "continue", "raise", "assert", "del", "global", "nonlocal":
		return true
	case "for":
		// A comprehension may follow an expression, but cannot replace
		// the required operand of a conditional expression.
		return prev == "else"
	}
	return false
}

func brokenAttribute(previous, next string) bool {
	return previous == "." && !identifier(next) ||
		next == "..." && (identifier(previous) || number(previous) || previous == ")" || previous == "]")
}

// A literal at the start cannot be an assignment target. After a colon it
// can be part of the annotation, e.g. a field declared as str | None.
func invalidTarget(index int, prev string, depth int) bool {
	return prev == "=" || prev == "(" || prev == "," && depth != 0 ||
		index == 1 && (number(prev) || prev == "'" || prev == "False" || prev == "True" || prev == "None")
}

func badPair(prev, next string) bool {
	switch next {
	case ")", "]", "}":
		return needsOperand(prev) || prev == "."
	case ",", "if":
		return prev == "=" || prev == "," || prev == "(" || prev == "[" || prev == "{" || prev == "else" && next == ","
	case "and", "or":
		return needsOperand(prev)
	case "*", "**":
		return prev == "+" || prev == "-" || prev == "/" || prev == "*"
	}
	return number(prev) && number(next)
}
