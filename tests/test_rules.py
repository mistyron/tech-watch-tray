from datetime import datetime, timedelta, timezone

from tech_watch.rules import apply_entry_rules, confirm_buy, startup_check


def test_confirm_buy_requires_three_consecutive_signals():
    verdict, summary, streak = confirm_buy(None, "BUY", "up")
    assert (verdict, streak) == ("WAIT", 1)
    assert "1/3" in summary

    verdict, summary, streak = confirm_buy({"buy_streak": 1}, "BUY", "up")
    assert (verdict, streak) == ("WAIT", 2)
    assert "2/3" in summary

    assert confirm_buy({"buy_streak": 2}, "BUY", "up") == ("BUY", "up", 3)
    assert confirm_buy({"buy_streak": 3}, "BUY", "up") == ("BUY", "up", 3)
    assert confirm_buy({"buy_streak": "bad"}, "BUY", "up")[0] == "WAIT"
    assert confirm_buy({"buy_streak": 2}, "WAIT", "mixed") == ("WAIT", "mixed", 0)
    assert confirm_buy({"buy_streak": 2}, "ERROR", "boom") == ("ERROR", "boom", 0)


def _cfg(mode: str = "due", symbols=("A", "B"), hours: object = 24) -> dict:
    return {"check_on_startup": mode, "symbols": list(symbols), "check_interval_hours": hours}


def test_startup_check_modes():
    now = datetime(2024, 5, 6, 12, tzinfo=timezone.utc)
    assert startup_check(_cfg("never"), {}, now) == (False, 24.0)
    assert startup_check(_cfg("always"), {}, now) == (True, 0.0)


def test_startup_check_due_without_results_or_timestamp():
    now = datetime(2024, 5, 6, 12, tzinfo=timezone.utc)
    assert startup_check(_cfg(), {}, now) == (True, 0.0)
    assert startup_check(_cfg(), {"A": {}, "B": {"checked_at": "2024-05-06T11:00:00+00:00"}}, now) == (True, 0.0)


def test_startup_check_uses_remaining_interval_when_fresh():
    now = datetime(2024, 5, 6, 12, tzinfo=timezone.utc)
    results = {
        "A": {"checked_at": "2024-05-06T08:00:00+00:00"},
        "B": {"checked_at": "2024-05-06T10:00:00+00:00"},
    }
    assert startup_check(_cfg(), results, now) == (False, 20.0)


def test_startup_check_due_when_result_is_old():
    now = datetime(2024, 5, 6, 12, tzinfo=timezone.utc)
    results = {"A": {"checked_at": "2024-05-04T12:00:00+00:00"}, "B": {"checked_at": "2024-05-06T10:00:00+00:00"}}
    assert startup_check(_cfg(), results, now) == (True, 0.0)


def test_startup_check_bad_timestamp_is_due():
    now = datetime(2024, 5, 6, 12, tzinfo=timezone.utc)
    assert startup_check(_cfg(), {"A": {"checked_at": "not-a-date"}}, now) == (True, 0.0)


def test_startup_check_clamps_tiny_remaining_interval():
    now = datetime(2024, 5, 6, 12, tzinfo=timezone.utc)
    ts = (now - timedelta(hours=24) + timedelta(seconds=30)).isoformat()
    assert startup_check(_cfg(symbols=("A",)), {"A": {"checked_at": ts}}, now) == (False, 1 / 60)


def test_startup_check_empty_watchlist_waits_full_interval():
    now = datetime(2024, 5, 6, 12, tzinfo=timezone.utc)
    assert startup_check(_cfg(symbols=()), {}, now) == (False, 24.0)


def test_startup_check_tolerates_bad_interval():
    now = datetime(2024, 5, 6, 12, tzinfo=timezone.utc)
    assert startup_check(_cfg(hours="bad", symbols=()), {}, now) == (False, 24.0)


def test_apply_entry_rules_composes_verdict_from_conditions():
    failed = {"passed": False, "lines": ["^VIX: 28.40 outside 20.00-26.00"]}
    verdict, summary = apply_entry_rules("BUY", "trend ok", failed)
    assert verdict == "WAIT"
    assert "Entry conditions not met" in summary
    assert "^VIX" in summary
    assert summary.endswith("trend ok")

    passed = {"passed": True, "lines": ["AI verdict BUY"]}
    assert apply_entry_rules("WAIT", "ai wait", passed) == (
        "BUY",
        "Entry conditions met - AI verdict BUY. ai wait",
    )
    assert apply_entry_rules("BUY", "trend ok", passed) == ("BUY", "trend ok")
    assert apply_entry_rules("WAIT", "BUY signal 1/3 — waiting for confirmation.", passed, 1) == (
        "WAIT",
        "BUY signal 1/3 — waiting for confirmation.",
    )
    verdict, summary = apply_entry_rules("SELL", "ai exit", failed)
    assert verdict == "WAIT"
    assert "Entry conditions not met" in summary
    assert apply_entry_rules("ERROR", "boom", passed) == ("ERROR", "boom")
    assert apply_entry_rules("BUY", "trend ok", None) == ("BUY", "trend ok")


def test_apply_entry_rules_sell_overrides_buy():
    checks = {"passed": False, "sell": True, "lines": ["QQQ: 90.00 below SMA200 99.55 for 21d (SELL after 20d)"]}
    verdict, summary = apply_entry_rules("BUY", "trend ok", checks)
    assert verdict == "SELL"
    assert "Exit condition met" in summary
    assert "SELL after 20d" in summary
