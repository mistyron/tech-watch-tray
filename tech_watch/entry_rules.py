from __future__ import annotations

from typing import Any

import pandas as pd

DEFAULT_SMA_PERIOD = 200


def _close_series(df: Any) -> pd.Series | None:
    if df is None or getattr(df, "empty", True) or "Close" not in df:
        return None
    close = df["Close"].dropna()
    return close if len(close) else None


def _fmt(value: Any) -> str:
    try:
        return f"{float(value):,.2f}"
    except (TypeError, ValueError):
        return "n/a"


def _int_rule(rule: dict[str, Any], key: str, default: int, minimum: int = 0) -> int:
    try:
        number = int(rule.get(key, default))
    except (TypeError, ValueError):
        number = default
    return max(minimum, number)


def _sma_check(ref: str, close: pd.Series, rule: dict[str, Any], below: bool) -> tuple[str, str]:
    period = _int_rule(rule, "period", DEFAULT_SMA_PERIOD, 1)
    min_days = _int_rule(rule, "min_days", 1, 1)
    max_days = _int_rule(rule, "max_days", 0, 0)
    side = "below" if below else "above"
    if len(close) < period:
        return "fail", f"{ref}: not enough history for SMA{period}"
    sma = close.rolling(period).mean()
    hit = (close < sma) if below else (close > sma)
    streak = 0
    for ok in reversed(hit.fillna(False).tolist()):
        if not ok:
            break
        streak += 1
    latest, average = float(close.iloc[-1]), float(sma.iloc[-1])
    state = f"{ref}: {_fmt(latest)} {side} SMA{period} {_fmt(average)} for {streak}d"
    if max_days and streak > max_days:
        if str(rule.get("on_expiry") or "").strip().lower() == "sell":
            return "sell", f"{state} (SELL after {max_days}d)"
        return "fail", f"{state} (want {min_days}-{max_days}d)"
    if streak < min_days:
        window = f">= {min_days}d" if not max_days else f"{min_days}-{max_days}d"
        return "fail", f"{state} (want {window})"
    return "pass", state


def _range_check(ref: str, close: pd.Series, rule: dict[str, Any]) -> tuple[str, str]:
    try:
        low = float(rule["min"])
        high = float(rule["max"])
    except (KeyError, TypeError, ValueError):
        return "fail", f"{ref}: invalid close_range rule"
    if low > high:
        low, high = high, low
    latest = float(close.iloc[-1])
    inside = low <= latest <= high
    return ("pass" if inside else "fail"), f"{ref}: {_fmt(latest)} {'in' if inside else 'outside'} {_fmt(low)}-{_fmt(high)}"


def _ai_check(rule: dict[str, Any], ai_verdict: str | None) -> tuple[str, str]:
    expected = str(rule.get("value") or "BUY").strip().upper()
    actual = str(ai_verdict or "").strip().upper()
    if actual == "SELL":
        return "sell", f"AI verdict {actual} (exit)"
    if actual == expected:
        return "pass", f"AI verdict {actual}"
    return "fail", f"AI verdict {actual or 'n/a'} (want {expected})"


def evaluate_entry_rules(
    target: str, rules: list[Any], history: dict[str, Any], ai_verdict: str | None = None
) -> dict[str, Any]:
    """Evaluate per-security conditions; all enabled rules must pass for a BUY."""
    passed = True
    sell = False
    lines: list[str] = []
    for rule in rules:
        if not isinstance(rule, dict):
            passed = False
            lines.append(f"{target}: invalid rule")
            continue
        if rule.get("enabled") is False:
            continue
        kind = str(rule.get("type") or "").strip().lower()
        if kind == "ai_verdict":
            state, text = _ai_check(rule, ai_verdict)
        else:
            ref = str(rule.get("symbol") or target).strip().upper()
            close = _close_series(history.get(ref))
            if close is None:
                state, text = "fail", f"{ref}: no price history"
            elif kind in {"below_sma", "above_sma"}:
                state, text = _sma_check(ref, close, rule, below=kind == "below_sma")
            elif kind == "close_range":
                state, text = _range_check(ref, close, rule)
            else:
                state, text = "fail", f"{ref}: unknown rule type {kind or '?'}"
        passed = passed and state == "pass"
        sell = sell or state == "sell"
        lines.append(text)
    return {"passed": passed, "sell": sell, "lines": lines}
