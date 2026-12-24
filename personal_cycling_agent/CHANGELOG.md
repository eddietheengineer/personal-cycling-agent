# Changelog

## 1.0.1

- **Route heatmap rewritten**: GPS tracks are now drawn as connected line segments, colored by how often each stretch was ridden (quantile density buckets, blue → red). Frequently-ridden roads show hot.
- **GPS coordinates fixed**: FIT `position_lat`/`position_long` are semicircles, not 1e7-scaled degrees. Routes previously plotted in the wrong place (e.g. Louisville rides appeared in Montana) now plot correctly.
- **Routes populated on sync**: GPS points are extracted during normal activity sync and FIT reparse, not only via the manual `--sync-routes` CLI.
- **Heatmap performance**: data load and trace building are cached (keyed on DB mtime/size), with a bounding-box SQL pre-filter, so reruns no longer rescan the route table.
- **Dependencies updated to latest**: `certifi` 2026.11.20 (above the eMudhra/emSign CA removal, GHSA-6q48-6c7w-9gw2), pandas 3.1.2, numpy 2.5.5, scikit-learn 1.10.0, plotly 7.3.0, streamlit 1.69.0, and all transitive packages; CI actions bumped to v7.
- **ML prediction + prescription engine reach the coach**: `run_analyze` now bakes ML readiness prediction and prescription-engine output into `latest_analysis.json`, and the prompt builder surfaces both in coach chat.
- **Sync reliability**: auto-sync skips firing while a reparse is running; scheduler interval changes, initial-sync, and double-loop races fixed.

## 1.0.0

- Initial release as Home Assistant Add-on
- Garmin Connect activity and stream sync
- Power and heart rate zone analysis
- W' capacity estimation
- Route heatmap visualization
- Athlete profile management via dashboard **Profile** tab and add-on configuration UI
- Persistent Garmin token storage for seamless restarts
- Streamlit dashboard with Ingress support for Home Assistant embedding