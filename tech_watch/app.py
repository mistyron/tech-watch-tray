import copy
import logging
import os
import shlex
import signal
import sys
import threading
from datetime import datetime
from typing import Any, Callable

from PyQt6.QtCore import (
    QEvent,
    QLockFile,
    QObject,
    QPointF,
    QProcess,
    QProcessEnvironment,
    QRectF,
    QSize,
    Qt,
    QTimer,
    QUrl,
    pyqtSignal,
)
from PyQt6.QtGui import (
    QAction,
    QBrush,
    QColor,
    QFontDatabase,
    QIcon,
    QDesktopServices,
    QKeySequence,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QTextCursor,
)
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QMenuBar,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QSplitter,
    QStyle,
    QSystemTrayIcon,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from .config import coerce_int, config_path, data_dir, load_config, save_config
from .gemini import AnalysisCancelled, AnalysisResult, ask_followup, fetch_live_history, query_gemini
from .logging_setup import log_path, setup_logging
from .rules import apply_entry_rules, confirm_buy, startup_check

log = logging.getLogger(__name__)

APP_ID = "io.github.mistyron.TechWatchTray"


def _fmt_time(ts: str | None) -> str:
    if not ts:
        return "never"
    try:
        dt = datetime.fromisoformat(ts)
        return dt.strftime("%Y-%m-%d %H:%M")
    except Exception:
        return ts


def _add_capital_text(gate: dict[str, Any]) -> str:
    price = gate.get("price")
    chg = gate.get("change_pct")
    head = "Technicals allow adding capital"
    if isinstance(price, (int, float)):
        head += f" @ {price:,.2f}"
    if isinstance(chg, (int, float)):
        head += f" ({chg:+.2f}%)"
    reasons = gate.get("reasons") if isinstance(gate.get("reasons"), list) else []
    return "\n".join([head] + [f"- {r}" for r in reasons[:3]])


def _entry_rule_text(rule: dict[str, Any], target: str) -> str:
    kind = str(rule.get("type") or "").strip().lower()
    if kind == "ai_verdict":
        return f"AI verdict is {str(rule.get('value') or 'BUY').strip().upper()}"
    symbol = str(rule.get("symbol") or target).strip().upper()
    if kind in {"below_sma", "above_sma"}:
        side = "below" if kind == "below_sma" else "above"
        period = coerce_int(rule.get("period"), 200, 2, 500)
        min_days = coerce_int(rule.get("min_days"), 1, 1, 250)
        max_days = coerce_int(rule.get("max_days"), 0, 0, 250)
        window = f">= {min_days}d" if not max_days else f"{min_days}-{max_days}d"
        suffix = ", then SELL" if str(rule.get("on_expiry") or "").lower() == "sell" else ""
        return f"{symbol}: price {side} SMA{period} for {window}{suffix}"
    if kind == "close_range":
        return f"{symbol}: close in {rule.get('min', '?')}-{rule.get('max', '?')}"
    return f"{symbol}: {kind or 'invalid rule'}"


def _fmt_elapsed(started_at: datetime | None, now: datetime | None = None) -> str:
    if started_at is None:
        return ""
    seconds = max(0, int(((now or datetime.now()) - started_at).total_seconds()))
    if seconds < 60:
        return f"{seconds}s"
    minutes, seconds = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes}m {seconds:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes:02d}m"


def _watchdog_delay_ms(cfg: dict[str, Any], symbol_count: int) -> int:
    ai = cfg.get("ai") if isinstance(cfg.get("ai"), dict) else {}
    timeout = coerce_int(ai.get("timeout_seconds"), 180, 10, 3600)
    ollama_timeout = coerce_int(ai.get("ollama_timeout_seconds"), 180, 10, 3600)
    models = ai.get("agy_fallback_models") if isinstance(ai.get("agy_fallback_models"), list) else []
    per_symbol = max(60, timeout * (1 + len(models)) + ollama_timeout + 60)
    return min(86_400_000, max(30_000, max(1, symbol_count) * per_symbol * 1000))


def _tray_icon_pixmap(state: str, size: int = 64) -> QPixmap:
    states = {
        "idle": {"bg": QColor(52, 73, 94), "fg": QColor(236, 240, 241), "accent": QColor(149, 165, 166)},
        "checking": {"bg": QColor(41, 128, 185), "fg": QColor(236, 240, 241), "accent": QColor(174, 214, 241)},
        "alert": {"bg": QColor(39, 174, 96), "fg": QColor(255, 255, 255), "accent": QColor(213, 245, 227)},
        "error": {"bg": QColor(192, 57, 43), "fg": QColor(255, 255, 255), "accent": QColor(245, 183, 177)},
        "ok": {"bg": QColor(44, 62, 80), "fg": QColor(236, 240, 241), "accent": QColor(46, 204, 113)},
    }
    colors = states.get(state, states["idle"])
    pm = QPixmap(size, size)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)

    pad = max(1, size // 16)
    rect = QRectF(pad, pad, size - 2 * pad, size - 2 * pad)
    radius = size * 0.22
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QBrush(colors["bg"]))
    p.drawRoundedRect(rect, radius, radius)

    # Subtle monitor/chart frame
    chart = rect.adjusted(size * 0.16, size * 0.20, -size * 0.16, -size * 0.22)
    p.setPen(QPen(QColor(255, 255, 255, 45), max(1, size // 32)))
    p.setBrush(Qt.BrushStyle.NoBrush)
    p.drawRoundedRect(chart, size * 0.06, size * 0.06)

    # Trend line / candlestick-like bars to suggest "tech watch"
    x0 = chart.left() + chart.width() * 0.12
    x1 = chart.right() - chart.width() * 0.12
    base = chart.bottom() - chart.height() * 0.18
    top = chart.top() + chart.height() * 0.18
    points = [
        QPointF(x0, base - chart.height() * 0.18),
        QPointF(x0 + (x1 - x0) * 0.33, base - chart.height() * 0.38),
        QPointF(x0 + (x1 - x0) * 0.62, base - chart.height() * 0.28),
        QPointF(x1, top + chart.height() * 0.08),
    ]
    path = QPainterPath(points[0])
    for pt in points[1:]:
        path.lineTo(pt)
    p.setPen(QPen(colors["fg"], max(1.5, size * 0.055), Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
    p.drawPath(path)

    # End marker colored by state accent
    marker_r = max(1.8, size * 0.055)
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QBrush(colors["accent"]))
    p.drawEllipse(points[-1], marker_r, marker_r)

    if state == "alert":
        # Small upward tick
        p.setPen(QPen(QColor(255, 255, 255, 230), max(1.5, size * 0.05), Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        cx = rect.right() - size * 0.18
        cy = rect.top() + size * 0.18
        d = size * 0.055
        p.drawLine(QPointF(cx - d, cy + d * 0.2), QPointF(cx - d * 0.1, cy + d))
        p.drawLine(QPointF(cx - d * 0.1, cy + d), QPointF(cx + d, cy - d * 0.6))
    elif state == "error":
        p.setPen(QPen(QColor(255, 255, 255, 230), max(1.5, size * 0.05), Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        cx = rect.right() - size * 0.18
        cy = rect.top() + size * 0.18
        d = size * 0.055
        p.drawLine(QPointF(cx - d, cy - d), QPointF(cx + d, cy + d))
        p.drawLine(QPointF(cx - d, cy + d), QPointF(cx + d, cy - d))

    p.end()
    return pm


def _tray_icon(state: str) -> QIcon:
    icon = QIcon()
    for size in (16, 22, 24, 32, 48, 64):
        icon.addPixmap(_tray_icon_pixmap(state, size))
    return icon


class WorkerSignals(QObject):
    result = pyqtSignal(object)
    progress = pyqtSignal(str, str)  # symbol, detail
    finished = pyqtSignal()


class ScreenerSignals(QObject):
    progress = pyqtSignal(int, int, str)
    done = pyqtSignal(object)
    error = pyqtSignal(str)


class LogEmitter(QObject):
    message = pyqtSignal(int, str)


class QtLogHandler(logging.Handler):
    def __init__(self, emitter: LogEmitter):
        super().__init__()
        self._emitter = emitter

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self._emitter.message.emit(record.levelno, self.format(record))
        except Exception:
            self.handleError(record)


class TerminalPanel(QWidget):
    levelsChanged = pyqtSignal(list)
    followChanged = pyqtSignal(bool)

    def __init__(self, levels: list[int] | None = None, follow: bool | None = None, parent: QWidget | None = None, **kwargs: Any):
        super().__init__(parent)
        fixed = QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont)
        self._records: list[tuple[int, str]] = []
        if follow is None:
            for key in ("follow", "follow_logs", "log_follow", "terminal_follow", "follow_log"):
                if key in kwargs and kwargs[key] is not None:
                    follow = kwargs.pop(key)
                    break
        self._follow = True if follow is None else bool(follow)
        self.follow = self._follow
        self.follow_logs = self._follow
        self.log_follow = self._follow

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.tabs = QTabWidget()
        layout.addWidget(self.tabs)

        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumBlockCount(5000)
        self.log_view.setFont(fixed)

        logs_page = QWidget()
        logs_layout = QVBoxLayout(logs_page)
        logs_layout.setContentsMargins(0, 0, 0, 0)
        level_row = QHBoxLayout()
        level_row.addWidget(QLabel("Levels:"))
        enabled = set(levels) if levels is not None else {
            logging.DEBUG, logging.INFO, logging.WARNING, logging.ERROR
        }
        self.checks: dict[int, QCheckBox] = {}
        for name in ("DEBUG", "INFO", "WARNING", "ERROR"):
            level = getattr(logging, name)
            box = QCheckBox(name)
            box.setChecked(level in enabled)
            box.toggled.connect(self._levels_changed)
            self.checks[level] = box
            level_row.addWidget(box)
        level_row.addStretch(1)
        self.clear_btn = QPushButton("Clear")
        self.clear_btn.setFixedWidth(70)
        self.clear_btn.setToolTip("Clear logs")
        self.clear_btn.clicked.connect(self.clear_logs)
        level_row.addWidget(self.clear_btn)
        logs_layout.addLayout(level_row)
        logs_layout.addWidget(self.log_view, 1)
        bottom_row = QHBoxLayout()
        bottom_row.addStretch(1)
        self.follow_box = QCheckBox("Follow")
        self.follow_box.setToolTip("Always show the latest log line")
        self.follow_box.setChecked(self._follow)
        self.follow_box.toggled.connect(self._follow_toggled)
        self.follow_checkbox = self.follow_box
        self.follow_check = self.follow_box
        self.follow_logs_box = self.follow_box
        bottom_row.addWidget(self.follow_box)
        logs_layout.addLayout(bottom_row)
        self.tabs.addTab(logs_page, "Logs")

        # Terminal tab removed: only logs are shown.

    @staticmethod
    def _visible(level: int, allowed: set[int]) -> bool:
        if level == logging.CRITICAL:
            return logging.ERROR in allowed
        return level in allowed

    def enabled_levels(self) -> list[int]:
        return [level for level, box in self.checks.items() if box.isChecked()]

    def _levels_changed(self, *_args: Any) -> None:
        self._render_logs()
        self.levelsChanged.emit(self.enabled_levels())

    def _follow_toggled(self, checked: bool) -> None:
        self._follow = bool(checked)
        self.follow = self._follow
        self.follow_logs = self._follow
        self.log_follow = self._follow
        if self._follow:
            self.log_view.moveCursor(QTextCursor.MoveOperation.End)
            self.log_view.ensureCursorVisible()
        self.followChanged.emit(self._follow)

    def _render_logs(self) -> None:
        allowed = set(self.enabled_levels())
        lines = [text for level, text in self._records if self._visible(level, allowed)]
        self.log_view.setPlainText("\n".join(lines))
        if self._follow:
            self.log_view.moveCursor(QTextCursor.MoveOperation.End)
        else:
            self.log_view.moveCursor(QTextCursor.MoveOperation.Start)

    def append_log(self, level: int, text: str) -> None:
        self._records.append((level, text))
        if len(self._records) > 5000:
            del self._records[:-5000]
        if self._visible(level, set(self.enabled_levels())):
            self.log_view.appendPlainText(text)
            if self._follow:
                self.log_view.moveCursor(QTextCursor.MoveOperation.End)
                self.log_view.ensureCursorVisible()

    def clear_logs(self) -> None:
        self._records.clear()
        self.log_view.clear()

    @staticmethod
    def _line_level(line: str) -> int:
        parts = line.split(None, 3)
        if len(parts) >= 3:
            return getattr(logging, parts[2].upper(), logging.INFO)
        return logging.INFO

    def load_recent_logs(self, limit: int = 500) -> None:
        try:
            with open(log_path(), "r", encoding="utf-8", errors="replace") as f:
                lines = f.readlines()[-limit:]
        except OSError:
            return
        self._records = [(self._line_level(line), line.rstrip("\n")) for line in lines]
        self._render_logs()

    def shutdown(self) -> None:
        return


class AnalysisWorker(threading.Thread):
    def __init__(self, symbols: list[str], cfg: dict[str, Any], signals: WorkerSignals):
        super().__init__(daemon=True)
        self.symbols = list(symbols)
        self.cfg = copy.deepcopy(cfg)
        self.signals = signals
        self._cancel = threading.Event()
        self._entry_history: dict[str, Any] = {}

    def cancel(self) -> None:
        self._cancel.set()

    @staticmethod
    def _assess_add_capital(symbol: str) -> dict[str, Any]:
        try:
            from .screener import evaluate_add_capital

            df, _ysym, err = fetch_live_history(symbol)
            if err or df is None:
                return {"error": err or "No live data returned."}
            gate = evaluate_add_capital(symbol, df)
            if gate is None:
                return {"error": "Not enough daily history for a technical signal."}
            return gate.to_dict()
        except Exception as e:
            log.warning("Technical add-capital check failed for %s: %s", symbol, e)
            return {"error": str(e)}

    def _assess_entry_rules(self, symbol: str, ai_verdict: str) -> dict[str, Any] | None:
        rules_by_symbol = self.cfg.get("entry_rules")
        rules = rules_by_symbol.get(symbol) if isinstance(rules_by_symbol, dict) else None
        if not isinstance(rules, list) or not rules:
            return None
        active = [
            rule for rule in rules
            if not (isinstance(rule, dict) and rule.get("enabled") is False)
        ]
        if not active:
            return None
        try:
            from .entry_rules import evaluate_entry_rules

            refs = {
                str(rule.get("symbol") or symbol).strip().upper()
                for rule in active
                if isinstance(rule, dict) and str(rule.get("type") or "").lower() != "ai_verdict"
            }
            history: dict[str, Any] = {}
            for ref in refs:
                if ref not in self._entry_history:
                    try:
                        df, _ysym, err = fetch_live_history(ref)
                    except Exception as e:
                        df, err = None, str(e)
                    if err:
                        log.warning("Entry-rule data for %s unavailable: %s", ref, err)
                    self._entry_history[ref] = df
                history[ref] = self._entry_history[ref]
            return evaluate_entry_rules(symbol, active, history, ai_verdict)
        except Exception as e:
            log.warning("Entry-rule check failed for %s: %s", symbol, e)
            return {"passed": False, "sell": False, "lines": [f"check unavailable: {e}"]}

    def run(self) -> None:
        def progress(detail: str, sym: str = "") -> None:
            log.info("%s: %s", sym or "?", detail)
            self.signals.progress.emit(sym or "", detail)

        try:
            for i, symbol in enumerate(self.symbols):
                if self._cancel.is_set():
                    break
                progress("preparing check", symbol)
                try:
                    result = query_gemini(symbol, self.cfg, progress=progress, cancel=self._cancel)
                except AnalysisCancelled:
                    break
                except Exception as e:
                    checked_at = datetime.now().astimezone().isoformat(timespec="seconds")
                    result = AnalysisResult(
                        symbol,
                        "ERROR",
                        f"Check failed: {e}",
                        "",
                        False,
                        str(e),
                        checked_at,
                    )
                if self._cancel.is_set():
                    break
                if isinstance(result, AnalysisResult):
                    progress("checking price/technicals", symbol)
                    result.add_capital = self._assess_add_capital(symbol)
                    result.entry_checks = self._assess_entry_rules(symbol, result.verdict)
                    if result.ok:
                        log.info("Check completed for %s: %s", symbol, result.verdict)
                    else:
                        log.warning(
                            "Check failed for %s: %s",
                            symbol,
                            result.summary or result.error or result.verdict or "unknown error",
                        )
                if self._cancel.is_set():
                    break
                progress("formatting reply", symbol)
                self.signals.result.emit(result)
                for pending in self.symbols[i + 1 :]:
                    self.signals.progress.emit(pending, "pending")
        finally:
            self.signals.finished.emit()


class FollowupSignals(QObject):
    done = pyqtSignal(str, str, str, bool)  # symbol, question, answer, ok


class FollowupWorker(threading.Thread):
    def __init__(
        self,
        symbol: str,
        response_text: str,
        question: str,
        history: list[tuple[str, str]],
        cfg: dict[str, Any],
        signals: FollowupSignals,
    ):
        super().__init__(daemon=True)
        self.symbol = symbol
        self.response_text = response_text
        self.question = question
        self.history = list(history)
        self.cfg = copy.deepcopy(cfg)
        self.signals = signals

    def run(self) -> None:
        ok = True
        try:
            answer = ask_followup(
                self.symbol,
                self.response_text,
                self.question,
                self.cfg,
                history=self.history,
            )
        except AnalysisCancelled:
            answer = "Follow-up cancelled."
            ok = False
        except Exception as e:
            answer = f"Error: {e}"
            ok = False
        try:
            self.signals.done.emit(self.symbol, self.question, answer, ok)
        except RuntimeError:
            pass


class ScreenerWorker(threading.Thread):
    def __init__(self, mode: str, min_score: int, limit: int, signals: ScreenerSignals):
        super().__init__(daemon=True)
        self.mode = mode
        self.min_score = min_score
        self.limit = limit
        self.signals = signals
        self._cancel = threading.Event()

    def cancel(self) -> None:
        self._cancel.set()

    def run(self) -> None:
        try:
            from .screener import get_universe, screen_symbols

            universe = get_universe(self.mode, limit=self.limit)
            min_score = self.min_score
            errors: list[str] = []
            scanned = 0

            def progress(done: int, total: int, symbol: str) -> None:
                nonlocal scanned
                scanned = done
                self.signals.progress.emit(done, total, symbol)

            hits = screen_symbols(
                universe,
                min_score=1,
                progress_cb=progress,
                errors=errors,
                cancel=self._cancel,
            )
            filtered = [h for h in hits if h.score >= min_score]
            cancelled = self._cancel.is_set()
            self.signals.done.emit({
                "hits": [h.to_dict() for h in filtered],
                "top": [h.to_dict() for h in hits[:15]],
                "scanned": scanned if cancelled else len(universe),
                "cancelled": cancelled,
                "mode": self.mode,
                "min_score": min_score,
                "errors": errors[:20],
            })
        except ImportError as e:
            self.signals.error.emit(
                f"TSX screener dependencies unavailable ({e}). Install with: pip install .[screener]"
            )
        except Exception as e:
            log.exception("TSX screener failed")
            self.signals.error.emit(str(e))


class ManageSymbolsDialog(QDialog):
    def __init__(self, cfg: dict[str, Any], parent: QWidget | None = None):
        super().__init__(parent)
        self.setWindowIcon(_tray_icon("idle"))
        self.setWindowTitle("Tech Watch Tray - Securities")
        self.cfg = cfg
        self.resize(420, 360)

        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("Symbols monitored daily (e.g., CGL.TO, HURA.TO):"))
        self.list_widget = QListWidget()
        self.list_widget.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        for s in cfg.get("symbols", []):
            self.list_widget.addItem(QListWidgetItem(str(s)))
        layout.addWidget(self.list_widget)

        row = QHBoxLayout()
        add_btn = QPushButton("Add")
        remove_btn = QPushButton("Remove")
        row.addWidget(add_btn)
        row.addWidget(remove_btn)
        row.addStretch(1)
        layout.addLayout(row)

        interval_row = QHBoxLayout()
        interval_row.addWidget(QLabel("Check interval (hours):"))
        self.interval = QSpinBox()
        self.interval.setRange(1, 168)
        self.interval.setValue(int(cfg.get("check_interval_hours") or 24))
        interval_row.addWidget(self.interval)
        interval_row.addStretch(1)
        layout.addLayout(interval_row)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        layout.addWidget(buttons)

        add_btn.clicked.connect(self.add_symbol)
        remove_btn.clicked.connect(self.remove_selected)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)

    def add_symbol(self) -> None:
        text, ok = QInputDialog.getText(self, "Add Security", "Symbol/ticker (e.g., AAPL, CGL.TO):")
        if not ok:
            return
        symbol = text.strip().upper()
        if not symbol:
            return
        existing = {self.list_widget.item(i).text().upper() for i in range(self.list_widget.count())}
        if symbol in existing:
            return
        self.list_widget.addItem(QListWidgetItem(symbol))

    def remove_selected(self) -> None:
        for item in self.list_widget.selectedItems():
            self.list_widget.takeItem(self.list_widget.row(item))

    def apply(self) -> dict[str, Any]:
        symbols = []
        for i in range(self.list_widget.count()):
            s = self.list_widget.item(i).text().strip().upper()
            if s and s not in symbols:
                symbols.append(s)
        self.cfg["symbols"] = symbols
        self.cfg["check_interval_hours"] = int(self.interval.value())
        return self.cfg


class EntryRuleDialog(QDialog):
    """Edit a single per-security entry condition."""

    def __init__(self, target: str, rule: dict[str, Any] | None = None, parent: QWidget | None = None):
        super().__init__(parent)
        self.setWindowIcon(_tray_icon("idle"))
        self.setWindowTitle("Tech Watch Tray - Entry condition")
        self.target = target
        self._enabled = bool((rule or {}).get("enabled", True))
        self.resize(460, 320)

        layout = QVBoxLayout(self)
        form = QFormLayout()
        self.type_box = QComboBox()
        self.type_box.addItem("AI verdict is BUY", "ai_verdict")
        self.type_box.addItem("Price below SMA", "below_sma")
        self.type_box.addItem("Price above SMA", "above_sma")
        self.type_box.addItem("Close in range", "close_range")
        form.addRow("Condition:", self.type_box)
        self.symbol_edit = QLineEdit(str((rule or {}).get("symbol") or ""))
        self.symbol_edit.setPlaceholderText(f"default: {target}")
        form.addRow("Symbol:", self.symbol_edit)
        layout.addLayout(form)

        self.sma_box = QGroupBox("SMA window")
        sma_form = QFormLayout(self.sma_box)
        self.period = QSpinBox()
        self.period.setRange(2, 500)
        self.period.setValue(coerce_int((rule or {}).get("period"), 200, 2, 500))
        self.min_days = QSpinBox()
        self.min_days.setRange(1, 250)
        self.min_days.setValue(coerce_int((rule or {}).get("min_days"), 1, 1, 250))
        self.max_days = QSpinBox()
        self.max_days.setRange(0, 250)
        self.max_days.setSpecialValueText("no limit")
        self.max_days.setValue(coerce_int((rule or {}).get("max_days"), 0, 0, 250))
        self.on_expiry = QCheckBox("Force SELL after the window (inverse ETF exit)")
        self.on_expiry.setChecked(str((rule or {}).get("on_expiry") or "").lower() == "sell")
        sma_form.addRow("SMA period:", self.period)
        sma_form.addRow("Min days:", self.min_days)
        sma_form.addRow("Max days:", self.max_days)
        sma_form.addRow("", self.on_expiry)
        layout.addWidget(self.sma_box)

        self.range_box = QGroupBox("Close range")
        range_form = QFormLayout(self.range_box)
        self.range_low = QDoubleSpinBox()
        self.range_low.setRange(-1_000_000.0, 1_000_000.0)
        self.range_low.setDecimals(2)
        low = (rule or {}).get("min")
        self.range_low.setValue(float(low) if isinstance(low, (int, float)) else 0.0)
        self.range_high = QDoubleSpinBox()
        self.range_high.setRange(-1_000_000.0, 1_000_000.0)
        self.range_high.setDecimals(2)
        high = (rule or {}).get("max")
        self.range_high.setValue(float(high) if isinstance(high, (int, float)) else 0.0)
        range_form.addRow("Low:", self.range_low)
        range_form.addRow("High:", self.range_high)
        layout.addWidget(self.range_box)
        layout.addStretch(1)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self._accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        kind = str((rule or {}).get("type") or "below_sma").strip().lower()
        index = self.type_box.findData(kind)
        if index >= 0:
            self.type_box.setCurrentIndex(index)
        self.type_box.currentIndexChanged.connect(self._sync_type)
        self._sync_type()

    def _sync_type(self) -> None:
        kind = str(self.type_box.currentData() or "")
        self.symbol_edit.setEnabled(kind != "ai_verdict")
        self.sma_box.setVisible(kind in {"below_sma", "above_sma"})
        self.range_box.setVisible(kind == "close_range")
        self.adjustSize()

    def _accept(self) -> None:
        kind = str(self.type_box.currentData() or "")
        if kind in {"below_sma", "above_sma"}:
            if self.max_days.value() and self.min_days.value() > self.max_days.value():
                QMessageBox.warning(self, "Entry condition", "Min days cannot be greater than max days.")
                return
            if not self.max_days.value() and self.on_expiry.isChecked():
                QMessageBox.warning(self, "Entry condition", "Set max days to use the SELL exit.")
                return
        if kind == "close_range" and self.range_low.value() > self.range_high.value():
            QMessageBox.warning(self, "Entry condition", "Low must not be greater than high.")
            return
        self.accept()

    def result_rule(self) -> dict[str, Any]:
        kind = str(self.type_box.currentData() or "")
        rule: dict[str, Any] = {"type": kind, "enabled": self._enabled}
        if kind == "ai_verdict":
            rule["value"] = "BUY"
            return rule
        rule["symbol"] = self.symbol_edit.text().strip().upper() or self.target
        if kind in {"below_sma", "above_sma"}:
            rule["period"] = self.period.value()
            rule["min_days"] = self.min_days.value()
            rule["max_days"] = self.max_days.value()
            if self.on_expiry.isChecked():
                rule["on_expiry"] = "sell"
        else:
            rule["min"] = round(self.range_low.value(), 2)
            rule["max"] = round(self.range_high.value(), 2)
        return rule


class EntryRulesDialog(QDialog):
    """Manage the conditions attached to one security."""

    def __init__(self, symbol: str, rules: list[Any], parent: QWidget | None = None):
        super().__init__(parent)
        self.setWindowIcon(_tray_icon("idle"))
        self.setWindowTitle(f"Tech Watch Tray - Entry conditions for {symbol}")
        self.symbol = symbol
        self._rules = [dict(rule) for rule in rules if isinstance(rule, dict)]
        self._rendering = False
        self.resize(640, 380)

        layout = QVBoxLayout(self)
        hint = QLabel(
            "All enabled conditions must pass to show BUY. A condition set to force SELL "
            "after its window, or an AI-verdict condition that sees SELL, overrides BUY. "
            "Changes apply on the next check."
        )
        hint.setWordWrap(True)
        layout.addWidget(hint)

        self.table = QTableWidget(0, 3)
        self.table.setHorizontalHeaderLabels(["On", "Symbol", "Condition"])
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        layout.addWidget(self.table)

        row = QHBoxLayout()
        add_btn = QPushButton("Add...")
        edit_btn = QPushButton("Edit...")
        remove_btn = QPushButton("Remove")
        row.addWidget(add_btn)
        row.addWidget(edit_btn)
        row.addWidget(remove_btn)
        row.addStretch(1)
        layout.addLayout(row)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        layout.addWidget(buttons)

        add_btn.clicked.connect(self.add_rule)
        edit_btn.clicked.connect(self.edit_rule)
        remove_btn.clicked.connect(self.remove_rule)
        self.table.cellDoubleClicked.connect(lambda _row, _col: self.edit_rule())
        self.table.itemChanged.connect(self._toggle_rule)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        self._render()

    def _render(self) -> None:
        self._rendering = True
        self.table.setRowCount(len(self._rules))
        for row, rule in enumerate(self._rules):
            check = QTableWidgetItem()
            check.setFlags(
                Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable
            )
            check.setCheckState(
                Qt.CheckState.Checked if rule.get("enabled") is not False else Qt.CheckState.Unchecked
            )
            self.table.setItem(row, 0, check)
            symbol_text = "—" if rule.get("type") == "ai_verdict" else str(rule.get("symbol") or self.symbol)
            self.table.setItem(row, 1, QTableWidgetItem(symbol_text))
            self.table.setItem(row, 2, QTableWidgetItem(_entry_rule_text(rule, self.symbol)))
        self._rendering = False
        self.table.resizeColumnToContents(0)
        self.table.resizeColumnToContents(1)

    def _toggle_rule(self, item: QTableWidgetItem) -> None:
        if self._rendering or item.column() != 0:
            return
        if 0 <= item.row() < len(self._rules):
            self._rules[item.row()]["enabled"] = item.checkState() == Qt.CheckState.Checked

    def add_rule(self) -> None:
        dlg = EntryRuleDialog(self.symbol, None, self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self._rules.append(dlg.result_rule())
            self._render()

    def edit_rule(self) -> None:
        row = self.table.currentRow()
        if row < 0 or row >= len(self._rules):
            return
        dlg = EntryRuleDialog(self.symbol, self._rules[row], self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self._rules[row] = dlg.result_rule()
            self._render()

    def remove_rule(self) -> None:
        row = self.table.currentRow()
        if 0 <= row < len(self._rules):
            del self._rules[row]
            self._render()

    def result_rules(self) -> list[dict[str, Any]]:
        return [dict(rule) for rule in self._rules]


class DetailsDialog(QDialog):
    def __init__(self, cfg: dict[str, Any], current_symbol: str | None = None, parent: QWidget | None = None,
                 on_check_symbol: Callable[[str], None] | None = None, tray_app: Any = None):
        super().__init__(parent)
        self.setWindowIcon(_tray_icon("idle"))
        self.cfg = cfg
        self._on_check_symbol = on_check_symbol
        self._tray_app = tray_app
        self._current_symbol = ""
        self._followup_history: dict[str, list[tuple[str, str]]] = {}
        self._followup_thread: FollowupWorker | None = None
        self._followup_signals = FollowupSignals(self)
        self._followup_signals.done.connect(self._on_followup_done)
        self.check_status: dict[str, str] = {}
        self._status_since: dict[str, datetime] = {}
        self._check_icon = QIcon.fromTheme("view-refresh")
        if self._check_icon.isNull():
            self._check_icon = self.style().standardIcon(QStyle.StandardPixmap.SP_BrowserReload)
        self.setWindowTitle("Tech Watch Tray - Details")
        self._was_shown = False
        d_size = self.cfg.get("details_size")
        if (
            isinstance(d_size, list)
            and len(d_size) == 2
            and all(isinstance(v, int) and v >= 100 for v in d_size)
        ):
            self.resize(d_size[0], d_size[1])
        else:
            self.resize(940, 660)
        d_pos = self.cfg.get("details_pos")
        if (
            isinstance(d_pos, list)
            and len(d_pos) == 2
            and all(isinstance(v, int) for v in d_pos)
        ):
            self.move(d_pos[0], d_pos[1])
        if self.cfg.get("details_maximized"):
            self.setWindowState(Qt.WindowState.WindowMaximized)
        layout = QVBoxLayout(self)

        self.tabs = QTabWidget()
        self.overview_table = QTableWidget(0, 5)
        self.overview_table.setHorizontalHeaderLabels(["Check", "Symbol", "Verdict", "Checked", "Summary"])
        self.overview_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.overview_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.overview_table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.overview_table.verticalHeader().setVisible(False)
        self.overview_table.setWordWrap(False)
        self.overview_table.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.overview_table.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        header = self.overview_table.horizontalHeader()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
        self.overview_table.cellDoubleClicked.connect(self._open_symbol_from_overview)
        self.overview_table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.overview_table.customContextMenuRequested.connect(self._overview_context_menu)
        self.tabs.addTab(self.overview_table, "Overview")

        add_page = QWidget()
        add_layout = QVBoxLayout(add_page)
        add_hint = QLabel(
            "Daily Yahoo Finance technicals. ADD requires an intact uptrend, constructive RSI, "
            "positive MACD, price at or above SMA20, and no falling-knife flags. Informational only."
        )
        add_hint.setWordWrap(True)
        add_hint.setStyleSheet("QLabel { padding: 4px 6px; color: palette(mid); }")
        add_layout.addWidget(add_hint)
        self.add_table = QTableWidget(0, 10)
        self.add_table.setHorizontalHeaderLabels(
            ["Check", "Symbol", "Price", "Chg %", "Add?", "Trend", "RSI", "MACD", "Checked", "Why"]
        )
        self.add_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.add_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.add_table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.add_table.verticalHeader().setVisible(False)
        self.add_table.setWordWrap(False)
        self.add_table.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.add_table.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        add_header = self.add_table.horizontalHeader()
        add_header.setStretchLastSection(False)
        for col in range(9):
            add_header.setSectionResizeMode(col, QHeaderView.ResizeMode.ResizeToContents)
        add_header.setSectionResizeMode(9, QHeaderView.ResizeMode.Stretch)
        self.add_table.cellDoubleClicked.connect(self._open_symbol_from_add_capital)
        add_layout.addWidget(self.add_table, 1)
        self.tabs.addTab(add_page, "Add capital")

        symbol_page = QWidget()
        symbol_layout = QVBoxLayout(symbol_page)
        nav = QHBoxLayout()
        nav.addWidget(QLabel("Security:"))
        self.symbol_box = QComboBox()
        self.symbols = [str(s).strip().upper() for s in cfg.get("symbols", []) if str(s).strip()]
        for s in self.symbols:
            self.symbol_box.addItem(s)
        nav.addWidget(self.symbol_box, 1)
        symbol_layout.addLayout(nav)
        self.detail_tabs = QTabWidget()
        self.summary_box = QPlainTextEdit()
        self.summary_box.setReadOnly(True)
        response_page = QWidget()
        response_layout = QVBoxLayout(response_page)
        self.response_box = QPlainTextEdit()
        self.response_box.setReadOnly(True)
        response_layout.addWidget(self.response_box, 2)
        self.followup_box = QPlainTextEdit()
        self.followup_box.setReadOnly(True)
        self.followup_box.setPlaceholderText("Ask a follow-up question about this AI response.")
        response_layout.addWidget(self.followup_box, 1)
        followup_row = QHBoxLayout()
        self.followup_input = QLineEdit()
        self._followup_hint = "e.g. Which level should I watch before adding?"
        self.followup_input.setPlaceholderText(self._followup_hint)
        self.followup_input.installEventFilter(self)
        self.followup_send = QPushButton("Ask")
        self.followup_input.returnPressed.connect(self._send_followup)
        self.followup_send.clicked.connect(self._send_followup)
        followup_row.addWidget(self.followup_input, 1)
        followup_row.addWidget(self.followup_send)
        response_layout.addLayout(followup_row)
        self.detail_tabs.addTab(self.summary_box, "Summary")
        self.detail_tabs.addTab(response_page, "AI response")
        symbol_layout.addWidget(self.detail_tabs)
        self.tabs.addTab(symbol_page, "Security details")

        # Keep the selected security in sync across both tables and the details combo.
        self._syncing_selection = False
        self.overview_table.itemSelectionChanged.connect(
            lambda: self._on_table_selection_changed(self.overview_table)
        )
        self.add_table.itemSelectionChanged.connect(
            lambda: self._on_table_selection_changed(self.add_table)
        )

        # Show app DEBUG records in the logs tab without enabling third-party DEBUG noise.
        logging.getLogger("tech_watch").setLevel(logging.DEBUG)
        levels = None
        saved_levels = self.cfg.get("log_levels")
        if isinstance(saved_levels, list):
            levels = [getattr(logging, str(name).upper(), None) for name in saved_levels]
            levels = [level for level in levels if isinstance(level, int)]
        follow = None
        for key in ("log_follow", "follow_logs", "terminal_follow", "follow", "follow_log"):
            value = self.cfg.get(key)
            if isinstance(value, bool):
                follow = value
                break
        self.terminal = TerminalPanel(levels, follow=follow)
        self.terminal.load_recent_logs()
        self.terminal.levelsChanged.connect(self._on_levels_changed)
        self.terminal.followChanged.connect(self._on_levels_changed)
        self.splitter = QSplitter(Qt.Orientation.Vertical)
        self.splitter.addWidget(self.tabs)
        self.splitter.addWidget(self.terminal)
        self.splitter.setStretchFactor(0, 1)
        self.splitter.setStretchFactor(1, 0)
        self.splitter.setChildrenCollapsible(False)
        sizes = self.cfg.get("terminal_split")
        if not (isinstance(sizes, list) and len(sizes) == 2 and all(isinstance(s, int) and s >= 0 for s in sizes)) or sum(sizes) <= 0:
            sizes = [450, 150]
        self.splitter.setSizes(sizes)
        layout.addWidget(self.splitter, 1)

        self.status_label = QLabel("Ready")
        self.status_label.setWordWrap(True)
        self.status_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.status_label.setStyleSheet("QLabel { padding: 4px 6px; color: palette(mid); }")
        layout.addWidget(self.status_label)

        self._status_timer = QTimer(self)
        self._status_timer.setInterval(1000)
        self._status_timer.timeout.connect(self._tick_status)
        self.finished.connect(lambda _: self._status_timer.stop())

        self._log_emitter = LogEmitter(self)
        self._log_emitter.message.connect(self.terminal.append_log)
        self._log_handler = QtLogHandler(self._log_emitter)
        self._log_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
        logging.getLogger().addHandler(self._log_handler)
        self.finished.connect(self._cleanup_terminal)
        self.destroyed.connect(self._detach_log_handler)

        self._ui_save_timer = QTimer(self)
        self._ui_save_timer.setSingleShot(True)
        self._ui_save_timer.setInterval(400)
        self._ui_save_timer.timeout.connect(self._save_ui_settings)
        self.splitter.splitterMoved.connect(lambda *_: self._ui_save_timer.start())

        self._build_menu_bar(layout)
        self.symbol_box.currentTextChanged.connect(self._load_symbol)
        self._refresh_overview()
        if current_symbol and current_symbol in self.symbols:
            self.symbol_box.setCurrentText(current_symbol)
            self.tabs.setCurrentIndex(2)
        elif self.symbols:
            self._load_symbol(self.symbols[0])

    def _build_menu_bar(self, layout: QVBoxLayout) -> None:
        bar = QMenuBar(self)
        layout.setMenuBar(bar)
        self._menu_bar = bar

        file_menu = bar.addMenu("&File")
        close_act = file_menu.addAction("&Close")
        close_act.setShortcut(QKeySequence.StandardKey.Close)
        close_act.triggered.connect(self.close)
        quit_act = file_menu.addAction("&Quit")
        quit_act.setShortcut(QKeySequence.StandardKey.Quit)
        quit_slot = getattr(getattr(self._tray_app, "app", None), "quit", None)
        quit_act.setEnabled(quit_slot is not None)
        if quit_slot is not None:
            quit_act.triggered.connect(quit_slot)

        edit_menu = bar.addMenu("&Edit")
        copy_act = edit_menu.addAction("&Copy")
        copy_act.setShortcut(QKeySequence.StandardKey.Copy)
        copy_act.triggered.connect(self._copy_selection)
        select_all_act = edit_menu.addAction("Select &All")
        select_all_act.setShortcut(QKeySequence.StandardKey.SelectAll)
        select_all_act.triggered.connect(self._select_all_text)

        view_menu = bar.addMenu("&View")
        overview_act = view_menu.addAction("&Overview")
        overview_act.setShortcut(QKeySequence("Ctrl+1"))
        overview_act.triggered.connect(lambda: self.tabs.setCurrentIndex(0))
        add_act = view_menu.addAction("Add &capital")
        add_act.setShortcut(QKeySequence("Ctrl+2"))
        add_act.triggered.connect(lambda: self.tabs.setCurrentIndex(1))
        details_act = view_menu.addAction("Security &details")
        details_act.setShortcut(QKeySequence("Ctrl+3"))
        details_act.triggered.connect(lambda: self.tabs.setCurrentIndex(2))
        view_menu.addSeparator()
        self._terminal_action = view_menu.addAction("&Terminal panel")
        self._terminal_action.setCheckable(True)
        self._terminal_action.setChecked(bool(self.cfg.get("terminal_visible", True)))
        self._terminal_action.setShortcut(QKeySequence("Ctrl+`"))
        self._terminal_action.toggled.connect(self._toggle_terminal)
        self.terminal.setVisible(self._terminal_action.isChecked())

        tools_menu = bar.addMenu("&Tools")
        self._check_all_action = self._add_tray_action(tools_menu, "Check all &now", "run_daily_check", "F5")
        self._cancel_action = self._add_tray_action(tools_menu, "&Cancel check", "cancel_check")
        tools_menu.addSeparator()
        self._manage_action = self._add_tray_action(tools_menu, "&Manage securities...", "manage_symbols")
        self._add_tray_action(tools_menu, "&Settings...", "show_settings", QKeySequence("Ctrl+,"))
        self._add_tray_action(tools_menu, "TSX &Screener...", "show_screener")
        tools_menu.addSeparator()
        self._add_tray_action(tools_menu, "Open &config file location", "show_config_location")
        self._add_tray_action(tools_menu, "Open &log file", "show_log_location")

        help_menu = bar.addMenu("&Help")
        about_act = help_menu.addAction("&About")
        about_act.triggered.connect(self._show_about)

        self._sync_menu_actions()

    def _add_tray_action(
        self,
        menu: QMenu,
        text: str,
        method: str,
        shortcut: QKeySequence | str | None = None,
    ) -> QAction:
        act = menu.addAction(text)
        if shortcut is not None:
            act.setShortcut(shortcut)
        slot = getattr(self._tray_app, method, None) if self._tray_app is not None else None
        act.setEnabled(slot is not None)
        if slot is not None:
            act.triggered.connect(slot)
        return act

    def _focused_text_widget(self) -> QLineEdit | QPlainTextEdit | None:
        widget = QApplication.focusWidget()
        return widget if isinstance(widget, (QLineEdit, QPlainTextEdit)) else None

    def _copy_selection(self) -> None:
        widget = self._focused_text_widget()
        if widget is not None:
            widget.copy()

    def _select_all_text(self) -> None:
        widget = self._focused_text_widget()
        if widget is not None:
            widget.selectAll()

    def _sync_menu_actions(self) -> None:
        if self._tray_app is None:
            return
        busy = bool(self.check_status)
        self._check_all_action.setEnabled(not busy)
        self._cancel_action.setEnabled(busy)
        self._manage_action.setEnabled(not busy)

    def _ensure_on_screen(self) -> None:
        if self.isMaximized():
            return
        screens = QApplication.screens()
        if not screens:
            return
        frame = self.frameGeometry()
        if not any(s.availableGeometry().intersects(frame) for s in screens):
            primary = QApplication.primaryScreen()
            if primary is not None:
                avail = primary.availableGeometry()
                if not avail.isEmpty():
                    self.move(avail.center() - self.rect().center())

    def showEvent(self, event: Any) -> None:
        super().showEvent(event)
        self._was_shown = True
        if self.cfg.get("details_maximized") and not self.isMaximized():
            self.showMaximized()
        elif not self.isMaximized():
            self._ensure_on_screen()

    def changeEvent(self, event: Any) -> None:
        super().changeEvent(event)
        if event.type() == QEvent.Type.WindowStateChange:
            if getattr(self, "_was_shown", False) and hasattr(self, "_ui_save_timer"):
                self._ui_save_timer.start()

    def moveEvent(self, event: Any) -> None:
        super().moveEvent(event)
        if getattr(self, "_was_shown", False) and hasattr(self, "_ui_save_timer"):
            self._ui_save_timer.start()

    def resizeEvent(self, event: Any) -> None:
        super().resizeEvent(event)
        if getattr(self, "_was_shown", False) and hasattr(self, "_ui_save_timer"):
            self._ui_save_timer.start()

    def _toggle_terminal(self, visible: bool) -> None:
        self.terminal.setVisible(visible)
        self._save_ui_settings()

    def _on_levels_changed(self, _levels: list[int]) -> None:
        self._save_ui_settings()

    def _save_ui_settings(self) -> None:
        if hasattr(self, "_ui_save_timer"):
            self._ui_save_timer.stop()
        if not self.terminal.isHidden():
            sizes = self.splitter.sizes()
            if sum(sizes) > 0:
                self.cfg["terminal_split"] = sizes
        else:
            sizes = self.cfg.get("terminal_split")
        visible = self._terminal_action.isChecked()
        levels = [logging.getLevelName(level) for level in self.terminal.enabled_levels()]
        self.cfg["log_levels"] = levels
        follow = bool(getattr(self.terminal, "_follow", True))
        for key in ("log_follow", "follow_logs", "terminal_follow", "follow", "follow_log"):
            self.cfg[key] = follow
        self.cfg["terminal_visible"] = visible
        if getattr(self, "_was_shown", False) or self.isVisible():
            maximized = self.isMaximized()
            self.cfg["details_maximized"] = maximized
            if not maximized:
                if self.width() >= 100 and self.height() >= 100:
                    self.cfg["details_size"] = [self.width(), self.height()]
                    self.cfg["details_pos"] = [self.x(), self.y()]
            elif "details_size" not in self.cfg:
                normal = self.normalGeometry()
                if normal.isValid() and normal.width() >= 100 and normal.height() >= 100:
                    self.cfg["details_size"] = [normal.width(), normal.height()]
                    self.cfg["details_pos"] = [normal.x(), normal.y()]
        tray = self._tray_app
        save = getattr(tray, "_save", None)
        if save is not None:
            if isinstance(getattr(tray, "cfg", None), dict):
                if sizes is not None and sum(sizes) > 0:
                    tray.cfg["terminal_split"] = sizes
                tray.cfg["log_levels"] = levels
                for key in ("log_follow", "follow_logs", "terminal_follow", "follow", "follow_log"):
                    tray.cfg[key] = follow
                tray.cfg["terminal_visible"] = visible
                if "details_size" in self.cfg:
                    tray.cfg["details_size"] = list(self.cfg["details_size"])
                if "details_pos" in self.cfg and self.cfg["details_pos"] is not None:
                    tray.cfg["details_pos"] = list(self.cfg["details_pos"])
                if "details_maximized" in self.cfg:
                    tray.cfg["details_maximized"] = self.cfg["details_maximized"]
            save()

    def _detach_log_handler(self, *_args: Any) -> None:
        root = logging.getLogger()
        if self._log_handler in root.handlers:
            root.removeHandler(self._log_handler)
        self._log_handler.close()

    def _cleanup_terminal(self, *_args: Any) -> None:
        if getattr(self, "_cleaned", False):
            return
        self._cleaned = True
        try:
            self._log_emitter.message.disconnect(self.terminal.append_log)
        except (TypeError, RuntimeError):
            pass
        self._save_ui_settings()
        self.terminal.shutdown()
        self._detach_log_handler()

    def done(self, r: int) -> None:
        self._save_ui_settings()
        super().done(r)

    def closeEvent(self, event: Any) -> None:
        self._save_ui_settings()
        self._cleanup_terminal()
        super().closeEvent(event)

    def _show_about(self) -> None:
        from . import __version__

        QMessageBox.about(
            self,
            "About Tech Watch Tray",
            f"Tech Watch Tray {__version__}\n\n"
            "KDE/Plasma tray app that checks security technicals via a configurable AI CLI.",
        )

    def update_data(self, cfg: dict[str, Any], symbol: str | None = None) -> None:
        self.cfg = cfg
        current = symbol or self.symbol_box.currentText()
        self.symbols = [str(s).strip().upper() for s in cfg.get("symbols", []) if str(s).strip()]
        self.symbol_box.blockSignals(True)
        self.symbol_box.clear()
        for s in self.symbols:
            self.symbol_box.addItem(s)
        self.symbol_box.blockSignals(False)
        self._refresh_overview()
        if current in self.symbols:
            self.symbol_box.setCurrentText(current)
            self._load_symbol(current)
        elif self.symbols:
            self.symbol_box.setCurrentIndex(0)
            self._load_symbol(self.symbols[0])
        else:
            self.summary_box.setPlainText("No securities configured.")
            self.response_box.setPlainText("")
            self._set_followup_enabled(False)
        self._update_status_bar()
        if symbol:
            self.tabs.setCurrentIndex(2)

    def _fmt_time(self, ts: str | None) -> str:
        if not ts:
            return "never"
        try:
            dt = datetime.fromisoformat(ts)
            return dt.strftime("%Y-%m-%d %H:%M")
        except Exception:
            return ts

    def set_check_status(
        self,
        status: dict[str, str] | None,
        status_since: dict[str, datetime] | None = None,
    ) -> None:
        previous = self.check_status
        self.check_status = dict(status or {})
        now = datetime.now()
        if status_since is None:
            for sym, st in self.check_status.items():
                if previous.get(sym) != st or sym not in self._status_since:
                    self._status_since[sym] = now
        else:
            self._status_since = dict(status_since)
        for sym in list(self._status_since):
            if sym not in self.check_status:
                del self._status_since[sym]
        if any(st not in {"pending", "queued"} for st in self.check_status.values()):
            self._status_timer.start()
        else:
            self._status_timer.stop()
        self._refresh_overview()
        self._update_status_bar()
        self._sync_menu_actions()
        current = self.symbol_box.currentText().strip().upper()
        if current:
            self._load_symbol(current)

    def _elapsed_label(self, symbol: str) -> str:
        return _fmt_elapsed(self._status_since.get(symbol))

    def _updating_label(self, symbol: str) -> str:
        elapsed = self._elapsed_label(symbol)
        return f"UPDATING {elapsed}" if elapsed else "UPDATING…"

    def _tick_status(self) -> None:
        active = {sym: st for sym, st in self.check_status.items() if st not in {"pending", "queued"}}
        if not active:
            self._status_timer.stop()
            self._update_status_bar()
            return
        for row, symbol in enumerate(self.symbols):
            if row >= self.overview_table.rowCount():
                break
            if symbol not in active:
                continue
            verdict_item = self.overview_table.item(row, 2)
            summary_item = self.overview_table.item(row, 4)
            if verdict_item is not None:
                verdict_item.setText(self._updating_label(symbol))
                elapsed = self._elapsed_label(symbol)
                verdict_item.setToolTip(
                    f"Status: {active[symbol]}\nElapsed: {elapsed or '0s'}\n"
                    "Use the tray menu's 'Cancel check' if this is taking too long."
                )
            if summary_item is not None:
                summary_item.setText(active[symbol])
                summary_item.setToolTip(active[symbol])
        self._update_status_bar()

    def _update_status_bar(self) -> None:
        status = self.check_status
        if not status:
            self.status_label.setText("Ready")
            return
        active = {sym: st for sym, st in status.items() if st not in {"pending", "queued"}}
        if not active:
            self.status_label.setText("Checking — waiting for next security…")
            return
        parts = []
        for sym in self.symbols:
            st = active.get(sym)
            if st:
                elapsed = self._elapsed_label(sym)
                parts.append(f"{sym}: {st} ({elapsed})" if elapsed else f"{sym}: {st}")
        # include any active symbols not in the current symbol list
        for sym, st in active.items():
            if sym not in self.symbols:
                elapsed = self._elapsed_label(sym)
                parts.append(f"{sym}: {st} ({elapsed})" if elapsed else f"{sym}: {st}")
        self.status_label.setText("Checking — " + " | ".join(parts))

    def _refresh_overview(self) -> None:
        results = self.cfg.get("last_results") if isinstance(self.cfg.get("last_results"), dict) else {}
        can_update_in_place = (
            self.overview_table.rowCount() == len(self.symbols)
            and all(
                self.overview_table.item(i, 1) is not None
                and self.overview_table.item(i, 1).text() == sym
                for i, sym in enumerate(self.symbols)
            )
        )
        self.overview_table.setUpdatesEnabled(False)
        try:
            if not can_update_in_place:
                self.overview_table.setRowCount(0)
            for row, symbol in enumerate(self.symbols):
                data = results.get(symbol) or {}
                verdict = str(data.get("verdict") or "—")
                checked = self._fmt_time(data.get("checked_at"))
                summary = str(data.get("summary") or "")
                status = self.check_status.get(symbol)
                if status in {"pending", "queued"}:
                    verdict = "QUEUED" if status == "queued" else "PENDING"
                    summary = summary or "Queued for update…"
                elif status:
                    verdict = self._updating_label(symbol)
                    summary = str(status) or "Check in progress…"

                if not can_update_in_place:
                    self.overview_table.insertRow(row)
                    check_btn = QPushButton()
                    check_btn.setFixedSize(26, 26)
                    check_btn.setIcon(self._check_icon)
                    check_btn.setIconSize(QSize(16, 16))
                    check_btn.setFlat(True)
                    # Focusable cell widgets get focus on tab show and reselect row 0.
                    check_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
                    check_btn.setCursor(Qt.CursorShape.PointingHandCursor)
                    check_btn.clicked.connect(lambda _checked=False, s=symbol: self._check_symbol(s))
                    self.overview_table.setCellWidget(row, 0, check_btn)
                    for col in range(1, 5):
                        self.overview_table.setItem(row, col, QTableWidgetItem())
                else:
                    check_btn = self.overview_table.cellWidget(row, 0)

                if check_btn is not None:
                    check_btn.setEnabled(status is None)
                    check_btn.setToolTip(
                        f"Check technicals for {symbol}"
                        if status is None
                        else f"Check already in progress for {symbol}"
                    )

                sym_item = self.overview_table.item(row, 1)
                verdict_item = self.overview_table.item(row, 2)
                checked_item = self.overview_table.item(row, 3)
                summary_item = self.overview_table.item(row, 4)

                sym_item.setText(symbol)
                verdict_item.setText(verdict)
                checked_item.setText(checked)
                summary_item.setText(summary)

                base_font = self.overview_table.font()
                italic_font = self.overview_table.font()
                italic_font.setItalic(True)

                sym_item.setFont(italic_font if status else base_font)
                verdict_item.setFont(italic_font if status else base_font)
                checked_item.setFont(base_font)
                summary_item.setFont(base_font)

                v_up = verdict.upper()
                if v_up == "BUY":
                    verdict_item.setForeground(Qt.GlobalColor.darkGreen)
                elif v_up in {"ERROR", "SELL"}:
                    verdict_item.setForeground(Qt.GlobalColor.darkRed)
                elif v_up == "WAIT":
                    verdict_item.setForeground(Qt.GlobalColor.darkYellow)
                elif v_up.startswith("UPDATING"):
                    verdict_item.setForeground(QColor(61, 174, 233))
                elif v_up in {"PENDING", "QUEUED"}:
                    verdict_item.setForeground(Qt.GlobalColor.gray)
                else:
                    verdict_item.setData(Qt.ItemDataRole.ForegroundRole, None)

                if status and status != "pending":
                    elapsed = self._elapsed_label(symbol)
                    verdict_item.setToolTip(
                        f"Status: {status}\nElapsed: {elapsed or '0s'}\n"
                        "Use the tray menu's 'Cancel check' if this is taking too long."
                    )
                else:
                    verdict_item.setToolTip("")

                summary_item.setToolTip(summary if summary else "")
        finally:
            self.overview_table.setUpdatesEnabled(True)
        self._refresh_add_capital()

    def _refresh_add_capital(self) -> None:
        results = self.cfg.get("last_results") if isinstance(self.cfg.get("last_results"), dict) else {}
        table = self.add_table
        can_update_in_place = (
            table.rowCount() == len(self.symbols)
            and all(
                table.item(i, 1) is not None
                and table.item(i, 1).text() == sym
                for i, sym in enumerate(self.symbols)
            )
        )
        table.setUpdatesEnabled(False)
        try:
            if not can_update_in_place:
                table.setRowCount(0)
            for row, symbol in enumerate(self.symbols):
                data = results.get(symbol) or {}
                gate = data.get("add_capital") if isinstance(data.get("add_capital"), dict) else {}
                metrics = gate.get("metrics") if isinstance(gate.get("metrics"), dict) else {}
                error = str(gate.get("error") or "")
                verdict = str(gate.get("verdict") or "").upper()
                reasons = gate.get("reasons") if isinstance(gate.get("reasons"), list) else []
                why = str(reasons[0]) if reasons else error or ("No technical check yet." if not gate else "")

                price = gate.get("price")
                price_s = f"{price:,.2f}" if isinstance(price, (int, float)) else "—"
                chg = gate.get("change_pct")
                chg_s = f"{chg:+.2f}%" if isinstance(chg, (int, float)) else "—"
                trend_raw = str(metrics.get("trend") or "").lower()
                trend_s = {"up": "Up", "weak": "Weak", "down": "Down"}.get(trend_raw, "—")
                rsi = metrics.get("rsi14")
                rsi_s = f"{rsi:.1f}" if isinstance(rsi, (int, float)) else "—"
                mh = metrics.get("macd_hist")
                macd_s = "—" if not isinstance(mh, (int, float)) else ("Positive" if mh > 0 else "Negative")
                add_s = verdict if verdict in {"ADD", "WAIT"} else "—"
                checked_s = self._fmt_time(gate.get("checked_at")) if gate else "never"
                status = self.check_status.get(symbol)
                if status in {"pending", "queued"}:
                    add_s = "QUEUED" if status == "queued" else "PENDING"
                elif status:
                    add_s = "UPDATING…"

                if not can_update_in_place:
                    table.insertRow(row)
                    check_btn = QPushButton()
                    check_btn.setFixedSize(26, 26)
                    check_btn.setIcon(self._check_icon)
                    check_btn.setIconSize(QSize(16, 16))
                    check_btn.setFlat(True)
                    # Focusable cell widgets get focus on tab show and reselect row 0.
                    check_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
                    check_btn.setCursor(Qt.CursorShape.PointingHandCursor)
                    check_btn.clicked.connect(lambda _checked=False, s=symbol: self._check_symbol(s))
                    table.setCellWidget(row, 0, check_btn)
                    for col in range(1, 10):
                        table.setItem(row, col, QTableWidgetItem())
                else:
                    check_btn = table.cellWidget(row, 0)

                if check_btn is not None:
                    check_btn.setEnabled(status is None)
                    check_btn.setToolTip(
                        f"Check technicals for {symbol}"
                        if status is None
                        else f"Check already in progress for {symbol}"
                    )

                values = [symbol, price_s, chg_s, add_s, trend_s, rsi_s, macd_s, checked_s, why]
                for col, text in enumerate(values, start=1):
                    item = table.item(row, col)
                    if item is None:
                        item = QTableWidgetItem()
                        table.setItem(row, col, item)
                    item.setText(text)
                    item.setFont(table.font())
                    item.setData(Qt.ItemDataRole.ForegroundRole, None)
                    item.setToolTip("\n".join(str(r) for r in reasons) if reasons else error)
                sym_item = table.item(row, 1)
                if status:
                    italic_font = table.font()
                    italic_font.setItalic(True)
                    sym_item.setFont(italic_font)
                add_item = table.item(row, 4)
                if add_s == "ADD":
                    add_item.setForeground(Qt.GlobalColor.darkGreen)
                elif add_s == "WAIT":
                    add_item.setForeground(Qt.GlobalColor.darkYellow)
                else:
                    add_item.setForeground(Qt.GlobalColor.gray)
        finally:
            table.setUpdatesEnabled(True)

    def _check_symbol(self, symbol: str) -> None:
        if symbol in self.check_status:
            return
        if self._on_check_symbol is not None:
            self._on_check_symbol(symbol)

    def _open_symbol_from_overview(self, row: int, _col: int) -> None:
        item = self.overview_table.item(row, 1)
        if not item:
            return
        symbol = item.text().strip().upper()
        if symbol:
            self.symbol_box.setCurrentText(symbol)
            self.tabs.setCurrentIndex(2)

    def _overview_context_menu(self, pos) -> None:
        row = self.overview_table.rowAt(pos.y())
        item = self.overview_table.item(row, 1) if row >= 0 else None
        if item is None:
            return
        symbol = item.text().strip().upper()
        if not symbol:
            return
        menu = QMenu(self)
        entry_action = menu.addAction("Entry conditions...")
        entry_action.triggered.connect(lambda: self._edit_entry_rules(symbol))
        menu.exec(self.overview_table.viewport().mapToGlobal(pos))

    def _edit_entry_rules(self, symbol: str) -> None:
        rules_by_symbol = self.cfg.get("entry_rules")
        rules = rules_by_symbol.get(symbol, []) if isinstance(rules_by_symbol, dict) else []
        dlg = EntryRulesDialog(symbol, rules, self)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        result = dlg.result_rules()
        if not isinstance(rules_by_symbol, dict):
            rules_by_symbol = {}
            self.cfg["entry_rules"] = rules_by_symbol
        if result:
            rules_by_symbol[symbol] = result
        else:
            rules_by_symbol.pop(symbol, None)
        tray = self._tray_app
        if tray is not None:
            if isinstance(getattr(tray, "cfg", None), dict):
                tray.cfg["entry_rules"] = copy.deepcopy(rules_by_symbol)
            save = getattr(tray, "_save", None)
            if save is not None:
                save()
        results = self.cfg.get("last_results")
        if isinstance(results, dict) and isinstance(results.get(symbol), dict):
            results[symbol].pop("entry_checks", None)
        self._load_symbol(symbol)
        log.info("Saved %d entry condition(s) for %s", len(result), symbol)

    def _open_symbol_from_add_capital(self, row: int, _col: int) -> None:
        item = self.add_table.item(row, 1)
        if not item:
            return
        symbol = item.text().strip().upper()
        if symbol:
            self.symbol_box.setCurrentText(symbol)
            self.tabs.setCurrentIndex(2)

    def _selected_symbol(self, table: QTableWidget) -> str:
        row = table.currentRow()
        item = table.item(row, 1) if row >= 0 else None
        return item.text().strip().upper() if item is not None else ""

    def _on_table_selection_changed(self, table: QTableWidget) -> None:
        if self._syncing_selection:
            return
        symbol = self._selected_symbol(table)
        if symbol:
            self.symbol_box.setCurrentText(symbol)

    def _select_symbol_rows(self, symbol: str) -> None:
        if not symbol or self._syncing_selection:
            return
        self._syncing_selection = True
        try:
            for table in (self.overview_table, self.add_table):
                if self._selected_symbol(table) == symbol:
                    continue
                for row in range(table.rowCount()):
                    item = table.item(row, 1)
                    if item is not None and item.text().strip().upper() == symbol:
                        table.selectRow(row)
                        break
        finally:
            self._syncing_selection = False

    def _load_symbol(self, symbol: str) -> None:
        symbol = (symbol or "").strip().upper()
        if symbol != self._current_symbol:
            self._current_symbol = symbol
            self._render_followups()
        self._select_symbol_rows(symbol)
        results = self.cfg.get("last_results") if isinstance(self.cfg.get("last_results"), dict) else {}
        data = results.get(symbol) or {}
        if not data:
            self.summary_box.setPlainText(f"Symbol: {symbol}\n\nNo analysis yet. Run 'Check all now' from the tray menu.")
            self.response_box.setPlainText("")
            self._set_followup_enabled(False)
            return
        verdict = data.get("verdict", "—")
        summary = data.get("summary", "")
        checked = self._fmt_time(data.get("checked_at"))
        error = data.get("error") or ""
        full = data.get("full_text") or ""
        gate = data.get("add_capital") if isinstance(data.get("add_capital"), dict) else {}
        add_text = ""
        if gate.get("error"):
            add_text = f"Add capital: unavailable ({gate['error']})\n"
        elif gate.get("verdict"):
            price = gate.get("price")
            add_text = f"Add capital: {gate['verdict']}"
            if isinstance(price, (int, float)):
                add_text += f" @ {price:,.2f}"
            add_text += "\n"
        checks = data.get("entry_checks") if isinstance(data.get("entry_checks"), dict) else {}
        entry_text = ""
        if checks:
            if checks.get("sell"):
                status = "exit signal"
            else:
                status = "met" if checks.get("passed") else "not met"
            lines = [str(line) for line in (checks.get("lines") or []) if str(line).strip()]
            entry_text = f"Entry conditions: {status}\n" + "".join(f"  {line}\n" for line in lines)
            if lines:
                entry_text += "\n"
        else:
            rules_by_symbol = self.cfg.get("entry_rules")
            rules = rules_by_symbol.get(symbol) if isinstance(rules_by_symbol, dict) else None
            active = [
                rule for rule in rules
                if isinstance(rule, dict) and rule.get("enabled") is not False
            ] if isinstance(rules, list) else []
            if active:
                rows = "".join(f"  {_entry_rule_text(rule, symbol)}\n" for rule in active)
                entry_text = f"Entry conditions: pending next check\n{rows}\n"
        text = (
            f"Symbol: {symbol}\n"
            f"Verdict: {verdict}\n"
            f"{add_text}"
            f"{entry_text}"
            f"Checked: {checked}\n\n"
            f"Summary:\n{summary}\n"
        )
        if error:
            text += f"\nError:\n{error}\n"
        self.summary_box.setPlainText(text)
        self.response_box.setPlainText(full)
        self._set_followup_enabled(bool(full))

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:
        if obj is self.followup_input and event.type() in (
            QEvent.Type.FocusIn,
            QEvent.Type.FocusOut,
        ):
            # Hide the hint while the field has the cursor, restore it when empty.
            focused = event.type() == QEvent.Type.FocusIn
            self.followup_input.setPlaceholderText("" if focused else self._followup_hint)
        return super().eventFilter(obj, event)

    def _set_followup_enabled(self, enabled: bool) -> None:
        can_ask = enabled and self._followup_thread is None
        self.followup_input.setEnabled(can_ask)
        self.followup_send.setEnabled(can_ask)

    def _render_followups(self) -> None:
        history = self._followup_history.get(self._current_symbol, [])
        lines = []
        for question, answer in history:
            lines += [f"You: {question}", f"AI: {answer}", ""]
        self.followup_box.setPlainText("\n".join(lines).rstrip())
        self.followup_box.moveCursor(QTextCursor.MoveOperation.End)

    def _send_followup(self) -> None:
        question = self.followup_input.text().strip()
        if not question or self._followup_thread is not None:
            return
        response = self.response_box.toPlainText().strip()
        if not self._current_symbol or not response:
            self.followup_box.setPlainText("No AI response available to ask about yet.")
            return
        self.followup_input.clear()
        self._set_followup_enabled(False)
        self.followup_send.setText("Asking…")
        self._followup_thread = FollowupWorker(
            self._current_symbol,
            response,
            question,
            self._followup_history.get(self._current_symbol, []),
            self.cfg,
            self._followup_signals,
        )
        self._followup_thread.start()

    def _on_followup_done(self, symbol: str, question: str, answer: str, ok: bool) -> None:
        self._followup_thread = None
        self.followup_send.setText("Ask")
        self._set_followup_enabled(bool(self.response_box.toPlainText().strip()))
        if ok:
            self._followup_history.setdefault(symbol, []).append((question, answer))
            if symbol == self._current_symbol:
                self._render_followups()
        elif symbol == self._current_symbol:
            self.followup_box.appendPlainText(f"You: {question}\nAI: {answer}")
        self.followup_input.setFocus()


class SettingsDialog(QDialog):
    def __init__(self, cfg: dict[str, Any], parent: QWidget | None = None):
        super().__init__(parent)
        self.setWindowIcon(_tray_icon("idle"))
        self.setWindowTitle("Tech Watch Tray - Settings")
        self.resize(760, 720)
        self._cfg = cfg

        root = QVBoxLayout(self)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        root.addWidget(scroll)
        body = QWidget()
        scroll.setWidget(body)
        layout = QVBoxLayout(body)

        general = QGroupBox("General")
        gform = QFormLayout(general)
        self.symbols_edit = QLineEdit(", ".join(str(s) for s in cfg.get("symbols", []) if str(s).strip()))
        self.symbols_edit.setPlaceholderText("e.g. CGL.TO, HURA.TO, XIC.TO")
        gform.addRow("Symbols (comma-separated):", self.symbols_edit)
        self.interval = QSpinBox()
        self.interval.setRange(1, 168)
        self.interval.setValue(coerce_int(cfg.get("check_interval_hours"), 24, 1, 168))
        gform.addRow("Check interval (hours):", self.interval)
        self.startup_mode = QComboBox()
        self.startup_mode.addItem("Only when due (recommended)", "due")
        self.startup_mode.addItem("Always check on startup", "always")
        self.startup_mode.addItem("Never check on startup", "never")
        cur_start = str(cfg.get("check_on_startup") or "due").strip().lower()
        idx = self.startup_mode.findData(cur_start)
        if idx >= 0:
            self.startup_mode.setCurrentIndex(idx)
        gform.addRow("On startup:", self.startup_mode)
        self.notify_on = QLineEdit(", ".join(str(v).upper() for v in (cfg.get("notify_on") or ["BUY"])))
        self.notify_on.setPlaceholderText("BUY, WAIT, HOLD, SELL")
        gform.addRow("Notify on verdicts:", self.notify_on)
        layout.addWidget(general)

        ai_cfg = cfg.get("ai") if isinstance(cfg.get("ai"), dict) else {}
        ai = QGroupBox("AI command / fallbacks")
        aform = QFormLayout(ai)
        cmd = ai_cfg.get("command") or ["gemini", "-p", "{prompt}"]
        try:
            cmd_s = shlex.join([str(x) for x in cmd])
        except Exception:
            cmd_s = 'gemini -p "{prompt}"'
        self.ai_command = QLineEdit(cmd_s)
        self.ai_command.setPlaceholderText('agy -p {prompt}  (use {prompt}, optional {symbol})')
        aform.addRow("Primary command:", self.ai_command)
        self.ai_timeout = QSpinBox()
        self.ai_timeout.setRange(10, 3600)
        self.ai_timeout.setValue(coerce_int(ai_cfg.get("timeout_seconds"), 180, 10, 3600))
        aform.addRow("Primary timeout (s):", self.ai_timeout)
        agy_models = ai_cfg.get("agy_fallback_models") if isinstance(ai_cfg.get("agy_fallback_models"), list) else []
        self.agy_models = QLineEdit(", ".join(str(m).strip() for m in agy_models if str(m).strip()))
        self.agy_models.setPlaceholderText("gpt-oss-120b-medium, claude-sonnet-4-6, ...")
        aform.addRow("agy fallback models:", self.agy_models)
        self.fallback_quota = QCheckBox("Use fallbacks on quota/rate/auth/resource errors")
        self.fallback_quota.setChecked(bool(ai_cfg.get("fallback_on_quota", True)))
        aform.addRow("", self.fallback_quota)
        self.ollama_command = QLineEdit(str(ai_cfg.get("ollama_command") or "ollama"))
        aform.addRow("Ollama command:", self.ollama_command)
        self.ollama_model = QLineEdit(str(ai_cfg.get("ollama_model") or "llama3.2:1b"))
        aform.addRow("Ollama model:", self.ollama_model)
        self.ollama_timeout = QSpinBox()
        self.ollama_timeout.setRange(10, 3600)
        self.ollama_timeout.setValue(coerce_int(ai_cfg.get("ollama_timeout_seconds"), 180, 10, 3600))
        aform.addRow("Ollama timeout (s):", self.ollama_timeout)
        layout.addWidget(ai)

        prompt = QGroupBox("Prompt template")
        pbox = QVBoxLayout(prompt)
        pbox.addWidget(QLabel("Use {symbol} placeholder. Include VERDICT: BUY|WAIT|HOLD|SELL and SUMMARY: lines for parsing."))
        self.prompt = QPlainTextEdit()
        self.prompt.setPlainText(str(cfg.get("query_template") or ""))
        self.prompt.setMinimumHeight(180)
        pbox.addWidget(self.prompt)
        layout.addWidget(prompt)

        path = QLabel(f"Config file: {config_path()}")
        path.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        path.setWordWrap(True)
        layout.addWidget(path)
        layout.addStretch(1)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self._accept)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)

    def _accept(self) -> None:
        try:
            parts = shlex.split(self.ai_command.text().strip())
        except Exception as e:
            QMessageBox.warning(self, "Settings", f"Could not parse primary command: {e}")
            return
        if not parts:
            QMessageBox.warning(self, "Settings", "Primary AI command cannot be empty.")
            return
        if not any("{prompt}" in p for p in parts):
            parts.append("{prompt}")
        symbols = []
        for s in self.symbols_edit.text().split(","):
            sym = s.strip().upper()
            if sym and sym not in symbols:
                symbols.append(sym)
        notify = []
        for v in self.notify_on.text().split(","):
            vv = v.strip().upper()
            if vv and vv not in notify:
                notify.append(vv)
        agy_models = []
        for m in self.agy_models.text().split(","):
            mm = m.strip()
            if mm and mm not in agy_models:
                agy_models.append(mm)
        template = self.prompt.toPlainText().strip()
        if "{symbol}" not in template:
            QMessageBox.warning(self, "Settings", "Prompt template must include {symbol}.")
            return
        self._cfg["symbols"] = symbols
        self._cfg["check_interval_hours"] = int(self.interval.value())
        self._cfg["check_on_startup"] = self.startup_mode.currentData() or "due"
        self._cfg["notify_on"] = notify or ["BUY"]
        self._cfg["query_template"] = template
        ai = self._cfg.setdefault("ai", {})
        ai["command"] = parts
        ai["timeout_seconds"] = int(self.ai_timeout.value())
        ai["agy_fallback_models"] = agy_models
        ai["fallback_on_quota"] = bool(self.fallback_quota.isChecked())
        ai["ollama_command"] = self.ollama_command.text().strip() or "ollama"
        ai["ollama_model"] = self.ollama_model.text().strip() or "llama3.2:1b"
        ai["ollama_timeout_seconds"] = int(self.ollama_timeout.value())
        self.accept()

    def result_config(self) -> dict[str, Any]:
        ai = self._cfg.get("ai") if isinstance(self._cfg.get("ai"), dict) else {}
        return {
            "symbols": list(self._cfg.get("symbols") or []),
            "check_interval_hours": self._cfg.get("check_interval_hours"),
            "check_on_startup": self._cfg.get("check_on_startup"),
            "notify_on": list(self._cfg.get("notify_on") or []),
            "query_template": self._cfg.get("query_template"),
            "ai": copy.deepcopy(ai),
        }


class ScreenerDialog(QDialog):
    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setWindowIcon(_tray_icon("idle"))
        self.setWindowTitle("Tech Watch Tray - TSX Screener")
        self.resize(980, 620)
        self._thread: ScreenerWorker | None = None
        self._signals: ScreenerSignals | None = None
        self._hits: list[dict[str, Any]] = []
        self._closing = False

        layout = QVBoxLayout(self)
        controls = QHBoxLayout()
        controls.addWidget(QLabel("Universe:"))
        self.mode = QComboBox()
        self.mode.addItem("TSX Composite (faster)", "tsx_composite")
        self.mode.addItem("TSX directory sample (broader, slower)", "tsx_directory")
        controls.addWidget(self.mode)
        controls.addWidget(QLabel("Min score:"))
        self.min_score = QSpinBox()
        self.min_score.setRange(1, 100)
        self.min_score.setValue(55)
        controls.addWidget(self.min_score)
        controls.addWidget(QLabel("Max symbols:"))
        self.limit = QSpinBox()
        self.limit.setRange(0, 5000)
        self.limit.setSingleStep(25)
        self.limit.setSpecialValueText("No limit")
        self.limit.setValue(221)
        self.limit.setToolTip("0 = no limit (TSX directory can be very large/slow)")
        controls.addWidget(self.limit)
        self.run_btn = QPushButton("Scan")
        controls.addWidget(self.run_btn)
        self.cancel_btn = QPushButton("Cancel")
        self.cancel_btn.setEnabled(False)
        controls.addWidget(self.cancel_btn)
        controls.addStretch(1)
        layout.addLayout(controls)

        self.status = QLabel("Scans TSX symbols using technicals (RSI/MACD/SMAs/volume). Not financial advice; verify before trading.")
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        layout.addWidget(self.progress)

        self.table = QTableWidget(0, 8)
        self.table.setHorizontalHeaderLabels(["Symbol", "Score", "Verdict", "Risk", "Price", "Chg %", "Div %", "Reasons"])
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.table.verticalHeader().setVisible(False)
        self.table.setWordWrap(False)
        self.table.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.table.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        th = self.table.horizontalHeader()
        th.setStretchLastSection(False)
        for i in range(8):
            th.setSectionResizeMode(i, QHeaderView.ResizeMode.ResizeToContents)
        layout.addWidget(self.table)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(self.reject)
        buttons.accepted.connect(self.accept)
        layout.addWidget(buttons)

        self.run_btn.clicked.connect(self.start_scan)
        self.cancel_btn.clicked.connect(self._cancel_scan)

    def start_scan(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._closing = False
        self.run_btn.setEnabled(False)
        self.cancel_btn.setEnabled(True)
        self._hits = []
        self.table.setRowCount(0)
        self.progress.setValue(0)
        self.status.setText("Loading TSX universe…")
        signals = ScreenerSignals()
        signals.progress.connect(self.on_progress)
        signals.done.connect(self.on_done)
        signals.error.connect(self.on_error)
        self._signals = signals
        self._thread = ScreenerWorker(self.mode.currentData(), int(self.min_score.value()), int(self.limit.value()), signals)
        self._thread.start()

    def on_progress(self, done: int, total: int, symbol: str) -> None:
        pct = int((done / total) * 100) if total else 0
        self.progress.setValue(max(0, min(100, pct)))
        self.status.setText(f"Scanning {done}/{total}: {symbol}")

    def on_done(self, payload: object) -> None:
        if self._closing:
            return
        self._thread = None
        self.run_btn.setEnabled(True)
        self.cancel_btn.setEnabled(False)
        self.progress.setValue(100)
        if not isinstance(payload, dict):
            self.status.setText("Scan finished.")
            return
        self._hits = payload.get("hits") or []
        top = payload.get("top") or []
        scanned = payload.get("scanned") or 0
        cancelled = bool(payload.get("cancelled"))
        min_score = payload.get("min_score") or self.min_score.value()
        errors = payload.get("errors") or []
        show = self._hits if self._hits else top
        if cancelled:
            text = f"Scan cancelled after {scanned} symbols."
        elif self._hits:
            text = f"Scanned {scanned} symbols. Found {len(self._hits)} match(es) with score >= {min_score}."
        else:
            text = f"Scanned {scanned} symbols. No symbols met score >= {min_score}; showing top {len(show)} by technical score (market may have few strong setups now)."
        if errors:
            text += f" {len(errors)} data error(s); hover for details."
            self.status.setToolTip("\n".join(str(e) for e in errors))
        else:
            self.status.setToolTip("")
        self.status.setText(text)
        for hit in show:
            row = self.table.rowCount()
            self.table.insertRow(row)
            reasons = "; ".join(hit.get("reasons") or [])
            div = hit.get("dividend_yield_pct")
            risk = hit.get("risk")
            risk_label = hit.get("risk_label") or ""
            risk_text = "" if risk is None else f"{risk_label} ({risk})"
            vals = [
                str(hit.get("symbol") or ""),
                str(hit.get("score") or ""),
                str(hit.get("verdict") or ""),
                risk_text,
                "" if hit.get("price") is None else str(hit.get("price")),
                "" if hit.get("change_pct") is None else f"{hit.get('change_pct')}%",
                "" if div is None else f"{div}%",
                reasons,
            ]
            for col, val in enumerate(vals):
                item = QTableWidgetItem(val)
                if col == 2 and val == "SCREAMING BUY":
                    item.setForeground(Qt.GlobalColor.darkGreen)
                if col == 3 and risk is not None:
                    rr = (hit.get("metrics") or {}).get("risk_reasons") or []
                    tip = f"Risk {risk_label} ({risk}/100, technical heuristic)\n" + ("\n".join(f"- {r}" for r in rr) if rr else "- no major technical risk flags detected")
                    item.setToolTip(tip)
                    if risk >= 75:
                        item.setForeground(Qt.GlobalColor.darkRed)
                    elif risk >= 55:
                        item.setForeground(QColor(180, 120, 0))
                    elif risk < 35:
                        item.setForeground(Qt.GlobalColor.darkGreen)
                if not self._hits and col in (0, 1, 2):
                    item.setForeground(Qt.GlobalColor.gray)
                if col == 7:
                    item.setToolTip(reasons)
                self.table.setItem(row, col, item)

    def on_error(self, msg: str) -> None:
        if self._closing:
            return
        self._thread = None
        self.run_btn.setEnabled(True)
        self.cancel_btn.setEnabled(False)
        self.progress.setValue(0)
        self.status.setText(f"Scan failed: {msg}")
        QMessageBox.warning(self, "Tech Watch Tray - TSX Screener", msg)

    def _cancel_scan(self) -> None:
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.cancel()
            self.status.setText("Cancelling scan…")
        self.cancel_btn.setEnabled(False)

    def _detach_signals(self) -> None:
        signals = self._signals
        if signals is None:
            return
        for signal, slot in (
            (signals.progress, self.on_progress),
            (signals.done, self.on_done),
            (signals.error, self.on_error),
        ):
            try:
                signal.disconnect(slot)
            except (TypeError, RuntimeError):
                pass
        self._signals = None

    def reject(self) -> None:
        self._closing = True
        self._cancel_scan()
        self._detach_signals()
        super().reject()

    def closeEvent(self, event: Any) -> None:
        self._closing = True
        self._cancel_scan()
        self._detach_signals()
        super().closeEvent(event)


class TrayApp(QObject):
    def __init__(self, app: QApplication):
        super().__init__()
        self.app = app
        self.cfg = load_config()
        self.check_in_progress = False
        self._last_notified: dict[str, str] = {}
        self._active_thread: AnalysisWorker | None = None
        self._details_dialog: DetailsDialog | None = None
        self._screener_dialog: ScreenerDialog | None = None
        self._settings_dialog: SettingsDialog | None = None
        self._check_status: dict[str, str] = {}
        self._status_since: dict[str, datetime] = {}
        self._check_queue: list[str] = []
        self._check_started_at: datetime | None = None
        self._check_generation = 0
        self._busy_angle = 0
        self._busy_base_icon: QIcon | None = None

        self.tray = QSystemTrayIcon(self._icon_for_state("idle"))
        self.tray.setToolTip("Tech Watch Tray: idle")
        self.menu = QMenu()
        self.tray.setContextMenu(self.menu)
        self.tray.activated.connect(self._on_activated)

        self.timer = QTimer(self)
        self.timer.timeout.connect(self.run_daily_check)
        self._apply_timer()

        self.busy_timer = QTimer(self)
        self.busy_timer.setInterval(120)
        self.busy_timer.timeout.connect(self._animate_busy_icon)

        self._rebuild_menu()
        self.tray.show()

        # Delay first automatic run slightly so tray/session settles.
        QTimer.singleShot(15_000, self.run_daily_check_if_due)

        about_to_quit = getattr(self.app, "aboutToQuit", None)
        if about_to_quit is not None and hasattr(about_to_quit, "connect"):
            about_to_quit.connect(self._on_about_to_quit)

    def _on_about_to_quit(self) -> None:
        if self._details_dialog is not None:
            self._details_dialog._save_ui_settings()
            self._details_dialog.close()

    def _icon_for_state(self, state: str) -> QIcon:
        return _tray_icon(state)

    def _busy_pixmap(self, angle: int) -> QPixmap:
        base = self._busy_base_icon or self._icon_for_state("checking")
        size = 64
        pm = base.pixmap(size, size)
        if pm.isNull():
            pm = _tray_icon_pixmap("checking", size)
        out = QPixmap(pm.size())
        out.fill(Qt.GlobalColor.transparent)
        p = QPainter(out)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.drawPixmap(0, 0, pm)
        width = max(2, size // 14)
        pen = QPen(QColor(236, 240, 241, 235))
        pen.setWidth(width)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        p.setPen(pen)
        inset = width + max(1, size // 20)
        rect = out.rect().adjusted(inset, inset, -inset, -inset)
        start = (-angle % 360) * 16
        p.drawArc(rect, start, 110 * 16)
        p.end()
        return out

    def _animate_busy_icon(self) -> None:
        if not self.check_in_progress:
            return
        self._busy_angle = (self._busy_angle + 30) % 360
        self.tray.setIcon(QIcon(self._busy_pixmap(self._busy_angle)))
        self.tray.setToolTip(self._checking_tooltip())

    def _start_busy_indicator(self) -> None:
        self._busy_angle = 0
        # Never inherit the green BUY icon while a check is running.
        self._busy_base_icon = self._icon_for_state("checking")
        self._animate_busy_icon()
        if not self.busy_timer.isActive():
            self.busy_timer.start()

    def _stop_busy_indicator(self) -> None:
        if self.busy_timer.isActive():
            self.busy_timer.stop()

    def _save(self) -> bool:
        try:
            save_config(self.cfg)
            return True
        except OSError as e:
            log.error("Could not save config: %s", e)
            self.tray.showMessage(
                "Tech Watch Tray",
                f"Could not save settings: {e}",
                QSystemTrayIcon.MessageIcon.Warning,
                10000,
            )
            return False

    def _apply_timer(self) -> None:
        hours = max(1, int(self.cfg.get("check_interval_hours") or 24))
        self.timer.start(hours * 60 * 60 * 1000)

    def _results(self) -> dict[str, Any]:
        res = self.cfg.get("last_results")
        return res if isinstance(res, dict) else {}

    def _rebuild_menu(self) -> None:
        self.menu.clear()

        header = QAction("Check all now", self.menu)
        header.triggered.connect(self.run_daily_check)
        header.setEnabled(not self.check_in_progress)
        self.menu.addAction(header)

        if self.check_in_progress:
            cancel_act = QAction("Cancel check", self.menu)
            cancel_act.triggered.connect(self.cancel_check)
            self.menu.addAction(cancel_act)

        manage_act = QAction("Manage securities...", self.menu)
        manage_act.triggered.connect(self.manage_symbols)
        manage_act.setEnabled(not self.check_in_progress)
        self.menu.addAction(manage_act)

        settings_act = QAction("Settings...", self.menu)
        settings_act.triggered.connect(self.show_settings)
        self.menu.addAction(settings_act)

        scan_act = QAction("TSX Screener...", self.menu)
        scan_act.triggered.connect(self.show_screener)
        self.menu.addAction(scan_act)

        config_act = QAction("Open config file location", self.menu)
        config_act.triggered.connect(self.show_config_location)
        self.menu.addAction(config_act)

        self.menu.addSeparator()

        quit_act = QAction("Quit", self.menu)
        quit_act.triggered.connect(self.app.quit)
        self.menu.addAction(quit_act)

        self._update_tray_state()

    def check_single_symbol(self, symbol: str) -> None:
        symbols = [str(s).strip().upper() for s in self.cfg.get("symbols", []) if str(s).strip()]
        if not symbols:
            self.tray.showMessage(
                "Tech Watch Tray",
                "No securities configured. Use 'Manage securities...' to add symbols.",
                QSystemTrayIcon.MessageIcon.Information,
                8000,
            )
            return
        if symbol not in symbols:
            self.tray.showMessage(
                "Tech Watch Tray",
                f"Symbol {symbol} is not in the configured securities list.",
                QSystemTrayIcon.MessageIcon.Warning,
                5000,
            )
            return
        if self.check_in_progress:
            if symbol in self._check_status:
                return
            log.info("Queueing single symbol check for %s", symbol)
            self._check_queue.append(symbol)
            self._check_status[symbol] = "queued"
            self._status_since[symbol] = datetime.now()
            self._sync_details_status()
            return
        log.info("Starting single symbol check for %s", symbol)
        self.check_in_progress = True
        self._check_started_at = datetime.now()
        self._check_generation += 1
        generation = self._check_generation
        self._check_status = {symbol: "pending"}
        self._status_since = {symbol: self._check_started_at}
        self._update_tray_state()
        self._rebuild_menu()
        self._start_busy_indicator()
        log.info("Starting check for %s", symbol)
        self.tray.showMessage(
            "Tech Watch Tray",
            f"Checking technicals for: {symbol}",
            QSystemTrayIcon.MessageIcon.Information,
            5000,
        )
        signals = WorkerSignals()
        signals.progress.connect(lambda s, st, g=generation: self._on_progress(s, st, g))
        signals.result.connect(lambda r, g=generation: self._on_result(r, g))
        signals.finished.connect(lambda g=generation: self._on_finished(g))
        thread = AnalysisWorker([symbol], self.cfg, signals)
        self._active_thread = thread
        self._sync_details_status()
        self._refresh_details_data()
        thread.start()
        QTimer.singleShot(
            _watchdog_delay_ms(self.cfg, 1),
            lambda g=generation: self._check_watchdog(g),
        )

    def _checking_tooltip(self) -> str:
        elapsed = _fmt_elapsed(self._check_started_at)
        suffix = f" ({elapsed})" if elapsed else ""
        return f"Tech Watch Tray: checking AI…{suffix}"

    def _update_tray_state(self) -> None:
        if self.check_in_progress or self._check_status:
            if not self.busy_timer.isActive():
                self._busy_base_icon = self._icon_for_state("checking")
                self.tray.setIcon(self._busy_base_icon)
            self.tray.setToolTip(self._checking_tooltip())
            return

        self._stop_busy_indicator()
        results = self._results()
        buy = False
        error = False
        lines = []
        for symbol in self.cfg.get("symbols", []):
            data = results.get(symbol) or {}
            verdict = str(data.get("verdict") or "—").upper()
            if verdict == "BUY":
                buy = True
            if verdict == "ERROR":
                error = True
            lines.append(f"{symbol}: {verdict} @ {_fmt_time(data.get('checked_at'))}")

        state = "error" if error else "alert" if buy else "idle" if not lines else "ok"
        self.tray.setIcon(self._icon_for_state(state))
        tip = "Tech Watch Tray\n" + ("\n".join(lines) if lines else "No securities configured")
        self.tray.setToolTip(tip[:1024])

    def _on_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (QSystemTrayIcon.ActivationReason.Trigger, QSystemTrayIcon.ActivationReason.DoubleClick):
            dlg = self._details_dialog
            if dlg is not None and dlg.isVisible():
                dlg.close()
                return
            if not self.cfg.get("symbols"):
                self.manage_symbols()
                return
            self.show_details(None)

    def _schedule_next_check(self) -> None:
        hours = max(1, int(self.cfg.get("check_interval_hours") or 24))
        self.timer.start(hours * 60 * 60 * 1000)

    def run_daily_check_if_due(self) -> None:
        due, wait_hours = startup_check(self.cfg, self._results(), datetime.now().astimezone())
        if due:
            self.run_daily_check()
            return
        # Not due yet (e.g. app restarted): schedule next auto-check for the remaining interval.
        self.timer.start(int(wait_hours * 60 * 60 * 1000))

    def run_daily_check(self) -> None:
        if self.check_in_progress:
            return
        symbols = [str(s).strip().upper() for s in self.cfg.get("symbols", []) if str(s).strip()]
        if not symbols:
            self.tray.showMessage(
                "Tech Watch Tray",
                "No securities configured. Use 'Manage securities...' to add symbols.",
                QSystemTrayIcon.MessageIcon.Information,
                8000,
            )
            return
        self.check_in_progress = True
        self._check_started_at = datetime.now()
        self._check_generation += 1
        generation = self._check_generation
        self._check_status = {symbol: "pending" for symbol in symbols}
        self._status_since = {symbol: self._check_started_at for symbol in symbols}
        self._update_tray_state()
        self._rebuild_menu()
        self._start_busy_indicator()
        self.tray.showMessage(
            "Tech Watch Tray",
            f"Checking technicals for: {', '.join(symbols)}",
            QSystemTrayIcon.MessageIcon.Information,
            5000,
        )
        signals = WorkerSignals()
        signals.progress.connect(lambda s, st, g=generation: self._on_progress(s, st, g))
        signals.result.connect(lambda r, g=generation: self._on_result(r, g))
        signals.finished.connect(lambda g=generation: self._on_finished(g))
        thread = AnalysisWorker(symbols, self.cfg, signals)
        self._active_thread = thread
        self._sync_details_status()
        self._refresh_details_data()
        thread.start()
        self._schedule_next_check()
        # Failsafe: don't leave UI stuck if a worker misbehaves (includes agy model retries + Ollama fallback).
        QTimer.singleShot(
            _watchdog_delay_ms(self.cfg, len(symbols)),
            lambda g=generation: self._check_watchdog(g),
        )

    def _sync_details_status(self) -> None:
        dlg = self._details_dialog
        if dlg is not None and dlg.isVisible():
            dlg.set_check_status(self._check_status, self._status_since)

    def _refresh_details_data(self) -> None:
        dlg = self._details_dialog
        if dlg is not None and dlg.isVisible():
            dlg.update_data(self.cfg)

    def _on_progress(self, symbol: str, status: str, generation: int | None = None) -> None:
        if generation is not None and generation != self._check_generation:
            return
        if symbol:
            previous = self._check_status.get(symbol)
            if previous == "pending" and status != "pending":
                self._status_since[symbol] = datetime.now()
            elif symbol not in self._status_since:
                self._status_since[symbol] = datetime.now()
            self._check_status[symbol] = status
        self._sync_details_status()

    def _on_result(self, result_obj: object, generation: int | None = None) -> None:
        if generation is not None and generation != self._check_generation:
            log.info(
                "Ignoring stale result for %s from check generation %s (current %s)",
                getattr(result_obj, "symbol", "?"),
                generation,
                self._check_generation,
            )
            return
        if not isinstance(result_obj, AnalysisResult):
            return
        results = self._results()
        previous = results.get(result_obj.symbol)
        if not isinstance(previous, dict):
            previous = {}
        raw_verdict = (result_obj.verdict or "").upper()
        verdict, summary, buy_streak = confirm_buy(previous, raw_verdict, result_obj.summary)
        verdict, summary = apply_entry_rules(verdict, summary, result_obj.entry_checks, buy_streak)
        if verdict != raw_verdict:
            log.info("%s: %s", result_obj.symbol, summary)
        result_obj.verdict = verdict
        result_obj.summary = summary
        entry = result_obj.to_dict()
        entry["raw_verdict"] = raw_verdict
        entry["buy_streak"] = buy_streak
        results[result_obj.symbol] = entry
        self.cfg["last_results"] = results
        self._check_status.pop(result_obj.symbol, None)
        self._status_since.pop(result_obj.symbol, None)
        self._save()
        self._rebuild_menu()
        self._refresh_details_data()
        self._sync_details_status()

        notify_on = {str(v).upper() for v in (self.cfg.get("notify_on") or ["BUY"])}
        verdict = (result_obj.verdict or "").upper()
        notify_key = f"{result_obj.symbol}:{verdict}:{result_obj.checked_at[:10]}"
        first_alert = verdict in notify_on and self._last_notified.get(result_obj.symbol) != notify_key
        gate = result_obj.add_capital if isinstance(result_obj.add_capital, dict) else {}
        gate_verdict = str(gate.get("verdict") or "").upper()
        gate_key = f"{result_obj.symbol}:add-capital"
        gate_notify_key = f"{result_obj.checked_at[:10]}:{gate_verdict}"
        gate_alert = gate_verdict == "ADD" and self._last_notified.get(gate_key) != gate_notify_key
        if result_obj.ok and first_alert:
            self._last_notified[result_obj.symbol] = notify_key
            message = f"Verdict: {verdict}\n{result_obj.summary}"
            if gate_alert:
                self._last_notified[gate_key] = gate_notify_key
                message += "\n\n" + _add_capital_text(gate)
            self.tray.showMessage(
                f"Tech Watch Tray: {result_obj.symbol}",
                message,
                QSystemTrayIcon.MessageIcon.Warning if verdict == "BUY" else QSystemTrayIcon.MessageIcon.Information,
                15000,
            )
        elif not result_obj.ok:
            msg = result_obj.summary or result_obj.error or "Check failed"
            if result_obj.error and result_obj.error not in msg and "IneligibleTierError" not in msg:
                msg = f"{msg}\n{(result_obj.error[:180] + '…') if len(result_obj.error) > 180 else result_obj.error}"
            self.tray.showMessage(
                f"Tech Watch Tray: {result_obj.symbol}",
                f"Check failed: {msg}",
                QSystemTrayIcon.MessageIcon.Critical,
                15000,
            )
        elif gate_alert:
            self._last_notified[gate_key] = gate_notify_key
            self.tray.showMessage(
                f"Tech Watch Tray: {result_obj.symbol}",
                _add_capital_text(gate),
                QSystemTrayIcon.MessageIcon.Information,
                15000,
            )

    def _on_finished(self, generation: int | None = None) -> None:
        if generation is not None and generation != self._check_generation:
            return
        self.check_in_progress = False
        self._active_thread = None
        self._check_status = {}
        self._status_since = {}
        self._check_started_at = None
        while self._check_queue:
            next_symbol = self._check_queue.pop(0)
            remaining = list(self._check_queue)
            self.check_single_symbol(next_symbol)
            if self.check_in_progress:
                for symbol in remaining:
                    self._check_status[symbol] = "queued"
                    self._status_since[symbol] = datetime.now()
                self._sync_details_status()
                return
        self._rebuild_menu()
        self._refresh_details_data()
        self._sync_details_status()

    def _check_watchdog(self, generation: int | None = None) -> None:
        if generation is not None and generation != self._check_generation:
            return
        if not self.check_in_progress:
            return
        t = self._active_thread
        alive = t is not None and t.is_alive()
        if alive and hasattr(t, "cancel"):
            t.cancel()
            log.warning("Cancelling stalled check worker after watchdog timeout")
        self._check_generation += 1
        self.check_in_progress = False
        self._active_thread = None
        self._check_status = {}
        self._status_since = {}
        self._check_started_at = None
        self._check_queue.clear()
        self._rebuild_menu()
        self._refresh_details_data()
        self._sync_details_status()
        msg = (
            "Check state was reset after a stalled check (worker is still running; cancellation requested)."
            if alive
            else "Check state was reset after a stalled check."
        )
        self.tray.showMessage("Tech Watch Tray", msg, QSystemTrayIcon.MessageIcon.Warning, 8000)

    def cancel_check(self) -> None:
        t = self._active_thread
        if t is not None and hasattr(t, "cancel"):
            self._check_queue.clear()
            for symbol in [s for s, st in self._check_status.items() if st == "queued"]:
                self._check_status.pop(symbol, None)
                self._status_since.pop(symbol, None)
            self._sync_details_status()
            t.cancel()
            self.tray.showMessage(
                "Tech Watch Tray",
                "Cancelling the current check…",
                QSystemTrayIcon.MessageIcon.Information,
                5000,
            )

    def manage_symbols(self) -> None:
        dlg = ManageSymbolsDialog(self.cfg, None)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self.cfg = dlg.apply()
            self._save()
            self._apply_timer()
            self._rebuild_menu()
            self._refresh_details_data()
            self._sync_details_status()

    def _details_closed(self) -> None:
        self._details_dialog = None

    def show_details(self, symbol: str | None = None) -> None:
        self.cfg = load_config()  # reflect latest saved results/command changes
        dlg = self._details_dialog
        if dlg is not None and dlg.isVisible():
            dlg.update_data(self.cfg, symbol)
            dlg.set_check_status(self._check_status, self._status_since)
            if self.cfg.get("details_maximized") and not dlg.isMaximized():
                dlg.showMaximized()
            else:
                dlg.show()
            dlg.raise_()
            dlg.activateWindow()
            return
        dlg = DetailsDialog(self.cfg, symbol, None, self.check_single_symbol, self)
        dlg.set_check_status(self._check_status, self._status_since)
        self._details_dialog = dlg
        dlg.finished.connect(self._details_closed)
        if self.cfg.get("details_maximized"):
            dlg.showMaximized()
        else:
            dlg.show()
        dlg.raise_()
        dlg.activateWindow()

    def show_config_location(self) -> None:
        path = str(config_path())
        self.tray.showMessage("Tech Watch Tray config", path, QSystemTrayIcon.MessageIcon.Information, 10000)

    def show_settings(self) -> None:
        dlg = self._settings_dialog
        if dlg is not None and dlg.isVisible():
            dlg.show()
            dlg.raise_()
            dlg.activateWindow()
            return
        self.cfg = load_config()
        dlg = SettingsDialog(copy.deepcopy(self.cfg), None)
        self._settings_dialog = dlg

        def _finished(code: int) -> None:
            self._settings_dialog = None
            if code == QDialog.DialogCode.Accepted:
                # Merge only editable fields so results/geometry written while
                # the dialog was open are not lost.
                self.cfg.update(dlg.result_config())
                saved = self._save()
                self._apply_timer()
                self._rebuild_menu()
                self._refresh_details_data()
                self._sync_details_status()
                if saved:
                    self.tray.showMessage(
                        "Tech Watch Tray",
                        "Settings saved. Restart is not required; new checks will use them.",
                        QSystemTrayIcon.MessageIcon.Information,
                        7000,
                    )

        dlg.finished.connect(_finished)
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()

    def show_screener(self) -> None:
        dlg = self._screener_dialog
        if dlg is not None and dlg.isVisible():
            dlg.show()
            dlg.raise_()
            dlg.activateWindow()
            return
        dlg = ScreenerDialog(None)
        self._screener_dialog = dlg
        dlg.finished.connect(lambda *_: setattr(self, "_screener_dialog", None))
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()

    def show_log_location(self) -> None:
        path = log_path()
        log.info("Opening log file %s", path)
        if path.exists():
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))
            return
        self.tray.showMessage(
            "Tech Watch Tray log",
            f"Log file will appear at {path}",
            QSystemTrayIcon.MessageIcon.Information,
            10000,
        )


def main(argv: list[str] | None = None) -> int:
    setup_logging()
    argv = argv if argv is not None else sys.argv
    app = QApplication(argv)
    app.setQuitOnLastWindowClosed(False)
    app.setApplicationName("Tech Watch Tray")
    app.setOrganizationName("Tech Watch Tray")
    app.setDesktopFileName(APP_ID)
    app.setWindowIcon(_tray_icon("idle"))

    if not QSystemTrayIcon.isSystemTrayAvailable():
        QMessageBox.critical(
            None,
            "Tech Watch Tray",
            "System tray is not available on this session. Start it in a Plasma/KDE tray-enabled session.",
        )
        return 1

    instance_lock = QLockFile(str(data_dir() / "tech-watch.lock"))
    if not instance_lock.tryLock(100):
        QMessageBox.information(
            None,
            "Tech Watch Tray",
            "Tech Watch Tray is already running.",
        )
        return 0

    tray_app = TrayApp(app)

    # allow Ctrl+C in terminal
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    sig_timer = QTimer()
    sig_timer.start(500)
    sig_timer.timeout.connect(lambda: None)

    if "--check-now" in argv:
        QTimer.singleShot(1000, tray_app.run_daily_check)

    return app.exec()
