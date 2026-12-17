"""Shared goal formatting for agent and loop receipts and listings."""

RECEIPT_GOAL_PREVIEW_CHARS = 100


def _receipt_goal_preview(goal: str, limit: int = RECEIPT_GOAL_PREVIEW_CHARS) -> str:
    """The goal as a receipt shows it: whole when it fits, otherwise cut and marked.

    Prefer the last space, newline or tab in the second half of the preview.
    Otherwise keep exactly `limit` characters before the ellipsis. The agent or
    loop itself always gets the whole goal.
    """
    if len(goal) <= limit:
        return goal
    cut = goal[:limit]
    boundary = max(cut.rfind(" "), cut.rfind("\n"), cut.rfind("\t"))
    if boundary >= limit // 2:
        cut = cut[:boundary].rstrip()
    return cut + "\u2026"
