package unicodecanon_test

import (
	"encoding/json"
	"os"
	"testing"

	"bbx-go/contracts/primitives/pathrules/unicodecanon"
)

func TestNFKCContract(t *testing.T) {
	var fixture struct {
		Unicode string
		Cases   []struct{ Raw, Normalized string }
	}
	data, err := os.ReadFile("../../../../tests/fixtures/unicodenfkc.json")
	if err != nil {
		t.Fatal(err)
	}
	if err = json.Unmarshal(data, &fixture); err != nil {
		t.Fatal(err)
	}
	if fixture.Unicode != "16.0.0" || len(fixture.Cases) == 0 {
		t.Fatal("missing Unicode 16.0.0 compatibility reference")
	}
	for _, sample := range fixture.Cases {
		if result := unicodecanon.NFKC(sample.Raw); result != sample.Normalized {
			t.Errorf("NFKC(%+q) = %+q, want %+q", sample.Raw, result, sample.Normalized)
		}
	}
}
