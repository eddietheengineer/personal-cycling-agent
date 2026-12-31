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


def test_tooltip_fields_carry_date_name_and_ride_count():
    """Paths must carry when/how-many-times info for the map tooltip."""
    df = pd.DataFrame(
        [
            (38.250, -85.75, 12, "a", True, 3, "2024-05-01 07:30:00", "Morning Ride", "cycling"),
            (38.251, -85.75, 12, "a", False, 3, "2024-05-01 07:30:00", "Morning Ride", "cycling"),
            (38.250, -85.75, 4, "b", True, 1, "2024-06-02 18:00:00", None, "cycling"),
        ],
        columns=["lat", "lon", "visits", "activity_id", "break_before",
                 "ride_count", "date", "activity_name", "activity_type"],
    )
    paths = build_heatmap_paths(df)
    assert paths[0]["date"] == "2024-05-01"
    assert paths[0]["activity_name"] == "Morning Ride"
    assert paths[0]["ride_count"] == 3  # distinct rides, not visits=12 samples
    # Missing name falls back to the activity type, not the opaque id.
    assert paths[1]["activity_name"] == "cycling"
    assert paths[1]["ride_count"] == 1


def test_top_rides_ranked_by_distance_and_capped_at_five():
    """Segment rides: union of its cells, deduped, longest first, max 5."""
    df = pd.DataFrame(
        [(38.250, -85.75, 1, "a", True, 19000, 19000)],
        columns=["lat", "lon", "visits", "activity_id", "break_before",
                 "cell_lat", "cell_lon"],
    )
    cell_rides = {(19000, 19000): [
        {"activity_id": f"r{i}", "date": f"2024-0{i}-01", "activity_name": f"Ride {i}",
         "activity_type": "cycling", "distance": i * 10000.0}
        for i in range(1, 8)  # 7 rides, 10k..70k m
    ]}
    (path,) = build_heatmap_paths(df, cell_rides=cell_rides)
    assert [r["distance"] for r in path["rides"]] == [70000.0, 60000.0, 50000.0, 40000.0, 30000.0]
    assert path["rides"][0]["date"] == "2024-07-01"


def test_top_rides_unions_cells_and_dedupes_activity():
    """A ride through two cells of a segment appears once."""
    df = pd.DataFrame(
        [(38.250, -85.75, 1, "a", True, 19000, 19000),
         (38.251, -85.75, 1, "a", False, 19001, 19000)],
        columns=["lat", "lon", "visits", "activity_id", "break_before",
                 "cell_lat", "cell_lon"],
    )
    ride = {"activity_id": "x", "date": "2024-05-01", "activity_name": "Long",
            "activity_type": "cycling", "distance": 50000.0}
    cell_rides = {(19000, 19000): [ride],
                  (19001, 19000): [ride, {"activity_id": "y", "date": "2024-06-01",
                                          "activity_name": "Short", "activity_type": "cycling",
                                          "distance": 10000.0}]}
    (path,) = build_heatmap_paths(df, cell_rides=cell_rides)
    assert [r["activity_name"] for r in path["rides"]] == ["Long", "Short"]


def test_top_rides_fallback_to_own_activity_without_cell_rides():
    df = pd.DataFrame(
        [(38.250, -85.75, 1, "a", True, "2024-05-01 07:30:00", "Morning Ride", "cycling", 42100.0)],
        columns=["lat", "lon", "visits", "activity_id", "break_before",
                 "date", "activity_name", "activity_type", "distance"],
    )
    (path,) = build_heatmap_paths(df)
    assert path["rides"] == [{"date": "2024-05-01", "activity_name": "Morning Ride", "distance": 42100.0}]


def test_tooltip_fields_default_without_metadata_columns():
    """Legacy callers without date/ride_count columns still build paths."""
    df = _df([(38.25, -85.75, 2, "garmin_1", True)])
    (path,) = build_heatmap_paths(df)
    assert path["date"] is None
    assert path["activity_name"] == "Activity"
    assert path["ride_count"] == 2  # falls back to visits
