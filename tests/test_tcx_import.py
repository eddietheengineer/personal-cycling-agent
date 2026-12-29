"""Tests for TCX parsing and import (browser-upload path)."""

import shutil
from pathlib import Path

import pytest

from src.ingestion import garmin_pipeline

TCX_FILE = Path.home() / "Archived Power Files" / "2012-06-24 13-26-58.tcx"


@pytest.fixture
def tcx_path(tmp_path):
    if not TCX_FILE.exists():
        pytest.skip(f"fixture TCX file not present: {TCX_FILE}")
    dest = tmp_path / TCX_FILE.name
    shutil.copyfile(TCX_FILE, dest)
    return dest


def test_parse_tcx_session_metrics(tcx_path):
    result = garmin_pipeline.parse_tcx_file(tcx_path)
    assert result is not None
    assert result.sport == "cycling"
    assert result.start_time is not None
    assert result.start_time.year == 2012
    assert result.duration_ms == pytest.approx(9694, abs=2)
    assert result.distance_m == pytest.approx(56925, abs=10)
    assert result.power_values, "expected power samples from TPX/Watts"
    assert result.hr_values, "expected heart-rate samples"
    assert result.avg_power is not None and result.max_power is not None


def test_import_tcx_file(env_vars, tmp_path, tcx_path):
    db_path = str(tmp_path / "db.sqlite")
    result = garmin_pipeline.import_local_files(tcx_path, db_path=db_path)

    assert result["found"] == 1
    assert result["imported"] == 1
    assert result["failed"] == 0
    # First trackpoint 2012-06-24T18:26:59Z -> local (EDT, UTC-4).
    assert result["imported_starts"] == ["2012-06-24 14:26:59"]

    import sqlite3
    conn = sqlite3.connect(db_path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM activities").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM activity_streams").fetchone()[0] > 0
    finally:
        conn.close()

    # Re-import is a duplicate (start within the window).
    again = garmin_pipeline.import_local_files(tcx_path, db_path=db_path)
    assert again["imported"] == 0
    assert again["skipped_duplicates"] == 1


def test_parse_tcx_garbage_returns_none(tmp_path):
    bad = tmp_path / "bad.tcx"
    bad.write_text("not xml at all")
    assert garmin_pipeline.parse_tcx_file(bad) is None
