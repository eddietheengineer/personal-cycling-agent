# Changelog

## 1.0.25

- **Map tile demand reduced**: the rendered map HTML is now cached across Streamlit reruns, and the tile layer fetches only when panning stops (`updateWhenIdle`), keeps tiles in a larger buffer, and caps zoom at 15. Esri tiles are already browser-cached for 24 hours; a server-side tile proxy is not possible under HA ingress (single Streamlit port, no custom routes).

## 1.0.24

- **Map basemap switched off OpenStreetMap**: the Map page now uses Esri World Street Map (no API key, attribution shown) instead of OSM's volunteer-run tile servers, which blocked the app for exceeding their usage policy.

## 1.0.23

- **Map heatmap tooltips list the top 5 rides through a section**: hovering now shows the total ride count plus up to 5 days, ranked by ride distance (longest first) with each ride's distance. The disk cache was version-bumped so stale tooltip data is not reused.

## 1.0.22

- **Map heatmap tooltips now show when and how often**: hovering a route segment shows its date, ride name, and how many distinct rides passed through that stretch (previously a generic `Activity {id}` label with a raw GPS-sample count). The disk cache was version-bumped so stale tooltip-less data is not reused.

## 1.0.21

- Fixed stale outlier rows surviving the bad-power filter: flagged rides now have their old `activity_metrics` row deleted (and their stale `ride_cp` purged from the rolling 90-day CP window), so Trends no longer keeps plotting 500+ W CP peaks after a rebuild.

## 1.0.20

- Fixed a crash in the new Power Data Filter: float `value` with int `min_value`/`max_value`/`step` raised `StreamlitMixedNumericTypesError` on the Settings page.

## 1.0.19

- **Configurable bad-power filter (Settings → Power Data Filter)**: rides whose power data looks bad are skipped for power metrics (HR-based TSS instead) when their CP exceeds an absolute cap, exceeds a factor × the median of prior rides, or shows high power at low HR. Replaces hand-maintained exclusion lists; the iBike (wind/grade power, 2011–2012) is now identified by its record fields instead of mis-tagging every Edge 500 ride `garmin:979`.

## 1.0.18

- **Glitch power samples clamped to 0 W**: FIT record power below 0 or above 2000 W (uint16-wrap glitches like 65505 W, i.e. −31 as int16, from the old Garmin Vector) is now stored as 0 W at parse time, and session `max_power` is recomputed from the cleaned records. Charts and all analytics see the same cleaned values.
- **"Extract Power Meter Info" always visible**: it was hidden whenever any power meter was already tagged, so older untagged FIT files could never be scanned. Extraction also skips anonymous `device_info` frames instead of tagging activities `"None:None"`.

## 1.0.17

- **Upload activity files from the browser**: Settings now has an "Upload Activity Files" section accepting `.tcx` and `.fit` files. Uploaded activities are parsed, deduplicated against existing start times, and stored in the vault — no local folders or Garmin sync needed.
- **Local FIT/TCX import**: added `import_local_files()` for importing FIT and TCX files from local folders (e.g. the 2011–2015 year folders) that have no Garmin activity ID, under synthetic negative IDs.

## 1.0.16

- **Rebuild Analysis / boot analyze no longer OOM-killed on HA**: `run_analyze` batch-loaded every stream row for every activity into memory and the kernel killed the process mid-analyze (no metrics, no error shown). Streams are now fetched lazily, one activity at a time (peak RSS 256 MB on the full history).

## 1.0.15

- **Rebuild Analysis no longer drops you back to Dashboard**: the background-task wait blocked the script thread for the whole analyze; on reconnect Streamlit restarted with a fresh session (nav reset to Dashboard). The wait is now a non-blocking progress + short rerun poll, keeping the session alive.

## 1.0.14

- **Rebuild Analysis now reports back**: after a rebuild, Settings shows how many activities have TSS and the latest TSS date, and warns if power meters are still excluded (their rides were skipped). The filter also shows a live "Analysis status" caption. `run_analyze` no longer crashes on a non-numeric `RESTING_HR`/`MAX_HR` env value.

## 1.0.13

- **Power meter filter rewritten**: replaced the inverted Include toggles and parallel session-state list with "Exclude \<meter\>" checkboxes whose values are the source of truth; the saved file is written from the widgets on every render and a "Saved: …" caption confirms what persisted. Added AppTest regression tests for save/load in both directions.

## 1.0.12

- **Power meter filter fixed**: toggles were inverted (on excluded, off included) and the saved exclusion file was never loaded, so every render re-excluded all meters. Toggles now read "Include …", load from the saved file, and persist immediately. Added a real **Rebuild Analysis** button next to the filter (previously referenced but nonexistent).

## 1.0.11

- Removed the activity month-coverage warning from Settings; sparse early history is expected and was only noise.

## 1.0.10

- **Missing ride months fixed**: activity discovery no longer stops at the first activity at/below the sync cursor (same-day and unsorted rides were dropped), an interrupted sync's resume offset is no longer overwritten by the cursor update, and unbounded re-syncs skip already-parsed FITs. Settings now shows activity month coverage and flags months with no rides.

## 1.0.9

- **Missing-days check fixed**: gap list is now limited to the last 90 days (was dumping 2,019 sparse-history days since 2016), and backfill fetches in 30-day windows instead of one multi-year request that returned 0 records. Days with a daily summary but no steps/weight are now fetched too, and a 0-record sync explains why.

## 1.0.8

- **Missing wellness days check**: Settings now lists calendar days passed by the sync cursor with no wellness row, and a one-click backfill re-fetches just that range without wiping existing data or moving the cursor backwards.

## 1.0.7

- **Heatmap rendering fixed**: deck.gl required WebGL2, which many browsers/embedded environments lack, leaving a blank map. The heatmap now uses Leaflet with a canvas renderer (no WebGL), drawing all thinned points as one GeoJSON layer — pan/zoom stays fast at full resolution, with built-in +/- controls and double-click zoom.

## 1.0.6

- **Heatmap rendered with deck.gl (GPU)**: tracks are now sent once as vector paths and pan/zoom runs natively in WebGL, like Strava's heatmap and Jonathan O'Keeffe's polyline map — no re-render on interaction. Replaces Plotly `Scattermap` traces.
- Path building extracted to `src/heatmap.py` (pure, unit-tested); the vault disk cache now stores path data.

## 1.0.5

- **GPS filtering**: isolated teleport spikes and impossible coordinates are dropped; tracks break at jumps > 500 m or time gaps > 120 s instead of drawing straight lines across voids. New `elapsed_sec` column on `activity_routes` (migration included) records FIT record timing.
- **Track fidelity**: thinning is now by arc length (every ~100 m at zoom 8, halving per zoom level) instead of by the clock, so curves keep their shape.

## 1.0.4

- **Zoom buttons**: − Zoom out / Reset zoom / + Zoom in controls above the heatmap. Double-click and scroll-wheel zoom already work on the map itself.

## 1.0.3

- **Disk cache for the heatmap**: the rendered heatmap is persisted in the vault (`map_cache.pkl`) keyed on DB mtime/size, center, and radius, so restarts render in ~1.3 s instead of ~6.7 s cold.

## 1.0.2

- **Persistent map defaults**: last-used city and radius are saved and restored across sessions.
- **Connected tracks**: heatmap draws connected line segments instead of points, with density computed on the full point set.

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