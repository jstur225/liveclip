"""Human selection eligibility; it never grants subtitle approval or rewrites status."""

SELECTED_STATUSES = frozenset({"选中", "老师通过"})
PENDING_STATUSES = frozenset({"待选", "剪辑通过"})
REJECTED_STATUSES = frozenset({"弃选", "剪辑弃选", "老师弃选", "AI弃选"})
KNOWN_STATUSES = SELECTED_STATUSES | PENDING_STATUSES | REJECTED_STATUSES


def is_selected_status(status):
    return status in SELECTED_STATUSES
