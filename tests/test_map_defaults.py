"""Tests for persisted Map page defaults (city / radius)."""

import json
import os
from pathlib import Path

import pytest

from src.config import schedule


@pytest.fixture
def vault(tmp_path, monkeypatch):
    vault = tmp_path / "vault"
    vault.mkdir()
    monkeypatch.setenv("CYCLING_AGENT_VAULT", str(vault))
    return vault


def test_no_defaults_file_returns_none(vault):
    assert schedule.load_map_defaults() is None


def test_save_and_load_roundtrip(vault):
    schedule.save_map_defaults("Louisville, Kentucky", 100)
    assert schedule.load_map_defaults() == ("Louisville, Kentucky", 100)
    assert json.loads((vault / "map_defaults.json").read_text()) == {
        "city": "Louisville, Kentucky",
        "radius_miles": 100,
    }


def test_load_rejects_out_of_range_radius(vault):
    (vault / "map_defaults.json").write_text(
        json.dumps({"city": "Louisville, Kentucky", "radius_miles": 9999})
    )
    assert schedule.load_map_defaults() is None


def test_load_rejects_corrupt_file(vault):
    (vault / "map_defaults.json").write_text("{not json")
    assert schedule.load_map_defaults() is None
