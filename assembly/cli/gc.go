package cli

import (
	"maps"

	"bbx-go/assembly/container"
	"bbx-go/contracts/cli/grammar"
)

func HandleGC(rt *container.RuntimeContainer, args grammar.Namespace) (map[string]any, int, error) {
	result, err := rt.CollectGarbage(Text(args, "repo"), Flag(args, "apply"))
	if err != nil {
		return nil, 1, err
	}
	payload := map[string]any{"ok": true}
	maps.Copy(payload, result)
	return payload, 0, nil
}
