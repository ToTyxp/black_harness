package source

import (
	"strings"
	"testing"
)

func TestProductCommandOwnership(t *testing.T) {
	const bridge = `exec.Command("agy", append(args, "-p", line)...)`
	const command = `exec.Command("/bin/sh","-c",command)`
	for _, c := range []struct {
		source, body string
		allowed      bool
	}{
		{relaySource, bridge, true},
		{verificationSource, command, true},
		{verificationSource, bridge, false},
		{relaySource, command, false},
		{"assembly/cli/run.go", command, false},
		{relaySource, `exec.Command("agy", args...)`, false},
		{relaySource, `exec.Command("agy", append(args, "-c", line)...)`, false},
		{relaySource, `exec.Command("agy", append(args, "-p", "fixed")...)`, false},
		{verificationSource, `exec.Command("/bin/sh","-c","echo embedded")`, false},
		{verificationSource, `const command = "echo embedded";` + command, false},
		{verificationSource, `exec.Command("/bin/sh","-c",missing)`, false},
		{verificationSource, `exec.Command("/bin/sh","-i",command)`, false},
		{verificationSource, `exec.Command("sh","-c",command)`, false},
		{verificationSource, `exec.Command("python3","-c",command)`, false},
	} {
		root := t.TempDir()
		body := "package code\nimport \"os/exec\"\nfunc run(args []string,line,command string){ " + c.body + " }"
		if strings.HasPrefix(c.body, "const ") {
			body = strings.Replace(body, "line,command string", "line string", 1)
		}
		write(t, root, c.source, body)
		err := Check(root, projectPolicy(t))
		if (err == nil) != c.allowed {
			t.Errorf("%s %s got %v", c.source, c.body, err)
		}
	}
}
