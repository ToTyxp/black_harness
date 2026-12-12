"""Public values passed between the launcher and the host guard."""

RELAY_AGENT = "bbx-relay"
SQUAD_AGENT = "bbx-squad-lead"
LEAD_TIERS = ("flash", "inherit")
RELAY_RESUME = {
    "sync": "同步冻结基准并复验交卷，保留已用修复额度。",
    "repair": "主控批准在原边界内续批一个修复窗口，按原规程复审交卷。",
}
