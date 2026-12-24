"""Unit tests for src.heatmap.build_heatmap_paths (pure, no Streamlit)."""

import sys
from pathlib import Path

import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from src.heatmap import build_heatmap_paths


def _df(rows):
    return pd.DataFrame(rows, columns=["lat", "lon", "visits", "activity_id", "break_before"])


def test_all_points_plotted():
    """Every input point appears in exactly one path."""
    df = _df([(38.25 + i * 0.001, -85.75 + i * 0.001, 1, "garmin_1", i == 0) for i in range(50)])
    paths = build_heatmap_paths(df)
    lats = [lat for p in paths for lon, lat in p["path"]]
    assert len(lats) == 50
    assert min(lats) == pytest.approx(38.25)
    assert max(lats) == pytest.approx(38.299)
    assert all(len(p["color"]) == 4 and p["color"][3] == 255 for p in paths)


def test_break_before_splits_path():
    """A flagged gap starts a new path instead of joining the line."""
    df = _df([
        (38.250, -85.75, 1, "garmin_1", True),
        (38.251, -85.75, 1, "garmin_1", False),
        (38.252, -85.75, 1, "garmin_1", False),
        (38.300, -85.75, 1, "garmin_1", True),  # jump
    ])
    paths = build_heatmap_paths(df)
    assert len(paths) == 2
    assert [lat for lon, lat in paths[0]["path"]] == [38.250, 38.251, 38.252]
    assert [lat for lon, lat in paths[1]["path"]] == [38.300]


def test_activities_are_separate_paths():
    """Different activities never share a path."""
    df = _df([
        (38.250, -85.75, 1, "a", True),
        (38.251, -85.75, 1, "a", False),
        (38.250, -85.75, 1, "b", True),
        (38.251, -85.75, 1, "b", False),
    ])
    paths = build_heatmap_paths(df)
    assert len(paths) == 2
    assert {p["activity_id"] for p in paths} == {"a", "b"}


def test_empty_input():
    assert build_heatmap_paths(pd.DataFrame(columns=["lat", "lon", "visits", "activity_id"])) == []
