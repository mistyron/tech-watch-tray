# Tech Watch Tray (KDE/Plasma)

A small Linux tray application for KDE/Plasma that monitors stock/security technicals by asking an **AI CLI/command** once per day (or on demand) and notifying you when a configured security looks positive for adding capital.

## What it does

- Runs in the system tray (`QSystemTrayIcon` / Plasma tray).
- Tracks a configurable list of securities (default: `XIC.TO`).
- Checks **all configured securities automatically every 24 hours** (configurable) while running, and also supports manual “Check all now”. On startup it checks anything due, or schedules the next auto-check for the remaining interval.
- Supports **cross-asset entry conditions** per security (for example: QQQ below its 200-day SMA for 2–4 weeks and VIX back in 20–26 before a BUY is surfaced).
- Parses a simple `VERDICT`/`SUMMARY` from the response.
- Shows a desktop notification when a verdict matches your alert set (default: `BUY`).
- Runs a deterministic add-capital check on the same daily bars: `ADD` only when the long-term trend is intact, RSI is constructive, MACD is positive, price is at or above SMA20, and no falling-knife flags are present (weak/oversold RSI, consecutive down closes, sharp drop from the 20-day high). The latest price and signal are shown in the **Add capital** tab, each row has its own check button, and an ADD notifies at most once per symbol per day.
- Lets you view the full response per symbol from the tray menu, and ask the configured AI follow-up questions about that response from the **Security details → AI response** tab.

## Architecture

See [docs/architecture.md](docs/architecture.md) for the component and data-flow diagram, and [TechWatch_Architecture_DeepSeek.pptx](TechWatch_Architecture_DeepSeek.pptx) for a slide deck covering the architecture, runtime flow, AI/fallback path, and screener.

## Requirements

- Linux KDE/Plasma session with system tray support.
- Python 3.10+.
- `PyQt6`.
- Optional, for the add-capital check, TSX screener, and Ollama live-data fallback:
  `pip install -e '.[screener]'` (numpy, pandas, requests, yfinance, lxml).
- A working **AI command** that can answer a prompt from the CLI. Default config tries:

  ```bash
  gemini -p "<prompt>"
  ```

  If your `gemini` CLI no longer works for your account (see troubleshooting), change `ai.command` in the config or use the tray menu: **Settings...** The command must accept the prompt; use `{prompt}` as a placeholder. Example: `agy -p {prompt}` (if you have an Antigravity CLI installed), or any script/wrapper that prints the model response to stdout.

## Run

From this directory:

```bash
python3 -m tech_watch
# or
python3 tech-watch.py
# optional immediate check:
python3 -m tech_watch --check-now
```

## Configuration

Config is stored at:

- `$XDG_CONFIG_HOME/tech-watch/config.json` (usually `~/.config/tech-watch/config.json`)

Tray menu actions: **Check all now**, **Cancel check** (while a check is running), **Manage securities...** (add/remove symbols and set the check interval), **Settings...** (AI command, prompt, notifications, and other options), **TSX Screener...**, and **Open config file location**.

Important config fields:

- `symbols`: list of tickers/symbols (e.g., `["XIC.TO", "AAPL"]`).
- `check_interval_hours`: how often to run checks.
- `ai.command`: argv list for the AI CLI/command. Use `{prompt}` (and optionally `{symbol}`). Example:
  ```json
  "ai": { "command": ["gemini", "-p", "{prompt}"], "timeout_seconds": 180 }
  ```
- `query_template`: prompt sent to the AI. Must include `{symbol}`. The default asks for:
  - `VERDICT: BUY|WAIT|HOLD|SELL`
  - `SUMMARY: <one short sentence>`
- `notify_on`: verdicts that trigger notifications (default: `["BUY"]`).
- `entry_rules`: optional per-security conditions (ANDed) that decide the verdict. A BUY is shown only when every enabled condition passes; a window that expires with `on_expiry: "sell"` forces SELL, and an enabled `ai_verdict` condition yields SELL when the AI says SELL. Rules are evaluated from daily closes; `symbol` defaults to the watched security:
  ```json
  "entry_rules": {
    "QQI.TO": [
      {"type": "ai_verdict", "value": "BUY"},
      {"symbol": "QQQ", "type": "below_sma", "period": 200, "min_days": 10, "max_days": 20, "on_expiry": "sell"},
      {"symbol": "^VIX", "type": "close_range", "min": 20, "max": 26}
    ]
  }
  ```
  Types: `ai_verdict` (`value`, default `BUY`), `below_sma` / `above_sma` (`period`, `min_days`, `max_days`; 0 = no upper limit) and `close_range` (`min`, `max`). Set `enabled: false` to keep a rule but skip it. Edit them from the Overview tab: right-click a security and choose **Entry conditions...**. Add `SELL` to `notify_on` to be notified about exit signals.
- `last_results`: cached latest result per symbol (written automatically); includes the `add_capital` technical gate result and `entry_checks`.

## Troubleshooting

Logs are written to stdout and to `$XDG_DATA_HOME/tech-watch/tech-watch.log` (usually `~/.local/share/tech-watch/tech-watch.log`); the file rotates at 1 MB with three backups. Set `TECH_WATCH_LOG_LEVEL` (e.g. `DEBUG`) to change verbosity.

### `IneligibleTierError` / "Gemini Code Assist for individuals ... migrate to Antigravity"

This error comes from the **Gemini CLI** (`gemini`), not from Tech Watch. Your `~/.config/tech-watch/config.json` still points to `gemini` unless you change `ai.command`, and a running tray app must be **restarted** to pick up code/config changes.

Fix options:
1. **Antigravity CLI (`agy`)** — Google’s migration path; official Linux install (Fedora supported): `curl -fsSL https://antigravity.google/cli/install.sh | bash` (installs to `~/.local/bin/agy`). Verify with `agy --version` and a prompt test, then set `ai.command` to e.g. `["agy", "-p", "{prompt}"]` (confirm flags with `agy --help`). Review the installer/docs before running any remote script: https://antigravity.google/docs/cli/install
2. **`aichat` / OpenRouter or another configured provider** — if you already have `aichat` working, set `ai.command` to a non-streaming command that prints the response, e.g.:
   ```json
   "ai": { "command": ["/usr/local/sbin/aichat", "-S", "-m", "openrouter:openrouter/free", "{prompt}"] }
   ```
   Use `-S` (no stream). OpenRouter free models change/ratelimit; `openrouter/free` routes to an available free model but quality/availability varies — test: `aichat -S -m openrouter:openrouter/free "Reply with OK"`.
3. **API-based wrapper script**: a small script that calls a provider you’re authorized to use, prints model text to stdout, configured as `["/path/to/wrapper.sh","{prompt}"]`. Keep API keys out of shared config/repos.

## Autostart on Plasma login (optional)

`start.sh` installs `~/.local/share/applications/io.github.mistyron.TechWatchTray.desktop`
and the application icons on launch, so Wayland task managers can associate the
open dialog windows with the Tech Watch icon.

Create `~/.config/autostart/tech-watch.desktop`:

```ini
[Desktop Entry]
Type=Application
Name=Tech Watch Tray
Comment=Daily AI technicals monitor for securities
Exec=/usr/bin/python3 /opt/src/tech-watch/tech-watch.py
Icon=tech-watch
X-KDE-autostart-after=panel
Terminal=false
Categories=Utility;Finance;
StartupWMClass=io.github.mistyron.TechWatchTray
```

Adjust `Exec` if you move the project.

## Notes / limitations

- Normal checks rely on the configured AI command/provider to analyze/report technicals for the symbol you provide; results depend on the provider's available data/tools and may be incomplete or stale. The optional Ollama fallback and TSX screener fetch Yahoo Finance data directly (adjusted prices).
- The local Ollama fallback runs on a live Yahoo Finance snapshot and reports `WAIT` instead of `BUY` when the snapshot price is below the 50-day SMA or the SMA is unavailable.
- The live snapshot tries the bare symbol first, then common Canadian suffixes such as `.TO`, which supports both US and TSX symbols.
- The add-capital gate uses fixed technical rules on daily Yahoo Finance bars. It is a conservative second opinion, not a prediction, and is unavailable if the optional screener dependencies are missing.
- Follow-up questions use the configured `ai.command`. Quota/rate/auth/timeout failures try other `agy` models, then the local Ollama fallback with a live Yahoo Finance snapshot. The conversation is kept in memory only while the dialog is open.
- If Yahoo moves a security to a new ticker, the app follows Yahoo's ticker-change link automatically, so checks continue under the new Yahoo symbol (for example HURA.TO → URA.TO). If Yahoo has only a few bars for the new ticker, checks use the available history and show indicators that need more bars as `n/a`.
- Treat output as informational, not financial advice.
- AI prompts can take time and require network/auth; failures are shown in notifications and stored per symbol.
- For unattended daily checks, make sure your configured `ai.command` works non-interactively in a terminal.
