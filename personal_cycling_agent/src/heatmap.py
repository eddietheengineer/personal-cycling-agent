"""Pure heatmap path building (no Streamlit dependency).

Turns thinned GPS points (from visualize._load_heatmap_points) into
deck.gl PathLayer data: one path per activity segment, split at GPS
gaps, colored by quantile bucket of mean visit density.
"""

import numpy as np
import pandas as pd


def build_heatmap_paths(df: pd.DataFrame, cell_rides: dict | None = None) -> list[dict]:
    """Build deck.gl PathLayer data from thinned points.

    Each segment (run of thinned points within one activity, split at
    GPS gaps) becomes one path, colored by quantile bucket of mean
    visit density so colors spread across the range. Paths are
    rendered on the GPU by deck.gl, so pan/zoom stays fast at full
    resolution; the data is built once and disk-cached.

    Each path also carries ``rides``: up to 5 distinct rides through
    the segment's cells (from *cell_rides*, keyed by ``(cell_lat,
    cell_lon)``), ranked by total ride distance descending, for the
    map tooltip. Without *cell_rides* it falls back to the segment's
    own activity.
    """
    palette = [(49, 54, 149), (69, 117, 180), (116, 173, 209), (255, 255, 191),
               (253, 174, 97), (244, 109, 67), (215, 48, 39), (165, 0, 38)]

    def _first(col, start, idx):
        """First non-null value of *col* in group[start:idx], or None."""
        if col not in group:
            return None
        for value in group[col].to_numpy()[start:idx]:
            if value is not None and str(value) != "nan":
                return str(value)
        return None

    def _top_rides(start, idx):
        """Top 5 rides through this segment's cells, by distance desc."""
        if cell_rides and "cell_lat" in group and "cell_lon" in group:
            by_id = {}
            for clat, clon in zip(group["cell_lat"].to_numpy()[start:idx],
                                  group["cell_lon"].to_numpy()[start:idx]):
                for ride in cell_rides.get((int(clat), int(clon)), []):
                    by_id.setdefault(ride["activity_id"], ride)
            rides = sorted(
                by_id.values(),
                key=lambda r: (r.get("distance") is not None, r.get("distance") or 0, r.get("date") or ""),
                reverse=True,
            )[:5]
            return [{
                "date": r.get("date"),
                "activity_name": r.get("activity_name") or r.get("activity_type") or "Activity",
                "distance": r.get("distance"),
            } for r in rides]
        # Fallback: no cell lookup — the segment's own activity only.
        date = _first("date", start, idx)
        if not date:
            return []
        dist = _first("distance", start, idx)
        return [{
            "date": date[:10],
            "activity_name": _first("activity_name", start, idx) or _first("activity_type", start, idx) or "Activity",
            "distance": float(dist) if dist not in (None, "") else None,
        }]

    paths = []
    for activity_id, group in df.groupby("activity_id", sort=False):
        lats = group["lat"].to_numpy()
        lons = group["lon"].to_numpy()
        visits = group["visits"].to_numpy()
        ride_counts = group["ride_count"].to_numpy() if "ride_count" in group else visits
        breaks = group["break_before"].to_numpy() if "break_before" in group else np.zeros(len(group), dtype=bool)
        start = 0
        for idx in range(1, len(group) + 1):
            if idx == len(group) or breaks[idx]:
                date = _first("date", start, idx)
                name = _first("activity_name", start, idx)
                activity_type = _first("activity_type", start, idx)
                paths.append({
                    "path": [[float(lon), float(lat)] for lon, lat in zip(lons[start:idx], lats[start:idx])],
                    "activity_id": activity_id,
                    "visits": float(visits[start:idx].mean()),
                    # Distinct rides through this segment's cells, not raw
                    # GPS samples: the "how many times" number for tooltips.
                    "ride_count": int(round(float(ride_counts[start:idx].mean()))),
                    "date": date[:10] if date else None,
                    "activity_name": name or activity_type or "Activity",
                    "activity_type": activity_type,
                    "rides": _top_rides(start, idx),
                })
                start = idx
    if not paths:
        return []
    means = np.array([p["visits"] for p in paths])
    edges = np.unique(np.percentile(means, np.linspace(0, 100, len(palette) + 1)))
    bucket_of = np.clip(np.searchsorted(edges, means, side="right") - 1, 0, len(palette) - 1)
    for path, bucket in zip(paths, bucket_of):
        path["color"] = (*palette[bucket], 255)
    return paths
