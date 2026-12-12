# Architecture

Tech Watch is a single PyQt6 tray application. One GUI process owns the
scheduler, the worker threads and all local state; everything external is
reached through subprocesses or HTTP.

```mermaid
%%{init: {"flowchart": {"nodeSpacing": 24, "rankSpacing": 36}}}%%
flowchart TB
    UI["app.py — PyQt6 tray process<br/>tray menu · QTimer scheduler · dialogs<br/>TerminalPanel (live logs)"]
    WORK["Worker threads<br/>AnalysisWorker · ScreenerWorker · FollowupWorker"]
    AI["gemini.py<br/>render prompt · run ai.command<br/>parse VERDICT / SUMMARY"]
    RULES["rules.py<br/>BUY confirmation · entry rules · startup due"]
    ENTRY["entry_rules.py<br/>per-security conditions"]
    AUTH["agy_auth.py<br/>auth-error detection"]
    FB["Fallback chain<br/>agy models → Ollama + live snapshot"]
    SCR["screener.py<br/>TSX list → yfinance history<br/>SMA/EMA/RSI/MACD score<br/>add-capital gate"]
    AIEXT["AI CLI or Ollama<br/>subprocess / HTTP"]
    DATAEXT["Yahoo Finance · TSX lists<br/>HTTPS"]
    STATE["Local state<br/>config.json (+ last_results)<br/>tech-watch.log · tech-watch.lock"]

    classDef ui fill:#dbeafe,stroke:#2563eb,stroke-width:2px,color:#0f172a
    classDef worker fill:#dcfce7,stroke:#16a34a,stroke-width:2px,color:#052e16
    classDef core fill:#ede9fe,stroke:#7c3aed,stroke-width:2px,color:#1e1b4b
    classDef fallback fill:#fef3c7,stroke:#d97706,stroke-width:2px,color:#451a03
    classDef external fill:#ffedd5,stroke:#ea580c,stroke-width:2px,color:#431407
    classDef state fill:#f1f5f9,stroke:#64748b,stroke-width:2px,color:#0f172a

    class UI ui
    class WORK worker
    class AI,RULES,AUTH,SCR,ENTRY core
    class FB fallback
    class AIEXT,DATAEXT external
    class STATE state
    linkStyle default stroke:#94a3b8,stroke-width:1.5px

    UI --> WORK
    UI --> RULES
    UI --> STATE
    WORK --> AI
    WORK -->|checks + add-capital gate| SCR
    WORK -->|entry checks| ENTRY
    AI --> AUTH
    AI --> FB
    AI --> AIEXT
    FB --> AIEXT
    FB --> DATAEXT
    SCR --> DATAEXT
    ENTRY -->|daily closes| DATAEXT

    AIEXT -.->|response| AI
    DATAEXT -.->|market data| FB
    DATAEXT -.->|price history| SCR
    FB -.->|fallback result| AI
    AI -.->|AnalysisResult| WORK
    SCR -.->|ScreenHit list| WORK
    WORK -.->|Qt signals| UI
    STATE -.->|load at startup| UI
```

Solid arrows are requests; dashed arrows are responses.

- **app.py — PyQt6 tray process**: all UI (tray icon/menu, dialogs, TerminalPanel) plus scheduling and result display.
- **Worker threads**: run AI checks, follow-up questions, the add-capital gate, and screener scans off the GUI thread; they have no UI and report back via Qt signals.
- **gemini.py**: builds prompts, runs the configured AI command, parses `VERDICT`/`SUMMARY`, and answers follow-up questions about a stored response.
- **rules.py**: pure workflow rules: the three-BUY confirmation streak, composing the verdict from per-security conditions, and the startup due-time / next-interval decision.
- **entry_rules.py**: evaluates configured per-security conditions (AI verdict, SMA streaks, close ranges) from daily closes; every enabled rule must pass for a BUY, and an expired `sell` window forces SELL.
- **agy_auth.py**: detects auth errors so the app can report or recover from them.
- **Fallback chain**: tries other `agy` models, then a local Ollama model using live data. The local fallback reports `WAIT` instead of `BUY` when the snapshot price is below the 50-day SMA.
- **screener.py**: builds the TSX universe, downloads price history, and scores technicals.
- **AI CLI or Ollama**: external processes/servers that produce the analysis.
- **Yahoo Finance · TSX lists**: market data and index constituents fetched over HTTPS.
- **Local state**: persisted config/results, rotating log, and single-instance lock.

## Check pipeline

1. `TrayApp` starts a check on startup (if due), on the configured interval, or
   from **Check all now**; each run spawns one `AnalysisWorker` thread.
   Per-symbol rechecks requested while a check is running are queued in
   `TrayApp._check_queue` and started one after another as each run finishes.
2. The worker calls `query_gemini()` per symbol, which renders `query_template`
   and runs `ai.command` as a subprocess.
3. If the configured CLI is `agy` and fails on quota/refusal/timeout, the
   fallback models in `ai.agy_fallback_models` are tried. If those fail too,
   the Ollama fallback builds a prompt from a live Yahoo Finance snapshot and
   asks the local model. If the reply has no explicit verdict, it retries once
   with a strict two-line prompt.
4. `parse_analysis()` extracts `VERDICT` and `SUMMARY`. A BUY is only surfaced
   after three consecutive BUY results; earlier signals show as WAIT with a
   `BUY signal n/3` summary. Results are written to `last_results` (including
   `raw_verdict` and `buy_streak`) and shown in the tray, details dialog and
   notification when the confirmed verdict is in `notify_on`.
5. After the AI result (successful or not), the worker downloads daily bars via
   `gemini.fetch_live_history()` and runs `screener.evaluate_add_capital()`.
   ADD requires price above a rising SMA200, RSI 40–70, positive MACD
   histogram, price at or above SMA20, and no falling-knife flag (three or more
   down closes or a drop of 12%+ from the 20-day high). The result is stored in
   `last_results[symbol].add_capital` and shown in the **Add capital** tab.
   ADD notifications are sent at most once per symbol/day; gate failures never
   block the AI result. If Yahoo has moved a symbol to a new ticker, the
   download prefers a candidate with enough bars and otherwise follows Yahoo's
   `prevTicker` link to the new symbol.
6. When a symbol has `entry_rules`, the worker downloads each referenced
   symbol's daily closes once per check run and evaluates the enabled
   conditions, including an optional AI-verdict condition. A BUY is shown only
   when every condition passes; a window configured with `on_expiry: "sell"`
   turns into SELL after its upper bound. Results are stored as `entry_checks`
   in `last_results`, and conditions are edited from the Overview context menu.

The **Security details → AI response** tab keeps the stored response and a per-symbol follow-up conversation. Sending a question starts a short-lived `FollowupWorker`, which calls `ask_followup()` with the prior response and conversation, runs the same configured `ai.command`, and appends the answer to the dialog. Quota/refusal/timeout failures try the other `agy` models, then the local Ollama fallback with a live snapshot; the conversation lives only in the open dialog.

The screener is independent of the AI path: it scrapes the TSX constituent
list, downloads daily history in batches with `yfinance`, computes SMA/EMA/RSI/
MACD-based scores in `analyze_history()`, and returns hits sorted by score.
`evaluate_add_capital()` reuses the same indicators for a single held symbol and
is also called from the regular check worker.
