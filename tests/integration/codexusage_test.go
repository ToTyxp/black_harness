package integration

import (
	"bbx-go/contracts/ports/runner"
	"bbx-go/contracts/primitives/jsonstrict"
	"os"
	"testing"
)

func TestCodexUsagePublicProjection(t *testing.T) {
	data, err := os.ReadFile("../fixtures/codexusage.json")
	if err != nil {
		t.Fatal(err)
	}
	ref, err := jsonstrict.Decode(data)
	if err != nil {
		t.Fatal(err)
	}
	rows := ref.(map[string]any)["cases"].([]any)
	last := rows[len(rows)-1].(map[string]any)["expect"].(map[string]any)
	out := runner.LiveTurnFromMapping(last)
	if out == nil || out.StepCount == nil || *out.StepCount != 3 || out.LastToolKind == nil || *out.LastToolKind != "other" || out.SubagentSpawns == nil || *out.SubagentSpawns != 1 {
		t.Fatalf("public projection: %+v", out)
	}
}
