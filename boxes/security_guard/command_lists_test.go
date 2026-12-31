package securityguard

import (
	"encoding/json"
	"os"
	"testing"
)

func TestGuardCommandListsContract(t *testing.T) {
	data, err := os.ReadFile("../../tests/fixtures/guard_commands.json")
	if err != nil {
		t.Fatal(err)
	}
	var f struct {
		Cases []struct{ Command, Denied string }
	}
	if err = json.Unmarshal(data, &f); err != nil {
		t.Fatal(err)
	}
	for _, tc := range f.Cases {
		segments := SplitCommands(tc.Command, "/home")
		words, _ := VisibleExecution(segments[0])
		_, readonly := sliceReadonlyPrograms[words[0]]
		switch words[0] {
		case "git":
			sub, _, _ := GitInvocation(words[1:])
			_, readonly = gitRead[sub]
		case "rg":
			readonly = readonly && !flagPresent(words[1:], rgExecOptions)
		case "find":
			readonly = readonly && !flagPresent(words[1:], findMutatingActions)
		}
		if readonly != (tc.Denied == "") {
			t.Errorf("%s classified readonly=%t, baseline denial %q", tc.Command, readonly, tc.Denied)
		}
	}
}

func TestGuardFlagBoundaries(t *testing.T) {
	if flagPresent([]string{"--prefix", "input"}, rgExecOptions) || !flagPresent([]string{"file", "--pre=tool"}, rgExecOptions) {
		t.Fatal("flag name does not end at equals sign")
	}
	if !flagPresent([]string{"--parents"}, childWriteFlags["mkdir"]) || flagPresent([]string{"--parents"}, childWriteFlags["rm"]) {
		t.Fatal("per-program flags leaked")
	}
	if !inPlace["sed"].MatchString("-Ei") || inPlace["perl"].MatchString("i") || !findOptions.MatchString("-LP") {
		t.Fatal("editing and traversal options")
	}
	for _, s := range []map[string]struct{}{childGitWrites, deputyGitDenied} {
		if !flagPresent([]string{"merge"}, s) {
			t.Fatal("merge lost")
		}
	}
}
