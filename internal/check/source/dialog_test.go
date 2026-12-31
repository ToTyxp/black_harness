package source

import (
	"strings"
	"testing"
)

func TestNativeDialogBoundary(t *testing.T) {
	const adapter = "assembly/confirmation/native.go"
	const original = "package confirmation\n" +
		"\n" +
		"import (\n" +
		"\t\"context\"\n" +
		"\t\"os/exec\"\n" +
		")\n" +
		"\n" +
		"const nativeDialog = `on run argv\n" +
		"    try\n" +
		"        return button returned of (display dialog (item 1 of argv) with title \"BBX · 操作确认\" buttons {\"取消\", \"确认执行\"} default button \"取消\" cancel button \"取消\" with icon caution)\n" +
		"    on error number -128\n" +
		"        return -128\n" +
		"    end try\n" +
		"end run`\n" +
		"\n" +
		"func runDialog(ctx context.Context, message string) ([]byte, error) {\n" +
		"\tcmd := exec.CommandContext(ctx, \"/usr/bin/osascript\", \"-e\", nativeDialog, \"--\", message)\n" +
		"\tcmd.Env = []string{}\n" +
		"\treturn cmd.Output()\n" +
		"}"
	run := func(name, body string, allowed bool) {
		t.Helper()
		root := t.TempDir()
		write(t, root, name, body)
		if err := Check(root, projectPolicy(t)); (err == nil) != allowed {
			t.Errorf("%s: allowed=%t, got %v", name, allowed, err)
		}
	}
	run("assembly/confirmation/confirmation.go", "package confirmation", true)
	run("assembly/sample/status.go", `package sample; const feedback = "Display dialog unavailable"`, true)
	run("assembly/sample/status.go", `package sample; const feedback = "osascript is not installed"`, true)
	run(adapter, original, true)
	run(adapter, strings.Replace(original, "cmd.Env =", "/* same semantics */ cmd.Env    =", 1), true)
	run("assembly/other/native.go", original, false)
	run("assembly/confirmation/native_test.go", original, false)
	for _, change := range [][2]string{
		{"package confirmation", "package elsewhere"},
		{"const nativeDialog", "var nativeDialog"},
		{"const nativeDialog", "const alternative"},
		{"`on run argv", "\"\" + `on run argv"},
		{"default button \"取消\"", "default button \"确认执行\""},
		{"return -128", "return 0"},
		{"end try", "do shell script (item 1 of argv)\n    end try"},
		{"exec.CommandContext(ctx, ", "exec.Command("},
		{"ctx, \"/usr/bin/osascript\"", "ctx, \"osascript\""},
		{"ctx, \"/usr/bin/osascript\"", "ctx, \"/usr/bin/\"+\"osascript\""},
		{"\"-e\", nativeDialog", "\"-e\", message"},
		{"\"-e\", nativeDialog", "\"-e\", nativeDialog + message"},
		{"nativeDialog, \"--\", message", "nativeDialog, message"},
		{"nativeDialog, \"--\", message", "nativeDialog, \"-e\", message"},
		{"cmd.Env = []string{}", "cmd.Args = append(cmd.Args, message)"},
		{"return cmd.Output()", "return cmd.CombinedOutput()"},
		{"\"os/exec\"", "other \"os/exec\""},
	} {
		t.Run(change[1], func(t *testing.T) {
			body := strings.Replace(original, change[0], change[1], 1)
			if body == original {
				t.Fatal("mutation missing")
			}
			run(adapter, body, false)
		})
	}
	run(adapter, original+"\nvar extra = exec.Command(\"osascript\",\"-e\",nativeDialog)", false)
	run(adapter, "package confirmation\nconst x = `display dialog \"test\"`", false)
	run("boxes/sample/main.go", `package sample; import "os/exec"; var tool="osa"+"script"; var c=exec.Command(tool)`, false)
	run("assembly/confirmation/other.go", `package confirmation; const tool="/usr/bin/osascript"`, false)
	run("assembly/sample/extra.go", `package sample; const body="-- example\non run argv\nend run"`, false)
	run("assembly/sample/extra_test.go", `package sample; import "os/exec"; var tool="osascript"; var c=exec.Command(tool)`, false)
}
