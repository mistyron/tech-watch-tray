import json
import logging
import os
import time
from datetime import datetime, timedelta

import pytest
from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QApplication

# Ensure offscreen before importing widgets that may touch Qt state.
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import tech_watch.app as app_mod
import tech_watch.screener as screener_mod


@pytest.fixture(scope="session")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


@pytest.fixture(autouse=True)
def _no_live_history(monkeypatch):
    # Keep background workers offline; tests that need bars override this.
    monkeypatch.setattr(app_mod, "fetch_live_history", lambda symbol: (None, "", "live data disabled in test"))


def test_fmt_time_none():
    assert app_mod._fmt_time(None) == "never"
    assert app_mod._fmt_time("") == "never"


def test_fmt_time_formats_and_fallback():
    ts = "2024-05-06T13:14:15+00:00"
    assert app_mod._fmt_time(ts) == datetime.fromisoformat(ts).strftime("%Y-%m-%d %H:%M")
    assert app_mod._fmt_time("not-a-date") == "not-a-date"


def test_fmt_elapsed():
    now = datetime(2024, 1, 1, 12, 0, 0)
    assert app_mod._fmt_elapsed(None, now) == ""
    assert app_mod._fmt_elapsed(now - timedelta(seconds=5), now) == "5s"
    assert app_mod._fmt_elapsed(now - timedelta(seconds=75), now) == "1m 15s"
    assert app_mod._fmt_elapsed(now - timedelta(hours=2, minutes=5), now) == "2h 05m"


def test_run_daily_check_if_due_schedules_remaining_interval():
    class Timer:
        def __init__(self):
            self.started = []

        def start(self, ms):
            self.started.append(ms)

    class FakeTray:
        run_daily_check_if_due = app_mod.TrayApp.run_daily_check_if_due

        def __init__(self, age_hours):
            self.cfg = {"check_on_startup": "due", "symbols": ["A"], "check_interval_hours": 24}
            self.timer = Timer()
            self.ran = []
            self._age_hours = age_hours

        def _results(self):
            ts = (datetime.now().astimezone() - timedelta(hours=self._age_hours)).isoformat()
            return {"A": {"checked_at": ts}}

        def run_daily_check(self):
            self.ran.append(True)

    fresh = FakeTray(23)
    fresh.run_daily_check_if_due()
    assert fresh.ran == []
    assert fresh.timer.started and 0 < fresh.timer.started[0] <= 60 * 60 * 1000

    stale = FakeTray(25)
    stale.run_daily_check_if_due()
    assert stale.ran == [True]
    assert stale.timer.started == []


def test_watchdog_delay_accounts_for_fallbacks():
    cfg = {"ai": {"timeout_seconds": 10, "ollama_timeout_seconds": 20, "agy_fallback_models": ["a", "b"]}}
    per_symbol_ms = (10 * 3 + 20 + 60) * 1000
    assert app_mod._watchdog_delay_ms(cfg, 1) == per_symbol_ms
    assert app_mod._watchdog_delay_ms(cfg, 3) == per_symbol_ms * 3
    assert app_mod._watchdog_delay_ms({}, 1) == 420_000
    assert app_mod._watchdog_delay_ms({"ai": {"timeout_seconds": "bad"}}, 1) == 420_000


def test_settings_dialog_tolerates_bad_timeouts(qapp):
    dlg = app_mod.SettingsDialog({"ai": {"timeout_seconds": "2m", "ollama_timeout_seconds": 99999}})
    assert dlg.ai_timeout.value() == 180
    assert dlg.ollama_timeout.value() == 3600
    dlg.close()


def test_details_dialog_shows_elapsed_status(qapp):
    dlg = app_mod.DetailsDialog({"symbols": ["HURA.TO"], "last_results": {}})
    started = datetime.now() - timedelta(seconds=75)
    dlg.set_check_status(
        {"HURA.TO": "receiving response from agy [model]"},
        {"HURA.TO": started},
    )
    assert dlg.overview_table.item(0, 2).text().startswith("UPDATING 1m")
    assert "receiving response" in dlg.overview_table.item(0, 4).text()
    assert "1m" in dlg.status_label.text()
    dlg._status_timer.stop()
    dlg.close()


def test_details_dialog_shows_queued_status(qapp):
    dlg = app_mod.DetailsDialog({"symbols": ["A.TO"], "last_results": {}})
    dlg.set_check_status({"A.TO": "queued"}, {"A.TO": datetime.now()})
    assert dlg.overview_table.item(0, 2).text() == "QUEUED"
    assert dlg.overview_table.item(0, 4).text() == "Queued for update…"
    assert not dlg._status_timer.isActive()
    dlg.close()


def test_details_dialog_only_ticks_active_status(qapp):
    dlg = app_mod.DetailsDialog({"symbols": ["A.TO", "B.TO"], "last_results": {}})
    started = datetime.now() - timedelta(seconds=75)
    dlg.set_check_status(
        {"A.TO": "receiving response", "B.TO": "pending"},
        {"A.TO": started, "B.TO": started},
    )
    dlg._tick_status()
    assert dlg.overview_table.item(0, 2).text().startswith("UPDATING 1m")
    assert dlg.overview_table.item(1, 2).text() == "PENDING"
    assert dlg.overview_table.item(1, 4).text() == "Queued for update…"
    assert dlg.overview_table.cellWidget(0, 0).text() == ""
    assert "A.TO" in dlg.status_label.text()
    assert "B.TO" not in dlg.status_label.text()

    dlg.set_check_status(
        {"A.TO": "pending", "B.TO": "pending"},
        {"A.TO": started, "B.TO": started},
    )
    assert not dlg._status_timer.isActive()
    assert "waiting for next security" in dlg.status_label.text()
    dlg.close()


def test_details_dialog_in_place_refresh_preserves_widgets(qapp):
    dlg = app_mod.DetailsDialog({"symbols": ["A.TO", "B.TO"], "last_results": {}})
    btn_before = dlg.overview_table.cellWidget(0, 0)
    item_before = dlg.overview_table.item(0, 1)
    dlg.set_check_status({"A.TO": "checking AI"})
    btn_after = dlg.overview_table.cellWidget(0, 0)
    item_after = dlg.overview_table.item(0, 1)
    assert btn_before is btn_after
    assert item_before is item_after
    assert not btn_after.isEnabled()
    dlg._status_timer.stop()
    dlg.close()


def test_details_dialog_menu_bar_invokes_tray_actions(qapp, monkeypatch):
    calls = []

    class FakeApp:
        def quit(self):
            calls.append("quit")

    class FakeTray:
        def __init__(self):
            self.app = FakeApp()

        def run_daily_check(self):
            calls.append("check")

        def cancel_check(self):
            calls.append("cancel")

        def manage_symbols(self):
            calls.append("manage")

        def show_settings(self):
            calls.append("settings")

        def show_screener(self):
            calls.append("screener")

        def show_config_location(self):
            calls.append("config")

        def show_log_location(self):
            calls.append("log")

    monkeypatch.setattr(app_mod.QMessageBox, "about", lambda *a, **k: calls.append("about"))
    dlg = app_mod.DetailsDialog({"symbols": ["A.TO"], "last_results": {}}, tray_app=FakeTray())
    actions = {action.text().replace("&", ""): action for action in dlg.findChildren(app_mod.QAction)}

    for label in ("File", "Edit", "View", "Tools", "Help"):
        assert label in actions
    for label in (
        "Close",
        "Copy",
        "Select All",
        "Check all now",
        "Cancel check",
        "Manage securities...",
        "Settings...",
        "TSX Screener...",
        "Open config file location",
        "Open log file",
        "Quit",
        "About",
    ):
        assert label in actions

    for label in ("Check all now", "Manage securities...", "Settings...", "TSX Screener...",
                  "Open config file location", "Open log file", "Quit", "About"):
        actions[label].trigger()
    assert calls == ["check", "manage", "settings", "screener", "config", "log", "quit", "about"]

    dlg.set_check_status({"A.TO": "pending"})
    assert not actions["Check all now"].isEnabled()
    assert actions["Cancel check"].isEnabled()
    assert not actions["Manage securities..."].isEnabled()
    actions["Cancel check"].trigger()
    assert calls[-1] == "cancel"

    actions["Add capital"].trigger()
    assert dlg.tabs.currentIndex() == 1
    actions["Security details"].trigger()
    assert dlg.tabs.currentIndex() == 2
    actions["Overview"].trigger()
    assert dlg.tabs.currentIndex() == 0
    dlg.close()


def test_details_dialog_terminal_split_toggle(qapp):
    dlg = app_mod.DetailsDialog({"symbols": ["A.TO"], "last_results": {}})
    actions = {action.text().replace("&", ""): action for action in dlg.findChildren(app_mod.QAction)}
    action = actions["Terminal panel"]
    assert action.isCheckable()
    assert action.isChecked()
    assert dlg.splitter.widget(1) is dlg.terminal
    assert dlg.splitter.handle(1) is not None
    assert not dlg.terminal.isHidden()

    action.trigger()
    assert dlg.terminal.isHidden()
    action.trigger()
    assert not dlg.terminal.isHidden()
    dlg.close()


def test_details_dialog_terminal_default_size_is_quarter(qapp):
    dlg = app_mod.DetailsDialog({"symbols": ["A.TO"], "last_results": {}})
    dlg.show()
    qapp.processEvents()
    top, bottom = dlg.splitter.sizes()
    assert top > 0 and bottom > 0
    assert abs(bottom / (top + bottom) - 0.25) < 0.08
    dlg.close()


def test_details_dialog_logs_tab_receives_log_records(qapp, caplog):
    dlg = app_mod.DetailsDialog({"symbols": ["A.TO"], "last_results": {}})
    with caplog.at_level(logging.INFO):
        logging.getLogger("tech_watch.test").info("terminal log line")
    assert "terminal log line" in dlg.terminal.log_view.toPlainText()
    dlg.close()
    assert dlg._log_handler not in logging.getLogger().handlers


def test_details_dialog_logs_tab_preloads_recent_log(qapp, tmp_path, monkeypatch):
    log_file = tmp_path / "tech-watch.log"
    log_file.write_text("old line one\nold line two\n", encoding="utf-8")
    monkeypatch.setattr(app_mod, "log_path", lambda: log_file)
    dlg = app_mod.DetailsDialog({"symbols": ["A.TO"], "last_results": {}})
    text = dlg.terminal.log_view.toPlainText()
    assert "old line one" in text
    assert "old line two" in text
    dlg.close()


def test_details_dialog_log_level_checkboxes_filter_and_save(qapp):
    cfg = {"symbols": ["A.TO"], "last_results": {}}
    dlg = app_mod.DetailsDialog(cfg)
    assert all(box.isChecked() for box in dlg.terminal.checks.values())
    logging.getLogger("tech_watch.gemini").debug("debug detail")
    assert "debug detail" in dlg.terminal.log_view.toPlainText()
    dlg.terminal.checks[logging.DEBUG].setChecked(False)
    assert "debug detail" not in dlg.terminal.log_view.toPlainText()
    assert "DEBUG" not in cfg["log_levels"]
    assert "INFO" in cfg["log_levels"]
    dlg.close()


def test_details_dialog_restores_saved_log_levels(qapp):
    cfg = {"symbols": ["A.TO"], "last_results": {}, "log_levels": ["ERROR"]}
    dlg = app_mod.DetailsDialog(cfg)
    assert dlg.terminal.checks[logging.ERROR].isChecked()
    assert not dlg.terminal.checks[logging.INFO].isChecked()
    assert not dlg.terminal.checks[logging.DEBUG].isChecked()
    dlg.close()


def test_details_dialog_saves_split_size(qapp):
    cfg = {"symbols": ["A.TO"], "last_results": {}}
    dlg = app_mod.DetailsDialog(cfg)
    dlg.show()
    qapp.processEvents()
    dlg.splitter.setSizes([200, 80])
    dlg._save_ui_settings()
    assert cfg["terminal_split"] == dlg.splitter.sizes()
    dlg.close()


def test_details_dialog_restores_saved_split_size(qapp):
    cfg = {"symbols": ["A.TO"], "last_results": {}}
    first = app_mod.DetailsDialog(cfg)
    first.show()
    qapp.processEvents()
    first.splitter.setSizes([321, 123])
    qapp.processEvents()
    first._save_ui_settings()
    saved = list(cfg["terminal_split"])
    first.close()

    second = app_mod.DetailsDialog(cfg)
    second.show()
    qapp.processEvents()
    assert second.splitter.sizes() == saved
    second.close()


def test_details_dialog_saves_levels_via_tray(qapp):
    class FakeTray:
        def __init__(self):
            self.cfg = {}
            self.saved = 0

        def _save(self):
            self.saved += 1
            return True

    tray = FakeTray()
    dlg = app_mod.DetailsDialog({"symbols": ["A.TO"], "last_results": {}}, tray_app=tray)
    dlg.terminal.checks[logging.DEBUG].setChecked(False)
    assert tray.saved == 1
    assert "DEBUG" not in tray.cfg["log_levels"]
    dlg.close()


def test_details_dialog_saves_and_restores_window_size_and_position(qapp):
    cfg = {"symbols": ["A.TO"], "last_results": {}}
    first = app_mod.DetailsDialog(cfg)
    first.show()
    qapp.processEvents()
    first.resize(1020, 720)
    first.move(140, 190)
    qapp.processEvents()
    first._save_ui_settings()
    assert cfg["details_size"] == [1020, 720]
    assert cfg["details_pos"] == [140, 190]
    first.close()

    second = app_mod.DetailsDialog(cfg)
    second.show()
    qapp.processEvents()
    assert second.width() == 1020
    assert second.height() == 720
    assert second.x() == 140
    assert second.y() == 190
    second.close()


def test_details_dialog_persistence_across_app_restart(qapp, tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    config_dir = tmp_path / "tech-watch"
    config_dir.mkdir(parents=True, exist_ok=True)
    cfg_file = config_dir / "config.json"
    initial_cfg = app_mod.load_config()
    initial_cfg["symbols"] = ["A.TO"]
    app_mod.save_config(initial_cfg)

    # 1. Start TrayApp instance 1
    tray1 = app_mod.TrayApp(qapp)
    tray1.show_details()
    dlg1 = tray1._details_dialog
    assert dlg1 is not None
    dlg1.show()
    qapp.processEvents()

    # Change level checkboxes: uncheck DEBUG and INFO
    dlg1.terminal.checks[logging.DEBUG].setChecked(False)
    dlg1.terminal.checks[logging.INFO].setChecked(False)
    # Change splitter sizes
    dlg1.splitter.setSizes([350, 150])
    # Change window size and position
    dlg1.resize(1050, 750)
    dlg1.move(120, 160)
    qapp.processEvents()
    expected_split = dlg1.splitter.sizes()

    # Close the dialog
    dlg1.close()
    qapp.processEvents()
    assert tray1._details_dialog is None

    # Verify saved to disk
    saved_on_disk = json.loads(cfg_file.read_text(encoding="utf-8"))
    assert saved_on_disk["log_levels"] == ["WARNING", "ERROR"]
    assert saved_on_disk["terminal_split"] == expected_split
    assert saved_on_disk["details_size"] == [1050, 750]
    assert saved_on_disk["details_pos"] == [120, 160]

    # 2. Simulate application restart: new TrayApp loads saved config from disk
    tray2 = app_mod.TrayApp(qapp)
    tray2.show_details()
    dlg2 = tray2._details_dialog
    assert dlg2 is not None
    dlg2.show()
    qapp.processEvents()

    # Verify restored settings and geometry
    assert not dlg2.terminal.checks[logging.DEBUG].isChecked()
    assert not dlg2.terminal.checks[logging.INFO].isChecked()
    assert dlg2.terminal.checks[logging.WARNING].isChecked()
    assert dlg2.terminal.checks[logging.ERROR].isChecked()
    assert dlg2.splitter.sizes() == expected_split
    assert dlg2.width() == 1050
    assert dlg2.height() == 750
    assert dlg2.x() == 120
    assert dlg2.y() == 160
    dlg2.close()


def test_details_dialog_saves_and_restores_maximized_state(qapp, tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    config_dir = tmp_path / "tech-watch"
    config_dir.mkdir(parents=True, exist_ok=True)
    cfg_file = config_dir / "config.json"
    initial_cfg = app_mod.load_config()
    initial_cfg["symbols"] = ["A.TO"]
    app_mod.save_config(initial_cfg)

    # Start TrayApp 1, show details, maximize, and close
    tray1 = app_mod.TrayApp(qapp)
    tray1.show_details()
    dlg1 = tray1._details_dialog
    assert dlg1 is not None
    dlg1.show()
    qapp.processEvents()

    dlg1.showMaximized()
    qapp.processEvents()
    assert dlg1.isMaximized()
    dlg1.close()
    qapp.processEvents()

    saved_on_disk = json.loads(cfg_file.read_text(encoding="utf-8"))
    assert saved_on_disk["details_maximized"] is True

    # Start TrayApp 2 (simulating restart), show details, verify restored maximized
    tray2 = app_mod.TrayApp(qapp)
    tray2.show_details()
    dlg2 = tray2._details_dialog
    assert dlg2 is not None
    qapp.processEvents()
    assert dlg2.isMaximized()
    dlg2.close()


def test_details_dialog_check_button_invokes_callback(qapp):
    checked = []
    callback = checked.append
    dlg = app_mod.DetailsDialog(
        {"symbols": ["A.TO", "B.TO"], "last_results": {}},
        None,
        None,
        callback,
    )
    assert dlg._on_check_symbol is callback
    btn = dlg.overview_table.cellWidget(1, 0)
    assert btn is not None
    assert btn.text() == ""
    assert not btn.icon().isNull()
    btn.click()
    assert checked == ["B.TO"]
    dlg.close()


def test_details_dialog_disables_check_button_while_symbol_check_running(qapp):
    checked = []
    dlg = app_mod.DetailsDialog(
        {"symbols": ["A.TO", "B.TO"], "last_results": {}},
        None,
        None,
        checked.append,
    )
    dlg.set_check_status({"A.TO": "receiving response"}, {"A.TO": datetime.now()})
    btn_a = dlg.overview_table.cellWidget(0, 0)
    btn_b = dlg.overview_table.cellWidget(1, 0)
    assert not btn_a.isEnabled()
    assert btn_b.isEnabled()
    assert "already in progress" in btn_a.toolTip()
    btn_a.click()
    assert checked == []

    dlg.set_check_status({}, {})
    assert dlg.overview_table.cellWidget(0, 0).isEnabled()
    dlg.close()


def test_details_dialog_check_button_without_callback_is_safe(qapp):
    dlg = app_mod.DetailsDialog({"symbols": ["A.TO"], "last_results": {}})
    assert dlg._on_check_symbol is None
    dlg.overview_table.cellWidget(0, 0).click()
    dlg.close()


def test_details_dialog_followup_question(qapp, monkeypatch):
    monkeypatch.setattr(app_mod, "ask_followup", lambda *args, **kwargs: "Watch 42.00.")
    cfg = {
        "symbols": ["A.TO"],
        "last_results": {
            "A.TO": {
                "verdict": "WAIT",
                "summary": "wait for confirmation",
                "full_text": "VERDICT: WAIT\nSUMMARY: wait for confirmation",
            }
        },
    }
    dlg = app_mod.DetailsDialog(cfg)
    assert dlg.followup_send.isEnabled()
    dlg.followup_input.setText("Which level should I watch?")
    dlg._send_followup()
    assert dlg._followup_thread is not None
    dlg._followup_thread.join(timeout=2)
    qapp.processEvents()
    text = dlg.followup_box.toPlainText()
    assert "Which level should I watch?" in text
    assert "Watch 42.00." in text
    assert dlg.followup_send.isEnabled()
    dlg.close()


def test_details_dialog_followup_hint_clears_on_focus(qapp):
    cfg = {
        "symbols": ["A.TO"],
        "last_results": {"A.TO": {"verdict": "WAIT", "summary": "s", "full_text": "response"}},
    }
    dlg = app_mod.DetailsDialog(cfg)
    dlg.show()
    dlg.tabs.setCurrentIndex(2)
    dlg.detail_tabs.setCurrentIndex(1)
    qapp.processEvents()
    hint = dlg.followup_input.placeholderText()
    assert hint

    dlg.followup_input.setFocus()
    qapp.processEvents()
    assert dlg.followup_input.placeholderText() == ""

    dlg.symbol_box.setFocus()
    qapp.processEvents()
    assert dlg.followup_input.placeholderText() == hint
    dlg.close()


def test_details_dialog_shows_entry_conditions(qapp):
    cfg = {
        "symbols": ["QQI.TO"],
        "last_results": {
            "QQI.TO": {
                "verdict": "WAIT",
                "summary": "waiting",
                "entry_checks": {"passed": False, "lines": ["^VIX: 28.40 outside 20.00-26.00"]},
            }
        },
    }
    dlg = app_mod.DetailsDialog(cfg)
    text = dlg.summary_box.toPlainText()
    assert "Entry conditions: not met" in text
    assert "^VIX: 28.40 outside 20.00-26.00" in text
    dlg.close()


def test_details_dialog_shows_pending_entry_rules(qapp):
    cfg = {
        "symbols": ["QQI.TO"],
        "last_results": {"QQI.TO": {"verdict": "WAIT", "summary": "waiting"}},
        "entry_rules": {"QQI.TO": [{"type": "ai_verdict", "value": "BUY"}]},
    }
    dlg = app_mod.DetailsDialog(cfg)
    text = dlg.summary_box.toPlainText()
    assert "Entry conditions: pending next check" in text
    assert "AI verdict is BUY" in text
    dlg.close()


def test_details_dialog_shows_entry_exit_signal(qapp):
    cfg = {
        "symbols": ["QQI.TO"],
        "last_results": {
            "QQI.TO": {
                "verdict": "SELL",
                "summary": "exit",
                "entry_checks": {"passed": False, "sell": True, "lines": ["QQQ ... (SELL after 20d)"]},
            }
        },
    }
    dlg = app_mod.DetailsDialog(cfg)
    assert "Entry conditions: exit signal" in dlg.summary_box.toPlainText()
    dlg.close()


def test_entry_rule_dialog_sma_roundtrip(qapp):
    dlg = app_mod.EntryRuleDialog("QQI.TO")
    dlg.type_box.setCurrentIndex(dlg.type_box.findData("below_sma"))
    dlg.symbol_edit.setText("qqq")
    dlg.min_days.setValue(10)
    dlg.max_days.setValue(20)
    dlg.on_expiry.setChecked(True)
    assert dlg.result_rule() == {
        "type": "below_sma",
        "enabled": True,
        "symbol": "QQQ",
        "period": 200,
        "min_days": 10,
        "max_days": 20,
        "on_expiry": "sell",
    }
    dlg.close()


def test_entry_rule_dialog_ai_condition_has_no_symbol(qapp):
    dlg = app_mod.EntryRuleDialog("QQI.TO")
    dlg.type_box.setCurrentIndex(dlg.type_box.findData("ai_verdict"))
    assert dlg.result_rule() == {"type": "ai_verdict", "enabled": True, "value": "BUY"}
    dlg.close()


def test_entry_rules_dialog_toggles_and_removes(qapp):
    rules = [
        {"type": "ai_verdict", "value": "BUY", "enabled": True},
        {"symbol": "QQQ", "type": "below_sma", "period": 200, "min_days": 10, "max_days": 20},
    ]
    dlg = app_mod.EntryRulesDialog("QQI.TO", rules)
    assert dlg.table.rowCount() == 2
    dlg.table.item(0, 0).setCheckState(Qt.CheckState.Unchecked)
    assert dlg.result_rules()[0]["enabled"] is False
    dlg.table.selectRow(1)
    dlg.remove_rule()
    assert len(dlg.result_rules()) == 1
    dlg.close()


def test_details_dialog_edit_entry_rules_saves(monkeypatch, qapp):
    cfg = {"symbols": ["QQI.TO"], "last_results": {}}
    dlg = app_mod.DetailsDialog(cfg)

    class _FakeRulesDialog:
        def __init__(self, symbol, rules, parent):
            pass

        def exec(self):
            return app_mod.QDialog.DialogCode.Accepted

        def result_rules(self):
            return [{"type": "ai_verdict", "value": "BUY", "enabled": True}]

    monkeypatch.setattr(app_mod, "EntryRulesDialog", _FakeRulesDialog)
    dlg._edit_entry_rules("QQI.TO")
    assert cfg["entry_rules"]["QQI.TO"] == [{"type": "ai_verdict", "value": "BUY", "enabled": True}]
    dlg.close()


def test_details_dialog_followup_disabled_without_response(qapp):
    dlg = app_mod.DetailsDialog({"symbols": ["A.TO"], "last_results": {}})
    assert not dlg.followup_input.isEnabled()
    assert not dlg.followup_send.isEnabled()
    dlg.followup_input.setText("Any question?")
    dlg._send_followup()
    assert "No AI response available" in dlg.followup_box.toPlainText()
    dlg.close()


def test_show_details_wires_single_symbol_check(qapp, monkeypatch):
    monkeypatch.setattr(app_mod, "load_config", lambda: {"symbols": ["A.TO"], "last_results": {}})

    class FakeApp:
        def quit(self):
            pass

    class FakeTray:
        show_details = app_mod.TrayApp.show_details

        def __init__(self):
            self.app = FakeApp()
            self._details_dialog = None
            self._check_status = {}
            self._status_since = {}

        def check_single_symbol(self, symbol):
            pass

        def _details_closed(self):
            self._details_dialog = None

    tray = FakeTray()
    tray.show_details("A.TO")
    dlg = tray._details_dialog
    assert dlg is not None
    assert dlg._on_check_symbol == tray.check_single_symbol
    dlg.close()


def test_details_dialog_overview_double_click_opens_symbol(qapp):
    dlg = app_mod.DetailsDialog({"symbols": ["A.TO", "B.TO"], "last_results": {}})
    dlg._open_symbol_from_overview(1, 1)
    assert dlg.symbol_box.currentText() == "B.TO"
    assert dlg.tabs.currentIndex() == 2
    tabs = dlg.detail_tabs.count()
    assert tabs == 2
    dlg.close()


def test_details_dialog_selection_syncs_across_tabs(qapp):
    dlg = app_mod.DetailsDialog({"symbols": ["A.TO", "B.TO"], "last_results": {}})
    dlg.overview_table.selectRow(1)
    assert dlg.symbol_box.currentText() == "B.TO"
    assert dlg.add_table.currentRow() == 1

    dlg.tabs.setCurrentIndex(1)
    dlg.add_table.selectRow(0)
    assert dlg.symbol_box.currentText() == "A.TO"
    assert dlg.overview_table.currentRow() == 0

    dlg.symbol_box.setCurrentText("B.TO")
    assert dlg.overview_table.currentRow() == 1
    assert dlg.add_table.currentRow() == 1
    dlg.close()


def test_details_dialog_selection_survives_tab_switch(qapp):
    dlg = app_mod.DetailsDialog({"symbols": ["A.TO", "B.TO"], "last_results": {}})
    dlg.show()
    qapp.processEvents()
    # A config refresh rebuilds the table rows, which used to leave stale
    # focus on the first check button and reset the selection on tab show.
    dlg.update_data({"symbols": ["A.TO", "B.TO", "C.TO"], "last_results": {}})

    dlg.tabs.setCurrentIndex(2)
    dlg.symbol_box.setCurrentText("C.TO")
    dlg.tabs.setCurrentIndex(0)
    qapp.processEvents()

    assert dlg.symbol_box.currentText() == "C.TO"
    assert dlg.overview_table.currentRow() == 2
    assert dlg.add_table.currentRow() == 2
    dlg.close()


def test_details_dialog_summary_column_sized_to_contents(qapp):
    dlg = app_mod.DetailsDialog({"symbols": ["A.TO"], "last_results": {}})
    header = dlg.overview_table.horizontalHeader()
    for col in range(dlg.overview_table.columnCount()):
        assert header.sectionResizeMode(col) == app_mod.QHeaderView.ResizeMode.ResizeToContents
    dlg.close()


def test_check_single_symbol_starts_busy_indicator(qapp, monkeypatch):
    class FakeWorker:
        def __init__(self, symbols, cfg, signals):
            self.symbols = symbols

        def start(self):
            pass

    monkeypatch.setattr(app_mod, "AnalysisWorker", FakeWorker)
    monkeypatch.setattr(app_mod.QTimer, "singleShot", staticmethod(lambda *a, **k: None))

    class FakeTray:
        check_single_symbol = app_mod.TrayApp.check_single_symbol

        def __init__(self):
            self.check_in_progress = False
            self.cfg = {"symbols": ["A.TO"], "last_results": {}}
            self._check_generation = 0
            self._check_status = {}
            self._status_since = {}
            self._check_queue = []
            self._check_started_at = None
            self.calls = []
            self._update_tray_state = lambda: self.calls.append("tray")
            self._rebuild_menu = lambda: self.calls.append("menu")
            self._start_busy_indicator = lambda: self.calls.append("busy")
            self._sync_details_status = lambda: None
            self._refresh_details_data = lambda: None
            self.tray = type("T", (), {"showMessage": lambda self, *a, **k: None})()

    tray = FakeTray()
    tray.check_single_symbol("A.TO")
    assert tray.check_in_progress is True
    assert tray._check_status == {"A.TO": "pending"}
    assert tray.calls == ["tray", "menu", "busy"]


def test_check_single_symbol_queues_while_check_in_progress():
    class FakeTray:
        check_single_symbol = app_mod.TrayApp.check_single_symbol

        def __init__(self):
            self.check_in_progress = True
            self.cfg = {"symbols": ["A.TO", "B.TO"], "last_results": {}}
            self._check_status = {"A.TO": "receiving response"}
            self._status_since = {"A.TO": datetime.now()}
            self._check_queue = []
            self.calls = []
            self._sync_details_status = lambda: self.calls.append("sync")
            self.tray = type("T", (), {"showMessage": lambda self, *a, **k: None})()

    tray = FakeTray()
    tray.check_single_symbol("B.TO")
    assert tray._check_queue == ["B.TO"]
    assert tray._check_status["B.TO"] == "queued"
    assert tray.calls == ["sync"]

    tray.check_single_symbol("B.TO")
    assert tray._check_queue == ["B.TO"]


def test_on_progress_resets_timer_for_next_symbol():
    old = datetime.now() - timedelta(seconds=30)

    class FakeTray:
        _on_progress = app_mod.TrayApp._on_progress

        def __init__(self):
            self._check_status = {"A.TO": "pending", "B.TO": "pending"}
            self._status_since = {"A.TO": old, "B.TO": old}
            self._check_generation = 0
            self.calls = []
            self._sync_details_status = lambda: self.calls.append("sync")

    tray = FakeTray()
    tray._on_progress("A.TO", "preparing check")
    first_started = tray._status_since["A.TO"]
    assert first_started > old

    tray._on_progress("A.TO", "receiving response")
    assert tray._status_since["A.TO"] == first_started

    tray._on_progress("B.TO", "preparing check")
    assert tray._status_since["B.TO"] > first_started
    assert tray.calls == ["sync", "sync", "sync"]


def test_manage_symbols_dialog_add_remove_apply(qapp, monkeypatch):
    cfg = {"symbols": ["XIC.TO", "HURA.TO"], "check_interval_hours": 24}
    dlg = app_mod.ManageSymbolsDialog(cfg)
    assert [dlg.list_widget.item(i).text() for i in range(dlg.list_widget.count())] == ["XIC.TO", "HURA.TO"]

    monkeypatch.setattr(app_mod.QInputDialog, "getText", lambda *a, **k: ("aapl", True))
    dlg.add_symbol()
    assert [dlg.list_widget.item(i).text() for i in range(dlg.list_widget.count())] == [
        "XIC.TO",
        "HURA.TO",
        "AAPL",
    ]

    dlg.list_widget.item(0).setSelected(True)
    dlg.remove_selected()
    dlg.interval.setValue(6)
    applied = dlg.apply()

    assert applied is cfg
    assert applied["symbols"] == ["HURA.TO", "AAPL"]
    assert applied["check_interval_hours"] == 6
    dlg.close()


def test_tray_menu_keeps_expected_actions(qapp):
    class FakeApp:
        def quit(self):
            pass

    class FakeTray:
        _rebuild_menu = app_mod.TrayApp._rebuild_menu

        def __init__(self):
            self.menu = app_mod.QMenu()
            self.check_in_progress = False
            self.cfg = {"symbols": ["XIC.TO"], "last_results": {}}
            self.app = FakeApp()
            self._update_tray_state = lambda: None
            self.run_daily_check = lambda: None
            self.cancel_check = lambda: None
            self.manage_symbols = lambda: None
            self.show_settings = lambda: None
            self.show_screener = lambda: None
            self.show_config_location = lambda: None

    tray = FakeTray()
    tray._rebuild_menu()
    texts = [a.text() for a in tray.menu.actions() if not a.isSeparator()]
    assert texts == [
        "Check all now",
        "Manage securities...",
        "Settings...",
        "TSX Screener...",
        "Open config file location",
        "Quit",
    ]

    tray.check_in_progress = True
    tray._rebuild_menu()
    texts = [a.text() for a in tray.menu.actions() if not a.isSeparator()]
    assert "Cancel check" in texts
    manage = next(a for a in tray.menu.actions() if a.text() == "Manage securities...")
    assert not manage.isEnabled()


def test_manage_symbols_saves_and_refreshes(monkeypatch):
    cfg = {"symbols": ["XIC.TO"]}

    class FakeDialog:
        def __init__(self, dialog_cfg, parent=None):
            self.cfg = dialog_cfg

        def exec(self):
            return app_mod.QDialog.DialogCode.Accepted

        def apply(self):
            self.cfg["symbols"] = ["AAPL"]
            return self.cfg

    monkeypatch.setattr(app_mod, "ManageSymbolsDialog", FakeDialog)

    class FakeTray:
        manage_symbols = app_mod.TrayApp.manage_symbols

        def __init__(self):
            self.cfg = cfg
            self.calls = []

        def _save(self):
            self.calls.append("save")

        def _apply_timer(self):
            self.calls.append("timer")

        def _rebuild_menu(self):
            self.calls.append("menu")

        def _refresh_details_data(self):
            self.calls.append("data")

        def _sync_details_status(self):
            self.calls.append("sync")

    tray = FakeTray()
    tray.manage_symbols()
    assert tray.cfg["symbols"] == ["AAPL"]
    assert tray.calls == ["save", "timer", "menu", "data", "sync"]


def test_show_settings_refreshes_open_details(monkeypatch):
    cfg = {"symbols": ["A.TO"], "last_results": {"A.TO": {"verdict": "BUY"}}}
    created = []

    class FakeSignal:
        def __init__(self):
            self.callbacks = []

        def connect(self, callback):
            self.callbacks.append(callback)

    class FakeDialog:
        def __init__(self, dialog_cfg, parent=None):
            self.cfg = dialog_cfg
            self.finished = FakeSignal()
            created.append(self)

        def result_config(self):
            return {"symbols": ["A.TO", "B.TO"]}

        def show(self):
            pass

        def raise_(self):
            pass

        def activateWindow(self):
            pass

    class FakeTray:
        show_settings = app_mod.TrayApp.show_settings

        def __init__(self):
            self.cfg = cfg
            self._settings_dialog = None
            self.calls = []
            self.tray = type("T", (), {"showMessage": lambda *a: None})()

        def _save(self):
            self.calls.append("save")
            return True

        def _apply_timer(self):
            self.calls.append("timer")

        def _rebuild_menu(self):
            self.calls.append("menu")

        def _refresh_details_data(self):
            self.calls.append("data")

        def _sync_details_status(self):
            self.calls.append("sync")

    monkeypatch.setattr(app_mod, "load_config", lambda: cfg)
    monkeypatch.setattr(app_mod, "SettingsDialog", FakeDialog)

    tray = FakeTray()
    tray.show_settings()
    created[0].finished.callbacks[0](app_mod.QDialog.DialogCode.Accepted)
    assert created[0].cfg is not cfg
    assert tray.cfg["symbols"] == ["A.TO", "B.TO"]
    assert tray.cfg["last_results"] == {"A.TO": {"verdict": "BUY"}}
    assert tray.calls == ["save", "timer", "menu", "data", "sync"]


def test_tray_icon_alert_for_buy_independent_of_notify_setting():
    class FakeTray:
        _update_tray_state = app_mod.TrayApp._update_tray_state

        def __init__(self):
            self.check_in_progress = False
            self.cfg = {
                "symbols": ["A.TO"],
                "last_results": {"A.TO": {"verdict": "BUY"}},
                "notify_on": ["SELL"],
            }
            self.states = []
            self._check_status = {}
            self.tray = type(
                "T",
                (),
                {"setIcon": lambda self, icon: None, "setToolTip": lambda self, tip: None},
            )()

        def _stop_busy_indicator(self):
            pass

        def _results(self):
            return self.cfg["last_results"]

        def _icon_for_state(self, state):
            self.states.append(state)
            return app_mod._tray_icon(state)

    tray = FakeTray()
    tray._update_tray_state()
    assert tray.states == ["alert"]

    tray.cfg["last_results"]["A.TO"]["verdict"] = "WAIT"
    tray._update_tray_state()
    assert tray.states[-1] == "ok"

    tray.cfg["last_results"]["B.TO"] = {"verdict": "ERROR"}
    tray.cfg["symbols"] = ["A.TO", "B.TO"]
    tray.cfg["last_results"]["A.TO"]["verdict"] = "BUY"
    tray._update_tray_state()
    assert tray.states[-1] == "error"


def test_update_tray_state_shows_checking_icon_while_queued_or_updating(qapp):
    class Tray:
        def __init__(self):
            self.icon = app_mod._tray_icon("alert")

        def setIcon(self, icon):
            self.icon = icon

        def setToolTip(self, tip):
            pass

    class FakeTray:
        _update_tray_state = app_mod.TrayApp._update_tray_state
        _icon_for_state = app_mod.TrayApp._icon_for_state

        def __init__(self, check_in_progress, status):
            self.check_in_progress = check_in_progress
            self._check_status = status
            self._busy_base_icon = None
            self.busy_timer = type("T", (), {"isActive": lambda self: False})()
            self.tray = Tray()

        def _checking_tooltip(self):
            return ""

    def icon_color(tray):
        color = tray.tray.icon.pixmap(64, 64).toImage().pixelColor(10, 10)
        return color.red(), color.green(), color.blue()

    for in_progress, status in (
        (True, {}),
        (True, {"A.TO": "queued"}),
        (False, {"A.TO": "pending"}),
        (False, {"A.TO": "receiving response"}),
    ):
        tray = FakeTray(in_progress, status)
        tray._update_tray_state()
        assert icon_color(tray) == (41, 128, 185)


def test_busy_indicator_uses_checking_icon_not_green(qapp):
    class FakeTray:
        _start_busy_indicator = app_mod.TrayApp._start_busy_indicator
        _animate_busy_icon = app_mod.TrayApp._animate_busy_icon
        _busy_pixmap = app_mod.TrayApp._busy_pixmap
        _icon_for_state = app_mod.TrayApp._icon_for_state

        def __init__(self):
            self.check_in_progress = True
            self._busy_angle = 0
            self._busy_base_icon = None
            self.busy_timer = type("T", (), {"isActive": lambda self: False, "start": lambda self: None})()
            self.tray = type(
                "T",
                (),
                {
                    "icon": lambda self: app_mod._tray_icon("alert"),
                    "setIcon": lambda self, icon: None,
                    "setToolTip": lambda self, tip: None,
                },
            )()

        def _checking_tooltip(self):
            return ""

    tray = FakeTray()
    tray._start_busy_indicator()
    color = tray._busy_pixmap(0).toImage().pixelColor(10, 10)
    assert (color.red(), color.green(), color.blue()) == (41, 128, 185)


def test_tray_icon_and_pixmap(qapp):
    for state in ("idle", "checking", "alert", "error", "ok", "unknown"):
        pm = app_mod._tray_icon_pixmap(state, 32)
        assert not pm.isNull()
        assert pm.width() == 32
        icon = app_mod._tray_icon(state)
        assert not icon.isNull()


def test_analysis_worker_emits(monkeypatch, qapp):
    calls = []
    signals = app_mod.WorkerSignals()
    signals.progress.connect(lambda s, d: calls.append(("p", s, d)))
    signals.result.connect(lambda r: calls.append(("r", r)))
    signals.finished.connect(lambda: calls.append(("f",)))

    monkeypatch.setattr(app_mod, "query_gemini", lambda sym, cfg, progress=None, cancel=None: f"res:{sym}")
    w = app_mod.AnalysisWorker(["A", "B"], {"x": 1}, signals)
    w.run()
    assert ("r", "res:A") in calls and ("r", "res:B") in calls
    assert calls[-1] == ("f",)
    assert any(c[0] == "p" and c[1] == "B" and c[2] == "pending" for c in calls)


def test_analysis_worker_logs_each_result(monkeypatch, qapp, caplog):
    signals = app_mod.WorkerSignals()

    def fake_query(sym, cfg, progress=None, cancel=None):
        if sym == "A":
            return app_mod.AnalysisResult(sym, "ERROR", "boom", "", False, "boom", "t")
        return app_mod.AnalysisResult(sym, "BUY", "ok", "body", True, "", "t")

    monkeypatch.setattr(app_mod, "query_gemini", fake_query)
    with caplog.at_level(logging.INFO, logger="tech_watch.app"):
        app_mod.AnalysisWorker(["A", "B"], {}, signals).run()
    assert "Check failed for A: boom" in caplog.text
    assert "Check completed for B: BUY" in caplog.text


def test_analysis_worker_logs_progress(monkeypatch, qapp, caplog):
    signals = app_mod.WorkerSignals()

    def fake_query(sym, cfg, progress=None, cancel=None):
        progress("sending query to agy [model]", sym)
        return app_mod.AnalysisResult(sym, "BUY", "ok", "body", True, "", "t")

    monkeypatch.setattr(app_mod, "query_gemini", fake_query)
    with caplog.at_level(logging.INFO, logger="tech_watch.app"):
        app_mod.AnalysisWorker(["A"], {}, signals).run()
    assert "A: sending query to agy [model]" in caplog.text


def test_screener_worker_success(monkeypatch, qapp):
    signals = app_mod.ScreenerSignals()
    out = {}
    signals.progress.connect(lambda d, t, s: out.setdefault("p", []).append((d, t, s)))
    signals.done.connect(lambda r: out.setdefault("d", r))
    signals.error.connect(lambda e: out.setdefault("e", e))

    class Hit:
        score = 60

        def to_dict(self):
            return {"symbol": "A.TO", "score": 60}

    monkeypatch.setattr(screener_mod, "get_universe", lambda mode, limit: [{"symbol": "A.TO"}])
    monkeypatch.setattr(
        screener_mod,
        "screen_symbols",
        lambda u, min_score, progress_cb, errors=None, cancel=None: progress_cb(1, 1, "A.TO") or [Hit()],
    )
    w = app_mod.ScreenerWorker("tsx_composite", 55, 10, signals)
    w.run()
    assert out["d"]["hits"][0]["symbol"] == "A.TO"
    assert out["d"]["scanned"] == 1
    assert out["d"]["mode"] == "tsx_composite"
    assert out["d"]["min_score"] == 55
    assert out["d"]["errors"] == []
    assert "e" not in out
    assert out.get("p")


def test_screener_worker_includes_partial_errors(monkeypatch, qapp):
    signals = app_mod.ScreenerSignals()
    out = {}
    signals.done.connect(lambda r: out.setdefault("d", r))

    class Hit:
        score = 60

        def to_dict(self):
            return {"symbol": "A.TO", "score": 60}

    def fake_screen(universe, min_score, progress_cb, errors=None, cancel=None):
        errors.append("Y.TO: no data")
        return [Hit()]

    monkeypatch.setattr(screener_mod, "get_universe", lambda mode, limit: [{"symbol": "A.TO"}])
    monkeypatch.setattr(screener_mod, "screen_symbols", fake_screen)
    w = app_mod.ScreenerWorker("tsx_composite", 55, 10, signals)
    w.run()
    assert out["d"]["errors"] == ["Y.TO: no data"]


def test_screener_worker_error(monkeypatch, qapp):
    signals = app_mod.ScreenerSignals()
    out = {}
    signals.error.connect(lambda e: out.setdefault("e", e))

    def boom(*a, **k):
        raise RuntimeError("bad")

    monkeypatch.setattr(screener_mod, "get_universe", boom)
    w = app_mod.ScreenerWorker("tsx_composite", 55, 10, signals)
    w.run()
    assert "bad" in out["e"]


def test_analysis_worker_cancel_stops_before_next_symbol(monkeypatch, qapp):
    calls = []
    finished = []
    signals = app_mod.WorkerSignals()
    signals.finished.connect(lambda: finished.append(True))
    worker = app_mod.AnalysisWorker(["A", "B"], {}, signals)

    def fake_query(sym, cfg, progress=None, cancel=None):
        calls.append(sym)
        worker.cancel()
        return f"res:{sym}"

    monkeypatch.setattr(app_mod, "query_gemini", fake_query)
    worker.run()
    assert calls == ["A"]
    assert finished == [True]


def test_analysis_worker_stops_when_command_is_cancelled(monkeypatch, qapp):
    signals = app_mod.WorkerSignals()
    results = []
    finished = []
    signals.result.connect(lambda r: results.append(r))
    signals.finished.connect(lambda: finished.append(True))

    def fake_query(sym, cfg, progress=None, cancel=None):
        raise app_mod.AnalysisCancelled

    monkeypatch.setattr(app_mod, "query_gemini", fake_query)
    app_mod.AnalysisWorker(["A", "B"], {}, signals).run()
    assert results == []
    assert finished == [True]


def test_analysis_worker_continues_after_exception(monkeypatch, qapp):
    calls = []
    signals = app_mod.WorkerSignals()
    signals.result.connect(lambda r: calls.append(("r", r)))
    signals.finished.connect(lambda: calls.append(("f",)))

    def fake_query(sym, cfg, progress=None, cancel=None):
        if sym == "A":
            raise RuntimeError("boom")
        return app_mod.AnalysisResult(sym, "BUY", "ok", "body", True, "", "t")

    monkeypatch.setattr(app_mod, "query_gemini", fake_query)
    w = app_mod.AnalysisWorker(["A", "B"], {}, signals)
    w.run()

    results = {}
    for item in calls:
        if item[0] == "r":
            results[item[1].symbol] = item[1]
    assert results["A"].verdict == "ERROR" and "boom" in results["A"].error
    assert results["B"].verdict == "BUY"
    assert calls[-1] == ("f",)


def test_finished_clears_status_and_syncs_details():
    class FakeTray:
        _on_finished = app_mod.TrayApp._on_finished

        def __init__(self):
            self.check_in_progress = True
            self._active_thread = object()
            self._check_status = {"HURA.TO": "receiving response"}
            self._status_since = {"HURA.TO": datetime.now()}
            self._check_queue = []
            self._check_started_at = datetime.now()
            self.calls = []
            self._rebuild_menu = lambda: self.calls.append("menu")
            self._refresh_details_data = lambda: self.calls.append("data")
            self._sync_details_status = lambda: self.calls.append("sync")

    tray = FakeTray()
    tray._on_finished()
    assert tray.check_in_progress is False
    assert tray._active_thread is None
    assert tray._check_status == {}
    assert tray._status_since == {}
    assert tray._check_started_at is None
    assert tray.calls == ["menu", "data", "sync"]


def test_finished_starts_next_queued_check(monkeypatch):
    started = []

    class FakeWorker:
        def __init__(self, symbols, cfg, signals):
            started.append(list(symbols))

        def start(self):
            pass

    monkeypatch.setattr(app_mod, "AnalysisWorker", FakeWorker)
    monkeypatch.setattr(app_mod.QTimer, "singleShot", staticmethod(lambda *a, **k: None))

    class FakeTray:
        _on_finished = app_mod.TrayApp._on_finished
        check_single_symbol = app_mod.TrayApp.check_single_symbol

        def __init__(self):
            self.check_in_progress = True
            self._active_thread = object()
            self.cfg = {"symbols": ["A.TO", "B.TO", "C.TO"], "last_results": {}}
            self._check_status = {"A.TO": "receiving response", "B.TO": "queued", "C.TO": "queued"}
            self._status_since = {s: datetime.now() for s in self.cfg["symbols"]}
            self._check_queue = ["B.TO", "C.TO"]
            self._check_started_at = datetime.now()
            self._check_generation = 0
            self._rebuild_menu = lambda: None
            self._refresh_details_data = lambda: None
            self._sync_details_status = lambda: None
            self._update_tray_state = lambda: None
            self._start_busy_indicator = lambda: None
            self.tray = type("T", (), {"showMessage": lambda self, *a, **k: None})()

    tray = FakeTray()
    tray._on_finished()
    assert started == [["B.TO"]]
    assert tray.check_in_progress is True
    assert tray._check_status == {"B.TO": "pending", "C.TO": "queued"}
    assert tray._check_queue == ["C.TO"]


def test_cancel_check_calls_worker_and_notifies():
    class Worker:
        def __init__(self):
            self.cancelled = False

        def cancel(self):
            self.cancelled = True

    class FakeTray:
        cancel_check = app_mod.TrayApp.cancel_check

        def __init__(self):
            self.worker = Worker()
            self._active_thread = self.worker
            self._check_queue = []
            self._check_status = {}
            self._status_since = {}
            self._sync_details_status = lambda: None
            self.messages = []
            self.tray = type(
                "Tray",
                (),
                {"showMessage": lambda self, *a, **k: self.owner.messages.append(a)},
            )()
            self.tray.owner = self

    tray = FakeTray()
    tray.cancel_check()
    assert tray.worker.cancelled is True
    assert "Cancelling" in tray.messages[0][1]


def test_watchdog_resets_even_if_worker_still_alive():
    class Worker:
        def __init__(self):
            self.cancelled = False

        def is_alive(self):
            return True

        def cancel(self):
            self.cancelled = True

    class FakeTray:
        _check_watchdog = app_mod.TrayApp._check_watchdog

        def __init__(self):
            self.check_in_progress = True
            self.worker = Worker()
            self._active_thread = self.worker
            self._check_generation = 0
            self._check_status = {"A": "pending"}
            self._status_since = {"A": datetime.now()}
            self._check_queue = []
            self._check_started_at = datetime.now()
            self.calls = []
            self._rebuild_menu = lambda: self.calls.append("menu")
            self._refresh_details_data = lambda: self.calls.append("data")
            self._sync_details_status = lambda: self.calls.append("sync")
            self.messages = []
            self.tray = type(
                "Tray",
                (),
                {"showMessage": lambda self, *a, **k: self.owner.messages.append(a)},
            )()
            self.tray.owner = self

    tray = FakeTray()
    tray._check_watchdog()
    assert tray.check_in_progress is False
    assert tray._check_status == {}
    assert tray._status_since == {}
    assert tray._check_started_at is None
    assert tray._check_generation == 1
    assert tray.worker.cancelled is True
    assert tray.calls == ["menu", "data", "sync"]
    assert "still running" in tray.messages[0][1]


def test_stale_check_generation_is_ignored():
    class FakeTray:
        _on_finished = app_mod.TrayApp._on_finished
        _check_watchdog = app_mod.TrayApp._check_watchdog

        def __init__(self):
            self.check_in_progress = True
            self._active_thread = object()
            self._check_status = {"A": "pending"}
            self._check_generation = 2
            self.calls = []
            self._sync_details_status = lambda: self.calls.append("sync")
            self._rebuild_menu = lambda: self.calls.append("menu")
            self._refresh_details_data = lambda: self.calls.append("data")

    tray = FakeTray()
    tray._on_finished(1)
    tray._check_watchdog(1)
    assert tray.check_in_progress is True
    assert tray._check_status == {"A": "pending"}
    assert tray.calls == []


def test_stale_result_is_logged(caplog):
    class FakeTray:
        _on_result = app_mod.TrayApp._on_result

        def __init__(self):
            self._check_generation = 2

    result = app_mod.AnalysisResult("A", "ERROR", "boom", "", False, "boom", "t")
    with caplog.at_level(logging.INFO, logger="tech_watch.app"):
        FakeTray()._on_result(result, 1)
    assert "Ignoring stale result for A" in caplog.text


def test_notification_repeats_for_same_verdict_on_new_day():
    class Tray:
        def __init__(self, owner):
            self.owner = owner

        def showMessage(self, *args):
            self.owner.messages.append(args)

    class FakeTray:
        _on_result = app_mod.TrayApp._on_result

        def __init__(self):
            self.cfg = {"last_results": {"AAPL": {"buy_streak": 2}}, "notify_on": ["BUY"]}
            self._check_status = {}
            self._status_since = {}
            self._last_notified = {}
            self.messages = []
            self.tray = Tray(self)

        def _results(self):
            return self.cfg["last_results"]

        def _save(self):
            pass

        def _rebuild_menu(self):
            pass

        def _refresh_details_data(self):
            pass

        def _sync_details_status(self):
            pass

    tray = FakeTray()

    def result(day):
        return app_mod.AnalysisResult("AAPL", "BUY", "up", "", True, "", f"2024-05-{day}T12:00:00+00:00")

    tray._on_result(result(6))
    entry = tray.cfg["last_results"]["AAPL"]
    assert entry["verdict"] == "BUY"
    assert entry["raw_verdict"] == "BUY"
    assert entry["buy_streak"] == 3
    tray._on_result(result(6))
    tray._on_result(result(7))
    assert len(tray.messages) == 2
    assert "AAPL" in tray.messages[0][0]


def test_details_dialog_add_capital_table(qapp):
    gate = {
        "symbol": "A.TO",
        "price": 12.34,
        "change_pct": 1.5,
        "verdict": "ADD",
        "reasons": ["uptrend intact", "RSI 55 constructive"],
        "metrics": {"trend": "up", "rsi14": 55.0, "macd_hist": 0.5},
        "checked_at": "2024-05-06T12:00:00+00:00",
    }
    cfg = {"symbols": ["A.TO", "B.TO"], "last_results": {"A.TO": {"add_capital": gate}}}
    checked = []
    dlg = app_mod.DetailsDialog(cfg, on_check_symbol=checked.append)
    assert dlg.tabs.tabText(1) == "Add capital"
    assert dlg.add_table.rowCount() == 2
    check_btn = dlg.add_table.cellWidget(0, 0)
    assert check_btn is not None
    check_btn.click()
    assert checked == ["A.TO"]
    assert dlg.add_table.item(0, 1).text() == "A.TO"
    assert dlg.add_table.item(0, 2).text() == "12.34"
    assert dlg.add_table.item(0, 4).text() == "ADD"
    assert dlg.add_table.item(0, 5).text() == "Up"
    assert dlg.add_table.item(0, 6).text() == "55.0"
    assert dlg.add_table.item(0, 9).text() == "uptrend intact"
    assert dlg.add_table.item(1, 4).text() == "—"
    dlg.set_check_status({"A.TO": "pending"})
    assert not check_btn.isEnabled()
    assert dlg.add_table.item(0, 4).text() == "PENDING"
    dlg._open_symbol_from_add_capital(0, 0)
    assert dlg.symbol_box.currentText() == "A.TO"
    assert dlg.tabs.currentIndex() == 2
    dlg.update_data({"symbols": ["A.TO", "B.TO", "C.TO"], "last_results": cfg["last_results"]})
    assert dlg.add_table.rowCount() == 3
    assert dlg.add_table.item(2, 1).text() == "C.TO"
    assert dlg.add_table.cellWidget(2, 0) is not None
    dlg.close()


def test_add_capital_notifies_independently_once_per_day():
    class Tray:
        def __init__(self, owner):
            self.owner = owner

        def showMessage(self, *args):
            self.owner.messages.append(args)

    class FakeTray:
        _on_result = app_mod.TrayApp._on_result

        def __init__(self):
            self.cfg = {"last_results": {}, "notify_on": ["BUY"]}
            self._check_status = {}
            self._status_since = {}
            self._last_notified = {}
            self.messages = []
            self.tray = Tray(self)

        def _results(self):
            return self.cfg["last_results"]

        def _save(self):
            pass

        def _rebuild_menu(self):
            pass

        def _refresh_details_data(self):
            pass

        def _sync_details_status(self):
            pass

    tray = FakeTray()

    def result(day):
        checked_at = f"2024-05-{day}T12:00:00+00:00"
        res = app_mod.AnalysisResult("AAPL", "HOLD", "hold", "", True, "", checked_at)
        res.add_capital = {
            "verdict": "ADD",
            "price": 10.0,
            "change_pct": 1.0,
            "reasons": ["uptrend intact"],
            "metrics": {"trend": "up"},
            "checked_at": checked_at,
        }
        return res

    tray._on_result(result(6))
    tray._on_result(result(6))
    tray._on_result(result(7))
    assert len(tray.messages) == 2
    assert "adding capital" in tray.messages[0][1].lower()


def test_main_sets_wayland_desktop_file_name(qapp, monkeypatch):
    calls = {}

    class FakeApp:
        def __init__(self, argv):
            pass

        def setQuitOnLastWindowClosed(self, value):
            calls["quit_on_last_window"] = value

        def setApplicationName(self, value):
            calls["app_name"] = value

        def setOrganizationName(self, value):
            calls["org_name"] = value

        def setDesktopFileName(self, value):
            calls["desktop_file"] = value

        def setWindowIcon(self, value):
            calls["icon"] = value

    monkeypatch.setattr(app_mod, "setup_logging", lambda: None)
    monkeypatch.setattr(app_mod, "QApplication", FakeApp)
    monkeypatch.setattr(app_mod.QSystemTrayIcon, "isSystemTrayAvailable", staticmethod(lambda: False))
    monkeypatch.setattr(app_mod.QMessageBox, "critical", staticmethod(lambda *a, **k: None))
    assert app_mod.main(["prog"]) == 1
    assert calls["desktop_file"] == app_mod.APP_ID


def test_main_no_tray(monkeypatch):
    # `main()` creates its own QApplication; pass a fake class that reuses the
    # existing Qt instance to avoid conflicting app lifecycles in pytest.
    monkeypatch.setattr(app_mod, "setup_logging", lambda: None)
    existing = QApplication.instance()

    class FakeApp:
        def __init__(self, argv):
            self._app = existing

        def __getattr__(self, name):
            return getattr(self._app, name)

        def exec(self):
            return 0

    monkeypatch.setattr(app_mod, "QApplication", FakeApp)
    monkeypatch.setattr(app_mod.QSystemTrayIcon, "isSystemTrayAvailable", staticmethod(lambda: False))
    monkeypatch.setattr(app_mod.QMessageBox, "critical", staticmethod(lambda *a, **k: None))
    assert app_mod.main(["prog"]) == 1


def test_main_exits_when_already_running(qapp, monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    monkeypatch.setattr(app_mod, "setup_logging", lambda: None)
    existing = QApplication.instance()

    class FakeApp:
        def __init__(self, argv):
            self._app = existing

        def __getattr__(self, name):
            return getattr(self._app, name)

        def exec(self):
            return 0

    monkeypatch.setattr(app_mod, "QApplication", FakeApp)
    monkeypatch.setattr(app_mod.QSystemTrayIcon, "isSystemTrayAvailable", staticmethod(lambda: True))
    messages = []
    monkeypatch.setattr(app_mod.QMessageBox, "information", staticmethod(lambda *a, **k: messages.append(a)))

    lock_path = tmp_path / "tech-watch" / "tech-watch.lock"
    lock_path.parent.mkdir()
    held = app_mod.QLockFile(str(lock_path))
    assert held.tryLock(100)
    try:
        assert app_mod.main(["prog"]) == 0
    finally:
        held.unlock()
    assert messages and "already running" in messages[0][2]


def test_save_warns_on_oserror(monkeypatch, caplog):
    class Tray:
        def __init__(self):
            self.messages = []

        def showMessage(self, *args):
            self.messages.append(args)

    class FakeTray:
        _save = app_mod.TrayApp._save

        def __init__(self):
            self.cfg = {}
            self.tray = Tray()

    def fail(cfg):
        raise OSError("disk full")

    monkeypatch.setattr(app_mod, "save_config", fail)
    tray = FakeTray()
    with caplog.at_level(logging.ERROR, logger="tech_watch.app"):
        assert tray._save() is False
    assert "Could not save config" in caplog.text
    assert tray.tray.messages
    assert "disk full" in tray.tray.messages[0][1]

    monkeypatch.setattr(app_mod, "save_config", lambda cfg: None)
    assert tray._save() is True


def test_analysis_worker_deep_copies_config(qapp):
    cfg = {"ai": {"command": ["ai"]}}
    worker = app_mod.AnalysisWorker([], cfg, app_mod.WorkerSignals())
    cfg["ai"]["command"].append("mutated")
    assert worker.cfg["ai"]["command"] == ["ai"]


def test_settings_result_config_excludes_runtime_state(qapp):
    cfg = {
        "symbols": ["A.TO"],
        "last_results": {"A.TO": {"verdict": "BUY"}},
        "details_size": [900, 700],
        "ai": {"command": ["ai", "{prompt}"]},
    }
    dlg = app_mod.SettingsDialog(cfg)
    out = dlg.result_config()
    assert out["symbols"] == ["A.TO"]
    assert out["ai"]["command"] == ["ai", "{prompt}"]
    assert "last_results" not in out
    assert "details_size" not in out
    dlg.close()


def test_details_dialog_cleanup_is_idempotent(qapp):
    root = logging.getLogger()
    before = len(root.handlers)
    dlg = app_mod.DetailsDialog({"symbols": ["A.TO"], "last_results": {}})
    assert len(root.handlers) == before + 1
    dlg._cleanup_terminal()
    assert len(root.handlers) == before
    dlg._cleanup_terminal()
    assert len(root.handlers) == before
    dlg.close()


def test_tray_activation_closes_visible_details():
    class FakeDialog:
        def __init__(self):
            self.closed = False

        def isVisible(self):
            return True

        def close(self):
            self.closed = True

    class FakeTray:
        _on_activated = app_mod.TrayApp._on_activated

        def __init__(self):
            self._details_dialog = FakeDialog()
            self.cfg = {"symbols": ["A.TO"]}
            self.shown = []

        def manage_symbols(self):
            pass

        def show_details(self, symbol):
            self.shown.append(symbol)

    tray = FakeTray()
    tray._on_activated(app_mod.QSystemTrayIcon.ActivationReason.Trigger)
    assert tray._details_dialog.closed
    assert tray.shown == []


def test_screener_worker_passes_cancel_event(monkeypatch, qapp):
    seen = {}
    signals = app_mod.ScreenerSignals()

    def fake_screen(universe, min_score, progress_cb, errors=None, cancel=None):
        seen["cancel"] = cancel
        return []

    monkeypatch.setattr(screener_mod, "get_universe", lambda mode, limit: [{"symbol": "A.TO"}])
    monkeypatch.setattr(screener_mod, "screen_symbols", fake_screen)
    worker = app_mod.ScreenerWorker("tsx_composite", 55, 10, signals)
    worker.run()
    assert seen["cancel"] is worker._cancel


def test_screener_dialog_cancel_requests_worker_stop(qapp):
    dlg = app_mod.ScreenerDialog()

    class Worker:
        def __init__(self):
            self.cancelled = False

        def is_alive(self):
            return True

        def cancel(self):
            self.cancelled = True

    worker = Worker()
    dlg._thread = worker
    dlg.cancel_btn.setEnabled(True)
    dlg._cancel_scan()
    assert worker.cancelled
    assert not dlg.cancel_btn.isEnabled()
    dlg.close()

