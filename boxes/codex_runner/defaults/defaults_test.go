package defaults

import (
	"encoding/json"
	"os"
	"slices"
	"testing"
	"time"
)

func TestRunnerDefaults(t *testing.T) {
	data, err := os.ReadFile("../../../tests/fixtures/runnerdefaults.json")
	if err != nil {
		t.Fatal(err)
	}
	var f struct {
		Cases []struct {
			Durations   []float64
			Pages, Size int
		}
	}
	if err := json.Unmarshal(data, &f); err != nil || len(f.Cases) != 1 {
		t.Fatalf("frozen timing fixture: %v", err)
	}
	var got []float64
	for _, d := range []time.Duration{ControlTimeout, DrainTimeout, CancelPoll, PoolLockPoll, PoolRequestTimeout, PoolIdleTimeout, PoolIdlePoll, ProxyConnectTimeout, AppRPCTimeout, ProcessShutdownTimeout} {
		got = append(got, d.Seconds())
	}
	want := f.Cases[0]
	if !slices.Equal(got, want.Durations) || want.Pages != ModelCatalogMaxPages || want.Size != ModelCatalogPageSize {
		t.Fatalf("wrong bounds: %v %d %d", got, ModelCatalogMaxPages, ModelCatalogPageSize)
	}
}
