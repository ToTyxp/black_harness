"""macOS confirmation adapter. Only the affirmative button is approval."""

import subprocess

from assembly._defaults import CONFIRM_TIMEOUT_SEC
from contracts.ports.worktree_contract import MergeConfirmation


_DIALOG = """
on run argv
    set reply to display dialog (item 1 of argv) with title "BBX · 操作确认" buttons {"取消", "确认执行"} default button "取消" cancel button "取消" with icon caution giving up after (item 2 of argv as integer)
    if not (gave up of reply) and (button returned of reply) is "确认执行" then return "approved"
    return "denied"
end run
"""


def confirm_operation(message: str) -> bool:
    try:
        response = subprocess.run(
            ["/usr/bin/osascript", "-e", _DIALOG, "--", message, str(CONFIRM_TIMEOUT_SEC)],
            capture_output=True, text=True, timeout=CONFIRM_TIMEOUT_SEC, check=False,
        )
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return False
    return response.returncode == 0 and response.stdout.strip() == "approved"


def confirm_merge(request: MergeConfirmation) -> bool:
    cleanup = "合入后清理分支工作树" if request.cleanup else "保留分支工作树"
    message = (
        f"确认将 {request.branch} 合入 main？\n\n"
        f"仓库　{request.repo}\n基准　{request.base_sha}\n"
        f"受审提交　{request.verified_sha}\n改动　{request.diff_stat}\n{cleanup}"
    )
    if request.hotspot_advisories:
        message += "\n\n体量提示（非阻断）：\n• " + "\n• ".join(request.hotspot_advisories)
    return confirm_operation(message)
