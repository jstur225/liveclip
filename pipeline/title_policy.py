"""Shared rules for intentionally hiding a clip's on-screen title."""
from __future__ import annotations

TITLE_DISABLE_MARKER = "不需要渲染标题"


def normalize_title(value: object) -> str:
    """Normalize ordinary and full-width whitespace in title cells."""
    return "".join(str(value or "").split()).replace("\u3000", "")


def title_disabled(value: object) -> bool:
    """A blank title or an explicit Feishu marker means do not render one."""
    normalized = normalize_title(value)
    return not normalized or TITLE_DISABLE_MARKER in normalized
