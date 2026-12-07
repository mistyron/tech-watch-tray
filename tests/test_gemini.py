import signal
import subprocess
import sys
import threading
from types import SimpleNamespace

import pandas as pd
import pytest

import tech_watch.gemini as gemini


def test_resolve_command_uses_which(monkeypatch):
    monkeypatch.setattr(gemini.shutil, "which", lambda c: "/bin/gemini" if c == "gemini" else None)
    assert gemini._resolve_command("gemini") == "/bin/gemini"
    assert gemini._resolve_command("") is None


def test_resolve_command_fallback_path(monkeypatch):
    monkeypatch.setattr(gemini.shutil, "which", lambda c: None)
    monkeypatch.setattr(gemini.os.path, "exists", lambda p: True)
    monkeypatch.setattr(gemini.os, "access", lambda p, mode: True)
    expected = gemini.os.path.join(
        gemini.os.path.expanduser("~"), ".npm-global", "bin", "gemini"
    )
    assert gemini._resolve_command("gemini") == expected


def test_reconcile_verdict_buy_wait_cues():
    assert gemini._reconcile_verdict("BUY", "wait for breakout confirmation", "") == "WAIT"
    assert gemini._reconcile_verdict("BUY", "no clear breakout yet", "") == "WAIT"
    assert gemini._reconcile_verdict("BUY", "add only if it breaks above resistance", "not yet confirmed") == "WAIT"
    assert gemini._reconcile_verdict("SELL", "wait for breakout", "") == "SELL"
    assert gemini._reconcile_verdict("BUY", "momentum is strong", "add capital now") == "BUY"


def test_parse_analysis_explicit_verdict():
    text = "Analysis\nVERDICT: BUY\nSUMMARY: Strong uptrend"
    v, s = gemini.parse_analysis("X", text)
    assert v == "BUY"
    assert s == "Strong uptrend"


def test_parse_analysis_reconciles_wait():
    text = "VERDICT: BUY\nSUMMARY: Wait for a breakout above resistance"
    v, _ = gemini.parse_analysis("X", text)
    assert v == "WAIT"


def test_parse_analysis_rejects_template_verdict_choices():
    assert not gemini.VERDICT_RE.search("VERDICT: BUY|WAIT|HOLD|SELL")
    assert not gemini.VERDICT_RE.search("VERDICT: BUY, WAIT, HOLD, or SELL")
    assert gemini.parse_analysis("X", "VERDICT: BUY|WAIT|HOLD|SELL")[0] == "WAIT"


def test_parse_analysis_heuristics():
    assert gemini.parse_analysis("X", "You should buy and accumulate")[0] == "BUY"
    assert gemini.parse_analysis("X", "Wait and see for now")[0] == "WAIT"
    assert gemini.parse_analysis("X", "Consider selling this position")[0] == "SELL"
    assert gemini.parse_analysis("X", "Hold your shares")[0] == "HOLD"
    v, s = gemini.parse_analysis("X", "")
    assert v == "UNKNOWN"
    assert s == ""


def test_command_argv_substitutes_and_resolves(monkeypatch):
    monkeypatch.setattr(gemini, "_resolve_command", lambda c: f"/x/{c}")
    cfg = {"ai": {"command": ["myai", "--sym", "{symbol}", "{prompt}"]}}
    argv = gemini._command_argv("AAPL", "hello", cfg)
    assert argv == ["/x/myai", "--sym", "AAPL", "hello"]


def test_command_argv_missing_command(monkeypatch):
    monkeypatch.setattr(gemini, "_resolve_command", lambda c: f"/x/{c}")
    assert gemini._command_argv("A", "p", {"gemini_command": "g", "gemini_args": ["-p"]}) is None
    assert gemini._command_argv("A", "p", {"ai": {"command": []}}) is None


def test_is_agy_command_and_model_helpers():
    assert gemini._is_agy_command(["/usr/bin/agy", "-p"])
    assert gemini._is_agy_command(["C:/antigravity.exe"])
    assert not gemini._is_agy_command(["gemini"])
    assert not gemini._is_agy_command([])

    argv = ["agy", "--model", "m1", "-p", "x"]
    assert gemini._current_agy_model(argv) == "m1"
    assert gemini._current_agy_model(["agy", "--model=m2"]) == "m2"
    assert gemini._current_agy_model(["agy", "-p"]) is None

    assert gemini._with_agy_model(["agy", "--model", "old", "-p", "x"], "new")[2] == "new"
    assert gemini._with_agy_model(["agy", "--model=old"], "new") == ["agy", "--model=new"]
    assert gemini._with_agy_model(["agy", "-p", "x"], "m") == ["agy", "--model", "m", "-p", "x"]
    assert gemini._with_agy_model(["agy"], "m") == ["agy", "--model", "m"]


def test_yf_symbol():
    assert gemini._yf_symbol("XIC.TO") == "XIC.TO"
    assert gemini._yf_symbol("xic") == "XIC.TO"
    assert gemini._yf_symbol("BRK-B") == "BRK-B.TO"
    assert gemini._yf_symbol("") == ""


def test_yf_symbol_candidates_tries_us_and_tsx():
    assert gemini._yf_symbol_candidates("AAPL") == ["AAPL", "AAPL.TO"]
    assert gemini._yf_symbol_candidates("$AAPL") == ["AAPL", "AAPL.TO"]
    assert gemini._yf_symbol_candidates("XIC") == ["XIC", "XIC.TO"]
    assert gemini._yf_symbol_candidates("XIC.TO") == ["XIC.TO"]
    assert gemini._yf_symbol_candidates("BBD.B") == ["BBD-B", "BBD-B.TO", "BBD.B"]
    assert gemini._yf_symbol_candidates("BBD.B.TO") == ["BBD-B.TO"]
    assert gemini._yf_symbol_candidates("BRK.B") == ["BRK-B", "BRK-B.TO", "BRK.B"]
    assert gemini._yf_symbol_candidates("BRK-B") == ["BRK-B", "BRK-B.TO"]
    assert gemini._yf_symbol_candidates("^GSPC") == ["^GSPC"]
    assert gemini._yf_symbol_candidates("EURUSD=X") == ["EURUSD=X"]
    assert gemini._yf_symbol_candidates("") == []


def test_fetch_live_history_returns_normalized_daily_bars(monkeypatch):
    idx = pd.date_range("2024-01-01", periods=60, freq="B")
    columns = pd.MultiIndex.from_product([["AAPL"], ["Close", "Volume"]])
    data = pd.DataFrame(
        [[i, 1_000_000] for i in range(1, 61)],
        index=idx,
        columns=columns,
    )

    monkeypatch.setitem(sys.modules, "yfinance", SimpleNamespace(download=lambda symbol, **kwargs: data))
    df, symbol, err = gemini.fetch_live_history("AAPL")
    assert err == ""
    assert symbol == "AAPL"
    assert list(df.columns) == ["Close", "Volume"]
    assert len(df) == 60


def test_fetch_live_history_prefers_candidate_with_enough_bars(monkeypatch):
    idx = pd.date_range("2024-01-01", periods=60, freq="B")
    long_df = pd.DataFrame({"Close": range(1, 61), "Volume": [1_000_000] * 60}, index=idx)
    short_df = long_df.tail(4)
    calls = []

    def download(symbol, **kwargs):
        calls.append(symbol)
        return short_df if symbol == "AAPL" else long_df

    monkeypatch.setitem(sys.modules, "yfinance", SimpleNamespace(download=download))
    df, symbol, err = gemini.fetch_live_history("AAPL")
    assert err == ""
    assert symbol == "AAPL.TO"
    assert len(df) == 60
    assert calls == ["AAPL", "AAPL.TO"]


def test_fetch_live_history_uses_short_history_when_nothing_longer(monkeypatch):
    idx = pd.date_range("2024-01-01", periods=11, freq="B")
    df = pd.DataFrame({"Close": range(1, 12), "Volume": [1_000_000] * 11}, index=idx)

    monkeypatch.setitem(sys.modules, "yfinance", SimpleNamespace(download=lambda symbol, **kwargs: df))
    out, symbol, err = gemini.fetch_live_history("URA.TO")
    assert err == ""
    assert symbol == "URA.TO"
    assert len(out) == 11


def test_fetch_live_snapshot_handles_short_history(monkeypatch):
    idx = pd.date_range("2024-01-01", periods=11, freq="B")
    df = pd.DataFrame({"Close": range(1, 12), "Volume": [1_000_000] * 11}, index=idx)

    monkeypatch.setitem(sys.modules, "yfinance", SimpleNamespace(download=lambda symbol, **kwargs: df))
    text, err = gemini.fetch_live_snapshot("URA.TO")
    assert err == ""
    assert "Bars used: 11" in text
    assert "SMA50: n/a" in text


def test_guard_fallback_buy_waits_when_sma50_unavailable():
    verdict, summary, text = gemini._guard_fallback_buy(
        "Price: 35.69\nSMA50: n/a\n", "BUY", "breakout", "body"
    )
    assert verdict == "WAIT"
    assert "50-day" in summary
    assert "Verdict adjusted" in text


def test_fetch_live_history_follows_yahoo_ticker_change(monkeypatch):
    idx = pd.date_range("2024-01-01", periods=60, freq="B")
    long_df = pd.DataFrame({"Close": range(1, 61), "Volume": [1_000_000] * 60}, index=idx)
    short_df = long_df.tail(4)
    calls = []
    searches = []

    def download(symbol, **kwargs):
        calls.append(symbol)
        return short_df if symbol == "OLD.TO" else long_df

    class FakeTicker:
        def __init__(self, symbol):
            self.symbol = symbol

        def get_info(self):
            return {"longName": "Fund Name"}

    class FakeSearch:
        def __init__(self, query, **kwargs):
            searches.append((query, kwargs))
            self.quotes = [
                {"symbol": "WRONG.TO", "prevTicker": "OTHER.TO"},
                {"symbol": "NEW.TO", "prevTicker": "OLD.TO"},
            ]

    fake_yf = SimpleNamespace(download=download, Ticker=FakeTicker, Search=FakeSearch)
    monkeypatch.setitem(sys.modules, "yfinance", fake_yf)
    df, symbol, err = gemini.fetch_live_history("OLD.TO")
    assert err == ""
    assert symbol == "NEW.TO"
    assert len(df) == 60
    assert calls == ["OLD.TO", "NEW.TO"]
    assert searches[0][0] == "Fund Name"


def test_fetch_live_snapshot_uses_adjusted_prices_and_candidates(monkeypatch):
    calls = []
    idx = pd.date_range("2024-01-01", periods=60, freq="B")
    df = pd.DataFrame({"Close": range(1, 61), "Volume": [1_000_000] * 60}, index=idx)

    def download(symbol, **kwargs):
        calls.append((symbol, kwargs))
        if symbol == "AAPL":
            return pd.DataFrame()
        return df

    monkeypatch.setitem(sys.modules, "yfinance", SimpleNamespace(download=download))
    text, err = gemini.fetch_live_snapshot("AAPL")
    assert err == ""
    assert calls[0][0] == "AAPL"
    assert calls[1][0] == "AAPL.TO"
    assert all(kwargs["auto_adjust"] is True for _, kwargs in calls)
    assert all(kwargs["period"] == "14mo" for _, kwargs in calls)
    assert "AAPL.TO" in text
    assert "Price vs SMA50: above" in text


def test_fetch_live_snapshot_retries_after_candidate_exception(monkeypatch):
    calls = []
    idx = pd.date_range("2024-01-01", periods=60, freq="B")
    df = pd.DataFrame({"Close": range(1, 61), "Volume": [1_000_000] * 60}, index=idx)

    def download(symbol, **kwargs):
        calls.append(symbol)
        if symbol == "AAPL":
            raise RuntimeError("temporary failure")
        return df

    monkeypatch.setitem(sys.modules, "yfinance", SimpleNamespace(download=download))
    text, err = gemini.fetch_live_snapshot("AAPL")
    assert err == ""
    assert calls == ["AAPL", "AAPL.TO"]
    assert "AAPL.TO" in text


def test_fetch_live_snapshot_reports_all_candidates_failed(monkeypatch):
    calls = []

    def download(symbol, **kwargs):
        calls.append(symbol)
        return pd.DataFrame()

    monkeypatch.setitem(sys.modules, "yfinance", SimpleNamespace(download=download))
    text, err = gemini.fetch_live_snapshot("AAPL")
    assert text == ""
    assert calls == ["AAPL", "AAPL.TO"]
    assert "tried AAPL, AAPL.TO" in err
    assert "Last error: AAPL.TO: no data" in err


def test_fmt_num():
    assert gemini._fmt_num(1.23456) == "1.2346"
    assert gemini._fmt_num(1234.5, 4) == "1,234.50"
    assert gemini._fmt_num("bad") == "n/a"
    assert gemini._fmt_num(float("nan")) == "n/a"
    assert gemini._fmt_num(float("inf")) == "n/a"


def test_friendly_error_and_fallback_detection():
    assert "no longer supported" in gemini._friendly_error("IneligibleTierError blah")
    assert "429" in gemini._friendly_error("HTTP 429 resource_exhausted quota")
    assert "authentication failed" in gemini._friendly_error("OAuth auth error")
    assert gemini._friendly_error("\n\nboom\nmore") == "boom"
    auth_code = gemini._friendly_error("Authentication failed. Code: 4/0ABCdef123456789")
    assert "4/0ABCdef123456789" not in auth_code
    assert "<code>" in auth_code
    url_error = gemini._friendly_error("Authentication failed at https://example.com/auth?token=secret")
    assert "example.com" not in url_error
    assert "<url>" in url_error
    assert gemini._is_fallback_error("resource_exhausted")
    assert gemini._is_fallback_error("code 429")
    assert gemini._is_fallback_error("rate limit")
    assert gemini._is_fallback_error("OAuth token exchange failed")
    assert not gemini._is_fallback_error("syntax error")


def test_model_label():
    assert gemini._model_label(["/bin/agy", "--model", "m"]) == "agy [m]"
    assert gemini._model_label(["/usr/bin/gemini"]) == "gemini"
    assert gemini._model_label([]) == "AI"


def test_agy_fallback_models_filters_current_and_dupes():
    argv = ["agy", "--model", "m1"]
    cfg = {"ai": {"agy_fallback_models": ["m1", "m2", "m2", " m3 ", ""]}}
    assert gemini._agy_fallback_models(argv, cfg) == ["m2", "m3"]


def test_is_unusable_analysis():
    assert gemini._is_unusable_analysis("I don't have access to live market data", "UNKNOWN")
    assert gemini._is_unusable_analysis("I am unable to provide real-time info", "UNKNOWN")
    assert gemini._is_unusable_analysis("short generic", "UNKNOWN")
    good = "Looks fine\nVERDICT: BUY\nSUMMARY: ok"
    assert not gemini._is_unusable_analysis(good, "BUY")


def test_run_command_uses_new_session(monkeypatch):
    seen = {}

    class Proc:
        pid = 1
        returncode = 0

        def communicate(self, timeout=None):
            return "VERDICT: BUY\nSUMMARY: up", ""

    def popen(argv, **kwargs):
        seen.update(kwargs)
        return Proc()

    monkeypatch.setattr(gemini.subprocess, "Popen", popen)
    proc = gemini._run_command(["gemini"], 10)
    assert proc.stdout == "VERDICT: BUY\nSUMMARY: up"
    assert seen["start_new_session"] is True
    assert seen["stdin"] is subprocess.DEVNULL


def test_run_command_cancel_kills_process_group(monkeypatch):
    cancel = threading.Event()
    killed = []

    class Proc:
        pid = 4321
        returncode = None

        def communicate(self, timeout=None):
            cancel.set()
            raise subprocess.TimeoutExpired("x", timeout)

        def kill(self):
            killed.append("kill")

    monkeypatch.setattr(gemini.subprocess, "Popen", lambda *a, **k: Proc())
    monkeypatch.setattr(gemini.os, "killpg", lambda pid, sig: killed.append((pid, sig)))
    with pytest.raises(gemini.AnalysisCancelled):
        gemini._run_command(["gemini"], 10, cancel)
    assert (4321, signal.SIGKILL) in killed


def test_run_analysis_command_success(monkeypatch):
    proc = subprocess.CompletedProcess(["gemini"], 0, "VERDICT: BUY\nSUMMARY: up", "")
    monkeypatch.setattr(gemini, "_run_command", lambda *a, **k: proc)
    events = []
    result, err = gemini._run_analysis_command(["gemini"], "X", 10, progress=lambda d, s: events.append((d, s)))
    assert err == ""
    assert result and result.verdict == "BUY" and result.ok
    assert any("sending" in e[0] for e in events)


def test_run_analysis_command_timeout(monkeypatch):
    def boom(*a, **k):
        raise subprocess.TimeoutExpired(cmd="x", timeout=1)

    monkeypatch.setattr(gemini, "_run_command", boom)
    result, err = gemini._run_analysis_command(["gemini"], "X", 1)
    assert result is None
    assert "timed out" in err


def test_run_analysis_command_unusable(monkeypatch):
    proc = subprocess.CompletedProcess(["agy"], 0, "I don't have access to live market data", "")
    monkeypatch.setattr(gemini, "_run_command", lambda *a, **k: proc)
    result, err = gemini._run_analysis_command(["agy"], "X", 10)
    assert result is None
    assert err


def test_ollama_fallback_disabled(monkeypatch):
    assert gemini._ollama_fallback("X", "p", {"ai": {"fallback_on_quota": False}}, "t", ["429 quota"]) is None


def test_ollama_fallback_not_triggered():
    assert gemini._ollama_fallback("X", "p", {"ai": {}}, "t", ["syntax error"]) is None
    assert gemini._ollama_fallback("X", "p", {"ai": {}}, "t", []) is None


def test_ollama_fallback_success(monkeypatch):
    monkeypatch.setattr(gemini, "_resolve_command", lambda c: "/bin/ollama")
    monkeypatch.setattr(gemini.shutil, "which", lambda c: "/bin/ollama")
    monkeypatch.setattr(gemini, "fetch_live_snapshot", lambda s: ("LIVE DATA", ""))
    proc = subprocess.CompletedProcess(["ollama"], 0, "VERDICT: WAIT\nSUMMARY: mixed", "")
    monkeypatch.setattr(gemini, "_run_command", lambda *a, **k: proc)
    res = gemini._ollama_fallback("XIC.TO", "prompt", {"ai": {"ollama_model": "m"}}, "t", ["429 quota"])
    assert res and res.verdict == "WAIT" and res.ok
    assert "Yahoo Finance snapshot" in res.full_text


def test_ollama_fallback_downgrades_buy_below_sma50(monkeypatch):
    monkeypatch.setattr(gemini, "_resolve_command", lambda c: "/bin/ollama")
    monkeypatch.setattr(gemini.shutil, "which", lambda c: "/bin/ollama")
    snapshot = (
        "Price: 100.0000 (+1.00% vs prior close)\n"
        "SMA20: 101.0000 | SMA50: 110.0000 | SMA200: 120.0000"
    )
    monkeypatch.setattr(gemini, "fetch_live_snapshot", lambda s: (snapshot, ""))
    proc = subprocess.CompletedProcess(["ollama"], 0, "VERDICT: BUY\nSUMMARY: breakout confirmed", "")
    monkeypatch.setattr(gemini, "_run_command", lambda *a, **k: proc)
    res = gemini._ollama_fallback("XIC.TO", "prompt", {"ai": {"ollama_model": "m"}}, "t", ["429 quota"])
    assert res and res.ok and res.verdict == "WAIT"
    assert "below the 50-day SMA" in res.summary
    assert "Verdict adjusted" in res.full_text


def test_ollama_fallback_keeps_buy_above_sma50(monkeypatch):
    monkeypatch.setattr(gemini, "_resolve_command", lambda c: "/bin/ollama")
    monkeypatch.setattr(gemini.shutil, "which", lambda c: "/bin/ollama")
    snapshot = (
        "Price: 120.0000 (+1.00% vs prior close)\n"
        "SMA20: 115.0000 | SMA50: 110.0000 | SMA200: 100.0000"
    )
    monkeypatch.setattr(gemini, "fetch_live_snapshot", lambda s: (snapshot, ""))
    proc = subprocess.CompletedProcess(["ollama"], 0, "VERDICT: BUY\nSUMMARY: breakout confirmed", "")
    monkeypatch.setattr(gemini, "_run_command", lambda *a, **k: proc)
    res = gemini._ollama_fallback("XIC.TO", "prompt", {"ai": {"ollama_model": "m"}}, "t", ["429 quota"])
    assert res and res.ok and res.verdict == "BUY"


def test_ollama_fallback_snapshot_error(monkeypatch):
    monkeypatch.setattr(gemini, "_resolve_command", lambda c: "/bin/ollama")
    monkeypatch.setattr(gemini.shutil, "which", lambda c: "/bin/ollama")
    monkeypatch.setattr(gemini, "fetch_live_snapshot", lambda s: ("", "no data"))
    res = gemini._ollama_fallback("X", "p", {"ai": {}}, "t", ["quota"])
    assert res and not res.ok and "no data" in res.summary


def test_fetch_live_snapshot_missing_deps(monkeypatch):
    real_import = __builtins__["__import__"] if isinstance(__builtins__, dict) else __builtins__.__import__

    def fake_import(name, *a, **k):
        if name in ("yfinance", "numpy", "pandas"):
            raise ImportError("nope")
        return real_import(name, *a, **k)

    monkeypatch.setattr("builtins.__import__", fake_import)
    text, err = gemini.fetch_live_snapshot("X")
    assert text == "" and "Live data unavailable" in err


def test_query_gemini_no_command(monkeypatch):
    monkeypatch.setattr(gemini, "_command_argv", lambda *a, **k: None)
    res = gemini.query_gemini("X", {})
    assert not res.ok and res.verdict == "ERROR"


def test_query_gemini_command_not_found_with_fallback(monkeypatch):
    monkeypatch.setattr(gemini, "_command_argv", lambda *a, **k: ["missing", "-p", "x"])
    monkeypatch.setattr(gemini, "_resolve_command", lambda c: None)
    monkeypatch.setattr(gemini.shutil, "which", lambda c: None)
    fb = gemini.AnalysisResult("X", "WAIT", "fb", "t", True, "", "t")
    monkeypatch.setattr(gemini, "_ollama_fallback", lambda *a, **k: fb)
    assert gemini.query_gemini("X", {"query_template": "{symbol}"}) is fb


def test_query_gemini_agy_fallback_chain(monkeypatch):
    argv = ["agy", "--model", "bad", "-p", "q"]
    monkeypatch.setattr(gemini, "_command_argv", lambda *a, **k: list(argv))
    monkeypatch.setattr(gemini, "_resolve_command", lambda c: f"/bin/{c}")
    monkeypatch.setattr(gemini.shutil, "which", lambda c: f"/bin/{c}")
    calls = []

    def run(argv, symbol, timeout, progress=None, cancel=None):
        calls.append(argv[2] if "--model" in argv else None)
        if argv[2] == "good":
            return gemini.AnalysisResult(symbol, "BUY", "ok", "body", True, "", "t"), ""
        return None, "429 resource_exhausted quota"

    monkeypatch.setattr(gemini, "_run_analysis_command", run)
    cfg = {"query_template": "{symbol}", "ai": {"agy_fallback_models": ["good"], "timeout_seconds": 5}}
    res = gemini.query_gemini("X", cfg)
    assert res.verdict == "BUY"
    assert "succeeded with model good" in res.full_text
    assert calls == ["bad", "good"]


def test_query_gemini_ollama_fallback_on_quota(monkeypatch):
    argv = ["gemini", "-p", "q"]
    monkeypatch.setattr(gemini, "_command_argv", lambda *a, **k: list(argv))
    monkeypatch.setattr(gemini, "_resolve_command", lambda c: f"/bin/{c}")
    monkeypatch.setattr(gemini, "_run_analysis_command", lambda *a, **k: (None, "429 quota"))
    fb = gemini.AnalysisResult("X", "WAIT", "fb", "t", True, "", "t")
    monkeypatch.setattr(gemini, "_ollama_fallback", lambda *a, **k: fb)
    assert gemini.query_gemini("X", {"query_template": "{symbol}"}) is fb


def test_query_gemini_ollama_fallback_on_auth_error(monkeypatch):
    argv = ["gemini", "-p", "q"]
    monkeypatch.setattr(gemini, "_command_argv", lambda *a, **k: list(argv))
    monkeypatch.setattr(gemini, "_resolve_command", lambda c: f"/bin/{c}")
    monkeypatch.setattr(gemini, "_run_analysis_command", lambda *a, **k: (None, "OAuth token exchange failed"))
    fb = gemini.AnalysisResult("X", "WAIT", "fb", "t", True, "", "t")
    monkeypatch.setattr(gemini, "_ollama_fallback", lambda *a, **k: fb)
    assert gemini.query_gemini("X", {"query_template": "{symbol}"}) is fb


def test_ask_followup_builds_prompt_and_returns_answer(monkeypatch):
    captured = {}

    def command_argv(symbol, prompt, cfg):
        captured["prompt"] = prompt
        return ["ai", "-p", prompt]

    monkeypatch.setattr(gemini, "_command_argv", command_argv)
    monkeypatch.setattr(gemini, "_resolve_command", lambda c: "/bin/ai")
    monkeypatch.setattr(
        gemini,
        "_run_command",
        lambda argv, timeout, cancel=None: subprocess.CompletedProcess(argv, 0, "Use 42.", ""),
    )
    answer = gemini.ask_followup(
        "X",
        "VERDICT: WAIT\nSUMMARY: wait",
        "Which level should I watch?",
        {"ai": {"timeout_seconds": 30}},
        history=[("Why wait?", "Momentum is weak.")],
    )
    assert answer == "Use 42."
    prompt = captured["prompt"]
    assert "VERDICT: WAIT" in prompt
    assert "Which level should I watch?" in prompt
    assert "User: Why wait?" in prompt
    assert "Assistant: Momentum is weak." in prompt


def test_ask_followup_timeout(monkeypatch):
    monkeypatch.setattr(gemini, "_command_argv", lambda *a: ["ai", "{prompt}"])
    monkeypatch.setattr(gemini, "_resolve_command", lambda c: "/bin/ai")
    monkeypatch.setattr(gemini, "_ollama_followup", lambda *a, **k: None)

    def boom(*args, **kwargs):
        raise subprocess.TimeoutExpired("ai", 10)

    monkeypatch.setattr(gemini, "_run_command", boom)
    with pytest.raises(RuntimeError, match="timed out"):
        gemini.ask_followup("X", "response", "question", {})


def test_ask_followup_agy_fallback_on_quota(monkeypatch):
    argv = ["agy", "--model", "bad", "-p", "q"]
    monkeypatch.setattr(gemini, "_command_argv", lambda *a: list(argv))
    monkeypatch.setattr(gemini, "_resolve_command", lambda c: f"/bin/{c}")
    calls = []

    def run(cmd, timeout, cancel=None):
        calls.append(cmd[2] if "--model" in cmd else None)
        if "good" in cmd:
            return subprocess.CompletedProcess(cmd, 0, "Wait for the 50-day SMA.", "")
        return subprocess.CompletedProcess(cmd, 1, "", "429 quota")

    monkeypatch.setattr(gemini, "_run_command", run)
    cfg = {"ai": {"agy_fallback_models": ["good"], "timeout_seconds": 5}}
    answer = gemini.ask_followup("GLD", "VERDICT: WAIT", "Should we wait?", cfg)
    assert answer == "Wait for the 50-day SMA."
    assert calls == ["bad", "good"]


def test_ask_followup_ollama_fallback_on_quota(monkeypatch):
    argv = ["gemini", "-p", "q"]
    monkeypatch.setattr(gemini, "_command_argv", lambda *a: list(argv))
    monkeypatch.setattr(gemini, "_resolve_command", lambda c: f"/bin/{c}")
    monkeypatch.setattr(
        gemini,
        "_run_command",
        lambda cmd, timeout, cancel=None: subprocess.CompletedProcess(cmd, 1, "", "429 quota"),
    )
    captured = {}

    def ollama(symbol, prompt, cfg, cancel=None):
        captured["prompt"] = prompt
        return "[Fallback: local Ollama] Use the 50-day SMA."

    monkeypatch.setattr(gemini, "_ollama_followup", ollama)
    answer = gemini.ask_followup(
        "GLD", "VERDICT: WAIT", "Should we wait for the 50-day SMA?", {"ai": {}}
    )
    assert "50-day SMA" in answer
    assert "Should we wait for the 50-day SMA?" in captured["prompt"]


def test_ollama_followup_uses_live_snapshot(monkeypatch):
    monkeypatch.setattr(gemini, "fetch_live_snapshot", lambda symbol: ("Price: 42\nSMA50: 41", ""))
    monkeypatch.setattr(gemini, "_resolve_command", lambda c: "/bin/ollama")
    captured = {}

    def run(cmd, timeout, cancel=None):
        captured["prompt"] = cmd[-1]
        return subprocess.CompletedProcess(cmd, 0, "Answer.", "")

    monkeypatch.setattr(gemini, "_run_command", run)
    answer = gemini._ollama_followup("GLD", "Question", {"ai": {"ollama_model": "m"}})
    assert "Answer." in answer
    assert "Price: 42" in captured["prompt"]
    assert "Question" in captured["prompt"]


def test_ask_followup_command_not_found(monkeypatch):
    monkeypatch.setattr(gemini, "_command_argv", lambda *a: ["missing", "{prompt}"])
    monkeypatch.setattr(gemini, "_resolve_command", lambda c: None)
    monkeypatch.setattr(gemini.shutil, "which", lambda c: None)
    with pytest.raises(RuntimeError, match="Could not find"):
        gemini.ask_followup("X", "response", "question", {})


def test_parse_analysis_markdown_bold():
    text = "Analysis\n**Verdict:** WAIT\n**Summary:** Hold current shares"
    assert gemini.parse_analysis("X", text) == ("WAIT", "Hold current shares")
    text = "- **VERDICT: BUY**\n- **SUMMARY: Breakout confirmed**"
    assert gemini.parse_analysis("X", text) == ("BUY", "Breakout confirmed")


def test_parse_analysis_conditional_buy_is_wait():
    assert gemini.parse_analysis("X", "You should buy only if it breaks above resistance")[0] == "WAIT"
    assert gemini.parse_analysis("X", "Buy now, momentum is strong")[0] == "BUY"


def test_is_unusable_analysis_requires_actionable_verdict():
    assert gemini._is_unusable_analysis("Analysis " * 100, "UNKNOWN")
    assert gemini._is_unusable_analysis("I don't have access to live market data\nVERDICT: BUY", "BUY")
    assert not gemini._is_unusable_analysis(
        "Based on the provided snapshot\nVERDICT: BUY\nSUMMARY: ok", "BUY"
    )
    assert not gemini._is_unusable_analysis("**VERDICT: BUY**\n**SUMMARY:** ok", "BUY")


def test_command_argv_preserves_unresolved_args(monkeypatch):
    monkeypatch.setattr(gemini, "_resolve_command", lambda c: None)
    cfg = {"ai": {"command": ["missing", "--flag", "{prompt}"]}}
    assert gemini._command_argv("X", "hi", cfg) == ["missing", "--flag", "hi"]


def test_command_argv_handles_literal_braces(monkeypatch):
    monkeypatch.setattr(gemini, "_resolve_command", lambda c: "/x/ai")
    cfg = {"ai": {"command": ["ai", "{prompt}"]}}
    assert gemini._command_argv("X", '{"a": 1}', cfg) == ["/x/ai", '{"a": 1}']


def test_query_gemini_template_with_literal_braces(monkeypatch):
    captured = {}

    def fake_argv(symbol, prompt, cfg):
        captured["prompt"] = prompt
        return ["ai", prompt]

    monkeypatch.setattr(gemini, "_command_argv", fake_argv)
    monkeypatch.setattr(gemini, "_resolve_command", lambda c: "/bin/ai")
    monkeypatch.setattr(gemini.shutil, "which", lambda c: "/bin/ai")
    monkeypatch.setattr(
        gemini,
        "_run_analysis_command",
        lambda *a, **k: (gemini.AnalysisResult("X", "BUY", "ok", "body", True, "", "t"), ""),
    )
    cfg = {"query_template": 'Analyze {"symbol": "{symbol}"}'}
    res = gemini.query_gemini("X", cfg)
    assert res.verdict == "BUY"
    assert captured["prompt"] == 'Analyze {"symbol": "X"}'


def test_query_gemini_falls_back_on_unusable(monkeypatch):
    argv = ["gemini", "-p", "q"]
    monkeypatch.setattr(gemini, "_command_argv", lambda *a, **k: list(argv))
    monkeypatch.setattr(gemini, "_resolve_command", lambda c: f"/bin/{c}")
    monkeypatch.setattr(gemini.shutil, "which", lambda c: f"/bin/{c}")
    monkeypatch.setattr(
        gemini, "_run_analysis_command", lambda *a, **k: (None, "unusable analysis: no verdict")
    )
    fb = gemini.AnalysisResult("X", "WAIT", "fb", "t", True, "", "t")
    monkeypatch.setattr(gemini, "_ollama_fallback", lambda *a, **k: fb)
    assert gemini.query_gemini("X", {"query_template": "{symbol}"}) is fb


def test_query_gemini_agy_fallback_on_unusable(monkeypatch):
    argv = ["agy", "--model", "bad", "-p", "q"]
    monkeypatch.setattr(gemini, "_command_argv", lambda *a, **k: list(argv))
    monkeypatch.setattr(gemini, "_resolve_command", lambda c: f"/bin/{c}")
    monkeypatch.setattr(gemini.shutil, "which", lambda c: f"/bin/{c}")
    calls = []

    def run(argv, symbol, timeout, progress=None, cancel=None):
        calls.append(argv[2] if "--model" in argv else None)
        if argv[2] == "good":
            return gemini.AnalysisResult(symbol, "BUY", "ok", "body", True, "", "t"), ""
        return None, "unusable analysis: no verdict"

    monkeypatch.setattr(gemini, "_run_analysis_command", run)
    cfg = {"query_template": "{symbol}", "ai": {"agy_fallback_models": ["good"], "timeout_seconds": 5}}
    res = gemini.query_gemini("X", cfg)
    assert res.verdict == "BUY"
    assert calls == ["bad", "good"]


def test_ollama_fallback_rejects_unusable_output(monkeypatch):
    monkeypatch.setattr(gemini, "_resolve_command", lambda c: "/bin/ollama")
    monkeypatch.setattr(gemini.shutil, "which", lambda c: "/bin/ollama")
    monkeypatch.setattr(gemini, "fetch_live_snapshot", lambda s: ("LIVE DATA", ""))
    proc = subprocess.CompletedProcess(["ollama"], 0, "no verdict here", "")
    monkeypatch.setattr(gemini, "_run_command", lambda *a, **k: proc)
    res = gemini._ollama_fallback("XIC.TO", "prompt", {"ai": {"ollama_model": "m"}}, "t", ["429 quota"])
    assert res and not res.ok
    assert "no usable verdict" in res.summary
    assert "retry reply" in res.full_text


def test_ollama_fallback_retries_with_strict_prompt(monkeypatch):
    monkeypatch.setattr(gemini, "_resolve_command", lambda c: "/bin/ollama")
    monkeypatch.setattr(gemini.shutil, "which", lambda c: "/bin/ollama")
    monkeypatch.setattr(gemini, "fetch_live_snapshot", lambda s: ("LIVE DATA", ""))
    replies = iter([
        subprocess.CompletedProcess(["ollama"], 0, "VERDICT: BUY|WAIT|HOLD|SELL", ""),
        subprocess.CompletedProcess(["ollama"], 0, "VERDICT: WAIT\nSUMMARY: mixed", ""),
    ])
    prompts = []

    def fake_run(argv, *a, **k):
        prompts.append(argv[-1])
        return next(replies)

    monkeypatch.setattr(gemini, "_run_command", fake_run)
    res = gemini._ollama_fallback("XIC.TO", "prompt", {"ai": {"ollama_model": "m"}}, "t", ["429 quota"])
    assert res and res.ok and res.verdict == "WAIT"
    assert len(prompts) == 2
    assert "today's date" in prompts[0]
    assert "today's date" in prompts[1]
    assert "do not refuse" in prompts[0].lower()
    assert "no other text" in prompts[1]


def test_snippet_keeps_head_and_tail():
    out = gemini._snippet("a" * 300 + "TAIL" + "b" * 300, 100)
    assert out.startswith("a" * 50)
    assert out.endswith("b" * 50)
    assert "..." in out


def test_query_gemini_end_to_end_markdown(monkeypatch):
    proc = subprocess.CompletedProcess(["ai"], 0, "**Verdict:** BUY\n**Summary:** Breakout confirmed", "")
    monkeypatch.setattr(gemini, "_run_command", lambda *a, **k: proc)
    monkeypatch.setattr(gemini, "_resolve_command", lambda c: "/bin/ai")
    monkeypatch.setattr(gemini.shutil, "which", lambda c: "/bin/ai")
    cfg = {"query_template": "Analyze {symbol}", "ai": {"command": ["ai", "{prompt}"]}}
    res = gemini.query_gemini("X", cfg)
    assert res.verdict == "BUY"
    assert res.summary == "Breakout confirmed"


def test_error_classifiers():
    assert gemini._is_refusal_error("I can't access real-time data")
    assert gemini._is_timeout_error("agy: timed out after 5s")
    assert gemini._is_unusable_error("unusable analysis: no verdict")


def test_run_analysis_command_nonzero_exit_with_output_is_failure(monkeypatch):
    proc = subprocess.CompletedProcess(["gemini"], 1, "VERDICT: BUY\nSUMMARY: up", "boom")
    monkeypatch.setattr(gemini, "_run_command", lambda *a, **k: proc)
    result, err = gemini._run_analysis_command(["gemini"], "X", 10)
    assert result is None
    assert "boom" in err

    proc = subprocess.CompletedProcess(["gemini"], 1, "VERDICT: BUY\nSUMMARY: up", "")
    monkeypatch.setattr(gemini, "_run_command", lambda *a, **k: proc)
    result, err = gemini._run_analysis_command(["gemini"], "X", 10)
    assert result is None
    assert "VERDICT: BUY" in err


def test_ollama_fallback_nonzero_exit_with_output_is_failure(monkeypatch):
    monkeypatch.setattr(gemini, "_resolve_command", lambda c: "/bin/ollama")
    monkeypatch.setattr(gemini.shutil, "which", lambda c: "/bin/ollama")
    monkeypatch.setattr(gemini, "fetch_live_snapshot", lambda s: ("LIVE DATA", ""))
    proc = subprocess.CompletedProcess(["ollama"], 1, "VERDICT: BUY\nSUMMARY: up", "boom")
    monkeypatch.setattr(gemini, "_run_command", lambda *a, **k: proc)
    res = gemini._ollama_fallback("XIC.TO", "prompt", {"ai": {"ollama_model": "m"}}, "t", ["429 quota"])
    assert res and not res.ok and res.verdict == "ERROR"


def test_ollama_fallback_strict_retry_nonzero_exit_is_failure(monkeypatch):
    monkeypatch.setattr(gemini, "_resolve_command", lambda c: "/bin/ollama")
    monkeypatch.setattr(gemini.shutil, "which", lambda c: "/bin/ollama")
    monkeypatch.setattr(gemini, "fetch_live_snapshot", lambda s: ("LIVE DATA", ""))
    replies = iter([
        subprocess.CompletedProcess(["ollama"], 0, "no usable verdict", ""),
        subprocess.CompletedProcess(["ollama"], 1, "VERDICT: BUY\nSUMMARY: up", "boom"),
    ])
    monkeypatch.setattr(gemini, "_run_command", lambda *a, **k: next(replies))
    res = gemini._ollama_fallback("XIC.TO", "prompt", {"ai": {"ollama_model": "m"}}, "t", ["429 quota"])
    assert res and not res.ok and res.verdict == "ERROR"
    assert "retry error: boom" in res.full_text


def test_parse_analysis_negation_aware_fallback():
    assert gemini.parse_analysis("X", "No reason to buy; hold")[0] == "HOLD"
    assert gemini.parse_analysis("X", "Do not sell")[0] == "UNKNOWN"
    assert gemini.parse_analysis("X", "Do not sell; buy more")[0] == "BUY"


def test_parse_analysis_uses_last_verdict_and_tail_caution():
    text = (
        "Risk: wait for a pullback before adding more\n"
        "Momentum is strong\n"
        "VERDICT: BUY\n"
        "SUMMARY: breakout confirmed"
    )
    assert gemini.parse_analysis("X", text)[0] == "BUY"
    text = "VERDICT: WAIT\nSUMMARY: first\n\nVERDICT: BUY\nSUMMARY: final"
    assert gemini.parse_analysis("X", text) == ("BUY", "final")


def test_fetch_live_history_renames_bare_candidate(monkeypatch):
    idx = pd.date_range("2024-01-01", periods=60, freq="B")
    long_df = pd.DataFrame({"Close": range(1, 61), "Volume": [1_000_000] * 60}, index=idx)
    short_df = long_df.tail(4)
    calls = []

    def download(symbol, **kwargs):
        calls.append(symbol)
        if symbol == "OLD":
            return pd.DataFrame()
        return short_df if symbol == "OLD.TO" else long_df

    class FakeTicker:
        def __init__(self, symbol):
            self.symbol = symbol

        def get_info(self):
            return {"longName": "Fund Name"} if self.symbol == "OLD.TO" else {}

    class FakeSearch:
        def __init__(self, query, **kwargs):
            self.quotes = [{"symbol": "NEW.TO", "prevTicker": "OLD.TO"}]

    fake_yf = SimpleNamespace(download=download, Ticker=FakeTicker, Search=FakeSearch)
    monkeypatch.setitem(sys.modules, "yfinance", fake_yf)
    df, symbol, err = gemini.fetch_live_history("OLD")
    assert err == ""
    assert symbol == "NEW.TO"
    assert len(df) == 60
    assert calls == ["OLD", "OLD.TO", "NEW.TO"]
