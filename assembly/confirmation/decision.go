package confirmation

import (
	"context"
	"errors"
	"math"
	"strings"
	"time"
)

// Native presents the frozen message to the local macOS user. The Go
// deadline applies to the whole process, including application startup.
func Native(ctx context.Context, message string, timeoutSec int) (string, error) {
	return native(ctx, message, timeoutSec, runDialog)
}

func native(parent context.Context, message string, timeoutSec int, show func(context.Context, string) ([]byte, error)) (string, error) {
	if timeoutSec <= 0 || timeoutSec > math.MaxInt64/int(time.Second) {
		return string(Timeout), context.DeadlineExceeded
	}
	ctx, cancel := context.WithTimeout(parent, time.Duration(timeoutSec)*time.Second)
	defer cancel()
	raw, err := show(ctx, message)
	// A partial reply can arrive before cancellation or a failed process exit.
	if ctx.Err() != nil {
		err = ctx.Err()
	}
	switch {
	case errors.Is(err, context.DeadlineExceeded):
		return string(Timeout), err
	case errors.Is(err, context.Canceled):
		return string(Denied), err
	case err != nil:
		return string(Unavailable), err
	}
	return string(buttonDecision(string(raw))), nil
}

func buttonDecision(reply string) Decision {
	// osascript appends one newline. Other output is never an affirmative click.
	switch strings.TrimSuffix(reply, "\n") {
	case "确认执行":
		return Approved
	case "取消", "-128":
		return Denied
	}
	return Unavailable
}
