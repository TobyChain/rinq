from __future__ import annotations

from typing import Any

from .push import push_message

VALID_STATES = {
    "started", "running", "subagents_running", "waiting", "idle",
    "completed", "failed", "closed",
}


def apply_event(state: dict[str, Any], ev: dict[str, Any], cfg: dict) -> dict[str, Any]:
    """Validate one external agent event and send its push notification."""
    es = ev.get("state", "")
    if es not in VALID_STATES:
        raise ValueError(f"invalid state {es!r}; want one of {sorted(VALID_STATES)}")
    title = str(ev.get("title", "")).strip()
    detail = str(ev.get("detail", "")).strip()
    if es in {"waiting", "failed", "completed"}:
        msg = detail or title
        push_message(cfg, f"AI {es}", f"{title}: {msg}" if detail and detail != title else title)
    return state
