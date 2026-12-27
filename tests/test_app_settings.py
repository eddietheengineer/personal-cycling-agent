"""Tests for the Settings page: Garmin Connect, LLM settings, Memory Journal."""

import json
import os
import sqlite3
import sys
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

VISUALIZE_PATH = str(Path(__file__).resolve().parent.parent / "src" / "visualize.py")


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def _minimal_vault(tmp_path):
    """Create a vault with a minimal SQLite DB for AppTest."""
    vault = tmp_path / "vault"
    data_dir = vault / "data"
    data_dir.mkdir(parents=True)

    db_path = data_dir / "cycling_agent.sqlite"
    conn = sqlite3.connect(str(db_path))
    conn.execute("CREATE TABLE IF NOT EXISTS wellness (date TEXT PRIMARY KEY, weight REAL, resting_hr REAL, rmssd REAL, stress REAL, sleep_score REAL, sleep_hours REAL, steps INTEGER, spo2 REAL, body_battery_start REAL, body_battery_end REAL, calories REAL, active_calories REAL, distance_m REAL, min_hr REAL, max_hr REAL, updated_at TEXT NOT NULL DEFAULT (datetime('now')))")
    conn.execute("CREATE TABLE IF NOT EXISTS activities (id TEXT PRIMARY KEY, start_date TEXT NOT NULL, activity_type TEXT, duration REAL, distance REAL, average_power REAL, max_power REAL, average_hr REAL, max_hr REAL, calories REAL, tss REAL, ifr REAL, normalized_power REAL, file_type TEXT, updated_at TEXT NOT NULL DEFAULT (datetime('now')))")
    conn.execute("CREATE TABLE IF NOT EXISTS morning_checkin (date TEXT PRIMARY KEY, soreness INTEGER, stress INTEGER, sleep_quality INTEGER, mood INTEGER, energy INTEGER, motivation INTEGER, caffeine INTEGER DEFAULT 0, alcohol INTEGER DEFAULT 0, late_meals INTEGER DEFAULT 0, updated_at TEXT NOT NULL DEFAULT (datetime('now')))")
    conn.execute("CREATE TABLE IF NOT EXISTS sync_state (source TEXT PRIMARY KEY, last_synced_at TEXT NOT NULL, details TEXT, resume_offset INTEGER DEFAULT 0)")
    conn.execute("CREATE TABLE IF NOT EXISTS activity_metrics (activity_id TEXT NOT NULL, ftp_used REAL, normalized_power REAL, intensity_factor REAL, tss REAL, variability_index REAL, w_prime_capacity REAL, w_prime_min_balance REAL, decoupling_drift REAL, duration_sec REAL, computed_at TEXT NOT NULL DEFAULT (datetime('now')), PRIMARY KEY (activity_id))")
    conn.execute("CREATE TABLE IF NOT EXISTS activity_streams (id INTEGER PRIMARY KEY AUTOINCREMENT, activity_id TEXT NOT NULL, elapsed REAL NOT NULL, metric TEXT NOT NULL, value REAL NOT NULL)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_streams_activity ON activity_streams(activity_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_streams_metric ON activity_streams(metric)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_streams_activity_metric ON activity_streams(activity_id, metric)")
    conn.execute("CREATE TABLE IF NOT EXISTS activity_routes (activity_id TEXT NOT NULL, latitude REAL NOT NULL, longitude REAL NOT NULL, sequence INTEGER NOT NULL, PRIMARY KEY (activity_id, sequence))")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_routes_activity ON activity_routes(activity_id)")
    conn.commit()
    conn.close()

    os.environ["CYCLING_AGENT_VAULT"] = str(vault)
    os.environ["PANDAS_PYARROW_TO_PYTHON"] = "deprecated"
    os.environ["ATHLETE_NAME"] = "Test Rider"
    os.environ["WEIGHT_KG"] = "72"
    os.environ["HEIGHT_CM"] = "175"
    os.environ["DISCIPLINE"] = "road"
    os.environ["FTP_WATTS"] = "250"
    os.environ["MAX_HR"] = "190"
    os.environ["RESTING_HR"] = "52"
    os.environ["LT1_POWER"] = "150"
    os.environ["LT2_POWER"] = "220"
    os.environ["PRIMARY_GOAL"] = "Improve FTP"
    os.environ["SECONDARY_GOAL"] = "Race readiness"
    os.environ["TRAINING_DAYS"] = "Mon,Wed,Fri"
    os.environ["MAX_SESSION_DURATION"] = "2h"
    os.environ["TERRAIN"] = "Hilly"
    os.environ["BIKES"] = "Road bike"
    os.environ["POWER_METER"] = "PowerTap"
    os.environ["HR_MONITOR"] = "Garmin HRM"
    os.environ["GARMIN_PERSONAL_API_KEY"] = ""

    yield str(vault)

    for k in list(os.environ.keys()):
        if k in ("CYCLING_AGENT_VAULT", "PANDAS_PYARROW_TO_PYTHON",
                  "ATHLETE_NAME", "WEIGHT_KG", "HEIGHT_CM", "DISCIPLINE",
                  "FTP_WATTS", "MAX_HR", "RESTING_HR", "LT1_POWER", "LT2_POWER",
                  "PRIMARY_GOAL", "SECONDARY_GOAL", "TRAINING_DAYS",
                  "MAX_SESSION_DURATION", "TERRAIN", "BIKES", "POWER_METER",
                  "HR_MONITOR", "GARMIN_PERSONAL_API_KEY"):
            del os.environ[k]


@pytest.fixture
def app(_minimal_vault) -> AppTest:
    """Create a fresh AppTest for the visualize script."""
    return AppTest.from_file(VISUALIZE_PATH)


def _go(app: AppTest, page: str) -> AppTest:
    """Navigate to *page* by setting session state directly, then re-run."""
    app.session_state.nav_page = page
    app.run()
    return app


# ---------------------------------------------------------------------------
# Garmin Connect Section Tests
# ---------------------------------------------------------------------------


class TestGarminConnectSection:
    """Garmin Connect subheader and Personal API setup UI."""

    def test_garmin_subheader(self, app):
        """Settings page shows 'Garmin Connect' subheader."""
        _go(app, "Settings")
        subheaders = [s.value for s in app.subheader]
        assert "Garmin Connect" in subheaders

    def test_personal_api_key_input_present(self, app):
        """Default (personal) backend shows the Personal API key input."""
        _go(app, "Settings")
        key_inputs = [t for t in app.text_input if t.label == "Personal API Key"]
        assert len(key_inputs) >= 1

    def test_personal_api_buttons_present(self, app):
        """Default (personal) backend shows Save key and Test connection."""
        _go(app, "Settings")
        btn_labels = [b.label for b in app.button]
        assert "💾 Save key" in btn_labels
        assert "🔍 Test connection" in btn_labels

    def test_sync_all_historical_button_present(self, app):
        """Sync All Historical Data button is rendered."""
        _go(app, "Settings")
        btn_labels = [b.label for b in app.button]
        assert "Sync All Historical Data" in btn_labels
    def test_sync_all_historical_disabled_without_auth(self, app):
        """Sync All Historical Data button is disabled without auth."""
        _go(app, "Settings")
        sync_btns = [b for b in app.button if b.label == "Sync All Historical Data"]
        assert len(sync_btns) >= 1
        assert sync_btns[0].disabled
    def test_reparse_fit_button_present(self, app):
        """Reparse FIT button is rendered."""
        _go(app, "Settings")
        btn_keys = [b.key for b in app.button]
        assert "reparse_fit" in btn_keys

    def test_sync_metrics_displayed(self, app):
        """Wellness/Activities/Routes metric counters are rendered."""
        _go(app, "Settings")
        metrics = [m.label for m in app.metric]
        assert "Wellness Days" in metrics
        assert "Activities" in metrics
        assert "Routes" in metrics


# ---------------------------------------------------------------------------
# Power Meter Filter Tests
# ---------------------------------------------------------------------------


@pytest.fixture
def pm_vault(tmp_path):
    """Vault whose activities carry power_meter values."""
    vault = tmp_path / "pm_vault"
    (vault / "data").mkdir(parents=True)
    conn = sqlite3.connect(str(vault / "data" / "cycling_agent.sqlite"))
    conn.execute("CREATE TABLE wellness (date TEXT PRIMARY KEY, weight REAL, resting_hr REAL, rmssd REAL, stress REAL, sleep_score REAL, sleep_hours REAL, steps INTEGER, spo2 REAL, body_battery_start REAL, body_battery_end REAL, calories REAL, active_calories REAL, distance_m REAL, min_hr REAL, max_hr REAL, updated_at TEXT NOT NULL DEFAULT (datetime('now')))")
    conn.execute("CREATE TABLE activities (id TEXT PRIMARY KEY, start_date TEXT NOT NULL, activity_type TEXT, duration REAL, distance REAL, average_power REAL, max_power REAL, average_hr REAL, max_hr REAL, calories REAL, tss REAL, ifr REAL, normalized_power REAL, file_type TEXT, updated_at TEXT NOT NULL DEFAULT (datetime('now')), power_meter TEXT)")
    conn.execute("CREATE TABLE morning_checkin (date TEXT PRIMARY KEY, soreness INTEGER, stress INTEGER, sleep_quality INTEGER, mood INTEGER, energy INTEGER, motivation INTEGER, caffeine INTEGER DEFAULT 0, alcohol INTEGER DEFAULT 0, late_meals INTEGER DEFAULT 0, updated_at TEXT NOT NULL DEFAULT (datetime('now')))")
    conn.execute("CREATE TABLE sync_state (source TEXT PRIMARY KEY, last_synced_at TEXT NOT NULL, details TEXT, resume_offset INTEGER DEFAULT 0)")
    conn.execute("CREATE TABLE activity_metrics (activity_id TEXT NOT NULL, ftp_used REAL, normalized_power REAL, intensity_factor REAL, tss REAL, variability_index REAL, w_prime_capacity REAL, w_prime_min_balance REAL, decoupling_drift REAL, duration_sec REAL, computed_at TEXT NOT NULL DEFAULT (datetime('now')), PRIMARY KEY (activity_id))")
    conn.execute("CREATE TABLE activity_streams (id INTEGER PRIMARY KEY AUTOINCREMENT, activity_id TEXT NOT NULL, elapsed REAL NOT NULL, metric TEXT NOT NULL, value REAL NOT NULL)")
    conn.execute("CREATE TABLE activity_routes (activity_id TEXT NOT NULL, latitude REAL NOT NULL, longitude REAL NOT NULL, sequence INTEGER NOT NULL, PRIMARY KEY (activity_id, sequence))")
    conn.execute("INSERT INTO activities (id, start_date, activity_type, power_meter) VALUES ('garmin_1', '2026-08-17 10:00:00', 'road_biking', 'magene:38')")
    conn.execute("INSERT INTO activities (id, start_date, activity_type, power_meter) VALUES ('garmin_2', '2026-08-30 10:00:00', 'mountain_biking', 'quarq:21765')")
    conn.commit()
    conn.close()
    os.environ["CYCLING_AGENT_VAULT"] = str(vault)
    os.environ["GARMIN_PERSONAL_API_KEY"] = ""
    os.environ["PANDAS_PYARROW_TO_PYTHON"] = "deprecated"
    yield vault
    os.environ.pop("CYCLING_AGENT_VAULT", None)
    os.environ.pop("GARMIN_PERSONAL_API_KEY", None)
    os.environ.pop("PANDAS_PYARROW_TO_PYTHON", None)


class TestPowerMeterFilter:
    def test_saved_exclusions_reflected_and_rebuild_button(self, pm_vault):
        (pm_vault / "excluded_power_meters.json").write_text('["magene:38"]')
        app = AppTest.from_file(VISUALIZE_PATH)
        _go(app, "Settings")
        assert not app.exception
        boxes = {c.key: c.value for c in app.checkbox if c.key.startswith("pm_exclude_")}
        assert boxes == {"pm_exclude_magene:38": True, "pm_exclude_quarq:21765": False}
        assert "rebuild_analysis" in [b.key for b in app.button]

    def test_unchecking_persists_to_file(self, pm_vault):
        (pm_vault / "excluded_power_meters.json").write_text('["magene:38"]')
        app = AppTest.from_file(VISUALIZE_PATH)
        _go(app, "Settings")
        for c in app.checkbox:
            if c.key == "pm_exclude_magene:38":
                c.set_value(False)
        app.run()
        assert not app.exception
        assert json.loads((pm_vault / "excluded_power_meters.json").read_text()) == []

    def test_checking_persists_to_file(self, pm_vault):
        (pm_vault / "excluded_power_meters.json").write_text("[]")
        app = AppTest.from_file(VISUALIZE_PATH)
        _go(app, "Settings")
        for c in app.checkbox:
            if c.key == "pm_exclude_quarq:21765":
                c.set_value(True)
        app.run()
        assert not app.exception
        assert json.loads((pm_vault / "excluded_power_meters.json").read_text()) == ["quarq:21765"]


# ---------------------------------------------------------------------------
# LLM Settings Tests
# ---------------------------------------------------------------------------


class TestLLMSettings:
    """LLM Endpoint configuration section."""

    def test_llm_subheader(self, app):
        """LLM Endpoint subheader is rendered."""
        _go(app, "Settings")
        subheaders = [s.value for s in app.subheader]
        assert "LLM Endpoint" in subheaders

    def test_base_url_input(self, app):
        """Base URL text input is present."""
        _go(app, "Settings")
        url_inputs = [t for t in app.text_input if t.label == "Base URL"]
        assert len(url_inputs) >= 1

    def test_api_key_input(self, app):
        """API Key text input is present."""
        _go(app, "Settings")
        key_inputs = [t for t in app.text_input if t.label == "API Key"]
        assert len(key_inputs) >= 1

    def test_timeout_number_input(self, app):
        """Timeout number input is present."""
        _go(app, "Settings")
        timeout_inputs = [n for n in app.number_input if "Timeout" in n.label]
        assert len(timeout_inputs) >= 1

    def test_test_connection_button(self, app):
        """Test Connection button is rendered."""
        _go(app, "Settings")
        btn_keys = [b.key for b in app.button]
        assert "test_llm" in btn_keys

    def test_save_llm_button(self, app):
        """Save LLM settings button is rendered."""
        _go(app, "Settings")
        btn_keys = [b.key for b in app.button]
        assert "save_llm" in btn_keys


# ---------------------------------------------------------------------------
# Memory Journal Tests
# ---------------------------------------------------------------------------


class TestMemoryJournal:
    """Memory Journal viewer and management controls."""

    def test_memory_journal_subheader(self, app):
        """Memory Journal subheader is rendered."""
        _go(app, "Settings")
        subheaders = [s.value for s in app.subheader]
        assert "Memory Journal" in subheaders

    def test_clear_journal_button(self, app):
        """Clear Journal button is rendered."""
        _go(app, "Settings")
        btn_keys = [b.key for b in app.button]
        assert "clear_journal" in btn_keys

    def test_add_entry_button(self, app):
        """Add Entry button is rendered."""
        _go(app, "Settings")
        btn_keys = [b.key for b in app.button]
        assert "add_entry_btn" in btn_keys

    def test_journal_viewer_present(self, app):
        """Journal viewer markdown block is rendered."""
        _go(app, "Settings")
        markdowns = [m.value for m in app.markdown]
        # The journal viewer renders a div with max-height style
        assert any("max-height" in m for m in markdowns)