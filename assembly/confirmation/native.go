package confirmation

import (
	"context"
	"os/exec"
)

// The dialog displays one argument and returns the raw button or the native
// cancellation number. Only Go decides whether a choice authorizes an action.
const nativeDialog = `on run argv
    try
        return button returned of (display dialog (item 1 of argv) with title "BBX · 操作确认" buttons {"取消", "确认执行"} default button "取消" cancel button "取消" with icon caution)
    on error number -128
        return -128
    end try
end run`

func runDialog(ctx context.Context, message string) ([]byte, error) {
	cmd := exec.CommandContext(ctx, "/usr/bin/osascript", "-e", nativeDialog, "--", message)
	cmd.Env = []string{}
	return cmd.Output()
}
