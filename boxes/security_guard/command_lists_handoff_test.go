package securityguard

import (
	"testing"

	"bbx-go/contracts/ports/guard"
)

func TestGuardCommandListsHandoff(t *testing.T) {
	req := guard.NewHostToolRequest("run_command")
	req.Args["CommandLine"] = "cat file && rm -f file"
	commands := SplitCommands(req.Args["CommandLine"].(string), "/home")
	if len(commands) != 2 {
		t.Fatal(commands)
	}
	if _, ok := control[commands[0].Separator]; !ok {
		t.Fatal("unknown separator")
	}
	for i, command := range commands {
		words, _ := VisibleExecution(command)
		_, writes := writeCommands[words[0]]
		_, deletes := removal[words[0]]
		if writes != (i == 1) || deletes != writes {
			t.Fatalf("wrong classification of %q", words)
		}
	}
}
