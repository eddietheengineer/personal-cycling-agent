"""Tests for import_local_fit_files (local FIT folders, no network)."""

import shutil
import sqlite3
from pathlib import Path

import pytest

from src.ingestion import garmin_pipeline

SOURCE_FIT = Path.home() / "2012 TCX" / "2012-01-19-12-00-49.fit"


@pytest.fixture
def source_dir(tmp_path):
    if not SOURCE_FIT.exists():
        pytest.skip(f"fixture FIT file not present: {SOURCE_FIT}")
    src = tmp_path / "2012 TCX"
    src.mkdir()
    shutil.copyfile(SOURCE_FIT, src / SOURCE_FIT.name)
    return src


def _count(db_path, table):
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    finally:
        conn.close()


def test_imports_missing_fit_and_is_idempotent(env_vars, tmp_path, source_dir):
    db_path = str(tmp_path / "db.sqlite")
    result = garmin_pipeline.import_local_fit_files(source_dir, db_path=db_path)

    assert result["found"] == 1
    assert result["imported"] == 1
    assert result["skipped_duplicates"] == 0
    assert result["failed"] == 0
    assert result["imported_starts"] == ["2012-01-19 12:00:49"]

    assert _count(db_path, "raw_activities") == 1
    assert _count(db_path, "raw_fit_sessions") == 1
    assert _count(db_path, "activities") == 1
    assert _count(db_path, "activity_streams") > 0

    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute(
            "SELECT id, start_date FROM activities"
        ).fetchone()
    finally:
        conn.close()
    assert row[0].startswith("garmin_-")
    assert row[1] == "2012-01-19 12:00:49"

    # Second run: same start time is a duplicate, nothing new stored.
    again = garmin_pipeline.import_local_fit_files(source_dir, db_path=db_path)
    assert again["imported"] == 0
    assert again["skipped_duplicates"] == 1
    assert _count(db_path, "activities") == 1


def test_dry_run_imports_nothing(env_vars, tmp_path, source_dir):
    db_path = str(tmp_path / "db.sqlite")
    result = garmin_pipeline.import_local_fit_files(
        source_dir, db_path=db_path, dry_run=True
    )
    assert result["imported"] == 1
    assert _count(db_path, "raw_activities") == 0
    assert _count(db_path, "activities") == 0


def test_duplicate_content_in_two_dirs_imported_once(env_vars, tmp_path, source_dir):
    db_path = str(tmp_path / "db.sqlite")
    other = tmp_path / "copy"
    other.mkdir()
    shutil.copyfile(SOURCE_FIT, other / SOURCE_FIT.name)

    result = garmin_pipeline.import_local_fit_files(
        [source_dir, other], db_path=db_path
    )
    assert result["found"] == 1
    assert result["imported"] == 1
    assert _count(db_path, "activities") == 1


def test_missing_source_dir_raises(tmp_path):
    with pytest.raises(FileNotFoundError):
        garmin_pipeline.import_local_fit_files(
            Path.home() / "definitely-not-a-real-dir", db_path=str(tmp_path / "db.sqlite")
        )
