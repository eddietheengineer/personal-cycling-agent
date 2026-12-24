"""Pure heatmap path building (no Streamlit dependency).

Turns thinned GPS points (from visualize._load_heatmap_points) into
deck.gl PathLayer data: one path per activity segment, split at GPS
gaps, colored by quantile bucket of mean visit density.
"""

import numpy as np
import pandas as pd


def build_heatmap_paths(df: pd.DataFrame) -> list[dict]:
    """Build deck.gl PathLayer data from thinned points.

    Each segment (run of thinned points within one activity, split at
    GPS gaps) becomes one path, colored by quantile bucket of mean
    visit density so colors spread across the range. Paths are
    rendered on the GPU by deck.gl, so pan/zoom stays fast at full
    resolution; the data is built once and disk-cached.
    """
    palette = [(49, 54, 149), (69, 117, 180), (116, 173, 209), (255, 255, 191),
               (253, 174, 97), (244, 109, 67), (215, 48, 39), (165, 0, 38)]
    paths = []
    for activity_id, group in df.groupby("activity_id", sort=False):
        lats = group["lat"].to_numpy()
        lons = group["lon"].to_numpy()
        visits = group["visits"].to_numpy()
        breaks = group["break_before"].to_numpy() if "break_before" in group else np.zeros(len(group), dtype=bool)
        start = 0
        for idx in range(1, len(group) + 1):
            if idx == len(group) or breaks[idx]:
                paths.append({
                    "path": [[float(lon), float(lat)] for lon, lat in zip(lons[start:idx], lats[start:idx])],
                    "activity_id": activity_id,
                    "visits": float(visits[start:idx].mean()),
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
