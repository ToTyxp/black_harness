package source

import (
	"go/ast"
	"go/types"
	"strconv"
)

// The engineering tool list stays closed. The two product adapters can
// transport externally supplied input only in their own protocol positions.
const (
	relaySource        = "boxes/agy_relay/process.go"
	verificationSource = "boxes/worktree_occ/verify.go"
)

func allowedProductCall(name string, call *ast.CallExpr, values types.Info) bool {
	if astName(call.Fun) != "exec.Command" {
		return false
	}
	args := call.Args
	switch name {
	case relaySource:
		if len(args) != 2 || !call.Ellipsis.IsValid() || !literal(args[0], "agy") {
			return false
		}
		argv, ok := args[1].(*ast.CallExpr)
		return ok && astName(argv.Fun) == "append" && len(argv.Args) == 3 &&
			astName(argv.Args[0]) == "args" && literal(argv.Args[1], "-p") && dynamicText(argv.Args[2], values, "line")
	case verificationSource:
		// Verify commands originate in the checked branch or slice contract.
		// Embedded shell source (including a named constant) is still forbidden.
		return len(args) == 3 && literal(args[0], "/bin/sh") && literal(args[1], "-c") &&
			dynamicText(args[2], values, "command")
	}
	return false
}

func dynamicText(expr ast.Expr, values types.Info, expected string) bool {
	v := values.Types[expr]
	return astName(expr) == expected && v.Type == types.Typ[types.String] && v.Value == nil
}

func literal(expr ast.Expr, want string) bool {
	v, ok := expr.(*ast.BasicLit)
	return ok && v.Value == strconv.Quote(want)
}
