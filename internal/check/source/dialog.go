package source

import (
	"crypto/sha256"
	"fmt"
	"go/ast"
	"go/format"
	"go/token"
	"regexp"
	"strings"
)

// The sole native dialog takes one argument and returns the raw selection.
// Bind the reviewed raw script and the complete launch AST separately. A
// caller never receives a mutable command or an additional script argument.
const (
	dialogSource   = "assembly/confirmation/native.go"
	dialogSHA256   = "a238ff3567b15695f57989fc7a77a69695ee0c429630a7bed9a3832ac1a503c3"
	dialogFunction = `func runDialog(ctx context.Context, message string) ([]byte, error) {
	cmd := exec.CommandContext(ctx, "/usr/bin/osascript", "-e", nativeDialog, "--", message)
	cmd.Env = []string{}
	return cmd.Output()
}`
)

type dialogApproval struct {
	script *ast.BasicLit
	run    *ast.FuncDecl
}

func approvedDialog(name string, file *ast.File, commands map[string]int) dialogApproval {
	var approval dialogApproval
	if name != dialogSource || file.Name.Name != "confirmation" || commands["exec.CommandContext"] != 1 {
		return approval
	}
	for _, decl := range file.Decls {
		switch d := decl.(type) {
		case *ast.GenDecl:
			if d.Tok != token.CONST || len(d.Specs) != 1 {
				continue
			}
			c := d.Specs[0].(*ast.ValueSpec)
			if len(c.Names) != 1 || c.Names[0].Name != "nativeDialog" || len(c.Values) != 1 {
				continue
			}
			if raw, ok := c.Values[0].(*ast.BasicLit); ok && raw.Value[0] == '`' && fmt.Sprintf("%x", sha256.Sum256([]byte(raw.Value[1:len(raw.Value)-1]))) == dialogSHA256 {
				approval.script = raw
			}
		case *ast.FuncDecl:
			if d.Name.Name == "runDialog" {
				var code strings.Builder
				if format.Node(&code, token.NewFileSet(), d) == nil && code.String() == dialogFunction {
					approval.run = d
				}
			}
		}
	}
	return approval
}

func (a dialogApproval) contains(n ast.Node) bool {
	return a.script != nil && a.run != nil && (n == a.script || a.run.Pos() <= n.Pos() && n.End() <= a.run.End())
}

// Match a launcher or a script statement with an explicit argument.
// Ordinary messages such as "Display dialog unavailable" are just text.
var (
	dialogLauncher  = regexp.MustCompile(`(?i)^(?:[^\r\n]*/)?osascript(?:$|[ \t]+-[el]\b)`)
	dialogStatement = regexp.MustCompile(`(?im)^[ \t]*(?:on[ \t]+run[ \t]+argv[ \t]*\r?$|(?:display[ \t]+(?:dialog|alert)|do[ \t]+shell[ \t]+script|tell[ \t]+application)[ \t]+["(])`)
)

func scriptEntry(value string) bool {
	value = strings.TrimSpace(value)
	return dialogLauncher.MatchString(value) || dialogStatement.MatchString(value)
}
