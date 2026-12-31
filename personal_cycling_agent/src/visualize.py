"""
Streamlit visualization dashboard for cycling telemetry data.

Launch with:
    streamlit run src/visualize.py
    or
    python3 -m src.main --visualize

Requires plotly and streamlit in requirements.txt.

NOTE on units from Garmin Connect:
  - duration is stored in seconds (converted from Garmin ms on ingest)
  - distance is stored in meters
  - speed in activity_streams is m/s
  - elapsed in activity_streams is seconds
"""

import os
import sys
import time
import queue
import logging
logging.basicConfig(level=logging.WARNING)
logger = logging.getLogger(__name__)
from datetime import date, timedelta
from pathlib import Path

import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
import streamlit as st

# Ensure project root is on sys.path so `src.*` imports work regardless of how
# the script is invoked (streamlit run sets cwd to the script's directory).
_project_root = Path(__file__).resolve().parent.parent
if str(_project_root) not in sys.path:
    sys.path.insert(0, str(_project_root))

from src import config
from src.config.constants import (
    SYNC_LOG_CAP,
    DEFAULT_CTL_FALLBACK,
    DEFAULT_ATL_FALLBACK,
    READINESS_GOOD_THRESHOLD,
    READINESS_MODERATE_THRESHOLD,
    CTL_VERY_HIGH,
    CTL_HIGH,
    CTL_MODERATE,
    TSB_FRESH,
    TSB_NEUTRAL_FLOOR,
    TSB_TIRED,
    MAX_SYNC_DAYS,
    MS_TO_KMH,
    MS_TO_MPH,
    MILES_TO_KM,
    EARTH_RADIUS_KM,
    HTTP_TIMEOUT_SEC,
)
from src.db.store import CyclingDB
from src.analytics.training_load import compute_training_load_history
from src.ui_helpers import (
    _build_zone_chart,
    _downsample,
    _elapsed_to_minutes,
    _format_duration,
    _distance_km,
    _format_distance,
    _format_elevation,
    _format_speed_label,
    _format_altitude_label,
    _get_units_system,
    _make_zones,
    _parse_profile_text,
    _stream_id,
    _zone_for_value,
    _ZONE_RANGES,
    _HR_RANGES,
    _LIGHT_COLORS,
    _DARK_COLORS,
)


# Sync progress helpers (background thread → session state bridge)
# ---------------------------------------------------------------------------
# IMPORTANT: Background threads CANNOT write to st.session_state (no ScriptRunContext).
# BackgroundSync/BackgroundTask store progress internally in TaskResult (thread-safe).
# The UI block-waits on the main thread, reading snapshot() and updating st.status().

def _sync_progress_callback(pct: int, msg: str) -> None:
    """Write progress to session state. Called ONLY from main thread."""
    entry = f"[{pct}%] {msg}"
    log = st.session_state.sync_log
    # Skip if the last log entry has the same message text (different pct only)
    if log:
        last_msg = log[-1].split("] ", 1)[-1] if "] " in log[-1] else log[-1]
        if last_msg == msg:
            # Update progress without duplicating the log line
            log[-1] = entry
            st.session_state.sync_log = log
            st.session_state.sync_progress = pct
            return
    log.append(entry)
    # Cap log to avoid websocket frame overflow on long historical syncs
    if len(log) > SYNC_LOG_CAP:
        st.session_state.sync_log = log[-SYNC_LOG_CAP:]
    st.session_state.sync_progress = pct


def _wait_for_task(bg, syncing_key="syncing", rearsing_key=None, sync_mode_key="sync_mode") -> dict | None:
    """Block-wait for a background task to complete, updating progress in real-time.

    Uses st.status() for live progress updates. Blocks the main thread until
    the background task completes or fails.

    On re-entry (e.g. page refresh), resumes from the current snapshot so
    progress is not lost.

    Returns the result dict on success, None on failure (error stored in session state).
    """
    import time

    # Read current state before rendering so we resume from where we left off
    initial = bg.snapshot()
    initial_pct = initial["progress"]
    initial_stage = initial["stage"]
    initial_status = initial["status"]

    # If task already finished, handle immediately without showing progress UI
    if initial_status == "completed":
        result = initial.get("result", {})
        return result
    if initial_status == "failed":
        st.session_state.sync_error = initial.get("error", "Unknown error")
        return None

    # Build a unique key for the cancel button so sync/reparse don't collide
    cancel_key = f"stop_{syncing_key}_{rearsing_key or ''}"

    with st.status(f"Sync: {initial_stage}", expanded=True) as status:
        # Create stable placeholders that update in-place each loop iteration
        progress_placeholder = st.empty()
        progress_placeholder.progress(initial_pct / 100.0)

        # Cancel button — unique key per task type
        if st.button("⏹ Stop Sync", key=cancel_key, type="secondary", use_container_width=True):
            st.session_state[syncing_key] = False
            if rearsing_key is not None:
                st.session_state[rearsing_key] = False
            bg.cancel()

        # Create log expander once, with an empty placeholder inside
        with st.expander("Sync Log", expanded=True):
            log_placeholder = st.empty()

        # Seed log from accumulated session state (persists across refreshes)
        log = st.session_state.get("sync_log", [])
        display_lines = list(reversed(log[-50:])) if log else [initial_stage]
        log_text = "\n".join(display_lines)
        log_placeholder.code(log_text, language="text")

        while True:
            snapshot = bg.snapshot()
            pct = snapshot["progress"]
            stage = snapshot["stage"]

            # Drain progress queue from background thread (thread-safe bridge)
            if hasattr(bg, "_progress_queue"):
                while not bg._progress_queue.empty():
                    try:
                        pct, msg = bg._progress_queue.get_nowait()
                        _sync_progress_callback(pct, msg)
                    except queue.Empty:
                        break

            # Update session state for log display
            _sync_progress_callback(pct, stage)

            # Update status display in-place
            status.update(label=f"Sync: {stage}", state="running", expanded=True)
            progress_placeholder.progress(pct / 100.0)

            # Update log text in-place — newest first so latest is always visible
            log = st.session_state.get("sync_log", [])
            # Show only last 50 lines to keep websocket frames small
            display_lines = list(reversed(log[-50:])) if log else [stage]
            log_text = "\n".join(display_lines)
            log_placeholder.code(log_text, language="text")

            if snapshot["status"] == "completed":
                result = snapshot.get("result", {})
                status.update(label="Sync complete!", state="complete", expanded=False)
                return result
            elif snapshot["status"] == "failed":
                err = snapshot.get("error", "Unknown error")
                status.update(label=f"Sync failed: {err}", state="complete", expanded=True)
                st.session_state.sync_error = err
                return None

            # Check if user cancelled via session state
            if not st.session_state.get(syncing_key) and (rearsing_key is None or not st.session_state.get(rearsing_key)):
                bg.cancel()
                return None

            time.sleep(0.5)
def _clear_sync_flags() -> None:
    """Clear all sync-related session state flags."""
    st.session_state.syncing = False
    st.session_state.rearsing = False
    st.session_state.sync_origin = ""
    st.session_state.sync_mode = ""
    # Invalidate the analysis cache so the next render picks up fresh data
    st.session_state.pop("_analysis_cache", None)

def _render_sync_progress(origin: str) -> None:
    """Render the sync progress dialog when a sync is running or just completed.

    Only shows progress on the page that initiated the sync (via `origin`).
    This prevents the progress dialog from leaking to unrelated pages.

    Block-waits on the background task, showing live progress via st.status().
    On page refresh, resumes from the current task snapshot so progress is not lost.
    Also re-detects running tasks by checking background task snapshots directly,
    so navigating away and back to the same page still shows the progress window.
    """
    syncing = st.session_state.get("syncing")
    rearsing = st.session_state.get("rearsing")
    sync_origin = st.session_state.get("sync_origin", "")

    # Only show progress on the page that initiated the sync
    if sync_origin and sync_origin != origin:
        return

    # Re-detect: even if flags are cleared, check if a background task is still running
    from src.tasks.worker import get_default_sync, get_default_task
    if not syncing and not rearsing:
        bg_sync = get_default_sync()
        bg_task = get_default_task()
        if bg_sync and bg_sync.is_running:
            syncing = True
            st.session_state.syncing = True
        if bg_task and bg_task.is_running:
            rearsing = True
            st.session_state.rearsing = True

    if not syncing and not rearsing:
        return

    # Ensure session state keys exist
    if "sync_log" not in st.session_state:
        st.session_state.sync_log = []
    if "sync_progress" not in st.session_state:
        st.session_state.sync_progress = 0

    sync_mode = st.session_state.get("sync_mode", "")
    result = None

    # Block-wait for Garmin sync
    if syncing and sync_mode != "prescribe":
        bg = get_default_sync()
        if bg is None:
            _clear_sync_flags()
            st.rerun()
        # Check if task already finished before entering blocking wait
        snap = bg.snapshot()
        if snap["status"] == "completed":
            result = snap.get("result", {})
            if result is not None:
                if sync_mode == "update" and result.get("analysis"):
                    try:
                        analyze_result = result["analysis"]
                        readiness_explanation = _generate_readiness_explanation(analyze_result)
                        _save_readiness_explanation(readiness_explanation, analyze_result)
                        result["analysis"]["readiness_explanation"] = readiness_explanation
                    except Exception:
                        logger.debug("Failed to generate readiness explanation", exc_info=True)
                st.session_state.sync_result = result
            _clear_sync_flags()
            st.rerun()
        elif snap["status"] == "failed":
            st.session_state.sync_error = snap.get("error", "Unknown error")
            _clear_sync_flags()
            st.rerun()
        else:
            result = _wait_for_task(bg, syncing_key="syncing")
            if result is not None:
                if sync_mode == "update" and result.get("analysis"):
                    try:
                        analyze_result = result["analysis"]
                        readiness_explanation = _generate_readiness_explanation(analyze_result)
                        _save_readiness_explanation(readiness_explanation, analyze_result)
                        result["analysis"]["readiness_explanation"] = readiness_explanation
                    except Exception:
                        logger.debug("Failed to generate readiness explanation", exc_info=True)
                st.session_state.sync_result = result
            _clear_sync_flags()
            st.rerun()

    # Block-wait for BackgroundTask (reparse, prescribe)
    if rearsing or (syncing and sync_mode == "prescribe"):
        bg = get_default_task()
        if bg is None:
            _clear_sync_flags()
            st.rerun()
        # Check if task already finished before entering blocking wait
        snap = bg.snapshot()
        if snap["status"] == "completed":
            result = snap.get("result", {})
            st.session_state.sync_result = result
            _clear_sync_flags()
            st.rerun()
        elif snap["status"] == "failed":
            st.session_state.sync_error = snap.get("error", "Unknown error")
            _clear_sync_flags()
            st.rerun()
        else:
            # Non-blocking poll: never block the script thread for the
            # task's duration (the old _wait_for_task loop held it for
            # minutes; on reconnect Streamlit restarts with a fresh
            # session, losing nav_page). Show progress, sleep briefly,
            # and rerun so the session stays alive.
            st.progress(
                snap["progress"] / 100.0,
                text=f"Sync: {snap['stage']}",
            )
            time.sleep(2)
            st.rerun()

# ---------------------------------------------------------------------------
# Page config
# ---------------------------------------------------------------------------
# Handle Home Assistant Ingress path prefix
# Streamlit checks HASSIO_INGRESS env var for native ingress support
st.set_page_config(page_title="Cycling Agent", layout="wide")


# ---------------------------------------------------------------------------
# DB connection (persisted across reruns via session_state)
# ---------------------------------------------------------------------------
if "db" not in st.session_state:
    try:
        config.setup()
        db_path = config.db_path("cycling_agent.sqlite")
        if not db_path.exists():
            st.error(f"Database not found at `{db_path}`. Run `--ingest` first.")
            st.stop()
        st.session_state.db = CyclingDB(str(db_path))
    except Exception as exc:
        st.error(f"Failed to open database: {exc}")
        st.stop()

db = st.session_state.db

# ---------------------------------------------------------------------------
# Auto-sync scheduler (start on first run)
# ---------------------------------------------------------------------------
if "scheduler_started" not in st.session_state:
    st.session_state.scheduler_started = True
    try:
        from src.tasks.scheduler import get_scheduler
        get_scheduler().start()
    except Exception:
        logger.debug("Auto-sync scheduler failed to start", exc_info=True)

# ---------------------------------------------------------------------------
# Seed default wiki pages (first run only)
# ---------------------------------------------------------------------------
if "wiki_seeded" not in st.session_state:
    st.session_state.wiki_seeded = True
    try:
        from src.wiki import seed_default_wiki
        seed_default_wiki()
    except Exception:
        logger.debug("Wiki seeding failed", exc_info=True)

# ---------------------------------------------------------------------------
# Sidebar navigation (compact icon-based)
# ---------------------------------------------------------------------------
st.sidebar.markdown(
    "<style>"
    ".stSidebar .stButton button {width: 100%; text-align: left; padding: 8px 12px;}"
    ".nav-section {font-size: 0.7em; text-transform: uppercase; color: #666; "
    "padding: 12px 0 4px 12px; letter-spacing: 0.05em;}"
    "</style>",
    unsafe_allow_html=True,
)

if "nav_page" not in st.session_state:
    st.session_state.nav_page = "Dashboard"

pages = [
    ("🏠 Dashboard", "Dashboard"),
    ("📋 Activities", "Activity Detail"),
    ("📈 Trends", "Trends"),
    ("🗺 Map", "Map"),
    ("👤 Profile", "Profile"),
    ("🧠 Wiki", "Wiki"),
    ("⚙️ Settings", "Settings"),
]

for label, page_id in pages:
    active = st.session_state.nav_page == page_id
    if st.sidebar.button(label, use_container_width=True, type="primary" if active else "secondary",
                         key=f"nav_{page_id}"):
        st.session_state.nav_page = page_id
        st.rerun()

nav_page = st.session_state.nav_page

# ---------------------------------------------------------------------------
# Zone helpers (theme-aware; kept here due to Streamlit dependency)
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Dashboard — primary view
# ---------------------------------------------------------------------------
def _render_dashboard():
    """Single-page dashboard: week strip, readiness, check-in, coach chat."""
    from src.analytics.weekly_planner import generate_weekly_plan, save_weekly_plan, load_weekly_plan
    from src.memory.journal import load_recent, extract_memories, append_entry

    st.title("Cycling Dashboard")


    # ── Auto-sync status badge ───────────────────────────────────────
    try:
        from src.tasks.scheduler import get_scheduler
        _sched = get_scheduler()
        if _sched.enabled:
            status_icon = "🟢" if _sched.is_running else "🟡"
            st.caption(f"{status_icon} Auto-sync {'running' if _sched.is_running else 'starting'}")
        else:
            st.caption("⚪ Auto-sync off (enable in Settings)")
    except Exception:
        logger.debug("Failed to read auto-sync scheduler status", exc_info=True)

    # ── 7-Day Training Calendar ─────────────────────────────────────────
    _render_week_strip()

    # ── Render progress dialog (dashboard sync) ──────────────────────
    _render_sync_progress(origin="dashboard")

    # ── Show sync errors ──────────────────────────────────────────────
    if st.session_state.get("sync_error"):
        err = st.session_state.sync_error
        st.error(f"Sync failed: {err}")
        if "MFA" in err or "mfa" in err or "two-factor" in err:
            st.info("Your session has expired. Please sign in again on Settings.")
        st.session_state.sync_error = None

    # ── Show sync result ──────────────────────────────────────────────
    if st.session_state.get("sync_result"):
        result = st.session_state.sync_result
        synced = result.get("activities", {}).get("activities_processed", 0)
        st.success(f"Synced {synced} new activities.")
        st.session_state.sync_result = None

    st.divider()

    # ── Readiness Summary ───────────────────────────────────────────────
    _render_readiness_card()

    st.divider()

    # ── Check-in ────────────────────────────────────────────────────────
    _render_dashboard_checkin()

    st.divider()

    # ── Coach Chat ──────────────────────────────────────────────────────
    _render_dashboard_coach()


def _render_week_strip():
    """Compact horizontal 7-day week strip with generate buttons."""
    from src.analytics.weekly_planner import generate_weekly_plan, save_weekly_plan, load_weekly_plan

    plan = load_weekly_plan()

    # Header row with sync + generate buttons
    h_cols = st.columns([4, 1, 1, 1])
    with h_cols[0]:
        st.markdown("**7-Day Plan**", help="Shows today + next 6 days")
        if plan:
            st.caption(f"Plan from {plan.week_start} · {plan.readiness_summary}")
    with h_cols[1]:
        if st.button("🔄 Sync", use_container_width=True, key="sync_dash"):
            if not st.session_state.get("syncing") and not st.session_state.get("rearsing"):
                from src.tasks.worker import background_sync
                background_sync(
                    days=1,
                    unbounded=False,
                    run_analyze_after=True,
                    run_prescribe_after=True,
                )
                st.session_state.syncing = True
                st.session_state.sync_origin = "dashboard"
                st.session_state.sync_mode = "dashboard"
                st.session_state.sync_days = 1
                st.session_state.sync_result = None
                st.session_state.sync_error = None
                st.session_state.sync_log = []
                st.session_state.sync_progress = 0
                st.rerun()
    with h_cols[2]:
        if st.button("📊 Rules", type="primary", use_container_width=True, key="gen_rules_dash"):
            try:
                p = generate_weekly_plan()
                save_weekly_plan(p)
                st.session_state.week_generated = True
                st.rerun()
            except Exception as e:
                st.error(f"Failed: {e}")
    with h_cols[3]:
        if st.button("🤖 AI", use_container_width=True, key="gen_ai_dash"):
            try:
                from src.analytics.weekly_planner import generate_ai_plan
                p = generate_ai_plan()
                save_weekly_plan(p)
                st.session_state.week_generated = True
                st.rerun()
            except Exception as e:
                st.error(f"AI failed: {e}")

    if st.session_state.get("week_generated"):
        st.success("Plan generated!")
        st.session_state.week_generated = False

    if not plan:
        st.info("Click **Rules** or **AI** above to generate your weekly plan.")
        return

    zone_colors = {
        "rest": "#555", "recovery": "#4caf50", "endurance": "#2196f3",
        "threshold": "#ff9800", "vo2": "#f44336", "anaerobic": "#9c27b0", "mixed": "#00bcd4",
    }
    weather_icons = {"clear": "☀️", "cloudy": "⛅", "rain": "🌧", "snow": "❄️", "storm": "⛈"}
    day_labels = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]

    # Fetch weather (cached for 1 hour to avoid per-render HTTP calls)
    from src.services.weather import get_location, get_weekly_forecast
    import time as _time
    _weather_cache = st.session_state.get("_weather_cache", {})
    _weather_ts = _weather_cache.get("ts", 0)
    if _time.time() - _weather_ts > 3600:
        location = get_location()
        if location:
            forecasts = get_weekly_forecast(location[0], location[1])
            st.session_state._weather_cache = {"ts": _time.time(), "data": {f.get("date", ""): f for f in forecasts}}
        else:
            st.session_state._weather_cache = {"ts": _time.time(), "data": {}}
    forecast_map: dict[str, dict] = st.session_state._weather_cache.get("data", {})

    cols = st.columns(7)
    for i, day in enumerate(plan.days):
        col = cols[i]
        color = zone_colors.get(day.session_type, "#555")
        is_today = day.date == date.today().isoformat()

        # Weather: fresh forecast first, fall back to plan data
        fc = forecast_map.get(day.date, {})
        if not fc and day.weather_condition:
            fc = {"condition": day.weather_condition, "temp_max": day.weather_temp_max,
                  "temp_min": day.weather_temp_min, "precipitation_prob": day.weather_precip}
        w_icon = weather_icons.get(fc.get("condition", ""), "🌤")
        tmax_f = fc.get("temp_max", 0)
        tmin_f = fc.get("temp_min", 0)
        w_precip = fc.get("precipitation_prob", 0)

        if is_today:
            col.markdown(f"**{day_labels[day.weekday]}**", help=f"{day.date}")
        else:
            col.markdown(day_labels[day.weekday], help=f"{day.date}")

        # Weather row — always at top
        col.markdown(f"{w_icon} {tmax_f:.0f}°F / {tmin_f:.0f}°F  {w_precip}%", help=fc.get("condition", ""))

        if day.rest_day:
            col.markdown("<div style='color:#666; font-size:0.85em;'>Rest</div>", unsafe_allow_html=True)
        else:
            indoor = "🏠" if day.indoor else "🚴"
            col.markdown(f"<div style='color:{color}; font-weight:600;'>{indoor} {day.session_type.title()}</div>", unsafe_allow_html=True)
            col.caption(f"{day.duration_min}min · TSS {day.target_tss:.0f}")
            if day.description:
                col.caption(day.description)

    # Projected fitness/fatigue/load chart
    if plan:

        # Use plan series if available, otherwise compute from current analysis
        if plan.ctl_series:
            ctl_s, atl_s, tsb_s = plan.ctl_series, plan.atl_series, plan.tsb_series
        else:
            from src.analytics.weekly_planner import _project_ctl_atl
            ctl_val, atl_val = DEFAULT_CTL_FALLBACK, DEFAULT_ATL_FALLBACK
            analysis = _load_analysis()
            if analysis:
                tl = analysis.get("training_load", {})
                ctl_val = tl.get("ctl", DEFAULT_CTL_FALLBACK)
                atl_val = tl.get("atl", DEFAULT_ATL_FALLBACK)
            daily_tss = [d.target_tss for d in plan.days]
            ctl_s, atl_s = _project_ctl_atl(ctl_val, atl_val, daily_tss)
            tsb_s = [c - a for c, a in zip(ctl_s, atl_s)]

        labels = [f"{d.date.split('-')[1]}/{d.date.split('-')[2]}" for d in plan.days]

        fig = go.Figure()
        fig.add_trace(go.Scatter(x=labels, y=ctl_s, name="CTL (Fitness)",
                                  line=dict(color="#2196f3", width=2), mode="lines+markers"))
        fig.add_trace(go.Scatter(x=labels, y=atl_s, name="ATL (Fatigue)",
                                  line=dict(color="#f44336", width=2), mode="lines+markers"))
        fig.add_trace(go.Scatter(x=labels, y=tsb_s, name="TSB (Form)",
                                  line=dict(color="#4caf50", width=2), mode="lines+markers"))

        fig.update_layout(
            height=200, margin=dict(l=50, r=20, t=10, b=30),
            xaxis_title="", yaxis_title="",
            legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="right", x=1),
            paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(0,0,0,0)",
            font=dict(size=11),
        )
        fig.update_xaxes(showgrid=False)
        fig.update_yaxes(showgrid=True, gridcolor="#333")
        st.plotly_chart(fig, use_container_width=True)



def _load_analysis() -> dict | None:
    """Load latest_analysis.json with mtime-based caching."""
    from src import config as cfg
    import json
    result_path = cfg.vault_path() / "data" / "latest_analysis.json"
    if not result_path.exists():
        return None
    try:
        mtime = result_path.stat().st_mtime
    except OSError:
        return None
    cache = st.session_state.get("_analysis_cache", {})
    if cache.get("mtime") == mtime:
        return cache.get("data")
    try:
        with open(result_path) as f:
            data = json.load(f)
        st.session_state._analysis_cache = {"mtime": mtime, "data": data}
        return data
    except Exception:
        logger.debug("Failed to load latest_analysis.json", exc_info=True)
        return None

def _render_readiness_card():
    """Compact readiness status card with metrics."""
    analysis = _load_analysis()
    if analysis is None:
        st.info("No analysis data yet. Use **Update Latest Data** in Settings.")
        return

    readiness = analysis.get("readiness") or {}
    training_load = analysis.get("training_load") or {}
    cp = analysis.get("cp")

    state = readiness.get("state", "unknown").replace("_", " ").title()
    score = readiness.get("composite_score", 0)
    if score >= READINESS_GOOD_THRESHOLD:
        color = "#4caf50"
    elif score >= READINESS_MODERATE_THRESHOLD:
        color = "#ff9800"
    else:
        color = "#f44336"

    st.markdown(f"""
    <div style="background:{color}15; border-left: 4px solid {color};
                 padding: 12px 20px; border-radius: 4px;">
        <div style="font-size: 1.1em; font-weight: 600; color: {color};">
            {state} — Readiness {score:.0f}/100
        </div>
    </div>
    """, unsafe_allow_html=True)

    m_cols = st.columns(6)
    m_cols[0].metric("CP", f"{cp:.0f}W" if cp else "—")
    m_cols[1].metric("CTL", f"{training_load.get('ctl', 0):.0f}")
    m_cols[2].metric("ATL", f"{training_load.get('atl', 0):.0f}")
    m_cols[3].metric("HRV", f"{readiness.get('rmssd', '—')}")
    m_cols[4].metric("RHR", f"{readiness.get('resting_hr', '—')}")

    rec = readiness.get("recommendation", "")
    if rec:
        st.caption(rec)

        # Fitness/Fatigue/Form indicators
        ctl = training_load.get("ctl", 0)
        atl = training_load.get("atl", 0)
        tsb = training_load.get("tsb", 0)

        c_cols = st.columns(3)
        # CTL thresholds per Coggan (TrainingPeaks Performance Manager):
        # <100 undertraining, 100-150 optimal, >150 unsustainable
        if ctl > CTL_VERY_HIGH:
            ctl_status = "🟠 Very high (unsustainable long-term)"
        elif ctl > CTL_HIGH:
            ctl_status = "🟢 Optimal fitness base"
        elif ctl > CTL_MODERATE:
            ctl_status = "🟡 Building (room to add volume)"
        else:
            ctl_status = "🔴 Low (undertraining)"
        c_cols[0].markdown(f"**CTL {ctl:.0f}** {ctl_status}")

        # ATL is recent load — interpret relative to CTL via TSB
        if tsb < -20:
            atl_status = "🔴 Very high (heavy fatigue)"
        elif tsb < 0:
            atl_status = "🟠 Elevated (fatigued)"
        elif tsb < TSB_FRESH:
            atl_status = "🟡 Moderate (normal training)"
        else:
            atl_status = "🟢 Low (recovered)"
        c_cols[1].markdown(f"**ATL {atl:.0f}** {atl_status}")

        # TSB thresholds per Coggan: <−10 not fresh, −10 to +10 neutral, >+10 fresh
        if tsb > TSB_FRESH:
            tsb_status = "🟢 Fresh"
        elif tsb > TSB_NEUTRAL_FLOOR:
            tsb_status = "🟡 Neutral"
        else:
            tsb_status = "🔴 Fatigued"
        c_cols[2].markdown(f"**TSB {tsb:.0f}** {tsb_status}")


def _render_dashboard_checkin():
    """Compact check-in form, expanded if no check-in today."""
    from src.db.store import CyclingDB

    today_str = date.today().isoformat()
    existing = db.get_morning_checkin(today_str)
    expanded = not bool(existing)

    label = "✅ Checked in" if existing else "📝 Morning Check-in"
    with st.expander(label, expanded=expanded):
        if existing:
            st.caption(f"Soreness {existing.get('soreness')} · Stress {existing.get('stress')} · Sleep {existing.get('sleep_quality')} · Mood {existing.get('mood')} · Energy {existing.get('energy')}")
            notes = existing.get("notes")
            if notes:
                st.caption(f"📝 {notes}")
            return

        if "checkin_date" not in st.session_state:
            st.session_state.checkin_date = today_str

        with st.form("dash_checkin_form", clear_on_submit=False):
            c1, c2 = st.columns(2)
            with c1:
                soreness = st.select_slider("Soreness", options=[1,2,3,4,5], value=3,
                    format_func=lambda v: {1:"None",2:"Mild",3:"Moderate",4:"High",5:"Severe"}[v])
                stress = st.select_slider("Life Stress", options=[1,2,3,4,5], value=3,
                    format_func=lambda v: {1:"None",2:"Low",3:"Moderate",4:"High",5:"Overwhelming"}[v])
                sleep_quality = st.select_slider("Sleep Quality", options=[1,2,3,4,5], value=3,
                    format_func=lambda v: {1:"Terrible",2:"Poor",3:"Okay",4:"Good",5:"Great"}[v])
            with c2:
                mood = st.select_slider("Mood", options=[1,2,3,4,5], value=3,
                    format_func=lambda v: {1:"Terrible",2:"Low",3:"Okay",4:"Good",5:"Great"}[v])
                energy = st.select_slider("Energy", options=[1,2,3,4,5], value=3,
                    format_func=lambda v: {1:"None",2:"Low",3:"Moderate",4:"High",5:"Peak"}[v])
                motivation = st.select_slider("Motivation", options=[1,2,3,4,5], value=3,
                    format_func=lambda v: {1:"None",2:"Low",3:"Moderate",4:"High",5:"Peak"}[v])

            cb1, cb2, cb3 = st.columns(3)
            caffeine = cb1.checkbox("☕ Caffeine")
            alcohol = cb2.checkbox("🍺 Alcohol")
            late_meals = cb3.checkbox("🌙 Late Meals")

            notes = st.text_area("Notes", placeholder="Travel day, feeling off...", key="dash_checkin_notes")

            if st.form_submit_button("Save Check-in", type="primary"):
                db.store_morning_checkin({
                    "date": today_str, "soreness": soreness, "stress": stress,
                    "sleep_quality": sleep_quality, "mood": mood, "energy": energy,
                    "motivation": motivation, "caffeine": caffeine, "alcohol": alcohol,
                    "late_meals": late_meals, "notes": notes,
                })
                st.rerun()


# ── Lazy wiki retrieval for coach context ──────────────────────────────

_WIKI_KEYWORDS = {
    "performance": [
        "critical power", "cp", "ftp", "w'", "w prime", "normalized power", "np",
        "tss", "training stress", "ctl", "atl", "tsb", "if", "intensity factor",
        "variability index", "vi", "decoupling", "durability", "power", "threshold",
        "lt1", "lt2", "dfa", "strain", "impulse-response", "banister", "training load",
        "acute chronic", "acwr", "zone", "zones", "power zone", "pdc", "pmax",
        "three-dimensional", "3d ir", "kontro", "skiba", "clarke", "coggan",
        "training zone", "functional threshold", "lactate", "ventilatory threshold",
        "power duration", "power-duration", "work capacity", "aerobic", "anaerobic",
        "glycolytic", "phosphocreatine", "alactic", "oxidative", "energy system",
        "reconstitution", "recovery tau", "detrain", "detraining", "cp decay",
    ],
    "wellness": [
        "hrv", "rmssd", "heart rate variability", "resting hr", "rhr", "sleep",
        "recovery", "readiness", "wellness", "stress", "soreness", "doms",
        "morning", "check-in", "checkin", "fatigue", "sleep quality",
        "baseline", "normality", "kiviniemi", "plews", "swc", "dfa-a1",
        "autonomic", "parasympathetic", "vagal", "orthostatic",
        "multi-modal", "multimodal", "alfonso", "saw", "readiness index",
        "pain", "guardrail", "sleep debt",
    ],
    "ml": [
        "model", "machine learning", "prediction", "predict", "feature",
        "lasso", "regression", "training data", "personal ml", "personal ml",
        "algorithm", "accuracy", "rmse", "drift", "online learning",
        "rothschild", "tidymodels", "z-score", "lag feature", "correlation",
        "pruning", "ewma", "composite score", "well-being score",
        "sleep index", "acwr", "feature engineering",
    ],
    "health": [
        "knee", "injury", "injured", "rehab", "rehabilitation", "recovery",
        "exercise", "stretch", "strengthen", "pt", "physical therapy",
        "patellofemoral", "patellar", "pfp", "pain", "sore", "soreness", "swelling",
        "non-cycling", "cross train", "cross-training", "swimming", "running",
        "quad", "glute", "hamstring", "calf", "hip", "mobility",
        "prehab", "prevention", "biomechanics", "bike fit", "saddle",
        "cleat", "pedal", "alignment", "tracking", "chondromalacia",
        "it band", "itb", "iliotibial", "meniscus", "mcl", "lcl",
        "bursitis", "tendinopathy", "tendinitis", "sprain", "strain",
        "ligament", "cartilage", "joint", "popliteal", "pes anserine",
    ],
}


def _wiki_context_for_question(question: str) -> str:
    """
    Search the wiki for relevant pages based on the user's question.
    Only injects context when the question touches wiki domains.

    Returns a concise context block or empty string.
    """
    q = question.lower()

    # Determine which domains are relevant
    active_domains = []
    for domain, keywords in _WIKI_KEYWORDS.items():
        for kw in keywords:
            if kw in q:
                active_domains.append(domain)
                break

    if not active_domains:
        return ""

    # Search the wiki for relevant pages
    from src.wiki.engine import search_pages

    # Search with the full question
    results = search_pages(question)

    # Also search with domain-filtered terms if results are sparse
    if len(results) < 2:
        for domain in active_domains:
            for kw in _WIKI_KEYWORDS[domain]:
                if kw in q:
                    extra = search_pages(kw)
                    existing_slugs = {r["slug"] for r in results}
                    for r in extra:
                        if r["slug"] not in existing_slugs:
                            results.append(r)
                            existing_slugs.add(r["slug"])
                    if len(results) >= 5:
                        break

    if not results:
        return ""

    # Build concise context from top results (max 5 pages, snippets only)
    lines = []
    for r in results[:5]:
        title = r.get("title", r["slug"])
        snippet = r.get("snippet", "")
        lines.append(f"- **{title}** ({r.get('directory', '')}): {snippet}")

    return (
        f"Relevant wiki pages for this question:\n"
        + "\n".join(lines)
        + "\n\nRead these pages for detailed information before answering."
    )
def _render_dashboard_coach():
    """Compact coach chat section."""
    if "coach_messages" not in st.session_state:
        st.session_state.coach_messages = []


    st.markdown("**💬 Coach**")

    # Show last few messages
    chat_area = st.container()
    with chat_area:
        for msg in st.session_state.coach_messages[-6:]:
            if msg["role"] == "user":
                st.markdown(f"**You:** {msg['content']}")
            else:
                st.markdown(f"*Coach:* {msg['content']}")

    # Input row
    ic1, ic2, ic3 = st.columns([4, 1, 1])
    with ic1:
        user_input = st.text_input("Ask your coach...", key="dash_coach_input",
            placeholder="Should I train today? How's my recovery?")
    with ic2:
        send_clicked = st.button("Send", type="primary", use_container_width=True, key="dash_coach_send")
    with ic3:
        clear_clicked = st.button("Clear", use_container_width=True, key="dash_coach_clear")

    if clear_clicked:
        st.session_state.coach_messages = []
        st.rerun()

    if send_clicked and user_input.strip():
        st.session_state.coach_messages.append({"role": "user", "content": user_input.strip()})

        from src.agent import prompt_builder, llm_client
        from src.memory.journal import load_recent
        from src import config as cfg

        analysis = _load_analysis()

        system_prompt = prompt_builder.build_system_prompt(
            readiness=analysis.get("readiness") if analysis else None,
            recent_activities=analysis.get("recent_activities") if analysis else None,
            thresholds=analysis.get("thresholds") if analysis else None,
            w_prime=analysis.get("w_prime") if analysis else None,
            durability=analysis.get("durability") if analysis else None,
            decoupling=analysis.get("decoupling") if analysis else None,
            analysis=analysis,
        )

        journal_context = load_recent(30)
        if journal_context:
            system_prompt = f"## Memory Journal\n{journal_context}\n\n{system_prompt}"

        # Inject wiki context only when the question touches wiki domains
        try:
            wiki_context = _wiki_context_for_question(user_input.strip())
            if wiki_context:
                system_prompt = f"## Wiki Knowledge Base\n{wiki_context}\n\n{system_prompt}"
        except Exception:
            logger.debug("Failed to load wiki context for coach", exc_info=True)

        conv_text = "\n".join(
            f"{m['role'].upper()}: {m['content']}"
            for m in st.session_state.coach_messages
        )
        full_prompt = f"{system_prompt}\n\nConversation:\n{conv_text}\n\nASSISTANT:"

        try:
            from src.agent.db_query import query_db

            with st.status("Coach is thinking...", expanded=False) as status:
                response = llm_client.generate(full_prompt, stream=False)
                status.update(label="Coach responded", state="complete", expanded=False)

            # If coach requests a DB query, execute it and ask again
            if response.strip().startswith("QUERY:"):
                sql = response.strip()[6:].strip()
                result = query_db(sql, cfg.vault_path())

                # Feed query result back for a final answer
                followup = (
                    f"{full_prompt}\n\nASSISTANT: QUERY: {sql}\n"
                    f"SYSTEM: Query results:\n{result}\n\n"
                    f"ASSISTANT:"
                )
                response = llm_client.generate(followup, stream=False)

            if not response.strip():
                response = "(The coach didn't provide a response.)"

            st.session_state.coach_messages.append({"role": "assistant", "content": response})

            # Save full conversation to journal
            try:
                from src.memory.journal import append_conversation
                append_conversation(user_input.strip(), response)
            except Exception:
                logger.debug("Failed to save coach conversation to journal", exc_info=True)

            # Extract key facts in background (non-blocking)
            def _extract_and_save():
                try:
                    from src.memory.journal import extract_memories, append_entry
                    bullets = extract_memories(user_input.strip(), response)
                    for bullet in bullets:
                        append_entry(bullet)
                except Exception:
                    logger.debug("Failed to extract memories from coach conversation", exc_info=True)
            import threading
            threading.Thread(target=_extract_and_save, daemon=True).start()
        except Exception as e:
            logger.warning(f"Coach error: {e}", exc_info=True)
            st.error(f"Coach error: {e}")
            st.session_state.coach_messages.append(
                {"role": "assistant", "content": f"Sorry, I encountered an error: {e}"}
            )

        st.rerun()
def _zone_colors():
    """Return zone color list matching current Streamlit theme."""
    theme = st.get_option("theme.base")
    if theme == "dark":
        return _DARK_COLORS
    return _LIGHT_COLORS




# ---------------------------------------------------------------------------
# Activity Detail tab
# ---------------------------------------------------------------------------
def _render_activity_detail():
    activities = db.get_activities()

    if not activities:
        st.info("No activities found. Run `--ingest` first.")
        return

    # Collect distinct activity types
    types = sorted({a["activity_type"] if a["activity_type"] else "unknown" for a in activities})
    type_labels = ["All"] + [t.replace("_", " ").title() for t in types]

    # Filter bar
    c1, c2 = st.columns([1, 3])
    chosen_type_label = c1.selectbox("Activity type", type_labels, key="activity_type_filter")
    if chosen_type_label != "All":
        chosen_type = [t for t, l in zip(types, type_labels[1:]) if l == chosen_type_label][0]
        activities = [a for a in activities if (a["activity_type"] or "unknown") == chosen_type]

    # Build display labels sorted by date descending (most recent first)
    options = []
    id_map = {}
    for a in activities:
        label = f"{a['start_date'][:10]} — {a['activity_name'] or a['activity_type'] or 'Activity'}"
        options.append(label)
        id_map[label] = a["id"]

    selected_label = c2.selectbox("Select activity", options)
    selected_id = id_map[selected_label]

    # Fetch combined activity + computed metrics
    combined = db.get_activity_with_metrics(selected_id)
    if combined is None:
        st.warning("Activity not found in database.")
        return

    # -- Metadata cards --
    st.subheader(f"Activity: {combined.get('activity_name') or combined.get('activity_type') or 'Unknown'}")
    st.caption(f"ID: {combined['id']} | Type: {combined.get('activity_type', 'Unknown') or 'Unknown'}")

    units = _get_units_system()
    col1, col2, col3, col4 = st.columns(4)
    col1.metric("Date", combined["start_date"][:10])
    col2.metric("Duration", _format_duration(combined.get("duration")), help=f"Source: {combined.get('source_duration', 'API')}")
    col3.metric("Distance", _format_distance(combined.get("distance"), units), help=f"Source: {combined.get('source_distance', 'API')}")
    col4.metric("Calories", f"{combined.get('calories', 0):.0f}" if combined.get("calories") else "—", help=f"Source: {combined.get('source_calories', 'API')}")

    col5, col6, col7, col8 = st.columns(4)
    col5.metric("Avg Power", f"{combined.get('average_power', 0):.0f} W" if combined.get("average_power") else "—", help=f"Source: {combined.get('source_power', 'API')}")
    col6.metric("Max Power", f"{combined.get('max_power', 0):.0f} W" if combined.get("max_power") else "—")
    col7.metric("Avg HR", f"{combined.get('average_hr', 0):.0f} bpm" if combined.get("average_hr") else "—", help=f"Source: {combined.get('source_hr', 'API')}")
    col8.metric("Max HR", f"{combined.get('max_hr', 0):.0f} bpm" if combined.get("max_hr") else "—")

    # Computed metrics (if available)
    computed_fields = {
        "CP Used": ("cp_used", "W"),
        "Normalized Power": ("normalized_power", "W"),
        "Intensity Factor": ("intensity_factor", ""),
        "TSS": ("tss", ""),
        "Variability Index": ("variability_index", ""),
        "W' Capacity": ("w_prime_capacity", "kJ"),
        "Decoupling Drift": ("decoupling_drift", "%"),
    }

    computed_cols = st.columns(len(computed_fields))
    for idx, (label, (key, unit)) in enumerate(computed_fields.items()):
        val = combined.get(key)
        if val is not None:
            if key == "intensity_factor":
                computed_cols[idx].metric(label, f"{val:.2f}")
            elif key == "decoupling_drift":
                computed_cols[idx].metric(label, f"{val:.1f}%")
            elif unit == "kJ":
                computed_cols[idx].metric(label, f"{val:.1f} kJ")
            else:
                computed_cols[idx].metric(label, f"{val:.1f} {unit}")
        else:
            computed_cols[idx].metric(label, "—")


    # -- Training Effects --
    st.subheader("Training Effects")
    col1, col2, col3 = st.columns(3)
    col1.metric("Aerobic TE", f"{combined.get('aerobic_training_effect', 0):.1f}" if combined.get('aerobic_training_effect') else "—")
    col2.metric("Anaerobic TE", f"{combined.get('anaerobic_training_effect', 0):.1f}" if combined.get('anaerobic_training_effect') else "—")
    col3.metric("VO2 Max", f"{combined.get('vo2_max', 0):.0f}" if combined.get('vo2_max') else "—")

    col4, col5, col6 = st.columns(3)
    col4.metric("TSS", f"{combined.get('tss', 0):.1f}" if combined.get('tss') else "—")
    col5.metric("Intensity Factor", f"{combined.get('intensity_factor', 0):.3f}" if combined.get('intensity_factor') else "—")
    col6.metric("Moving Time", _format_duration(combined.get('moving_duration')) if combined.get('moving_duration') else "—")

    # -- Environment --
    st.subheader("Environment")
    col1, col2, col3, col4 = st.columns(4)
    col1.metric("Elev Gain", _format_elevation(combined.get('elevation_gain'), units) if combined.get('elevation_gain') else "—")
    col2.metric("Elev Loss", _format_elevation(combined.get('elevation_loss'), units) if combined.get('elevation_loss') else "—")
    col3.metric("Min Elev", _format_elevation(combined.get('min_elevation'), units) if combined.get('min_elevation') else "—")
    col4.metric("Max Elev", _format_elevation(combined.get('max_elevation'), units) if combined.get('max_elevation') else "—")

    col5, col6 = st.columns(2)
    col5.metric("Temp", f"{combined.get('min_temperature', 0):.0f}–{combined.get('max_temperature', 0):.0f} °C" if combined.get('min_temperature') and combined.get('max_temperature') else "—")
    col6.metric("Respiration", f"{combined.get('avg_respiration_rate', 0):.1f} /min" if combined.get('avg_respiration_rate') else "—")

    # -- HR Zones (expandable) --
    with st.expander("Heart Rate Zones"):
        hr_cols = st.columns(5)
        for i, col in enumerate(hr_cols):
            val = combined.get(f"hr_zone_{i+1}")
            col.metric(f"Zone {i+1}", f"{_format_duration(val)}" if val else "—")

    with st.expander("Power Zones"):
        pwr_cols = st.columns(7)
        for i, col in enumerate(pwr_cols):
            val = combined.get(f"power_zone_{i+1}")
            col.metric(f"Zone {i+1}", f"{_format_duration(val)}" if val else "—")

    with st.expander("Power Duration Curve"):
        durations_s = [1, 2, 5, 10, 20, 30, 60, 120, 300, 600, 1200, 1800, 3600]
        durations_label = ["1s", "2s", "5s", "10s", "20s", "30s", "60s", "2m", "5m", "10m", "20m", "30m", "60m"]
        pwr_vals = []
        for s, dur in zip(durations_s, ["1s", "2s", "5s", "10s", "20s", "30s", "60s", "120s", "300s", "600s", "1200s", "1800s", "3600s"]):
            val = combined.get(f"max_avg_power_{dur}")
            pwr_vals.append(val)

        has_pwr = any(v is not None for v in pwr_vals)
        if has_pwr:
            theme = st.get_option("theme.base")
            fig = px.line(
                x=durations_label,
                y=pwr_vals,
                markers=True,
                labels={"x": "Duration", "y": "Power (W)"},
                title="Power Duration Curve",
                template="plotly_white" if theme != "dark" else "plotly_dark",
            )
            fig.update_traces(line=dict(width=3), marker=dict(size=8))
            fig.update_layout(height=350, margin=dict(l=50, r=20, t=40, b=40))
            st.plotly_chart(fig, width="stretch")
        else:
            st.info("No power duration data available for this activity.")

    # -- Stream charts --
    stream_metrics = ["power", "heart_rate", "speed", "cadence", "altitude"]
    metric_labels = {
        "power": "Power (W)",
        "heart_rate": "Heart Rate (bpm)",
        "speed": _format_speed_label(units),
        "cadence": "Cadence (rpm)",
        "altitude": _format_altitude_label(units),
    }

    sid = _stream_id(selected_id)

    # Determine zone thresholds from activity data
    ftp = combined.get("cp_used") or combined.get("average_power") or 0.0
    max_hr = combined.get("max_hr") or 0.0

    has_any_stream = False
    for metric in stream_metrics:
        rows = db.get_activity_streams(sid, metric)
        if not rows:
            continue

        has_any_stream = True
        elapsed = [r["elapsed"] for r in rows]
        values = [r["value"] for r in rows]
        elapsed, values = _downsample(elapsed, values)

        # Convert units for display
        if metric == "speed":
            if units == "imperial":
                values = [v * MS_TO_MPH for v in values]
            else:
                values = [v * MS_TO_KMH for v in values]
        elif metric == "altitude" and units == "imperial":
            from src.config.constants import M_TO_FEET
            values = [v * M_TO_FEET for v in values]

        y_label = metric_labels.get(metric, metric)
        title = y_label

        if metric == "power" and ftp > 0:
            colors = _zone_colors()
            zones = _make_zones(_ZONE_RANGES, colors)
            fig = _build_zone_chart(elapsed, values, ftp, zones, y_label, title, st)
            st.plotly_chart(fig, width="stretch")
        elif metric == "heart_rate" and max_hr > 0:
            colors = _zone_colors()
            zones = _make_zones(_HR_RANGES, colors)
            fig = _build_zone_chart(elapsed, values, max_hr, zones, y_label, title, st)
            st.plotly_chart(fig, width="stretch")
        else:
            theme = st.get_option("theme.base")
            fig = px.line(
                x=[_elapsed_to_minutes(e) for e in elapsed],
                y=values,
                labels={"x": "Elapsed (min)", "y": y_label},
                title=title,
                template="plotly_white" if theme != "dark" else "plotly_dark",
            )
            fig.update_traces(line=dict(width=2.5))
            fig.update_layout(height=320, margin=dict(l=50, r=20, t=40, b=40))
            st.plotly_chart(fig, width="stretch")

    if not has_any_stream:
        st.warning("No stream data for this activity.")
    # -- Post-exercise checkin --
    st.subheader("Post-Ride Check-in")
    existing_checkin = db.get_post_ride_checkin(selected_id)
    expanded = not bool(existing_checkin)

    label = "Checked in" if existing_checkin else "Log how this ride felt"
    with st.expander(label, expanded=expanded):
        if existing_checkin:
            rpe_val = existing_checkin.get("rpe")
            legs_val = existing_checkin.get("legs_feeling")
            notes_val = existing_checkin.get("notes")
            rpe_label = {1:"Very Easy",2:"Easy",3:"Moderate",4:"Somewhat Hard",5:"Hard",
                          6:"Very Hard",7:"Extremely Hard",8:"Very Very Hard",9:"Max Effort",10:"Absolute Max"}.get(rpe_val, str(rpe_val)) if rpe_val else "—"
            st.caption(f"RPE: {rpe_label} ({rpe_val}/10) · Legs: {legs_val or '—'}")
            if notes_val:
                st.caption(f"Notes: {notes_val}")
            return

        with st.form("post_ride_checkin_form", clear_on_submit=False):
            rpe = st.select_slider("RPE (Rate of Perceived Exertion)", options=list(range(1, 11)), value=5,
                format_func=lambda v: {1:"Very Easy",2:"Easy",3:"Moderate",4:"Somewhat Hard",5:"Hard",
                                       6:"Very Hard",7:"Extremely Hard",8:"Very Very Hard",9:"Max Effort",10:"Absolute Max"}[v])
            legs_feeling = st.selectbox("How did your legs feel?",
                options=["Fresh", "Normal", "Heavy", "Dead"], index=1)
            notes = st.text_area("Notes", placeholder="Any observations about the ride...", key="post_ride_notes")

            if st.form_submit_button("Save Check-in", type="primary"):
                db.store_post_ride_checkin({
                    "activity_id": selected_id,
                    "rpe": rpe,
                    "legs_feeling": legs_feeling,
                    "notes": notes,
                })
                st.rerun()


# ---------------------------------------------------------------------------
# Trends tab
# ---------------------------------------------------------------------------
def _render_trends():
    theme = st.get_option("theme.base")
    dark_mode = theme == "dark"
    trend_template = "plotly_dark" if dark_mode else "plotly_white"
    # Date range presets
    wellness_rows = db.get_trend_data("wellness", ["date"])
    if not wellness_rows:
        st.info("No wellness data found. Run sync first.")
        return

    # Use earliest activity date (not wellness) for the date range.
    # Wellness data starts when the user got a Garmin watch, but
    # power data may go back much further.
    all_dates = [r["date"] for r in wellness_rows]
    wellness_min = min(all_dates)
    wellness_max = max(all_dates)

    # Get earliest activity date
    earliest_act = db.conn.execute(
        "SELECT MIN(substr(start_date, 1, 10)) FROM activities"
    ).fetchone()[0]
    min_date = min(earliest_act, wellness_min)
    max_date = max(wellness_max, date.today().isoformat())

    today = date.today()
    this_year_start = date(today.year, 1, 1).isoformat()
    this_year_end = today.isoformat()

    preset_map = {
        "This Year": (date(today.year, 1, 1), today),
        "Last 90 Days": (today - timedelta(days=90), today),
        "Last 30 Days": (today - timedelta(days=30), today),
        "All Time": (date.fromisoformat(min_date), today),
        "Custom": None,
    }

    selected_preset = st.selectbox("Time range", list(preset_map.keys()), index=0)

    if selected_preset == "Custom":
        col1, col2 = st.columns(2)
        with col1:
            custom_start = st.date_input(
                "Start date",
                value=today - timedelta(days=90),
                min_value=date.fromisoformat(min_date),
                max_value=today,
            )
        with col2:
            custom_end = st.date_input(
                "End date",
                value=today,
                min_value=date.fromisoformat(min_date),
                max_value=today,
            )
        oldest = custom_start.isoformat()
        newest = custom_end.isoformat()
    else:
        preset_start, preset_end = preset_map[selected_preset]
        oldest = preset_start.isoformat()
        newest = preset_end.isoformat()

    # ---- Critical Power trend ----
    # CP is estimated per-activity using a rolling 90-day PDC window
    # in main.py. The chart plots these values filtered to the selected range.
    all_metrics_for_cp = db.get_activity_metrics_by_date()
    cp_chart_data = []
    for row in all_metrics_for_cp:
        sd = row.get("start_date")
        cp_val = row.get("cp_used")
        if not sd or cp_val is None:
            continue
        if oldest <= sd[:10] <= newest:
            cp_chart_data.append({"date": sd[:10], "cp_used": cp_val})

    # CTL/ATL/TSB: always compute from full history, then filter to range.
    # This ensures CTL/ATL reflect the true accumulated training load
    # even when viewing a zoomed-in window (e.g. last 90 days).
    all_metrics = db.get_activity_metrics_by_date()
    tss_by_date: dict[str, float] = {}
    for row in all_metrics:
        sd = row.get("start_date")
        if not sd:
            continue
        if row.get("tss") is not None:
            d = sd[:10]
            tss_by_date[d] = tss_by_date.get(d, 0.0) + row["tss"]

    # ---- Combined CTL / ATL / TSB plot ----
    if tss_by_date:
        sorted_dates = sorted(tss_by_date.keys())
        tss_records = [{"date": d, "tss": tss_by_date[d]} for d in sorted_dates]
        history = compute_training_load_history(tss_records)

        # Filter to selected date range for display
        history = [h for h in history if oldest <= h["date"] <= newest]

        if history:
            df_load = pd.DataFrame(history)

            # Plot historical data
            ctl_color = "#4fc3f7" if dark_mode else "#1f77b4"
            atl_color = "#ffb347" if dark_mode else "#ff7f0e"
            tsb_color = "#66dd77" if dark_mode else "#2ca02c"
            fig = px.line(
                df_load, x="date", y=["ctl", "atl", "tsb"],
                labels={"value": "", "variable": ""},
                title="CTL · ATL · TSB",
                template=trend_template,
                color_discrete_map={
                    "ctl": ctl_color,
                    "atl": atl_color,
                    "tsb": tsb_color,
                },
            )
            fig.update_traces(line=dict(width=2.5))
            fig.update_layout(height=350, legend=dict(title=""))

            # Overlay projected plan data as dashed lines
            from src.analytics.weekly_planner import load_weekly_plan
            plan = load_weekly_plan()
            if plan and plan.ctl_series:
                plan_dates = [d.date for d in plan.days]
                colors = {"ctl": ctl_color, "atl": atl_color, "tsb": tsb_color}
                series_map = {"ctl": plan.ctl_series, "atl": plan.atl_series, "tsb": plan.tsb_series}
                for metric in ["ctl", "atl", "tsb"]:
                    fig.add_trace(go.Scatter(
                        x=plan_dates, y=series_map[metric],
                        mode="lines", name=f"{metric} (projected)",
                        line=dict(color=colors[metric], width=2.5, dash="dash"),
                        opacity=0.7,
                    ))

            # Add zone bands for TSB
            fig.add_hline(y=TSB_FRESH, line_dash="dot", line_color=tsb_color, opacity=0.4, annotation_text="Fresh")
            fig.add_hline(y=TSB_TIRED, line_dash="dot", line_color="#dc3545", opacity=0.4, annotation_text="Tired")
            fig.add_hrect(y0=TSB_NEUTRAL_FLOOR, y1=TSB_FRESH, fillcolor="grey", opacity=0.12, layer="below")

            st.plotly_chart(fig, width="stretch")


    # ---- Wellness trends ----
    wellness_data = db.get_trend_data(
        "wellness",
        ["date", "rmssd", "resting_hr", "weight", "stress", "sleep_hours", "sleep_score"],
        oldest,
        newest,
    )

    if not wellness_data:
        return

    df_wellness = pd.DataFrame(wellness_data)
    # ---- Critical Power: bars (per-activity ride CP) + rolling 90-day CP line ----
    if cp_chart_data:
        df_cp = pd.DataFrame(cp_chart_data)

        # Fetch ride_cp values for bars, aggregated by date (max per day)
        ride_cp_rows = db.conn.execute(
            "SELECT substr(a.start_date, 1, 10) AS dt, MAX(m.ride_cp) AS max_ride_cp "
            "FROM activity_metrics m JOIN activities a ON a.id = m.activity_id "
            "WHERE m.ride_cp IS NOT NULL AND a.start_date >= ? AND a.start_date <= ? "
            "GROUP BY substr(a.start_date, 1, 10)",
            (oldest, newest),
        ).fetchall()

        fig = go.Figure()
        # Rolling 90-day CP line from cp_used
        line_dates = [d["date"] for d in cp_chart_data]
        line_vals = [d["cp_used"] for d in cp_chart_data]
        fig.add_trace(go.Scatter(
            x=line_dates, y=line_vals,
            mode="lines", name="CP (90d rolling)",
            line=dict(width=2.5, color="#9467bd"),
            hovertemplate="Date: %{x}<br>CP: %{y:.0f} W<extra></extra>",
        ))
        # Per-activity ride CP bars
        if ride_cp_rows:
            bar_dates = [r[0] for r in ride_cp_rows]
            bar_vals = [r[1] for r in ride_cp_rows]
            fig.add_trace(go.Bar(
                x=bar_dates, y=bar_vals, name="Ride CP",
                marker_color="#e0e0e0", opacity=0.4,
                hovertemplate="Date: %{x}<br>Ride CP: %{y:.0f} W<extra></extra>",
            ))
        fig.update_layout(
            title="Critical Power",
            height=280, margin=dict(l=40, r=20, t=35, b=40),
            template=trend_template,
            yaxis_title="CP (W)",
            legend=dict(title=""),
        )
        fig.update_xaxes(tickangle=45)
        st.plotly_chart(fig, width="stretch")

    # Resting HR
    rhr_rows = df_wellness[df_wellness["resting_hr"].notna()]
    if not rhr_rows.empty:
        fig = px.line(
            rhr_rows, x="date", y="resting_hr",
            labels={"resting_hr": "Resting HR (bpm)"},
            title="Resting Heart Rate",
            template=trend_template,
        )
        fig.update_traces(line=dict(width=2.5))
        fig.update_layout(height=280)
        st.plotly_chart(fig, width="stretch")

    # Weight
    weight_rows = df_wellness[df_wellness["weight"].notna()]
    if not weight_rows.empty:
        fig = px.line(
            weight_rows, x="date", y="weight",
            labels={"weight": "Weight (kg)"},
            title="Weight",
            template=trend_template,
        )
        fig.update_traces(line=dict(width=2.5))
        fig.update_layout(height=280)
        st.plotly_chart(fig, width="stretch")

    # Sleep
    sleep_rows = df_wellness[
        df_wellness["sleep_hours"].notna() | df_wellness["sleep_score"].notna()
    ]
    if not sleep_rows.empty:
        fig = go.Figure()
        if sleep_rows["sleep_hours"].notna().any():
            fig.add_trace(go.Scatter(
                x=sleep_rows["date"], y=sleep_rows["sleep_hours"],
                name="Hours", mode="lines",
                line=dict(width=2.5, color="#9467bd"),
            ))
        if sleep_rows["sleep_score"].notna().any():
            fig.add_trace(go.Scatter(
                x=sleep_rows["date"], y=sleep_rows["sleep_score"],
                name="Score", mode="lines",
                line=dict(width=2.5, color="#1f77b4"),
            ))
        fig.update_layout(
            title="Sleep",
            height=280,
            template=trend_template,
            yaxis=dict(title="Hours / Score"),
            legend=dict(title=""),
        )
        st.plotly_chart(fig, width="stretch")

    # Stress
    stress_rows = df_wellness[df_wellness["stress"].notna()]
    if not stress_rows.empty:
        fig = px.line(
            stress_rows, x="date", y="stress",
            labels={"stress": "Stress"},
            title="Daily Stress",
            template=trend_template,
        )
        fig.update_traces(line=dict(width=2.5))
        fig.update_layout(height=280)
        st.plotly_chart(fig, width="stretch")



# ---------------------------------------------------------------------------
# Map tab
# ---------------------------------------------------------------------------
def _geocode_city(city: str) -> tuple[float, float] | None:
    """Geocode a city name to (lat, lon) using Nominatim. Cached in session_state."""
    cache = st.session_state.setdefault("_geocode_cache", {})
    if city not in cache:
        from geopy.geocoders import Nominatim
        from geopy.exc import GeopyError
        try:
            geolocator = Nominatim(user_agent="personal-cycling-agent")
            location = geolocator.geocode(city)
            if location is not None:
                cache[city] = (location.latitude, location.longitude)
            else:
                cache[city] = None
        except GeopyError:
            cache[city] = None
    return cache.get(city)


@st.cache_data(show_spinner=False)
def _load_heatmap_points(db_path, db_mtime_ns, db_size, center_lat, center_lon, radius_miles):
    """Load thinned GPS points with per-point visit density for the heatmap.

    Cached on (db_path, mtime, size, center, radius): Streamlit reruns the
    whole script on every widget interaction, so this must not rescan the
    route table each time. A sync that writes to the DB changes its mtime
    and busts the cache. Returns (df, raw_point_count, n_activities).
    """
    import math
    import sqlite3

    radius_km = radius_miles * MILES_TO_KM
    # Bounding box is a superset of the radius circle; filtering in SQL
    # keeps most points out of Python entirely.
    lat_delta = radius_km / 111.19
    cos_lat = math.cos(math.radians(center_lat))
    lon_delta = lat_delta / cos_lat if abs(cos_lat) > 1e-6 else 180.0

    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        centroids = conn.execute(
            "SELECT activity_id, AVG(latitude), AVG(longitude) FROM activity_routes GROUP BY activity_id"
        ).fetchall()
        center_lat_rad = math.radians(center_lat)
        center_lon_rad = math.radians(center_lon)
        matching_ids = []
        for activity_id, c_lat, c_lon in centroids:
            if c_lat is None or c_lon is None:
                continue
            dlat = math.radians(c_lat) - center_lat_rad
            dlon = math.radians(c_lon) - center_lon_rad
            a = math.sin(dlat / 2) ** 2 + math.cos(center_lat_rad) * math.cos(math.radians(c_lat)) * math.sin(dlon / 2) ** 2
            if EARTH_RADIUS_KM * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a)) <= radius_km:
                matching_ids.append(activity_id)
        if not matching_ids:
            return pd.DataFrame(columns=["lat", "lon", "activity_id", "visits"]), 0, 0, len(centroids), {}
        placeholders = ",".join(["?"] * len(matching_ids))
        try:
            points = conn.execute(
                f"SELECT latitude, longitude, elapsed_sec, activity_id FROM activity_routes "
                f"WHERE activity_id IN ({placeholders}) "
                f"AND latitude BETWEEN ? AND ? AND longitude BETWEEN ? AND ? "
                f"ORDER BY activity_id, sequence",
                (*matching_ids, center_lat - lat_delta, center_lat + lat_delta,
                 center_lon - lon_delta, center_lon + lon_delta),
            ).fetchall()
            columns = ["lat", "lon", "elapsed", "activity_id"]
        except sqlite3.OperationalError:
            # Legacy DBs created before the elapsed_sec column existed.
            points = conn.execute(
                f"SELECT latitude, longitude, activity_id FROM activity_routes "
                f"WHERE activity_id IN ({placeholders}) "
                f"AND latitude BETWEEN ? AND ? AND longitude BETWEEN ? AND ? "
                f"ORDER BY activity_id, sequence",
                (*matching_ids, center_lat - lat_delta, center_lat + lat_delta,
                 center_lon - lon_delta, center_lon + lon_delta),
            ).fetchall()
            columns = ["lat", "lon", "activity_id"]
        # Activity metadata for tooltips: date/name/type live in
        # `activities`, not activity_routes. Guarded: legacy DBs may
        # lack the table or the migrated activity_name column.
        activity_meta = {}
        try:
            act_cols = {row[1] for row in conn.execute("PRAGMA table_info(activities)")}
            if {"id", "start_date"} <= act_cols:
                cols = ["id", "start_date"] + [c for c in ("activity_type", "activity_name", "distance") if c in act_cols]
                for row in conn.execute(
                    f"SELECT {', '.join(cols)} FROM activities WHERE id IN ({placeholders})",
                    matching_ids,
                ):
                    activity_meta[row[0]] = dict(zip(cols, row))
        except sqlite3.Error:
            activity_meta = {}
    finally:
        conn.close()

    df = pd.DataFrame(points, columns=columns)
    if "elapsed" not in df:
        df["elapsed"] = None
    df["date"] = df["activity_id"].map(lambda a: activity_meta.get(a, {}).get("start_date"))
    df["activity_type"] = df["activity_id"].map(lambda a: activity_meta.get(a, {}).get("activity_type"))
    df["activity_name"] = df["activity_id"].map(lambda a: activity_meta.get(a, {}).get("activity_name"))
    df["distance"] = df["activity_id"].map(lambda a: activity_meta.get(a, {}).get("distance"))
    raw_count = len(df)
    if df.empty:
        return df, 0, len(matching_ids), len(centroids), {}

    # Drop impossible coordinates, then isolated GPS spikes: a point far
    # from both neighbours while the neighbours are close to each other
    # is a teleport glitch, not a ride.
    df = df[(df["lat"].abs() <= 90) & (df["lon"].abs() <= 180) & df["lat"].notna() & df["lon"].notna()]
    if df.empty:
        return df, 0, len(matching_ids), len(centroids), {}
    df = df.reset_index(drop=True)
    import numpy as np

    def _dist_m(lat1, lon1, lat2, lon2):
        lat1, lon1, lat2, lon2 = map(np.radians, (lat1, lon1, lat2, lon2))
        dlat, dlon = lat2 - lat1, lon2 - lon1
        a = np.sin(dlat / 2) ** 2 + np.cos(lat1) * np.cos(lat2) * np.sin(dlon / 2) ** 2
        return EARTH_RADIUS_KM * 1000 * 2 * np.arcsin(np.sqrt(np.clip(a, 0, 1)))

    prev = df.groupby("activity_id").shift(1)
    nxt = df.groupby("activity_id").shift(-1)
    dist_prev = _dist_m(df["lat"], df["lon"], prev["lat"], prev["lon"])
    dist_next = _dist_m(df["lat"], df["lon"], nxt["lat"], nxt["lon"])
    dist_prev_next = _dist_m(prev["lat"], prev["lon"], nxt["lat"], nxt["lon"])
    spike = (dist_prev > 500) & (dist_next > 500) & (dist_prev_next <= 500)
    df = df[~spike.fillna(False)].reset_index(drop=True)
    if df.empty:
        return df, 0, len(matching_ids), len(centroids), {}

    # Visit density per ~220 m cell, computed on the FULL point set so
    # frequently-ridden roads stand out, then thinned by arc length:
    # keep a point every `spacing` metres along the track, so curves
    # keep their shape instead of being cut into long straight chords.
    # Spacing tightens with zoom (100 m at zoom 8, halving per level).
    cell = 0.002
    df = df.assign(
        _cell_lat=(df["lat"] // cell).astype(int),
        _cell_lon=(df["lon"] // cell).astype(int),
    )
    df["visits"] = df.groupby(["_cell_lat", "_cell_lon"])["lat"].transform("size")
    # Distinct rides through each ~220 m cell, unlike `visits` (raw GPS
    # samples, so one slow ride inflates it). This is the "ridden N×"
    # number shown in the map tooltip.
    df["ride_count"] = df.groupby(["_cell_lat", "_cell_lon"])["activity_id"].transform("nunique")
    # Rides through each cell, from the FULL point set (before thinning
    # drops points): build_heatmap_paths unions these across a segment's
    # cells and ranks by ride distance for the top-5 tooltip.
    cell_rides = {}
    for (clat, clon), grp in df.groupby(["_cell_lat", "_cell_lon"], sort=False):
        seen, rides = set(), []
        for row in grp.to_dict("records"):
            if row["activity_id"] in seen:
                continue
            seen.add(row["activity_id"])
            dist = row.get("distance")
            rides.append({
                "activity_id": row["activity_id"],
                "date": str(row["date"])[:10] if row.get("date") else None,
                "activity_name": row.get("activity_name"),
                "activity_type": row.get("activity_type"),
                "distance": float(dist) if dist is not None else None,
            })
        cell_rides[(int(clat), int(clon))] = rides
    df = df.rename(columns={"_cell_lat": "cell_lat", "_cell_lon": "cell_lon"})
    zoom = max(5, min(12, int(round(11 - math.log2(radius_miles / 10)))))
    spacing_m = max(20.0, min(150.0, 100.0 / 2 ** (zoom - 8)))
    prev_d = df.groupby("activity_id").shift(1)
    dist_prev_d = _dist_m(df["lat"], df["lon"], prev_d["lat"], prev_d["lon"]).fillna(0)
    cumdist = df.assign(_d=dist_prev_d).groupby("activity_id")["_d"].cumsum()
    bucket = (cumdist // spacing_m).astype(int)
    keep = (bucket != bucket.groupby(df["activity_id"]).shift(1).fillna(-1)) | (
        df.groupby("activity_id").cumcount() == 0
    )
    df = df[keep].reset_index(drop=True)

    # Break the track where consecutive (thinned) points are implausibly
    # far apart (>500 m) or separated by a long time gap (>120 s, when
    # elapsed is known). The renderer inserts a gap instead of drawing
    # a straight line across the void.
    prev_t = df.groupby("activity_id").shift(1)
    dist_prev_t = _dist_m(df["lat"], df["lon"], prev_t["lat"], prev_t["lon"])
    elapsed_delta = df["elapsed"] - prev_t["elapsed"]
    df["break_before"] = (
        (df.groupby("activity_id").cumcount() == 0)
        | (dist_prev_t > 500).fillna(False)
        | (elapsed_delta > 120).fillna(False)
    )
    return df, raw_count, len(matching_ids), len(centroids), cell_rides


@st.cache_data(show_spinner=False)
def _heatmap_paths(df, cell_rides=None):
    """Build deck.gl PathLayer data from thinned points (cached)."""
    from src.heatmap import build_heatmap_paths

    return build_heatmap_paths(df, cell_rides=cell_rides)


def _map_cache_path():
    """Disk cache for the rendered heatmap, persisted in the vault."""
    return config.vault_path() / "map_cache.pkl"


def _read_map_cache(key):
    """Return the cached heatmap payload for *key*, or None on miss/corruption."""
    import pickle

    try:
        with open(_map_cache_path(), "rb") as f:
            payload = pickle.load(f)
        if isinstance(payload, dict) and payload.get("key") == key:
            return payload
    except Exception:
        pass
    return None


def _write_map_cache(key, payload):
    """Persist the heatmap payload atomically; failures are non-fatal."""
    import pickle

    try:
        path = _map_cache_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        with open(tmp, "wb") as f:
            pickle.dump({"key": key, **payload}, f, protocol=pickle.HIGHEST_PROTOCOL)
        tmp.replace(path)
    except OSError:
        pass


@st.cache_data(show_spinner=False)
def _folium_map_html(center_lat, center_lon, zoom, features):
    """Render the heatmap map to HTML, cached on (center, zoom, features).

    Streamlit reruns the whole script on every widget interaction; without
    this, each rerun rebuilt the Folium map and re-embedded the full
    GeoJSON, churning the iframe. Tiles themselves are fetched by the
    browser directly from Esri (Cache-Control: max-age=86400, so the
    browser HTTP cache serves revisits for 24h) — a server-side tile
    proxy is not possible here: HA ingress exposes only Streamlit's
    port and Streamlit has no custom HTTP routes. The levers that do
    cut tile demand are below: updateWhenIdle (no tile fetches while
    panning), keepBuffer (tiles retained when panning back), and a
    maxZoom cap (tile count quadruples per zoom level).
    """
    import folium

    fmap = folium.Map(
        location=[center_lat, center_lon],
        zoom_start=zoom,
        tiles=folium.TileLayer(
            tiles="https://server.arcgisonline.com/ArcGIS/rest/services/World_Street_Map/MapServer/tile/{z}/{y}/{x}",
            attr="Tiles (C) Esri -- Source: Esri, DeLorme, NAVTEQ, USGS, Intermap, iPC, NRCAN, Esri Japan, METI, Esri China (Hong Kong), Esri (Thailand), TomTom, 2012",
            updateWhenIdle=True,
            keepBuffer=4,
            maxZoom=15,
        ),
        prefer_canvas=True,
        control_scale=True,
    )
    folium.GeoJson(
        {"type": "FeatureCollection", "features": features},
        style_function=lambda f: {
            "color": f["properties"]["color"],
            "weight": 3,
            "opacity": 0.9,
        },
        # GeoJsonTooltip (not folium.Tooltip): only it interpolates
        # feature properties; a plain Tooltip binds the literal text.
        tooltip=folium.GeoJsonTooltip(
            fields=["ride_count", "top_rides"],
            aliases=["Ridden", "Top 5 rides"],
        ),
    ).add_to(fmap)
    return fmap._repr_html_()


def _render_map():
    """Render a map tab with heatmap of route activity."""
    import math

    st.subheader("Route Map")

    # Sidebar inputs for geographic filter; saved defaults persist
    # across sessions (map_defaults.json in the vault).
    from src.config.schedule import load_map_defaults, save_map_defaults
    saved = load_map_defaults()
    default_city, default_radius = saved if saved else ("Louisville, Kentucky", 100)
    city = st.text_input("City", value=default_city, key="map_city")
    radius_miles = st.slider("Radius (miles)", min_value=10, max_value=500, value=default_radius, step=10, key="map_radius")
    if saved != (city, radius_miles):
        try:
            save_map_defaults(city, radius_miles)
        except OSError:
            pass

    # Geocode the city
    center = _geocode_city(city)
    if center is None:
        st.error(f"Could not geocode \"{city}\". Try a more specific address.")
        return

    center_lat, center_lon = center
    st.info(f"Center: {city} ({center_lat:.4f}, {center_lon:.4f}) — Radius: {radius_miles} mi")

    db_path = str(config.db_path("cycling_agent.sqlite"))
    try:
        stat = Path(db_path).stat()
    except FileNotFoundError:
        st.info("No route data found. Run --sync-routes first.")
        return

    # Disk cache: the rendered heatmap is saved in the vault and reused
    # until the DB changes (a new activity sync bumps its mtime/size),
    # so restarts and reruns don't rebuild it from scratch.
    cache_key = (
        "v3",  # bump when path_data shape changes (top-5 rides added)
        db_path, stat.st_mtime_ns, stat.st_size,
        round(center_lat, 4), round(center_lon, 4), radius_miles,
    )
    cached = _read_map_cache(cache_key)
    if cached is not None:
        df = cached["df"]
        raw_count = cached["raw_count"]
        n_activities = cached["n_activities"]
        n_total = cached["n_total"]
        path_data = cached["path_data"]
    else:
        df, raw_count, n_activities, n_total, cell_rides = _load_heatmap_points(
            db_path, stat.st_mtime_ns, stat.st_size,
            round(center_lat, 4), round(center_lon, 4), radius_miles,
        )
        path_data = _heatmap_paths(df, cell_rides) if not df.empty else []
        if path_data:
            _write_map_cache(cache_key, {
                "df": df, "raw_count": raw_count,
                "n_activities": n_activities, "n_total": n_total,
                "path_data": path_data,
            })
    if df.empty:
        if n_total == 0:
            st.info("No route data found. Run --sync-routes first.")
        else:
            st.info(f"No routes found within {radius_miles} mi of {city}.")
        return
    if not path_data:
        st.info(f"No routes found within {radius_miles} mi of {city}.")
        return

    # Stats
    col1, col2, col3 = st.columns(3)
    col1.metric("Activities", n_activities)
    col2.metric("Total Points", raw_count)
    col3.metric("Coverage", f"{radius_miles} mi radius")

    # Zoom controls: double-click / scroll-wheel zoom works on the map
    # itself; these buttons adjust the initial view zoom for
    # keyboard/touch users. Changing city or radius resets the offset.
    if st.session_state.get("map_view_key") != (city, radius_miles):
        st.session_state["map_view_key"] = (city, radius_miles)
        st.session_state["map_zoom_offset"] = 0
    zc1, zc2, zc3 = st.columns(3)
    if zc1.button("− Zoom out", key="map_zoom_out", use_container_width=True):
        st.session_state["map_zoom_offset"] = max(-4, st.session_state.get("map_zoom_offset", 0) - 1)
    if zc2.button("Reset zoom", key="map_zoom_reset", use_container_width=True):
        st.session_state["map_zoom_offset"] = 0
    if zc3.button("+ Zoom in", key="map_zoom_in", use_container_width=True):
        st.session_state["map_zoom_offset"] = min(4, st.session_state.get("map_zoom_offset", 0) + 1)

    # Leaflet (canvas renderer, no WebGL required) draws all thinned
    # points as one GeoJSON layer, so pan/zoom stays fast at full
    # resolution, like Strava's heatmap and Jonathan O'Keeffe's
    # polyline map. Double-click / scroll-wheel zoom work natively.
    zoom = max(3, min(15, max(5, min(12, int(round(11 - math.log2(radius_miles / 10))))) + st.session_state.get("map_zoom_offset", 0)))
    def _top_rides_text(rides):
        """Top-5 rides as tooltip lines: date — distance, longest first."""
        lines = []
        for ride in rides or []:
            date = ride.get("date") or "Unknown date"
            dist = ride.get("distance")
            lines.append(f"{date} — {_format_distance(dist)}" if dist else date)
        return "<br>".join(lines) or "—"

    features = [
        {
            "type": "Feature",
            "properties": {
                "color": "#%02x%02x%02x" % path["color"][:3],
                "activity_id": path["activity_id"],
                "visits": path["visits"],
                "ride_count": path.get("ride_count", 1),
                "top_rides": _top_rides_text(path.get("rides")),
            },
            "geometry": {
                "type": "LineString",
                "coordinates": [[lon, lat] for lon, lat in path["path"]],
            },
        }
        for path in path_data
    ]
    # Basemap: Esri World Street Map, not OSM's volunteer tile servers
    # (tile.openstreetmap.org blocks apps that exceed its usage
    # policy — osm.wiki/blocked). Esri's CDN needs no key; attribution
    # is required and passed via `attr` in _folium_map_html. Note {y}
    # precedes {x} in the Esri tile scheme.
    st.components.v1.html(
        _folium_map_html(center_lat, center_lon, zoom, features),
        height=600, scrolling=False,
    )


def _render_profile():
    """Render the athlete profile editing tab."""
    profile_path = config.user_profile_path()

    # Read existing profile into a dict
    profile = {
        "name": os.getenv("ATHLETE_NAME", ""),
        "weight_kg": int(os.getenv("WEIGHT_KG", "0")),
        "height_cm": int(os.getenv("HEIGHT_CM", "0")),
        "discipline": os.getenv("DISCIPLINE", "road"),
        "ftp_watts": int(os.getenv("FTP_WATTS", "0")),
        "max_hr": int(os.getenv("MAX_HR", "0")),
        "resting_hr": int(os.getenv("RESTING_HR", "0")),
        "lt1_power": int(os.getenv("LT1_POWER", "0")),
        "lt2_power": int(os.getenv("LT2_POWER", "0")),
        "primary_goal": os.getenv("PRIMARY_GOAL", ""),
        "secondary_goal": os.getenv("SECONDARY_GOAL", ""),
        "training_days": os.getenv("TRAINING_DAYS", ""),
        "max_session_duration": os.getenv("MAX_SESSION_DURATION", ""),
        "terrain": os.getenv("TERRAIN", ""),
        "bikes": os.getenv("BIKES", ""),
        "power_meter": os.getenv("POWER_METER", ""),
        "hr_monitor": os.getenv("HR_MONITOR", ""),
        "gender": os.getenv("GENDER", "male"),
        "tsb_floor": -10,
        "units": "metric",
    }

    if profile_path.exists():
        _parse_profile_text(profile_path.read_text(), profile)

    st.subheader("Athlete Profile")
    st.caption("Edit your profile below. Changes are saved to your vault directory and used by the analytics engine.")

    with st.form("profile_form", clear_on_submit=False):
        col1, col2 = st.columns(2)

        with col1:
            st.subheader("Identity")
            name = st.text_input("Name", value=profile["name"], key="prof_name")
            weight = st.number_input("Weight (kg)", min_value=0, value=profile["weight_kg"], key="prof_weight")
            height = st.number_input("Height (cm)", min_value=0, value=profile["height_cm"], key="prof_height")
            units = st.selectbox("Display Units", ["metric", "imperial"],
                                 index=["metric", "imperial"].index(profile["units"]) if profile["units"] in ["metric", "imperial"] else 0,
                                 key="prof_units")

            st.subheader("Training")
            disciplines = ["road", "gravel", "MTB", "TT"]
            discipline = st.selectbox("Primary Discipline", disciplines,
                                      index=disciplines.index(profile["discipline"]) if profile["discipline"] in disciplines else 0,
                                      key="prof_discipline")

        with col2:
            st.subheader("Physiological Baselines")
            ftp = st.number_input("FTP (watts)", min_value=0, value=profile["ftp_watts"], key="prof_ftp")
            max_hr = st.number_input("Max HR", min_value=0, value=profile["max_hr"], key="prof_max_hr")
            resting_hr = st.number_input("Resting HR (avg)", min_value=0, value=profile["resting_hr"], key="prof_resting_hr")
            gender = st.selectbox(
                "Gender", ["male", "female"],
                index=["male", "female"].index(profile["gender"]) if profile["gender"] in ["male", "female"] else 0,
                key="prof_gender",
            )
            lt1 = st.number_input("LT1 Power (watts)", min_value=0, value=profile["lt1_power"], key="prof_lt1")
            lt2 = st.number_input("LT2 Power (watts)", min_value=0, value=profile["lt2_power"], key="prof_lt2")

        st.subheader("Goals & Constraints")
        goal_col1, goal_col2 = st.columns(2)
        with goal_col1:
            primary_goal = st.text_input("Primary Goal", value=profile["primary_goal"], key="prof_primary_goal")
            training_days = st.text_input("Available Training Days", value=profile["training_days"],
                                          placeholder="e.g., Mon,Wed,Fri", key="prof_training_days")
        with goal_col2:
            secondary_goal = st.text_input("Secondary Goal", value=profile["secondary_goal"], key="prof_secondary_goal")
            max_session = st.text_input("Max Session Duration", value=profile["max_session_duration"],
                                        placeholder="e.g., 2h", key="prof_max_session")

        terrain = st.text_area("Terrain Notes", value=profile["terrain"],
                                placeholder="e.g., flat, hilly, mountainous", key="prof_terrain")

        st.subheader("Equipment")
        equip_col1, equip_col2 = st.columns(2)
        with equip_col1:
            bikes = st.text_input("Bike(s)", value=profile["bikes"], key="prof_bikes")
        with equip_col2:
            power_meter = st.text_input("Power Meter", value=profile["power_meter"], key="prof_power_meter")
            hr_monitor = st.text_input("HR Monitor", value=profile["hr_monitor"], key="prof_hr_monitor")

        st.subheader("Training Safety")
        st.caption("TSB floor: minimum TSB the planner will allow. Going below this risks injury.")

        tsb_floor = st.slider(
            "TSB Floor", min_value=-30, max_value=10, value=profile["tsb_floor"],
            step=1, key="prof_tsb_floor",
        )
        profile["tsb_floor"] = tsb_floor

        # Color-coded reference bar matching slider range (-30 to +10)
        # -10 is at 50% of the range
        if tsb_floor < TSB_TIRED:
            zone_color, zone = "#dc3545", "Red (Tired)"
        elif tsb_floor <= TSB_FRESH:
            zone_color, zone = "#868e96", "Grey (Zero Form)"
        else:
            zone_color, zone = "#28a745", "Green (Fresh)"

        st.markdown(f"""
        <div style="display:flex;align-items:center;gap:6px;margin-top:4px">
          <span style="font-size:11px;color:#dc3545">Red</span>
          <div style="flex:1;height:6px;border-radius:3px;
            background:linear-gradient(to right, #dc3545 0%, #dc3545 50%, #868e96 50%, #868e96 100%)">
          </div>
          <span style="font-size:11px;color:#868e96">Grey</span>
        </div>
        <div style="text-align:center;font-size:12px;color:{zone_color};font-weight:bold;margin-top:2px">
          {tsb_floor:+d} → {zone}
        </div>
        """, unsafe_allow_html=True)

        st.subheader("Location & Schedule")
        loc_col1, loc_col2 = st.columns(2)
        from src.config.schedule import load_weather_location, save_weather_location
        wl = load_weather_location()
        wl_lat, wl_lon = wl if wl else (0.0, 0.0)
        with loc_col1:
            weather_lat = st.number_input("Latitude", value=wl_lat,
                                          format="%.6f", key="prof_lat")
        with loc_col2:
            weather_lon = st.number_input("Longitude", value=wl_lon,
                                          format="%.6f", key="prof_lon")
        st.caption("Used for weather forecasts. Leave at 0 to auto-detect from Garmin GPS.")

        submitted = st.form_submit_button("Save Profile")

        if submitted:
            content = f"""# Athlete Profile

## Identity
- Name: {name}
- Weight (kg): {int(weight)}
- Height (cm): {int(height)}
- Units: {units}

## Training History
- Primary discipline: {discipline}

## Physiological Baselines
- FTP (watts): {int(ftp)}
- Max HR: {int(max_hr)}
- Resting HR (avg): {int(resting_hr)}
- Gender: {gender}
- LT1 power (if known): {int(lt1)}
- LT2 power (if known): {int(lt2)}

## Goals & Constraints
- Primary goal: {primary_goal}
- Secondary goal: {secondary_goal}
- Available training days: {training_days}
- Max session duration: {max_session}
- Terrain notes: {terrain}

## Equipment
- Bike(s): {bikes}
- Power meter: {power_meter}
- HR monitor: {hr_monitor}
"""
            profile_path.parent.mkdir(parents=True, exist_ok=True)
            profile_path.write_text(content)
            if weather_lat != 0.0 or weather_lon != 0.0:
                save_weather_location(weather_lat, weather_lon)
            st.success("Profile saved!")

    # Hour availability grid (outside form to avoid re-render issues)
    st.divider()
    _render_schedule_config()


# ---------------------------------------------------------------------------
# Garmin Setup tab
# ---------------------------------------------------------------------------
def _update_config_env(updates: dict) -> None:
    """Update KEY=VALUE pairs in config.env and reload into os.environ."""
    env_path = config.config_env_path()
    env_path.parent.mkdir(parents=True, exist_ok=True)
    if env_path.exists():
        lines = env_path.read_text().splitlines()
    else:
        lines = []
    existing_keys = {l.split("=", 1)[0] for l in lines if "=" in l}
    for k, v in updates.items():
        if k in existing_keys:
            lines = [f'{k}="{v}"' if l.startswith(f"{k}=") else l for l in lines]
        else:
            lines.append(f'{k}="{v}"')
    env_path.write_text("\n".join(lines) + "\n")
    for k, v in updates.items():
        os.environ[k] = v


def _render_personal_api_setup() -> None:
    """Render the Personal API key setup (key input, save, test, status)."""
    from src.ingestion.garmin_personal import (
        PersonalApi,
        GarminPersonalAuthError,
        test_personal_connection,
    )

    st.markdown("**Personal API**")
    st.caption(
        "Uses your official Garmin Personal API key. Create one at "
        "https://developer.garmin.com/ (Personal API). No password or MFA "
        "required."
    )

    existing_key = os.environ.get("GARMIN_PERSONAL_API_KEY", "")
    key = st.text_input(
        "Personal API Key",
        value=existing_key,
        type="password",
        placeholder="GCDC…",
        key="garmin_personal_api_key_input",
    )

    col1, col2, col3 = st.columns([1, 1, 2])
    with col1:
        save_clicked = st.button("💾 Save key", key="save_personal_key")
    with col2:
        test_clicked = st.button("🔍 Test connection", key="test_personal_key")
    with col3:
        if existing_key:
            st.caption(f"Key saved ({len(existing_key)} chars).")

    if save_clicked:
        if not key or not key.strip():
            st.error("API key is required.")
        else:
            _update_config_env({"GARMIN_PERSONAL_API_KEY": key.strip()})
            os.environ["GARMIN_PERSONAL_API_KEY"] = key.strip()
            st.success("Personal API key saved.")
            st.rerun()

    if test_clicked:
        ok, msg = test_personal_connection(key if key.strip() else existing_key)
        if ok:
            st.success(msg)
        else:
            st.error(msg)

    if existing_key:
        try:
            api = PersonalApi()
            api._ensure_token()
            profile = api.get_user_profile()
            name = (
                profile.get("fullName")
                or profile.get("displayName")
                or "your Garmin account"
            )
            st.success(f"Connected to {name} via Personal API.")
        except GarminPersonalAuthError as e:
            st.error(f"Personal API auth failed: {e}")
        except Exception as e:
            st.warning(f"Could not verify Personal API connection: {e}")


def _render_garmin_setup():
    """Render the Garmin Connect setup and sync tab."""
    from src.tasks.worker import BackgroundSync
    from src.ingestion.garmin_export import sync_routes_from_fit
    from src.db.store import CyclingDB

    st.subheader("Garmin Connect")

    _render_personal_api_setup()

    # Connection status for gating the sync buttons
    is_connected = bool(os.environ.get("GARMIN_PERSONAL_API_KEY", "").strip())

    # ── Sync state ───────────────────────────────────────────────────
    db_sync = CyclingDB(str(config.db_path("cycling_agent.sqlite")))
    last_wellness = db_sync.get_last_synced("garmin_wellness")
    last_activities = db_sync.get_last_synced("garmin_activities")
    wellness_count = db_sync.conn.execute("SELECT COUNT(*) FROM wellness").fetchone()[0]
    activities_count = db_sync.conn.execute("SELECT COUNT(*) FROM activities").fetchone()[0]
    routes_count = db_sync.conn.execute(
        "SELECT COUNT(DISTINCT activity_id) FROM activity_routes"
    ).fetchone()[0]
    wellness_gaps = db_sync.find_wellness_gaps()
    db_sync.close()

    col_w1, col_w2, col_w3 = st.columns(3)
    with col_w1:
        st.metric("Wellness Days", wellness_count)
    with col_w2:
        st.metric("Activities", activities_count)
    with col_w3:
        st.metric("Routes", routes_count)

    st.caption(
        f"Last wellness sync: {last_wellness or 'never'} · "
        f"Last activity sync: {last_activities or 'never'}"
    )

    # ── Missing wellness days ────────────────────────────────────────
    # Gaps = calendar days up to the wellness cursor with no row. Days
    # after the cursor are merely unsynced, not missing. Activities
    # are not expected daily, so no activity gap list is shown.
    if not wellness_gaps:
        st.success("✅ No missing wellness days up to the last sync.")
    else:
        shown = wellness_gaps[-20:]
        st.warning(
            f"⚠️ {len(wellness_gaps)} missing wellness day(s) in the last "
            f"90 days up to {last_wellness or 'last sync'} "
            f"({wellness_gaps[0]} … {wellness_gaps[-1]}): "
            f"{', '.join(shown)}"
            + (f" (+{len(wellness_gaps) - len(shown)} more)" if len(shown) < len(wellness_gaps) else "")
        )
        st.caption(
            "These days were passed by the sync cursor but have no row. "
            "They may have no Garmin data (watch not worn) — backfill "
            "re-fetches the range in 30-day windows and only stores "
            "days with data. Older history is not checked."
        )
        if st.button(
            f"🔄 Backfill {len(wellness_gaps)} missing day(s)",
            disabled=not is_connected or bool(st.session_state.get("syncing")),
            key="backfill_wellness_gaps",
        ):
            from src.tasks.worker import background_sync
            background_sync(
                days=1,
                unbounded=False,
                date_range=(wellness_gaps[0], wellness_gaps[-1]),
            )
            st.session_state.syncing = True
            st.session_state.sync_origin = "settings"
            st.session_state.sync_mode = "all"
            st.session_state.sync_result = None
            st.session_state.sync_error = None
            st.session_state.sync_log = []
            st.session_state.sync_progress = 0
            st.rerun()

    # ── Historical sync ──────────────────────────────────────────────
    col1, col2, col3 = st.columns([2, 1, 1])
    with col1:
        st.caption("Re-sync all historical data from Garmin (may take a while).")
    with col2:
        sync_all_clicked = st.button(
            "Sync All Historical Data",
            disabled=not is_connected,
            use_container_width=True,
            key="sync_all_historical",
        )
    with col3:
        reparse_clicked = st.button(
            "🔁 Reparse FIT",
            use_container_width=True,
            help="Re-parse all local FIT files and recalculate metrics. No network calls.",
            key="reparse_fit",
        )

    # ── Force resync (clears sync state) ─────────────────────────────
    st.caption("⚠️ Force Resync re-downloads every activity from Garmin, even already-synced ones. Takes a while.")
    force_resync_clicked = st.button(
        "🔄 Force Resync All Activities",
        disabled=not is_connected or bool(st.session_state.get("syncing")),
        use_container_width=True,
        help="Reset sync state and re-download all activities from scratch.",
        key="force_resync_all",
    )

    if sync_all_clicked:
        if not st.session_state.get("syncing") and not st.session_state.get("rearsing"):
            from src.tasks.worker import background_sync
            background_sync(
                days=MAX_SYNC_DAYS,
                unbounded=True,
                run_analyze_after=True,
            )
            st.session_state.syncing = True
            st.session_state.sync_origin = "settings"
            st.session_state.sync_mode = "all"
            st.session_state.sync_days = MAX_SYNC_DAYS
            st.session_state.sync_result = None
            st.session_state.sync_error = None
            st.session_state.sync_log = []
            st.session_state.sync_progress = 0
            st.rerun()

    if force_resync_clicked:
        if not st.session_state.get("syncing") and not st.session_state.get("rearsing"):
            # Clear sync state so everything gets re-fetched
            from src import config as cfg
            db = CyclingDB(str(cfg.db_path("cycling_agent.sqlite")))
            db.set_last_synced("garmin_activities", None, resume_offset=0)
            db.close()
            st.info("Sync state cleared. Starting full re-download...")

            from src.tasks.worker import background_sync
            background_sync(
                days=MAX_SYNC_DAYS,
                unbounded=True,
                run_analyze_after=True,
            )
            st.session_state.syncing = True
            st.session_state.sync_origin = "settings"
            st.session_state.sync_mode = "all"
            st.session_state.sync_days = MAX_SYNC_DAYS
            st.session_state.sync_result = None
            st.session_state.sync_error = None
            st.session_state.sync_log = []
            st.session_state.sync_progress = 0
            st.rerun()

    # ── Reparse FIT files ────────────────────────────────────────────
    if reparse_clicked:
        if not st.session_state.get("rearsing") and not st.session_state.get("syncing"):
            from src.tasks.worker import background_task
            from src.ingestion.garmin_pipeline import reparse_all_fit_files
            from src.main import run_analyze

            def _reparse_work(cb):
                cb(0, "Deleting existing stream data...")
                result = reparse_all_fit_files(
                    db_path=str(config.db_path("cycling_agent.sqlite")),
                    progress_callback=cb,
                )
                cb(90, "Running analytics...")
                run_analyze()
                cb(100, f"Done. {result['activities_processed']} activities, {result['stream_records']} records.")
                return result

            background_task(_reparse_work, result_key="reparse")
            st.session_state.rearsing = True
            st.session_state.sync_result = None
            st.session_state.sync_error = None
            st.session_state.sync_origin = "settings"
            st.session_state.sync_log = []
            st.session_state.sync_progress = 0
            st.rerun()


    # ── Upload activity files (TCX / FIT) ────────────────────────────
    st.subheader("Upload Activity Files")
    st.caption(
        "Upload .tcx or .fit files from a watch, computer, or export. "
        "Duplicates (same start time as an existing activity) are skipped. "
        "Imported files are stored in the vault and included in future analyses."
    )
    uploaded = st.file_uploader(
        "Activity files",
        type=["tcx", "fit"],
        accept_multiple_files=True,
        key="activity_file_upload",
    )
    if uploaded:
        if st.button(
            f"📥 Import {len(uploaded)} file(s)",
            use_container_width=True,
            key="import_uploaded_files",
            disabled=bool(st.session_state.get("syncing") or st.session_state.get("rearsing")),
        ):
            import tempfile
            from pathlib import Path as _Path
            from src.ingestion.garmin_pipeline import import_local_files

            with tempfile.TemporaryDirectory() as _tmp:
                _paths = []
                for _f in uploaded:
                    _dest = _Path(_tmp) / _f.name
                    _dest.write_bytes(_f.getvalue())
                    _paths.append(_dest)
                with st.spinner(f"Importing {len(_paths)} file(s)…"):
                    _result = import_local_files(
                        _paths, db_path=str(config.db_path("cycling_agent.sqlite"))
                    )
            st.session_state["upload_import_result"] = _result
            st.rerun()

    if st.session_state.get("upload_import_result"):
        _r = st.session_state["upload_import_result"]
        st.session_state["upload_import_result"] = None
        if _r["imported"]:
            st.success(
                f"Imported {_r['imported']} new activit{'y' if _r['imported'] == 1 else 'ies'}"
                + (f" ({', '.join(_r['imported_starts'])})" if _r["imported_starts"] else "")
                + (f"; skipped {_r['skipped_duplicates']} duplicate(s)" if _r["skipped_duplicates"] else "")
            )
        elif _r["skipped_duplicates"]:
            st.info(f"All {len(uploaded or [])} file(s) already in the database — no duplicates imported.")
        if _r["failed"]:
            st.error(f"Failed to parse {len(_r['failed_files'])} file(s): {', '.join(_r['failed_files'])}")

    # ── Render progress dialog ───────────────────────────────────────
    _render_sync_progress(origin="settings")

    # ── Show sync errors ──────────────────────────────────────────────
    if st.session_state.get("sync_error"):
        err = st.session_state.sync_error
        st.error(f"Sync failed: {err}")
        st.session_state.sync_error = None

    # ── Show sync results ─────────────────────────────────────────────
    if st.session_state.get("sync_result"):
        result = st.session_state.sync_result
        with st.expander("Sync Results", expanded=True):
            _display_sync_results(result)
            if st.button("Done", type="primary", use_container_width=True, key="dismiss_sync_results"):
                st.session_state.sync_result = None
                st.session_state.sync_log = []
                st.session_state.sync_progress = 0
                st.rerun()

    # ── Auto-sync configuration ──────────────────────────────────────
    st.subheader("Auto-Sync")
    st.caption(
        "Automatically poll Garmin Connect for new activities and wellness data "
        "on a schedule. No manual sync needed."
    )

    from src.tasks.scheduler import get_scheduler
    scheduler = get_scheduler()

    enabled = scheduler.enabled
    activity_hr = scheduler.activity_interval_hours
    wellness_hr = scheduler.wellness_interval_hours

    col_as1, col_as2, col_as3 = st.columns([2, 1, 1])
    col_as1.toggle("Enable auto-sync", value=enabled, key="auto_sync_toggle")
    col_as2.number_input(
        "Activity check (hours)",
        min_value=1, max_value=48, value=activity_hr, step=1,
        key="auto_sync_activity_hr",
        help="How often to check for new completed activities",
    )
    col_as3.number_input(
        "Wellness check (hours)",
        min_value=1, max_value=48, value=wellness_hr, step=1,
        key="auto_sync_wellness_hr",
        help="How often to check for new daily wellness data (HRV, RHR, sleep)",
    )

    if st.button("Save Auto-Sync Settings", type="primary", use_container_width=True, key="save_auto_sync"):
        new_enabled = st.session_state.auto_sync_toggle
        new_activity_hr = st.session_state.auto_sync_activity_hr
        new_wellness_hr = st.session_state.auto_sync_wellness_hr

        scheduler.set_enabled(new_enabled)
        scheduler.set_intervals(new_activity_hr, new_wellness_hr)
        st.session_state.auto_sync_saved = True
        st.rerun()

    if st.session_state.get("auto_sync_saved"):
        st.success("Auto-sync settings saved.")
        st.session_state.auto_sync_saved = False

    # Status
    stats = scheduler.stats
    st.markdown("---")
    c1, c2, c3, c4 = st.columns(4)
    c1.metric(
        "Status",
        "Running" if scheduler.is_running else ("Enabled (starting)" if scheduler.enabled else "Off"),
    )
    c2.metric("Activity syncs", stats.get("total_activity_syncs", 0))
    c3.metric("Wellness syncs", stats.get("total_wellness_syncs", 0))
    c4.metric("Errors", stats.get("total_errors", 0))

    # Last synced timestamps from DB (relative)
    try:
        from datetime import datetime, timezone

        def _relative_time(ts_str: str | None) -> str:
            if not ts_str:
                return "never"
            try:
                dt = datetime.strptime(ts_str, "%Y-%m-%d %H:%M:%S")
            except ValueError:
                try:
                    dt = datetime.strptime(ts_str, "%Y-%m-%d")
                except ValueError:
                    return ts_str
            diff = datetime.now() - dt
            total_seconds = int(diff.total_seconds())
            if total_seconds < 60:
                return f"{total_seconds}s ago"
            minutes = total_seconds // 60
            if minutes < 60:
                return f"{minutes}m ago"
            hours = minutes // 60
            if hours < 24:
                return f"{hours}h ago"
            days = hours // 24
            return f"{days}d ago"

        # Activities: use latest activity timestamp
        act_row = db.conn.execute(
            "SELECT start_date FROM activities ORDER BY start_date DESC LIMIT 1"
        ).fetchone()
        last_act = act_row["start_date"] if act_row else None

        # Wellness: use latest wellness date
        wel_row = db.conn.execute(
            "SELECT date FROM wellness ORDER BY date DESC LIMIT 1"
        ).fetchone()
        last_wel = wel_row["date"] if wel_row else None

        c_la, c_lw = st.columns(2)
        c_la.write(f"Last synced activities: **{_relative_time(last_act)}**")
        c_lw.write(f"Last synced wellness: **{_relative_time(last_wel)}**")
    except Exception:
        logger.debug("Failed to read last sync timestamps", exc_info=True)
    if stats.get("last_error"):
        st.error(f"Last error: {stats['last_error']} ({stats.get('last_error_time', '')})")

    # Power meter filter
    st.markdown("---")
    st.subheader("Power Meter Filter")
    st.caption(
        "Exclude activities from specific power meters. "
        "The iBike (wind/grade-based power, 2011–2012) and other old "
        "meters can produce bad data."
    )

    # Get unique power meters from DB
    db_pm = CyclingDB(str(config.db_path("cycling_agent.sqlite")))
    pm_rows = db_pm.conn.execute(
        "SELECT DISTINCT power_meter FROM activities WHERE power_meter IS NOT NULL ORDER BY power_meter"
    ).fetchall()

    if pm_rows:
        power_meters = [r[0] for r in pm_rows]

        # Count activities per power meter
        pm_counts = {}
        for pm in power_meters:
            cnt = db_pm.conn.execute(
                "SELECT COUNT(*) FROM activities WHERE power_meter = ?", (pm,)
            ).fetchone()[0]
            pm_counts[pm] = cnt

        # Analysis status: what Trends actually has to plot.
        tss_row = db_pm.conn.execute(
            "SELECT COUNT(*) AS n, MAX(substr(a.start_date, 1, 10)) AS last_tss "
            "FROM activity_metrics m JOIN activities a ON a.id = m.activity_id "
            "WHERE m.tss IS NOT NULL"
        ).fetchone()
        st.caption(
            f"Analysis status: {tss_row['n']} activities with TSS"
            f"{f', latest {tss_row['last_tss']}' if tss_row['last_tss'] else ' (none yet)'} "
            "— Trends plots only activities with TSS/CP."
        )

        # Initial checkbox state comes from the saved file; on reruns
        # Streamlit returns each checkbox's stored value, so derive the
        # exclusion set directly from the widgets (no parallel
        # session-state list to drift out of sync with them).
        import json as _json
        try:
            saved_excluded = _json.loads(
                (config.vault_path() / "excluded_power_meters.json").read_text()
            )
            if not isinstance(saved_excluded, list):
                saved_excluded = []
        except (OSError, ValueError):
            saved_excluded = []

        st.write("**Detected power meters:**")
        st.caption("Check a meter to exclude its activities from analysis.")
        excluded_now = []
        for pm in power_meters:
            if st.checkbox(
                f"Exclude {pm} ({pm_counts[pm]} activities)",
                value=pm in saved_excluded,
                key=f"pm_exclude_{pm}",
            ):
                excluded_now.append(pm)

        # Persist on every render (idempotent) so the choice survives
        # browser restarts and is visible in the caption below.
        with open(config.vault_path() / "excluded_power_meters.json", "w") as f:
            _json.dump(excluded_now, f)

        excluded_count = sum(pm_counts[pm] for pm in excluded_now)
        if excluded_now:
            st.info(
                f"Saved: excluding {excluded_count} activities from "
                f"{len(excluded_now)} power meter(s) ({', '.join(excluded_now)}). "
                "Run 'Rebuild Analysis' to apply."
            )
        else:
            st.success("Saved: no power meters excluded — all power data is used.")

        if st.button(
            "🔄 Rebuild Analysis",
            disabled=bool(st.session_state.get("syncing")) or bool(st.session_state.get("rearsing")),
            help="Re-run analytics (TSS/CP) over all stored activities using the current power-meter exclusions. No network calls.",
            key="rebuild_analysis",
        ):
            if not st.session_state.get("rearsing") and not st.session_state.get("syncing"):
                from src.tasks.worker import background_task
                from src.main import run_analyze

                def _rebuild_work(cb):
                    cb(0, "Running analytics...")
                    run_analyze()
                    cb(90, "Summarizing...")
                    summary: dict = {"ok": True}
                    try:
                        from src.db.store import CyclingDB as _CyclingDB
                        import json as _json
                        _db = _CyclingDB(str(config.db_path("cycling_agent.sqlite")))
                        _row = _db.conn.execute(
                            "SELECT COUNT(*) AS n, MAX(substr(a.start_date, 1, 10)) AS last_tss "
                            "FROM activity_metrics m JOIN activities a ON a.id = m.activity_id "
                            "WHERE m.tss IS NOT NULL"
                        ).fetchone()
                        _total = _db.conn.execute(
                            "SELECT COUNT(*) FROM activities"
                        ).fetchone()[0]
                        _db.close()
                        summary.update(
                            activities_total=_total,
                            activities_with_tss=_row["n"],
                            last_tss_date=_row["last_tss"],
                        )
                        try:
                            summary["excluded"] = _json.loads(
                                (config.vault_path() / "excluded_power_meters.json").read_text()
                            )
                        except (OSError, ValueError):
                            summary["excluded"] = []
                    except Exception as exc:  # summary only; analyze already ran
                        summary["summary_error"] = str(exc)
                    cb(100, "Done.")
                    return summary

                background_task(_rebuild_work, result_key="rebuild_analysis")
                st.session_state.rearsing = True
                st.session_state.sync_result = None
                st.session_state.sync_error = None
                st.session_state.sync_origin = "settings"
                st.session_state.sync_log = []
                st.session_state.sync_progress = 0
                st.rerun()
    else:
        st.info("No power meter data found. Extract power meter info to scan FIT files.")

    # Always available: already-tagged meters (e.g. the current ones) must
    # not hide extraction for older, untagged FIT files. extract_power_meters
    # skips activities that already have a power_meter.
    if st.button("Extract Power Meter Info", type="primary", use_container_width=True, key="extract_pm"):
        from src.ingestion.garmin_pipeline import extract_power_meters
        count = extract_power_meters()
        st.success(f"Extracted power meter info for {count} activities.")
        st.rerun()

    # Bad-power filter (power_filter.json in the vault, read by run_analyze).
    st.markdown("---")
    st.subheader("Power Data Filter")
    st.caption(
        "Skip power metrics for rides whose power data looks bad, using "
        "HR-based TSS instead. A ride is flagged when its CP estimate "
        "exceeds the factor × the median of prior rides, when its best "
        "180s window shows high power at low HR, or (opt-in) when its "
        "power source could not be identified from the FIT."
    )
    import json as _json_pf
    _pf_defaults = {
        "enabled": True,
        "ride_cp_outlier_factor": 1.75,
        "min_prior_rides": 10,
        "absolute_cp_cap_w": 400.0,
        "hr_coherence_power_w": 450.0,
        "hr_coherence_hr": 150.0,
        "exclude_unidentified": False,
    }
    try:
        _pf_saved = _json_pf.loads(
            (config.vault_path() / "power_filter.json").read_text()
        )
        if isinstance(_pf_saved, dict):
            _pf_defaults.update(_pf_saved)
    except (OSError, ValueError):
        pass
    _pf_enabled = st.checkbox(
        "Enable bad-power filter", value=bool(_pf_defaults["enabled"]),
        key="pf_enabled",
    )
    _pf_cols = st.columns(5)
    _pf_factor = _pf_cols[0].number_input(
        "CP outlier factor", min_value=1.1, max_value=5.0, step=0.05,
        value=float(_pf_defaults["ride_cp_outlier_factor"]), key="pf_factor",
    )
    _pf_min_prior = _pf_cols[1].number_input(
        "Min prior rides", min_value=1, max_value=100, step=1,
        value=int(_pf_defaults["min_prior_rides"]), key="pf_min_prior",
    )
    _pf_cap = _pf_cols[2].number_input(
        "Absolute CP cap (W)", min_value=100.0, max_value=2000.0, step=10.0,
        value=float(_pf_defaults["absolute_cp_cap_w"]), key="pf_cap",
        help="Flag any ride above this CP regardless of history "
             "(catches bad rides before any baseline exists).",
    )
    _pf_hr_power = _pf_cols[3].number_input(
        "HR-coherence power (W)", min_value=100.0, max_value=2000.0, step=10.0,
        value=float(_pf_defaults["hr_coherence_power_w"]), key="pf_hr_power",
    )
    _pf_hr = _pf_cols[4].number_input(
        "HR-coherence HR (bpm)", min_value=60.0, max_value=220.0, step=1.0,
        value=float(_pf_defaults["hr_coherence_hr"]), key="pf_hr",
    )
    _pf_unidentified = st.checkbox(
        "Exclude rides with unidentified power source",
        value=bool(_pf_defaults["exclude_unidentified"]),
        key="pf_unidentified",
        help="Edge 500 files pair two power sensors and the FIT does not "
             "say which fed `power`; excluding these drops all such rides "
             "(2011–2020), not just bad ones.",
    )
    with open(config.vault_path() / "power_filter.json", "w") as _pf_f:
        _json_pf.dump({
            "enabled": _pf_enabled,
            "ride_cp_outlier_factor": _pf_factor,
            "min_prior_rides": _pf_min_prior,
            "absolute_cp_cap_w": _pf_cap,
            "hr_coherence_power_w": _pf_hr_power,
            "hr_coherence_hr": _pf_hr,
            "exclude_unidentified": _pf_unidentified,
        }, _pf_f, indent=2)
    st.caption("Saved. Run 'Rebuild Analysis' to apply.")
    db_pm.close()

# ---------------------------------------------------------------------------
# Sync results display
# ---------------------------------------------------------------------------
def _display_sync_results(result: dict) -> None:
    """Render formatted sync results."""
    # Wellness summary
    if "wellness" in result:
        w = result["wellness"]
        recs = w.get("wellness_records", 0)
        hrv = w.get("with_hrv", 0)
        st.write(f"**Wellness:** {recs} record(s) synced{f' ({hrv} with HRV)' if hrv else ''}")
        if recs == 0:
            considered = w.get("dates_considered", 0)
            fetched = w.get("days_fetched", 0)
            no_data = w.get("days_no_data", 0)
            if considered == 0:
                st.caption("Already up to date — no new dates to sync.")
            elif fetched == 0:
                st.caption(f"Garmin returned no daily data for the {considered} date(s) considered.")
            elif no_data:
                st.caption(f"{fetched} date(s) fetched, {no_data} had no wellness data to store.")
            else:
                st.caption(f"{fetched} date(s) fetched, none stored.")

    # Activities summary
    if "activities" in result:
        a = result["activities"]
        processed = a.get("activities_processed", 0)
        streams = a.get("stream_records", 0)
        st.write(f"**Activities:** {processed} processed, {streams} stream records")

    # Rebuild Analysis summary
    if "rebuild_analysis" in result:
        rb = result["rebuild_analysis"] or {}
        if rb.get("summary_error"):
            st.warning(f"Rebuild finished but summary failed: {rb['summary_error']}")
        else:
            st.write(
                f"**Rebuild Analysis:** {rb.get('activities_with_tss', '?')} of "
                f"{rb.get('activities_total', '?')} activities now have TSS"
                f"{f', latest {rb['last_tss_date']}' if rb.get('last_tss_date') else ' (none)'}."
            )
            if rb.get("excluded"):
                st.warning(
                    f"Excluded power meters still active: {', '.join(rb['excluded'])} — "
                    "their rides were skipped. Uncheck them above and rebuild again."
                )

    # Analysis summary
    if "analysis" in result:
        analysis = result["analysis"]
        cp = analysis.get("cp")
        readiness = analysis.get("readiness")
        training_load = analysis.get("training_load")

        # Metrics row
        cols = st.columns(4)
        if cp:
            cols[0].metric("Critical Power", f"{cp:.0f} W")
        if training_load:
            cols[1].metric("CTL", f"{training_load.get('ctl', 0):.0f}")
            cols[2].metric("ATL", f"{training_load.get('atl', 0):.0f}")
            cols[3].metric("TSB", f"{training_load.get('tsb', 0):.0f}")

        # Readiness breakdown
        if readiness:
            st.markdown("---")
            st.write(f"**Readiness:** {readiness.get('state', 'unknown').replace('_', ' ').title()}")
            score = readiness.get("composite_score", 0)
            state = readiness.get("state", "unknown")

            # Color-coded score
            if score >= READINESS_GOOD_THRESHOLD:
                emoji = "🟢"
            elif score >= READINESS_MODERATE_THRESHOLD:
                emoji = "🟡"
            else:
                emoji = "🔴"
            st.write(f"{emoji} **Score:** {score:.0f}/100")

            # Key metrics
            r_cols = st.columns(3)
            r_cols[0].write(f"**HRV (RMSSD):** {readiness.get('rmssd', '—')}")
            r_cols[1].write(f"**RHR:** {readiness.get('resting_hr', '—')}")
            r_cols[2].write(f"**Limiting Factor:** {readiness.get('limiting_factor', '—')}")

            rec = readiness.get("recommendation", "")
            if rec:
                st.info(rec)

    # Prescription
    if "prescription" in result:
        st.markdown("---")
        st.subheader("Today's Prescription")
        st.markdown(result["prescription"])
    if "prescription_error" in result:
        st.error(f"Prescription failed: {result['prescription_error']}")

    # Reparse
    if "reparse" in result:
        rp = result["reparse"]
        processed = rp.get("activities_processed", 0)
        records = rp.get("stream_records", 0)
        st.write(f"**Re-parsed:** {processed} activities, {records} stream records")

def _generate_readiness_explanation(analyze_result: dict) -> str:
    """Generate a plain-English readiness explanation from data (no LLM)."""
    readiness = analyze_result.get("readiness", {})
    training_load = analyze_result.get("training_load", {})
    cp = analyze_result.get("cp")

    if not readiness:
        return ""

    state = readiness.get("state", "unknown")
    score = readiness.get("composite_score", 0)
    rmssd = readiness.get("rmssd")
    rmssd_mean = readiness.get("rmssd_mean")
    rhr = readiness.get("resting_hr")
    rhr_mean = readiness.get("rhr_mean")
    limiting = readiness.get("limiting_factor", "")
    ctl = training_load.get("ctl", 0)
    atl = training_load.get("atl", 0)
    tsb = training_load.get("tsb", 0)

    parts = []

    # State description
    state_desc = {
        "parasympathetic_hyperactivity": "Your nervous system is in a deep recovery mode. This usually means you've accumulated significant fatigue and your body is pushing back against more load. It's a sign to take it easy.",
        "parasympathetic_dominance": "Your body is in a strong recovery state. The parasympathetic nervous system is active, meaning you're well-rested and ready for a harder session.",
        "sympathetic_dominance": "Your sympathetic nervous system is elevated — you're in a 'fight or flight' state. This can come from stress, illness, or overreaching. Keep intensity low.",
        "sympathetic_stress": "You're showing signs of sympathetic stress. Your body is under pressure from training or life stress. Consider reducing volume or intensity today.",
        "eustress": "You're in a healthy stress zone — enough stimulus to adapt without being overwhelmed. A good day for a planned training session.",
        "unknown": "Not enough data to determine readiness state yet.",
    }
    parts.append(state_desc.get(state, f"Readiness state is {state.replace('_', ' ')}."))

    # HRV analysis
    if rmssd is not None and rmssd_mean is not None:
        if rmssd < rmssd_mean - 5:
            parts.append(f"Your HRV ({rmssd:.0f}) is below your 7-day average ({rmssd_mean:.0f}), suggesting your body hasn't fully recovered. This often shows up after hard training blocks, poor sleep, or illness.")
        elif rmssd > rmssd_mean + 5:
            parts.append(f"Your HRV ({rmssd:.0f}) is above your 7-day average ({rmssd_mean:.0f}), which is a positive sign of good recovery.")
        else:
            parts.append(f"Your HRV ({rmssd:.0f}) is close to your 7-day average ({rmssd_mean:.0f}) — nothing unusual here.")

    # RHR analysis
    if rhr is not None and rhr_mean is not None:
        if rhr > rhr_mean + 5:
            parts.append(f"Your resting heart rate ({rhr:.0f}) is above your 7-day average ({rhr_mean:.0f}), which can indicate incomplete recovery, dehydration, or illness.")
        elif rhr < rhr_mean - 5:
            parts.append(f"Your resting heart rate ({rhr:.0f}) is below your 7-day average ({rhr_mean:.0f}) — a good sign of recovery.")

    # Limiting factor
    if limiting:
        factor_desc = {
            "stress": "Life stress is the main drag on your readiness right now.",
            "load": "Recent training load is the limiting factor. Your body needs more time to adapt.",
            "rmssd": "Low HRV is holding your readiness score down.",
            "rhr": "Elevated resting heart rate is the main concern.",
        }
        parts.append(f"The main limiting factor is {limiting}: {factor_desc.get(limiting, '')}")

    # Training load context
    if ctl and atl:
        if ctl > CTL_HIGH:
            load_note = "Your chronic training load (CTL) is high, meaning you've built a solid fitness base."
        elif ctl > CTL_MODERATE:
            load_note = f"Your chronic training load (CTL {ctl:.0f}) is moderate — you're building fitness steadily."
        else:
            load_note = f"Your chronic training load (CTL {ctl:.0f}) is low — there's room to build volume."
        parts.append(load_note)

        if tsb < -20:
            parts.append("Your training stress balance is deeply negative — you're in a fatigue phase. Recovery sessions only.")
        elif tsb < 0:
            parts.append("Your training stress balance is slightly negative — you're accumulating some fatigue. Keep today moderate.")
        elif tsb > TSB_FRESH:
            parts.append("Your training stress balance is positive — you're in a recovery phase. Good day for a harder effort.")

    # Recommendation
    if score >= READINESS_GOOD_THRESHOLD:
        parts.append("Overall: you're in good shape to train today as planned.")
    elif score >= READINESS_MODERATE_THRESHOLD:
        parts.append("Overall: keep today moderate. If you feel off, err on the side of lighter effort.")
    else:
        parts.append("Overall: today should be easy — recovery ride, walk, or rest. Don't push it.")

    return " ".join(parts)


def _save_readiness_explanation(explanation: str, analyze_result: dict) -> None:
    """Save readiness explanation to latest_analysis.json."""
    try:
        from src import config as cfg
        import json

        result_path = cfg.vault_path() / "data" / "latest_analysis.json"
        data = {}
        if result_path.exists():
            with open(result_path) as f:
                data = json.load(f)
        data["readiness_explanation"] = explanation
        data["cp"] = analyze_result.get("cp")
        data["readiness"] = analyze_result.get("readiness")
        data["training_load"] = analyze_result.get("training_load")
        with open(result_path, "w") as f:
            json.dump(data, f, indent=2)
    except Exception:
        logger.debug("Failed to save readiness explanation", exc_info=True)
# ---------------------------------------------------------------------------
# LLM Settings
# ---------------------------------------------------------------------------
def _render_llm_settings():
    """Render OpenAI-compatible LLM endpoint configuration."""
    from src.agent.llm_client import _discover_models
    from src.config.llm_config import load_llm_config, save_llm_config

    st.subheader("LLM Endpoint")
    st.caption("Configure your OpenAI-compatible API endpoint (vLLM, Ollama, LM Studio, etc.).")

    cfg = load_llm_config()

    base_url = st.text_input(
        "Base URL",
        value=cfg.get("base_url", ""),
        key="llm_base_url",
        help="OpenAI-compatible /v1 endpoint (e.g. http://192.168.1.119:8013/v1)",
    )
    api_key = st.text_input(
        "API Key",
        value=cfg.get("api_key", ""),
        type="password",
        key="llm_api_key",
        help="API key (optional for local servers)",
    )
    timeout = st.number_input(
        "Timeout (seconds)",
        min_value=10,
        max_value=600,
        value=int(cfg.get("timeout", 120)),
        key="llm_timeout",
        help="Request timeout in seconds",
    )

    if st.button("🔍 Test Connection", type="primary", use_container_width=True, key="test_llm"):
        import requests
        test_url = base_url.rstrip("/") + "/models"
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        try:
            resp = requests.get(test_url, headers=headers, timeout=HTTP_TIMEOUT_SEC)
            if resp.status_code == 200:
                data = resp.json()
                models = [m.get("id", "") for m in data.get("data", [])]
                if models:
                    st.session_state.llm_models = models
                    st.session_state.llm_test_ok = True
                    st.rerun()
                else:
                    st.error("Connected but no models returned. Check your endpoint config.")
            else:
                st.error(f"Server returned HTTP {resp.status_code}: {resp.text[:200]}")
        except requests.exceptions.ConnectionError:
            st.error(f"Cannot connect to {test_url}. Is the server running and reachable from the container?")
        except Exception as e:
            st.error(f"Connection failed: {e}")

    if st.session_state.get("llm_test_ok"):
        st.success(f"Connected! {len(st.session_state.llm_models)} model(s) found.")
        st.session_state.llm_test_ok = False

    if st.session_state.get("llm_models"):
        models = st.session_state.llm_models
        st.caption("Select a model from the discovered list:")
        selected = st.selectbox(
            "Available Models",
            models,
            index=0 if not cfg.get("model") else (models.index(cfg["model"]) if cfg["model"] in models else 0),
            key="llm_model_select",
        )
        if selected and selected != cfg.get("model"):
            cfg["model"] = selected
            save_llm_config(cfg)
            st.success(f"Model set to **{selected}**")

    st.divider()
    if st.button("💾 Save", type="primary", use_container_width=True, key="save_llm"):
        save_llm_config({
            "base_url": base_url,
            "api_key": api_key,
            "model": cfg.get("model", ""),
            "timeout": timeout,
        })
        st.session_state.llm_saved = True

    if st.session_state.get("llm_saved"):
        st.success("Saved!")
        st.session_state.llm_saved = False

# ---------------------------------------------------------------------------
# Memory Journal Settings
# ---------------------------------------------------------------------------
def _render_memory_settings():
    """Render memory journal viewer and management controls."""
    from src.memory.journal import load_journal, append_entry
    from pathlib import Path
    from src.config import vault_path

    st.subheader("Memory Journal")
    st.caption("Facts your AI coach remembers across sessions. Edit the file directly or use controls below.")

    journal_text = load_journal()

    # Scrollable journal viewer (HTML-escaped to prevent XSS)
    import html
    safe_text = html.escape(journal_text) if journal_text else "<em>No entries yet. Chat with the coach to build memory.</em>"
    st.markdown(
        '<div style="max-height: 300px; overflow-y: auto; border: 1px solid #ddd; '
        'border-radius: 4px; padding: 12px; background: #fafafa; font-family: monospace; '
        'font-size: 0.85em; white-space: pre-wrap;">'
        + safe_text
        + "</div>",
        unsafe_allow_html=True,
    )

    col1, col2, col3 = st.columns([1, 1, 3])

    with col1:
        if st.button("🗑️ Clear Journal", use_container_width=True, key="clear_journal"):
            journal_path = vault_path() / "memory_journal.md"
            if journal_path.exists():
                journal_path.write_text("", encoding="utf-8")
            st.rerun()

    with col2:
        if st.button("📝 Add Entry", use_container_width=True, key="add_entry_btn"):
            st.session_state.show_manual_entry = True

    # Manual entry form
    if st.session_state.get("show_manual_entry"):
        st.markdown("---")
        entry_text = st.text_area(
            "New Journal Entry",
            key="manual_journal_entry",
            placeholder="e.g., Left knee hurts after long rides",
            height=80,
        )
        entry_col1, entry_col2 = st.columns(2)
        with entry_col1:
            if st.button("💾 Save Entry", type="primary", use_container_width=True, key="save_manual_entry"):
                if entry_text.strip():
                    append_entry(entry_text.strip())
                    st.session_state.show_manual_entry = False
                    st.rerun()
        with entry_col2:
            if st.button("Cancel", use_container_width=True, key="cancel_manual_entry"):
                st.session_state.show_manual_entry = False
                st.rerun()

# ---------------------------------------------------------------------------
# Wiki — LLM-maintained second brain
# ---------------------------------------------------------------------------
def _render_wiki():
    """Render the LLM Wiki page: ingest, query, browse."""
    from src.wiki.engine import ensure_wiki, wiki_stats, search_pages, read_page, all_pages
    from src.wiki.index import read_index, read_log, read_recent_log
    from src.wiki.ingest import ingest_source, quick_ingest
    from src.wiki.query import query_wiki

    st.title("🧠 Wiki")
    st.caption(
        "LLM-maintained knowledge base. Ingest sources, ask questions, browse pages. "
        "Covers: performance, wellness, ML, health."
    )

    # Initialize wiki on first visit
    ensure_wiki()

    # ── Stats bar ─────────────────────────────────────────────────────
    stats = wiki_stats()
    c1, c2, c3, c4, c5 = st.columns(5)
    c1.metric("Sources", stats["sources"])
    c2.metric("Entities", stats["entities"])
    c3.metric("Concepts", stats["concepts"])
    c4.metric("Analyses", stats["analyses"])
    c5.metric("Total Pages", stats["total_pages"])

    st.markdown("---")

    # ── Tabs ──────────────────────────────────────────────────────────
    tab_ingest, tab_query, tab_browse, tab_log, tab_lint, tab_digest = st.tabs([
        "📥 Ingest", "❓ Query", "📚 Browse", "📋 Log", "🔍 Lint", "📊 Digest"
    ])

    # ── INGEST TAB ────────────────────────────────────────────────────
    with tab_ingest:
        st.subheader("Ingest a Source")
        st.caption(
            "Paste content from an article, research paper, notes, or any text. "
            "The LLM will process it and integrate it into the wiki."
        )

        ingest_title = st.text_input("Source Title", placeholder="e.g., Knee Recovery Protocol for Cyclists")
        ingest_domain = st.selectbox(
            "Domain",
            options=["health", "wellness", "performance", "ml"],
            help="Classify the source domain",
        )
        ingest_author = st.text_input("Author (optional)")
        ingest_url = st.text_input("URL (optional)")
        ingest_content = st.text_area(
            "Content",
            height=300,
            placeholder="Paste the article text, notes, or research content here...",
        )

        col_i1, col_i2, col_i3 = st.columns([2, 1, 1])
        with col_i1:
            ingest_clicked = st.button(
                "🧠 Ingest with LLM", type="primary",
                disabled=not (ingest_title.strip() and ingest_content.strip()),
                help="LLM will process and integrate into wiki",
            )
        with col_i2:
            quick_clicked = st.button(
                "💾 Quick Save",
                disabled=not (ingest_title.strip() and ingest_content.strip()),
                help="Save raw content without LLM processing",
            )
        with col_i3:
            sample_clicked = st.button("📄 Sample", help="Load a sample source")

        if sample_clicked:
            st.session_state.wiki_sample_loaded = True
            st.rerun()

        if "wiki_sample_loaded" in st.session_state and st.session_state.wiki_sample_loaded:
            st.session_state.wiki_sample_loaded = False
            st.info("Paste your content above. The LLM will extract entities, concepts, and integrate everything.")

        if ingest_clicked:
            with st.status("Ingesting source...", expanded=True) as status:
                status.write(f"Processing: **{ingest_title}** (domain: {ingest_domain})")
                try:
                    result = ingest_source(
                        title=ingest_title.strip(),
                        content=ingest_content.strip(),
                        domain=ingest_domain,
                        author=ingest_author.strip(),
                        url=ingest_url.strip(),
                    )
                    status.update(
                        label=f"✅ Ingested: {ingest_title}",
                        state="complete",
                    )
                    st.success(
                        f"Created {result.get('entities_created', 0)} entities, "
                        f"{result.get('concepts_created', 0)} concepts, "
                        f"updated {result.get('pages_updated', 0)} pages."
                    )
                    if result.get("contradictions"):
                        st.warning("Contradictions found:")
                        for c in result["contradictions"]:
                            st.write(f"- {c}")
                except Exception as e:
                    status.update(label=f"❌ Ingest failed", state="error")
                    st.error(f"Ingest failed: {e}")

        if quick_clicked:
            try:
                slug = quick_ingest(
                    title=ingest_title.strip(),
                    content=ingest_content.strip(),
                    domain=ingest_domain,
                    author=ingest_author.strip(),
                    url=ingest_url.strip(),
                )
                st.success(f"Quick-saved as **{slug}**. Use 'Ingest with LLM' to process later.")
            except Exception as e:
                st.error(f"Quick save failed: {e}")

    # ── QUERY TAB ─────────────────────────────────────────────────────
    with tab_query:
        st.subheader("Ask the Wiki")
        st.caption(
            "Query your knowledge base. The LLM searches relevant pages and synthesizes an answer."
        )

        query_input = st.text_input(
            "Your question",
            placeholder="e.g., What's the best recovery protocol for knee issues?",
            key="wiki_query_input",
        )

        col_q1, col_q2 = st.columns([3, 1])
        with col_q1:
            query_clicked = st.button("🔍 Search & Answer", type="primary", disabled=not query_input.strip())
        with col_q2:
            file_analysis = st.checkbox("File as analysis", value=False,
                help="Save substantial answers as wiki pages")

        if query_clicked:
            with st.status("Searching wiki...", expanded=True) as status:
                status.write(f"Query: **{query_input}**")
                try:
                    result = query_wiki(query_input.strip(), file_analysis=file_analysis)
                    status.update(label="✅ Answer found", state="complete")

                    st.markdown("### Answer")
                    st.markdown(result.get("answer", "No answer found."))

                    if result.get("citations"):
                        st.markdown("**Citations:**")
                        for cite in result["citations"]:
                            st.write(f"- {cite}")

                    st.caption(f"Confidence: {result.get('confidence', 'unknown')}")

                    if result.get("suggested_sources"):
                        st.markdown("**Suggested sources to add:**")
                        for s in result["suggested_sources"]:
                            st.write(f"- {s}")

                    if result.get("filed_as"):
                        st.success(f"Analysis filed as: {result['filed_as']}")

                except Exception as e:
                    status.update(label="❌ Query failed", state="error")
                    st.error(f"Query failed: {e}")

    # ── BROWSE TAB ────────────────────────────────────────────────────
    with tab_browse:
        st.subheader("Browse Wiki")

        # Search bar
        search_query = st.text_input(
            "Search pages...",
            placeholder="Search entities, concepts, sources...",
            key="wiki_search",
        )

        if search_query.strip():
            results = search_pages(search_query.strip())
            if results:
                st.write(f"**{len(results)}** pages found")
                for r in results[:20]:
                    with st.expander(
                        f"**{r.get('title', r['slug'])}** "
                        f"(`{r['directory']}`) — score: {r['score']}"
                    ):
                        st.markdown(r.get("snippet", "No snippet available"))
            else:
                st.info("No pages match your search.")
        else:
            # Show index
            index_content = read_index()
            if index_content:
                st.markdown(index_content)
            else:
                st.info("Wiki is empty. Ingest some sources to get started.")

        # Page viewer
        st.markdown("---")
        st.subheader("View Page")

        all_wiki_pages = all_pages()
        if all_wiki_pages:
            page_options = [
                f"[{p.get('type', 'page')}] {p.get('title', p['slug'])}"
                for p in all_wiki_pages
            ]
            selected_page = st.selectbox(
                "Select a page to view",
                options=page_options,
                key="wiki_page_viewer",
            )
            if selected_page:
                # Parse type and title from selection
                bracket_end = selected_page.index("]") + 2
                page_type = selected_page[1:selected_page.index("]")]
                title_part = selected_page[bracket_end:]
                # Find the matching page
                for p in all_wiki_pages:
                    if p.get("type", "page") == page_type and p.get("title", p["slug"]) == title_part:
                        directory = p["path"].split("/")[1]
                        content = read_page(directory, p["slug"])
                        if content:
                            st.markdown(content)
                        break
        else:
            st.info("No pages to browse yet.")

    # ── LOG TAB ───────────────────────────────────────────────────────
    with tab_log:
        st.subheader("Wiki Activity Log")
        st.caption("Chronological record of all wiki operations.")

        log_content = read_recent_log(50)
        if log_content:
            st.markdown(log_content)
        else:
            st.info("No activity logged yet.")

    # ── LINT TAB ──────────────────────────────────────────────────────
    with tab_lint:
        from src.wiki.lint import lint_wiki, lint_wiki_for_display

        st.subheader("Wiki Lint")
        st.caption(
            "Check for broken links, orphaned pages, thin content, stale pages, "
            "and missing cross-references."
        )

        col_l1, col_l2 = st.columns([1, 3])
        with col_l1:
            lint_clicked = st.button("🔍 Run Lint", type="primary")

        if lint_clicked:
            with st.status("Running lint checks...", expanded=True) as status:
                try:
                    issues = lint_wiki()
                    report = lint_wiki_for_display(issues)

                    # Summary metrics
                    by_severity: dict[str, list] = {}
                    for issue in issues:
                        by_severity.setdefault(issue.severity, []).append(issue)
                    errors = len(by_severity.get("error", []))
                    warnings = len(by_severity.get("warning", []))
                    info = len(by_severity.get("info", []))

                    m1, m2, m3 = st.columns(3)
                    m1.metric("Errors", errors)
                    m2.metric("Warnings", warnings)
                    m3.metric("Info", info)

                    status.update(
                        label=f"✅ Lint complete: {len(issues)} issues found",
                        state="complete",
                    )

                    st.markdown(report)
                except Exception as e:
                    status.update(label="❌ Lint failed", state="error")
                    st.error(f"Lint failed: {e}")

    # ── DIGEST TAB ────────────────────────────────────────────────────
    with tab_digest:
        from src.wiki.digest import generate_digest, list_digests

        st.subheader("Weekly Digest")
        st.caption(
            "Generate a weekly synthesis of wiki activity, or browse past digests."
        )

        col_d1, col_d2 = st.columns([1, 3])
        with col_d1:
            digest_clicked = st.button("📊 Generate Weekly Digest", type="primary")

        if digest_clicked:
            with st.status("Generating digest...", expanded=True) as status:
                try:
                    result = generate_digest(week_offset=0)
                    if result.get("path"):
                        status.update(
                            label=f"✅ Digest generated for {result['week_label']}",
                            state="complete",
                        )
                        st.success(f"Digest saved for week **{result['week_label']}**")
                        if result.get("summary"):
                            st.markdown(result["summary"])
                    else:
                        status.update(
                            label=f"No activity for {result['week_label']}",
                            state="complete",
                        )
                        st.info(result.get("summary", "No wiki activity this week."))
                except Exception as e:
                    status.update(label="❌ Digest generation failed", state="error")
                    st.error(f"Digest generation failed: {e}")

        st.markdown("---")
        st.subheader("Past Digests")

        digests = list_digests()
        if digests:
            digest_options = [
                f"{d.get('week', '')} — {d.get('title', d['slug'])}"
                for d in digests
            ]
            selected_digest = st.selectbox(
                "Select a digest to view",
                options=digest_options,
                key="wiki_digest_viewer",
            )
            if selected_digest:
                # Find the matching digest entry
                for d in digests:
                    label = f"{d.get('week', '')} — {d.get('title', d['slug'])}"
                    if label == selected_digest:
                        content = read_page("syntheses", d["slug"])
                        if content:
                            st.markdown(content)
                        else:
                            st.info("Digest content not found.")
                        break
        else:
            st.info("No digests generated yet. Click 'Generate Weekly Digest' to create one.")
# ---------------------------------------------------------------------------
# Weekly Calendar Page
# ---------------------------------------------------------------------------
def _render_weekly_calendar():
    """Render the 7-day training calendar."""
    from src.analytics.weekly_planner import generate_weekly_plan, save_weekly_plan, load_weekly_plan
    from src.config.schedule import load_schedule, save_schedule, DAY_NAMES

    st.header("Weekly Training Plan")

    # Load or generate plan
    plan = load_weekly_plan()

    # Two generate buttons: Rules (instant) and AI (LLM)
    col1, col2, col3 = st.columns([3, 1, 1])
    with col1:
        if plan:
            week_label = f"Plan from {plan.week_start}"
            st.caption(week_label)
        else:
            st.caption("No plan generated yet")
    with col2:
        if st.button("📊 Rules", type="primary", use_container_width=True, key="generate_rules"):
            try:
                plan = generate_weekly_plan()
                save_weekly_plan(plan)
                st.session_state.week_generated = True
                st.rerun()
            except Exception as e:
                st.error(f"Failed: {e}")
    with col3:
        if st.button("🤖 AI", use_container_width=True, key="generate_ai"):
            try:
                from src.analytics.weekly_planner import generate_ai_plan
                plan = generate_ai_plan()
                save_weekly_plan(plan)
                st.session_state.week_generated = True
                st.rerun()
            except Exception as e:
                st.error(f"AI generation failed: {e}")

    if st.session_state.get("week_generated"):
        st.success("Weekly plan generated!")
        st.session_state.week_generated = False

    if not plan:
        st.info("Generate a plan: **Rules** uses readiness + weather. **AI** adds LLM analysis of your history.")
        _render_schedule_config()
        return

    # Summary row
    st.markdown(f"`{plan.readiness_summary}`")
    s_cols = st.columns(3)
    s_cols[0].metric("Weekly TSS Target", f"{plan.weekly_tss_target:.0f}")
    s_cols[1].metric("Weekly TSS Planned", f"{plan.weekly_tss_planned:.0f}")
    train_days = sum(1 for d in plan.days if not d.rest_day)
    s_cols[2].metric("Training Days", str(train_days))

    st.divider()

    # Calendar grid
    day_labels = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]

    # Intensity colors
    zone_colors = {
        "rest": "#666",
        "recovery": "#4caf50",
        "endurance": "#2196f3",
        "threshold": "#ff9800",
        "vo2": "#f44336",
        "anaerobic": "#9c27b0",
        "mixed": "#00bcd4",
    }
    import html
    for day in plan.days:
        day_name = day_labels[day.weekday]
        day_date = day.date.split("-")[2]

        color = zone_colors.get(day.session_type, "#666")
        is_today = day.date == date.today().isoformat()
        border = "2px solid #fff" if is_today else "1px solid #333"
        bg = "#1e1e2e" if is_today else "#0f1117"
        color_display = color if not is_today else "#fff"

        # Weather icon
        weather_icons = {"clear": "☀️", "cloudy": "⛅", "rain": "🌧", "snow": "❄️", "storm": "⛈"}
        w_icon = weather_icons.get(day.weather_condition, "")
        tmax_f = day.weather_temp_max if day.weather_temp_max else 0
        tmin_f = day.weather_temp_min if day.weather_temp_min else 0
        w_temp = f"{tmax_f:.0f}°F/{tmin_f:.0f}°F" if tmax_f else ""
        w_line = f"{w_icon} {w_temp}" if w_temp else ""

        # HTML-escape user/LLM-controlled content to prevent XSS
        safe_ride_note = html.escape(str(day.ride_note)) if day.ride_note else ""
        safe_session_type = html.escape(str(day.session_type)).title()

        if day.rest_day:
            ride_line = f'<div style="color: #555; font-size: 0.75em; margin-top: 2px;">{safe_ride_note}</div>' if safe_ride_note else ''
            content = f"""
            <div style="padding: 12px; border: {border}; border-radius: 8px; background: {bg}; text-align: center; min-height: 90px;">
                <div style="font-weight: 600; color: #888;">{day_name} {day_date}</div>
                <div style="color: #666; margin-top: 8px;">Rest</div>
                <div style="color: #555; font-size: 0.8em; margin-top: 4px;">{w_line}</div>
                {ride_line}
            </div>"""
        else:
            indoor_icon = "🏠" if day.indoor else "🚴"
            ride_line = f'<div style="color: #555; font-size: 0.75em; margin-top: 2px;">{safe_ride_note}</div>' if safe_ride_note else ''
            content = f"""
            <div style="padding: 12px; border: {border}; border-radius: 8px; background: {bg}; text-align: center; min-height: 110px;">
                <div style="font-weight: 600; color: {color_display};">{day_name} {day_date}</div>
                <div style="font-size: 1.2em; margin: 4px 0;">{indoor_icon} {safe_session_type}</div>
                <div style="color: #aaa; font-size: 0.85em;">{day.duration_min}min · TSS {day.target_tss:.0f}</div>
                <div style="color: {color_display}; font-size: 0.8em;">{day.target_zone}</div>
                <div style="color: #555; font-size: 0.8em; margin-top: 4px;">{w_line}</div>
                {ride_line}
            </div>"""

        st.markdown(content, unsafe_allow_html=True)

        # Workout description always visible
        if not day.rest_day and day.description:
            st.caption(day.description)
        if day.ride_note:
            st.caption(f"🚴 {day.ride_note}")
        if day.weather_note:
            st.caption(f"🌤 {day.weather_note}")

    st.divider()

    if plan and plan.ctl_series:

        labels = [f"{d.date.split('-')[1]}/{d.date.split('-')[2]}" for d in plan.days]

        fig = go.Figure()
        fig.add_trace(go.Scatter(x=labels, y=plan.ctl_series, name="CTL (Fitness)",
                                  line=dict(color="#2196f3", width=2), mode="lines+markers"))
        fig.add_trace(go.Scatter(x=labels, y=plan.atl_series, name="ATL (Fatigue)",
                                  line=dict(color="#f44336", width=2), mode="lines+markers"))
        fig.add_trace(go.Scatter(x=labels, y=plan.tsb_series, name="TSB (Form)",
                                  line=dict(color="#4caf50", width=2), mode="lines+markers"))

        fig.update_layout(
            height=200, margin=dict(l=50, r=20, t=10, b=30),
            xaxis_title="", yaxis_title="",
            legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="right", x=1),
            paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(0,0,0,0)",
            font=dict(size=11),
        )
        fig.update_xaxes(showgrid=False)
        fig.update_yaxes(showgrid=True, gridcolor="#333")
        st.plotly_chart(fig, use_container_width=True)

    st.divider()

    # Schedule config
    _render_schedule_config()


def _render_schedule_config():
    """Render 7x24 hour availability grid using table rows for alignment."""
    from src.config.schedule import load_schedule, save_schedule, DAY_NAMES

    schedule = load_schedule()
    day_labels = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]

    with st.expander("⚙️ Training Schedule", expanded=True):
        st.caption("Click cells to toggle availability. Each row = 1 hour block.")

        # Quick presets
        p1, p2, p3, p4 = st.columns(4)
        presets = {
            "p_morning": ("Morning", [6,7,8,9,10,11]),
            "p_afternoon": ("Afternoon", [12,13,14,15,16,17]),
            "p_evening": ("Evening", [18,19,20,21]),
            "p_all": ("All Day", list(range(6, 22))),
        }
        for col, (label, hours) in zip([p1, p2, p3, p4], presets.values()):
            if col.button(label, key=f"preset_{label}"):
                for day in DAY_NAMES:
                    schedule[day] = {"available_hours": list(hours)}
                st.rerun()

        st.divider()

        # Header row
        hdr_cols = st.columns([0.8, 1, 1, 1, 1, 1, 1, 1])
        hdr_cols[0].markdown("**Time**")
        for i, label in enumerate(day_labels):
            hdr_cols[i + 1].markdown(f"**{label}**")

        # One row per hour — use st.columns with consistent sizing
        for hour in range(24):
            row_cols = st.columns([0.8, 1, 1, 1, 1, 1, 1, 1])
            # Use empty spacer + checkbox-style label to match vertical position
            row_cols[0].markdown(f'<div style="display:flex;align-items:center;justify-content:center;height:24px;"><span style="font-size:11px;color:#888;font-family:monospace;">{hour:02d}:00</span></div>', unsafe_allow_html=True)
            for day_idx, day_name in enumerate(DAY_NAMES):
                hours = set(schedule.get(day_name, {}).get("available_hours", []))
                checked = hour in hours
                if row_cols[day_idx + 1].checkbox(
                    "", value=checked, key=f"hour_{day_name}_{hour}",
                    label_visibility="collapsed",
                ):
                    hours.add(hour)
                else:
                    hours.discard(hour)
                schedule[day_name] = {"available_hours": sorted(hours)}

        if st.button("Save Schedule", type="primary", use_container_width=True, key="save_schedule"):
            save_schedule(schedule)
            st.session_state.schedule_saved = True

        if st.session_state.get("schedule_saved"):
            st.success("Schedule saved!")
            st.session_state.schedule_saved = False
    st.divider()
# ---------------------------------------------------------------------------
# Main dispatch
# ---------------------------------------------------------------------------
if nav_page == "Dashboard":
    _render_dashboard()
elif nav_page == "Activity Detail":
    _render_activity_detail()
elif nav_page == "Trends":
    _render_trends()
elif nav_page == "Map":
    _render_map()
elif nav_page == "Profile":
    _render_profile()
elif nav_page == "Wiki":
    _render_wiki()
elif nav_page == "Settings":
    _render_garmin_setup()
    st.divider()
    _render_llm_settings()
    st.divider()
    _render_memory_settings()
