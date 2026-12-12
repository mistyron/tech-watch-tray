import pandas as pd

from tech_watch.entry_rules import evaluate_entry_rules


def _frame(*closes: float) -> pd.DataFrame:
    return pd.DataFrame({"Close": list(closes)})


def test_below_sma_requires_configured_streak():
    rules = [{"symbol": "QQQ", "type": "below_sma", "period": 200, "min_days": 10, "max_days": 20}]
    history = {"QQQ": _frame(*([100.0] * 200 + [90.0] * 10))}
    result = evaluate_entry_rules("QQI.TO", rules, history)
    assert result["passed"]
    assert "for 10d" in result["lines"][0]

    history = {"QQQ": _frame(*([100.0] * 200 + [90.0] * 9))}
    result = evaluate_entry_rules("QQI.TO", rules, history)
    assert not result["passed"]
    assert "for 9d (want 10-20d)" in result["lines"][0]

    history = {"QQQ": _frame(*([100.0] * 200 + [90.0] * 21))}
    result = evaluate_entry_rules("QQI.TO", rules, history)
    assert not result["passed"]
    assert "want 10-20d" in result["lines"][0]


def test_above_sma_condition():
    rules = [{"symbol": "SPY", "type": "above_sma", "period": 5, "min_days": 3}]
    result = evaluate_entry_rules("X", rules, {"SPY": _frame(*range(1, 11))})
    assert result["passed"]


def test_close_range_condition():
    rules = [{"symbol": "^VIX", "type": "close_range", "min": 20, "max": 26}]
    assert evaluate_entry_rules("QQI.TO", rules, {"^VIX": _frame(24.0)})["passed"]
    result = evaluate_entry_rules("QQI.TO", rules, {"^VIX": _frame(28.4)})
    assert not result["passed"]
    assert "outside" in result["lines"][0]


def test_rule_without_symbol_defaults_to_target():
    rules = [{"type": "below_sma", "period": 5, "min_days": 1}]
    result = evaluate_entry_rules("QQQ", rules, {"QQQ": _frame(10, 9, 8, 7, 6, 5, 4)})
    assert result["passed"]


def test_missing_history_and_unknown_rule_fail_closed():
    rules = [
        {"symbol": "QQQ", "type": "below_sma", "period": 200},
        {"symbol": "^VIX", "type": "mystery"},
    ]
    result = evaluate_entry_rules("QQI.TO", rules, {"^VIX": _frame(24.0)})
    assert not result["passed"]
    assert "no price history" in result["lines"][0]
    assert "unknown rule type" in result["lines"][1]


def test_ai_verdict_condition():
    rules = [{"type": "ai_verdict", "value": "BUY"}]
    assert evaluate_entry_rules("QQI.TO", rules, {}, "BUY")["passed"]
    assert not evaluate_entry_rules("QQI.TO", rules, {}, "WAIT")["passed"]
    result = evaluate_entry_rules("QQI.TO", rules, {}, "SELL")
    assert result["sell"]
    assert not result["passed"]
    assert "AI verdict SELL" in result["lines"][0]


def test_disabled_rule_is_skipped():
    rules = [{"symbol": "^VIX", "type": "close_range", "min": 20, "max": 26, "enabled": False}]
    result = evaluate_entry_rules("QQI.TO", rules, {})
    assert result["passed"]
    assert result["lines"] == []


def test_sma_window_can_force_sell_after_expiry():
    rules = [
        {
            "symbol": "QQQ",
            "type": "below_sma",
            "period": 200,
            "min_days": 10,
            "max_days": 20,
            "on_expiry": "sell",
        }
    ]
    history = {"QQQ": _frame(*([100.0] * 200 + [90.0] * 21))}
    result = evaluate_entry_rules("QQI.TO", rules, history)
    assert result["sell"]
    assert not result["passed"]
    assert "(SELL after 20d)" in result["lines"][0]
