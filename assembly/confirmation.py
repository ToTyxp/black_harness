"""macOS confirmation adapter. Only the affirmative button is approval."""

from enum import Enum
import subprocess

from assembly._defaults import CONFIRM_TIMEOUT_SEC
from contracts.ports.worktree_contract import MergeConfirmation
from vocab import BbxError


_DIALOG = """
on run argv
    try
        set reply to display dialog (item 1 of argv) with title "BBX · 操作确认" buttons {"取消", "确认执行"} default button "取消" cancel button "取消" with icon caution giving up after (item 2 of argv as integer)
    on error number -128
        return "denied"
    end try
    if gave up of reply then return "timeout"
    if (button returned of reply) is "确认执行" then return "approved"
    return "denied"
end run
"""


class Confirmation(Enum):
    APPROVED = "approved"
    DENIED = "denied"
    TIMEOUT = "timeout"
    UNAVAILABLE = "unavailable"


def confirm_operation(message: str) -> Confirmation:
    try:
        response = subprocess.run(
            ["/usr/bin/osascript", "-e", _DIALOG, "--", message, str(CONFIRM_TIMEOUT_SEC)],
            capture_output=True, text=True, timeout=CONFIRM_TIMEOUT_SEC + 5, check=False,
        )
        if response.returncode == 0:
            return Confirmation(response.stdout.strip())
    except subprocess.TimeoutExpired:
        return Confirmation.TIMEOUT
    except (OSError, ValueError):
        return Confirmation.UNAVAILABLE
    return Confirmation.UNAVAILABLE


def confirm_merge(request: MergeConfirmation) -> bool:
    cleanup = "合入后清理分支工作树" if request.cleanup else "保留分支工作树"
    message = (
        f"确认将 {request.branch} 合入 main？\n\n"
        f"仓库　{request.repo}\n基准　{request.base_sha}\n"
        f"受审提交　{request.verified_sha}\n改动　{request.diff_stat}\n{cleanup}"
    )
    if request.hotspot_advisories:
        message += "\n\n体量提示（非阻断）：\n• " + "\n• ".join(request.hotspot_advisories)
    decision = confirm_operation(message)
    if decision is not Confirmation.APPROVED:
        raise BbxError("merge", "MERGE_CONFIRMATION_REQUIRED", request.branch, details={"reason": decision.value})
    return True
