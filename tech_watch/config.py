import fcntl
import json
import logging
import os
import time
from pathlib import Path
from typing import Any

APP_NAME = "tech-watch"
log = logging.getLogger(__name__)
DEFAULT_CONFIG = {
    "symbols": ["XIC.TO"],
    "check_interval_hours": 24,
    "check_on_startup": "due",  # due | always | never
    "ai": {
        # Command argv list. Supported placeholders: {prompt}, {symbol}
        "command": ["gemini", "-p", "{prompt}"],
        "timeout_seconds": 180,
        # When the primary command is `agy`/Antigravity and fails with quota/rate/resource errors,
        # try these models in order before falling back to Ollama.
        "agy_fallback_models": [
            "gpt-oss-120b-medium",
            "claude-sonnet-4-6",
            "gemini-3.8-flash-medium",
            "gemini-3.8-flash-low",
        ],
        # Ollama fallback uses live Yahoo Finance technical data + a small local model.
        # It runs automatically when provider/model fallbacks fail with quota/rate/auth/resource errors.
        "fallback_on_quota": True,
        "ollama_command": "ollama",
        "ollama_model": "llama3.2:1b",
        "ollama_timeout_seconds": 180,
    },
    "query_template": (
        "Analyze the current technical indicators for {symbol} (price trend, moving averages, "
        "RSI, MACD, volume, and key support/resistance if available). "
        "I already hold this security. Based on the technicals right now, is it promising to add "
        "capital to my existing holding, or should I wait and see?\n\n"
        "Be specific and practical. Use BUY only when adding capital now is justified; if adding "
        "should wait for a breakout/confirmation/trigger, use WAIT.\n"
        "End your response with exactly these two lines (VERDICT must be consistent with your analysis):\n"
        "VERDICT: BUY|WAIT|HOLD|SELL\n"
        "SUMMARY: <one short sentence>"
    ),
    "notify_on": ["BUY"],
    "log_levels": ["DEBUG", "INFO", "WARNING", "ERROR"],
    "terminal_split": [450, 150],
    "terminal_visible": True,
    "details_size": [940, 660],
    "details_pos": None,
    "details_maximized": False,
    "entry_rules": {},
    "last_results": {},
}


def config_dir() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME")
    path = Path(base) / APP_NAME if base else Path.home() / ".config" / APP_NAME
    path.mkdir(parents=True, exist_ok=True)
    _restrict_permissions(path, 0o700)
    return path


def data_dir() -> Path:
    base = os.environ.get("XDG_DATA_HOME")
    path = Path(base) / APP_NAME if base else Path.home() / ".local" / "share" / APP_NAME
    path.mkdir(parents=True, exist_ok=True)
    _restrict_permissions(path, 0o700)
    return path


def config_path() -> Path:
    return config_dir() / "config.json"


def coerce_int(value: Any, default: int, minimum: int, maximum: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return max(minimum, min(maximum, number))


def _restrict_permissions(path: Path, mode: int = 0o600) -> None:
    try:
        path.chmod(mode)
    except OSError as exc:
        log.warning("Could not restrict permissions on %s: %s", path, exc)


def _backup_invalid_config(path: Path) -> None:
    backup = path.with_suffix(".bak")
    if backup.exists():
        backup = path.with_name(f"{backup.name}.{int(time.time_ns())}")
    try:
        path.replace(backup)
        _restrict_permissions(backup, 0o600)
    except OSError as exc:
        log.warning("Could not back up invalid config %s: %s", path, exc)


def load_config() -> dict[str, Any]:
    path = config_path()
    if not path.exists():
        save_config(DEFAULT_CONFIG.copy())
        return json.loads(json.dumps(DEFAULT_CONFIG))
    _restrict_permissions(path)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("config root is not a JSON object")
    except Exception as exc:
        log.warning("Config %s is invalid (%s); using defaults", path, exc)
        _backup_invalid_config(path)
        data = {}
    merged = json.loads(json.dumps(DEFAULT_CONFIG))
    merged.update({k: v for k, v in data.items() if k != "ai" and v is not None})
    # deep-merge ai config
    ai = json.loads(json.dumps(DEFAULT_CONFIG.get("ai") or {}))
    user_ai = data.get("ai") if isinstance(data.get("ai"), dict) else {}
    if user_ai:
        ai.update({k: v for k, v in user_ai.items() if v is not None})
    merged["ai"] = ai
    # Ensure types/keys for nested-ish fields
    if not isinstance(merged.get("symbols"), list):
        merged["symbols"] = DEFAULT_CONFIG["symbols"][:]
    else:
        symbols = []
        for raw in merged["symbols"]:
            symbol = str(raw).strip().upper()
            if symbol and symbol not in symbols:
                symbols.append(symbol)
        merged["symbols"] = symbols
    entry_rules = merged.get("entry_rules")
    if not isinstance(entry_rules, dict):
        merged["entry_rules"] = {}
    else:
        merged["entry_rules"] = {
            str(target).strip().upper(): ruleset
            for target, ruleset in entry_rules.items()
            if str(target).strip() and isinstance(ruleset, list)
        }
    if not isinstance(merged.get("last_results"), dict):
        merged["last_results"] = {}
    else:
        merged["last_results"] = {
            str(k).strip().upper(): v
            for k, v in merged["last_results"].items()
            if isinstance(v, dict) and str(k).strip()
        }
    if not isinstance(merged.get("notify_on"), list):
        merged["notify_on"] = DEFAULT_CONFIG["notify_on"][:]
    levels = merged.get("log_levels")
    valid_levels = {"DEBUG", "INFO", "WARNING", "ERROR"}
    if not isinstance(levels, list):
        merged["log_levels"] = DEFAULT_CONFIG["log_levels"][:]
    else:
        merged["log_levels"] = [str(level).upper() for level in levels if str(level).upper() in valid_levels]
    split = merged.get("terminal_split")
    if not isinstance(split, list) or len(split) != 2 or not all(isinstance(size, int) and size >= 0 for size in split):
        merged["terminal_split"] = DEFAULT_CONFIG["terminal_split"][:]
    elif sum(split) <= 0:
        merged["terminal_split"] = DEFAULT_CONFIG["terminal_split"][:]
    if not isinstance(merged.get("terminal_visible"), bool):
        merged["terminal_visible"] = True
    details_size = merged.get("details_size")
    if (
        not isinstance(details_size, list)
        or len(details_size) != 2
        or not all(isinstance(v, int) and v >= 100 for v in details_size)
    ):
        merged["details_size"] = DEFAULT_CONFIG["details_size"][:]
    details_pos = merged.get("details_pos")
    if (
        details_pos is not None
        and (
            not isinstance(details_pos, list)
            or len(details_pos) != 2
            or not all(isinstance(v, int) for v in details_pos)
        )
    ):
        merged["details_pos"] = None
    if not isinstance(merged.get("details_maximized"), bool):
        merged["details_maximized"] = False
    mode = str(merged.get("check_on_startup") or "due").strip().lower()
    merged["check_on_startup"] = mode if mode in {"due", "always", "never"} else "due"
    merged["check_interval_hours"] = coerce_int(
        merged.get("check_interval_hours"), DEFAULT_CONFIG["check_interval_hours"], 1, 168
    )
    if not isinstance(user_ai.get("command"), list) or not user_ai.get("command"):
        legacy_cmd = data.get("gemini_command")
        legacy_args = data.get("gemini_args")
        if isinstance(legacy_cmd, str) and legacy_cmd.strip():
            if not isinstance(legacy_args, list):
                legacy_args = ["-p"]
            merged["ai"]["command"] = [
                legacy_cmd.strip(),
                *[str(arg) for arg in legacy_args],
                "{prompt}",
            ]
        else:
            merged["ai"]["command"] = DEFAULT_CONFIG["ai"]["command"][:]
    merged.pop("gemini_command", None)
    merged.pop("gemini_args", None)
    ai = merged["ai"]
    ai["timeout_seconds"] = coerce_int(ai.get("timeout_seconds"), 180, 10, 3600)
    ai["ollama_timeout_seconds"] = coerce_int(ai.get("ollama_timeout_seconds"), 180, 10, 3600)
    if not isinstance(ai.get("agy_fallback_models"), list):
        ai["agy_fallback_models"] = DEFAULT_CONFIG["ai"]["agy_fallback_models"][:]
    return merged


def save_config(cfg: dict[str, Any]) -> None:
    path = config_path()
    lock_path = path.with_suffix(".lock")
    with lock_path.open("a", encoding="utf-8") as lock:
        _restrict_permissions(lock_path, 0o600)
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(cfg, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            _restrict_permissions(tmp, 0o600)
            tmp.replace(path)
            _restrict_permissions(path, 0o600)
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)
