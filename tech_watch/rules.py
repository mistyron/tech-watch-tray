from __future__ import annotations

from datetime import datetime
from typing import Any

BUY_CONFIRMATIONS = 3


def confirm_buy(previous: dict[str, Any] | None, verdict: str, summary: str) -> tuple[str, str, int]:
    verdict = (verdict or "").upper()
    if verdict != "BUY":
        return verdict, summary, 0
    try:
        streak = int((previous or {}).get("buy_streak") or 0) + 1
    except (TypeError, ValueError):
        streak = 1
    if streak < BUY_CONFIRMATIONS:
        prefix = f"BUY signal {streak}/{BUY_CONFIRMATIONS} — waiting for confirmation."
        return "WAIT", f"{prefix} {summary}".strip(), streak
    return verdict, summary, BUY_CONFIRMATIONS


def startup_check(cfg: dict[str, Any], results: dict[str, Any], now: datetime) -> tuple[bool, float]:
    """Return whether a startup check is due and how long to wait when it is not."""
    mode = str(cfg.get("check_on_startup") or "due").strip().lower()
    try:
        hours = max(1, int(cfg.get("check_interval_hours") or 24))
    except (TypeError, ValueError):
        hours = 24
    if mode == "never":
        return False, float(hours)
    if mode == "always":
        return True, 0.0
    remaining_hours: float | None = None
    for symbol in cfg.get("symbols", []):
        ts = (results.get(symbol) or {}).get("checked_at")
        if not ts:
            return True, 0.0
        try:
            last = datetime.fromisoformat(ts)
            age_hours = max(0.0, (now - last).total_seconds() / 3600)
        except Exception:
            return True, 0.0
        if age_hours >= hours:
            return True, 0.0
        remaining = hours - age_hours
        remaining_hours = remaining if remaining_hours is None else min(remaining_hours, remaining)
    wait_hours = float(hours) if remaining_hours is None else max(1 / 60, remaining_hours)
    return False, wait_hours
