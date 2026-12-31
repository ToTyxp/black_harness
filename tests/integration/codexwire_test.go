package integration

import (
	"encoding/json"
	"os"
	"testing"

	"bbx-go/contracts/ports/guard"
	"bbx-go/contracts/primitives/jsonstrict"
)

// Cross the guard port using the same strict JSON frames the runner receives.
func TestCodexApprovalHandoff(t *testing.T) {
	data, err := os.ReadFile("../fixtures/codexwire.json")
	if err != nil {
		t.Fatal(err)
	}
	var ref struct {
		Cases []struct {
			Method  string
			Accept  *bool
			Payload map[string]any
		}
	}
	if err = json.Unmarshal(data, &ref); err != nil {
		t.Fatal(err)
	}
	checked := map[string]bool{}
	for _, c := range ref.Cases {
		if c.Accept == nil {
			continue
		}
		decision := guard.RPCApprovalDecision{Accept: *c.Accept}
		line, err := jsonstrict.Marshal(map[string]any{"method": c.Method, "accept": decision.Accept})
		if err != nil {
			t.Fatal(err)
		}
		frame, err := jsonstrict.Decode(line)
		if err != nil {
			t.Fatal(err)
		}
		fields := frame.(map[string]any)
		method := fields["method"].(string)
		permitted := guard.IsRPCApprovalMethod(method) && fields["accept"] == true
		if method == guard.RPCPermissionsApproval {
			if (len(c.Payload["permissions"].(map[string]any)) > 0) != permitted || c.Payload["scope"] != "turn" {
				t.Errorf("bad permission handoff %v", c)
			}
		} else if (c.Payload["decision"] == "accept") != permitted {
			t.Errorf("bad decision handoff %v", c)
		}
		checked[method] = true
	}
	for _, method := range append(guard.RPCApprovalMethods(), "unknown") {
		if !checked[method] {
			t.Errorf("missing %q", method)
		}
	}
}
