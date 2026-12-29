"""
Cycling AI Agent - Main Pipeline Orchestrator.

Runs the full daily pipeline:
1. Ingest data from Garmin Connect
2. Run analytics (readiness, thresholds, W', durability, decoupling)
3. Build LLM prompt from analytics + user profile
4. Generate training prescription via local LLM

Usage:
    python -m src.main              # run full pipeline
    python -m src.main --ingest     # ingest only
    python -m src.main --analyze    # analytics only (from existing DB)
    python -m src.main --prescribe  # prescribe only (from existing analytics)
"""
import argparse
import json
import logging
import os
import sys
import sqlite3
from pathlib import Path
from datetime import datetime, timedelta, date
import numpy as np

PROJECT_ROOT = Path(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
VENV_DIR = PROJECT_ROOT / ".venv"

from src import config
from src.config.constants import ROLLING_CP_WINDOW_DAYS

config.setup()

from src.ingestion.garmin_personal import sync_garmin, sync_activities
from src.ingestion.garmin_export import sync_routes_from_fit
from src.db.store import CyclingDB
from src.analytics.readiness import assess_readiness, readiness_to_dict
from src.analytics.threshold import analyze_thresholds, threshold_to_dict
from src.analytics.w_prime import estimate_w_prime_from_activity, w_prime_to_dict
from src.analytics.durability import compute_durability, durability_to_dict
from src.analytics.decoupling import compute_decoupling, decoupling_to_dict
from src.analytics.power_metrics import (
    _compute_power_duration_curve, compute_power_metrics,
    estimate_ride_cp, power_metrics_to_dict
)
from src.analytics.training_load import (
    compute_training_load, compute_training_load_history, training_load_to_dict
)
from src.analytics.hr_training_load import (
    compute_hr_training_load,
    compute_hr_tss_with_calibration,
)
from src.analytics.strain_score import estimate_pmax, compute_strain_score, pmax_to_dict, strain_score_to_dict
from src.analytics.three_dim_ir import ThreeDIMModel, three_dim_to_dict
from src.analytics.feedback_loop import analyze_post_ride_feedback, feedback_to_dict
from src.analytics.individual_model import IndividualizedModel
from src.analytics.feature_engineering import compute_features
from src.analytics.recovery_model import IndividualRecoveryModel
from src.analytics.prescription_engine import (
    PrescriptionInput,
    generate_prescription,
)
from src.agent.prompt_builder import build_system_prompt
from src.agent.llm_client import generate_with_retries

VAULT = config.vault_path()
DB_PATH = str(config.db_path("cycling_agent.sqlite"))
LOG_FORMAT = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"

logger = logging.getLogger("cycling_agent")

def _get_resting_hr_for_date(
    wellness_by_date: dict[str, dict],
    target_date: str,
) -> float | None:
    """
    Get resting HR from wellness data for the target date.
    Falls back to the nearest preceding wellness record within 7 days.
    """
    if target_date in wellness_by_date:
        rhr = wellness_by_date[target_date].get("resting_hr")
        if rhr is not None and rhr > 0:
            return float(rhr)

    # Search backward up to 7 days
    try:
        d = datetime.strptime(target_date, "%Y-%m-%d").date()
    except ValueError:
        return None

    for days_back in range(1, 8):
        check_date = (d - timedelta(days=days_back)).isoformat()
        if check_date in wellness_by_date:
            rhr = wellness_by_date[check_date].get("resting_hr")
            if rhr is not None and rhr > 0:
                return float(rhr)

    return None


def _deduplicate_samples(rows: list) -> list[float]:
    """
    Extract values from stream rows, deduplicating by elapsed time.

    Garmin FIT files can have multiple records per second (e.g., 3 Hz HR
    from chest strap + optical HR from watch).  When the FIT parser stores
    these in the DB they appear as separate rows with identical elapsed
    times.  Keep only the first sample per second.

    Input MUST be sorted by elapsed time (guaranteed by the SQL query's
    ORDER BY elapsed).  np.unique returns indices of the first occurrence
    in sorted order, so unsorted input would produce incorrect results.
    """
    if not rows:
        return []
    elapsed = np.array([float(r["elapsed"]) for r in rows])
    values = np.array([float(r["value"]) for r in rows])
    _, unique_idx = np.unique(elapsed, return_index=True)
    return values[np.sort(unique_idx)].tolist()


def _hr_coherence_bad(p_rows, h_rows, power_w: float, hr_max: float) -> bool:
    """True when the best 180s power window is implausibly high for the
    HR recorded in that same window (e.g. 745 W at 137 bpm). Aligned by
    elapsed second, first sample wins."""
    if len(p_rows) < 180 or len(h_rows) < 180:
        return False
    pw_by_elapsed: dict[float, float] = {}
    for r in p_rows:
        pw_by_elapsed.setdefault(float(r["elapsed"]), float(r["value"]))
    hr_by_elapsed: dict[float, float] = {}
    for r in h_rows:
        hr_by_elapsed.setdefault(float(r["elapsed"]), float(r["value"]))
    pw_elapsed = np.array(sorted(pw_by_elapsed))
    pw_values = np.array([pw_by_elapsed[t] for t in pw_elapsed])
    hr_elapsed = np.array(sorted(hr_by_elapsed))
    hr_values = np.array([hr_by_elapsed[t] for t in hr_elapsed])
    pw_cumsum = np.insert(np.cumsum(pw_values), 0, 0.0)
    hr_cumsum = np.insert(np.cumsum(hr_values), 0, 0.0)
    best_power = 0.0
    best_hr = None
    for start in pw_elapsed:
        end = start + 180
        lo = np.searchsorted(pw_elapsed, start)
        hi = np.searchsorted(pw_elapsed, end)
        if hi - lo < 180:
            continue
        mean_power = (pw_cumsum[hi] - pw_cumsum[lo]) / (hi - lo)
        if mean_power > best_power:
            hlo = np.searchsorted(hr_elapsed, start)
            hhi = np.searchsorted(hr_elapsed, end)
            best_power = mean_power
            best_hr = (
                (hr_cumsum[hhi] - hr_cumsum[hlo]) / (hhi - hlo)
                if hhi > hlo else None
            )
    return (
        best_hr is not None
        and best_power > power_w
        and best_hr < hr_max
    )


def run_ingest() -> dict:
    """Fetch and store data from Garmin Connect."""
    logger.info("Starting data ingestion...")
    counts = sync_garmin(db_path=DB_PATH)
    logger.info(f"Wellness sync complete: {counts}")

    # Sync activity streams for recent activities
    activity_counts = sync_activities(days=1, db_path=DB_PATH)
    logger.info(f"Activity sync complete: {activity_counts}")

    return {**counts, **activity_counts}


def run_analyze() -> dict:
    """Run all analytics on stored data."""
    logger.info("Starting analytics...")

    with CyclingDB(DB_PATH) as db:
        # Rebuild activities table from raw data before computing metrics
        try:
            db.refresh_activities()
        except Exception as e:
            logger.warning(f"Failed to refresh activities: {e}")

        # --- Readiness ---
        wellness_records = db.get_wellness()
        if not wellness_records:
            logger.warning("No wellness data in DB; run --ingest first")
            return {
                "cp": 0.0,
                "readiness": None,
                "training_load": None,
                "training_load_history": [],
                "power_metrics": [],
                "recent_activities": [],
                "w_prime": [],
                "durability": [],
                "decoupling": [],
                "thresholds": [],
                "ml_model": None,
                "strain_scores": [],
                "pmax_estimates": [],
                "three_dim_ir": {},
                "individual_model": None,
                "feedback": None,
            }

        wellness_dicts = [dict(r) for r in wellness_records]
        # Build wellness index by date for HR resting HR lookup
        wellness_by_date: dict[str, dict] = {}
        for w in wellness_dicts:
            date_key = w.get("date", "")
            if date_key:
                wellness_by_date[date_key] = w
        latest_date = wellness_dicts[0].get("date", "")
        # Fetch activity metrics for load-aware readiness.
        # JOIN with activities to provide start_date (activity_metrics has no date column).
        metrics_rows = db.conn.execute(
            "SELECT m.*, substr(a.start_date, 1, 10) as start_date "
            "FROM activity_metrics m "
            "JOIN activities a ON a.id = m.activity_id"
        ).fetchall()
        activity_metrics_dicts = [dict(r) for r in metrics_rows]
        readiness_result = assess_readiness(wellness_dicts, activity_metrics_dicts, target_date=latest_date)
        readiness_dict = readiness_to_dict(readiness_result)
        logger.info(f"Readiness: {readiness_result.state.value} - {readiness_result.recommendation}")

        # --- All activities, sorted chronologically ---
        activities = db.get_activities()

        # Filter out excluded power meters. Bad-power rides are handled by
        # the configurable outlier filter below (power_filter.json), not
        # by hand-maintained ID lists.
        excluded_pm = set()
        pm_config = config.vault_path() / "excluded_power_meters.json"
        if pm_config.exists():
            try:
                excluded_pm = set(json.loads(pm_config.read_text()))
            except Exception:
                logger.debug("Failed to parse excluded_power_meters.json", exc_info=True)
        activity_dicts = [
            dict(a) for a in activities
            if a["power_meter"] not in excluded_pm
        ]
        if len(activity_dicts) != len(activities):
            logger.info(
                f"Filtered out {len(activities) - len(activity_dicts)} activities "
                "from excluded power meters"
            )

        # Configurable bad-power filter (power_filter.json in the vault,
        # edited from Settings > Power Data Filter). A ride is treated as
        # bad power data when any check fires: its ride CP exceeds
        # `factor` x the median of previously accepted ride CPs, its best
        # 180s window shows implausibly high power at low HR, or (opt-in)
        # its power source could not be identified from the FIT. Power
        # metrics are skipped and HR-based TSS is used instead.
        # Defaults apply when the file is missing.
        power_filter = {
            "enabled": True,
            "ride_cp_outlier_factor": 1.75,
            "min_prior_rides": 10,
            "absolute_cp_cap_w": 400.0,
            "hr_coherence_power_w": 450.0,
            "hr_coherence_hr": 150.0,
            "exclude_unidentified": False,
        }
        pf_config = config.vault_path() / "power_filter.json"
        if pf_config.exists():
            try:
                loaded = json.loads(pf_config.read_text())
                if isinstance(loaded, dict):
                    power_filter.update(loaded)
            except Exception:
                logger.debug("Failed to parse power_filter.json", exc_info=True)
        try:
            power_filter["ride_cp_outlier_factor"] = float(power_filter["ride_cp_outlier_factor"])
            power_filter["min_prior_rides"] = int(power_filter["min_prior_rides"])
            power_filter["absolute_cp_cap_w"] = float(power_filter["absolute_cp_cap_w"])
            power_filter["hr_coherence_power_w"] = float(power_filter["hr_coherence_power_w"])
            power_filter["hr_coherence_hr"] = float(power_filter["hr_coherence_hr"])
            power_filter["enabled"] = bool(power_filter["enabled"])
            power_filter["exclude_unidentified"] = bool(power_filter["exclude_unidentified"])
        except (TypeError, ValueError):
            power_filter = {
                "enabled": True,
                "ride_cp_outlier_factor": 1.75,
                "min_prior_rides": 10,
                "absolute_cp_cap_w": 400.0,
                "hr_coherence_power_w": 450.0,
                "hr_coherence_hr": 150.0,
                "exclude_unidentified": False,
            }
        accepted_ride_cps: list[float] = []

        activity_dicts = sorted(activity_dicts, key=lambda a: a.get("start_date", ""))
        # Walk chronologically, building CP over time.
        # CP = max ride_cp from last 90 days (intervals.icu style).
        # Starts at 0 until the first ride with power data.
        def _env_int(name: str, default: int) -> int:
            try:
                return int(os.environ.get(name, "") or default)
            except ValueError:
                return default

        _profile = {
            "resting_hr": _env_int("RESTING_HR", 70),
            "max_hr": _env_int("MAX_HR", 190),
            "gender": os.environ.get("GENDER", "male"),
        }
        try:
            profile_path = config.user_profile_path()
            if profile_path.exists():
                from src.ui_helpers import _parse_profile_text
                _parse_profile_text(profile_path.read_text(), _profile)
        except Exception:
            logger.debug("Failed to parse user profile", exc_info=True)
        last_activity_date: datetime | None = None
        current_w_prime = 0.0

        power_metrics_results = []
        w_prime_results = []
        durability_results = []
        decoupling_results = []
        thresholds_results = []
        tss_records = []
        strain_score_results = []
        pmax_results = []
        three_dim_model = ThreeDIMModel()
        last_three_dim_date: date | None = None
        hr_calibration_pairs: list[dict] = []

        # --- Fetch streams lazily, one activity at a time ---
        # Stream keys use the full activity id (e.g. "garmin_12345").
        # The old single batch query loaded every stream row for every
        # activity into memory and OOM-killed the process on the HA
        # add-on; per-activity fetches bound peak memory to one ride.
        _stream_cache: dict[tuple[str, str], list] = {}

        def _fetch_streams(sid: str, metric: str):
            key = (sid, metric)
            if key not in _stream_cache:
                _stream_cache[key] = db.conn.execute(
                    "SELECT activity_id, metric, elapsed, value FROM activity_streams "
                    "WHERE activity_id = ? AND metric = ? ORDER BY elapsed",
                    (sid, metric),
                ).fetchall()
            return _stream_cache[key]

        # --- Batch-fetch all ride_cp values for rolling CP computation ---
        ride_cp_rows = db.conn.execute(
            "SELECT m.ride_cp, substr(a.start_date, 1, 10) as date "
            "FROM activity_metrics m "
            "JOIN activities a ON a.id = m.activity_id "
            "WHERE m.ride_cp IS NOT NULL "
            "ORDER BY a.start_date"
        ).fetchall()
        # Excluded IDs' metrics were deleted above, so the pre-fetch is clean.
        ride_cp_by_date: dict[str, float] = {}
        for row in ride_cp_rows:
            d = row["date"]
            cp = row["ride_cp"]
            if d not in ride_cp_by_date or cp > ride_cp_by_date[d]:
                ride_cp_by_date[d] = cp

        # Pre-compute sorted dates for O(log n) rolling CP window lookup
        import bisect
        sorted_cp_dates = sorted(ride_cp_by_date.keys())
        sorted_cp_values = [ride_cp_by_date[d] for d in sorted_cp_dates]

        current_cp: float = 0.0
        wp_result = None
        dc_result = None

        for act in activity_dicts:
            activity_id = act.get("id", "")
            if not activity_id:
                continue

            stream_id = activity_id

            power_rows = _fetch_streams(stream_id, "power")
            power_samples = _deduplicate_samples(power_rows) if power_rows else []

            hr_rows = _fetch_streams(stream_id, "heart_rate")
            hr_samples = _deduplicate_samples(hr_rows) if hr_rows else []

            dfa_rows = _fetch_streams(stream_id, "dfa_a1")
            dfa_samples = [float(r["value"]) for r in dfa_rows] if dfa_rows else []
            duration = len(power_samples) if power_samples else 0
            _stream_cache.clear()

            # Parse activity date
            act_date_str = act.get("start_date", "")[:10]
            act_date = None
            act_date_str_fmt = act_date_str
            try:
                act_date = datetime.strptime(act_date_str, "%Y-%m-%d")
            except ValueError:
                pass

            # Compute PDC for this ride
            pdc = None
            if power_samples:
                try:
                    pdc = _compute_power_duration_curve(np.array(power_samples, dtype=np.float64))
                except Exception as e:
                    logger.warning(f"PDC computation failed for {activity_id}: {e}")


            # Compute per-ride CP first (from this ride's PDC only)
            ride_cp_est = estimate_ride_cp(pdc) if pdc is not None else None
            power_outlier = False
            if power_filter.get("enabled"):
                if power_filter.get("exclude_unidentified") and power_samples and not act.get("power_meter"):
                    logger.warning(
                        f"Power outlier: {activity_id} power source unidentified; "
                        "skipping power metrics for this ride"
                    )
                    power_outlier = True
                elif ride_cp_est is not None and ride_cp_est > power_filter["absolute_cp_cap_w"]:
                    logger.warning(
                        f"Power outlier: {activity_id} ride_cp {ride_cp_est:.0f} W "
                        f"> absolute cap {power_filter['absolute_cp_cap_w']:.0f} W; "
                        "skipping power metrics for this ride"
                    )
                    power_outlier = True
                elif _hr_coherence_bad(
                    power_rows, hr_rows,
                    power_filter["hr_coherence_power_w"],
                    power_filter["hr_coherence_hr"],
                ):
                    logger.warning(
                        f"Power outlier: {activity_id} best 180s power "
                        f"> {power_filter['hr_coherence_power_w']:.0f} W at HR "
                        f"< {power_filter['hr_coherence_hr']:.0f} bpm; "
                        "skipping power metrics for this ride"
                    )
                    power_outlier = True
                elif ride_cp_est is not None and len(accepted_ride_cps) >= power_filter["min_prior_rides"]:
                    threshold = power_filter["ride_cp_outlier_factor"] * float(np.median(accepted_ride_cps))
                    if ride_cp_est > threshold:
                        logger.warning(
                            f"Power outlier: {activity_id} ride_cp {ride_cp_est:.0f} W "
                            f"> {power_filter['ride_cp_outlier_factor']}x median of "
                            f"{len(accepted_ride_cps)} prior rides ({threshold:.0f} W); "
                            "skipping power metrics for this ride"
                        )
                        power_outlier = True
                if power_outlier:
                    ride_cp_est = None
                    # Metrics merge on store and are never deleted, so a
                    # previously computed row for this ride would keep
                    # plotting in Trends. Drop it; the HR block below
                    # re-stores hr_tss/hr_trimp if applicable.
                    db._exec(
                        "DELETE FROM activity_metrics WHERE activity_id = ?",
                        (activity_id,),
                    )
                    db._commit()
                    # Also drop any stale pre-fetched ride_cp for this
                    # ride, or the rolling 90-day CP window keeps using it.
                    if act_date is not None:
                        d = act_date_str_fmt
                        if d in ride_cp_by_date:
                            del ride_cp_by_date[d]
                            idx = bisect.bisect_left(sorted_cp_dates, d)
                            if idx < len(sorted_cp_dates) and sorted_cp_dates[idx] == d:
                                sorted_cp_dates.pop(idx)
                                sorted_cp_values.pop(idx)
            if ride_cp_est is not None:
                accepted_ride_cps.append(ride_cp_est)
                db.store_activity_metrics(activity_id, {"ride_cp": ride_cp_est})

                # Update the pre-fetched CP lookup so rolling window sees the new value.
                if act_date is not None:
                    d = act_date_str_fmt
                    if d not in ride_cp_by_date or ride_cp_est > ride_cp_by_date[d]:
                        ride_cp_by_date[d] = ride_cp_est
                        # Find and update the corresponding entry in sorted lists.
                        idx = bisect.bisect_left(sorted_cp_dates, d)
                        if idx < len(sorted_cp_dates) and sorted_cp_dates[idx] == d:
                            sorted_cp_values[idx] = ride_cp_est
                        else:
                            # New date — insert in sorted order.
                            sorted_cp_dates.insert(idx, d)
                            sorted_cp_values.insert(idx, ride_cp_est)

            # Rolling 90-day CP: max ride_cp from last 90 days (including this ride).
            # Computed from pre-fetched sorted dates + range max (O(log n) bisect + O(window) max).
            current_cp = 0.0
            if act_date is not None:
                cutoff = (act_date - timedelta(days=ROLLING_CP_WINDOW_DAYS)).strftime("%Y-%m-%d")
                lo = bisect.bisect_left(sorted_cp_dates, cutoff)
                hi = bisect.bisect_right(sorted_cp_dates, act_date_str_fmt)
                if lo < hi:
                    current_cp = max(sorted_cp_values[lo:hi])
            if current_cp <= 0 and ride_cp_est is not None:
                current_cp = ride_cp_est
            # --- Compute power metrics with current CP ---
            pm_result = None
            if power_samples and current_cp > 0 and not power_outlier:
                try:
                    pm_result = compute_power_metrics(
                        activity_id, power_samples, duration, current_cp
                    )
                    power_metrics_results.append(power_metrics_to_dict(pm_result))
                    tss_records.append({
                        "date": act.get("start_date", "")[:10],
                        "tss": pm_result.tss,
                    })
                except Exception as e:
                    logger.warning(f"Power metrics failed for {activity_id}: {e}")

            # --- HR-based training load ---
            if hr_samples:
                try:
                    resting_hr = _get_resting_hr_for_date(wellness_by_date, act_date_str)
                    if resting_hr is None or resting_hr <= 0:
                        resting_hr = _profile.get("resting_hr", 70)
                    max_hr = act.get("max_hr") or _profile.get("max_hr") or 190
                    gender = _profile.get("gender", "male")

                    hr_result = compute_hr_training_load(
                        activity_id, hr_samples, float(max_hr), float(resting_hr), gender,
                    )

                    if pm_result is not None and pm_result.tss > 0 and hr_result.hr_tss > 0:
                        hr_calibration_pairs.append({
                            "tss_power": pm_result.tss,
                            "hr_tss": hr_result.hr_tss,
                            "date": act_date_str,
                            "distance": act.get("distance", 0),
                        })
                    elif pm_result is None or pm_result.tss == 0:
                        calibration = db.get_hr_calibration()
                        cal_factor = calibration.get("calibration_factor") if calibration else None
                        final_hr_tss = compute_hr_tss_with_calibration(hr_result.hr_tss, cal_factor)
                        tss_records.append({
                            "date": act.get("start_date", "")[:10],
                            "tss": final_hr_tss,
                        })
                        db.store_activity_metrics(activity_id, {
                            "hr_tss": final_hr_tss,
                            "hr_trimp": hr_result.trimp,
                        })
                except Exception as e:
                    logger.warning(f"HR training load failed for {activity_id}: {e}")

            # --- Durability ---
            if power_samples and not power_outlier:
                try:
                    dp = compute_durability(activity_id, power_samples)
                    durability_results.append(durability_to_dict(dp))
                except Exception as e:
                    logger.warning(f"Durability analysis failed for {activity_id}: {e}")

            # --- Decoupling ---
            dc_result = None
            if power_samples and hr_samples and not power_outlier:
                try:
                    dc_result = compute_decoupling(activity_id, power_samples, hr_samples)
                    decoupling_results.append(decoupling_to_dict(dc_result))
                except Exception as e:
                    logger.warning(f"Decoupling analysis failed for {activity_id}: {e}")

            # --- Thresholds ---
            if power_samples and dfa_samples and not power_outlier:
                try:
                    tr = analyze_thresholds(activity_id, power_samples, dfa_samples)
                    thresholds_results.append(threshold_to_dict(tr))
                except Exception as e:
                    logger.warning(f"Threshold analysis failed for {activity_id}: {e}")

            # --- W' estimation ---
            wp_result = None
            if power_samples and not power_outlier:
                try:
                    wp_cap = current_w_prime / 1000.0 if current_w_prime > 0 else None
                    wp_result = estimate_w_prime_from_activity(
                        activity_id, power_samples,
                        cp_estimate=current_cp,
                        w_prime_capacity=wp_cap,
                    )
                    w_prime_results.append(w_prime_to_dict(wp_result))
                except Exception as e:
                    logger.warning(f"W' estimation failed for {activity_id}: {e}")

            # --- Strain Score & Pmax ---
            if pm_result is not None and current_cp > 0:
                try:
                    wp_joules = (wp_result.w_prime_capacity * 1000) if wp_result and wp_result.w_prime_capacity else current_cp * 60
                    pmax_result = estimate_pmax(pm_result.power_duration_curve, current_cp, wp_joules)
                    pmax_results.append(pmax_to_dict(pmax_result))

                    ss_result = compute_strain_score(
                        power_samples, duration, current_cp, wp_joules,
                        pmax_result.pmax, current_cp
                    )
                    strain_score_results.append(strain_score_to_dict(ss_result))

                    if act_date is not None and ss_result is not None:
                        act_date_only = act_date.date() if hasattr(act_date, 'date') else act_date
                        three_dim_result = three_dim_model.update(
                            ss_cp=ss_result.ss_cp,
                            ss_wp=ss_result.ss_wp,
                            ss_pmax=ss_result.ss_pmax,
                            current_date=act_date_only,
                            last_date=last_three_dim_date,
                        )
                        last_three_dim_date = act_date_only
                except Exception as e:
                    logger.warning(f"Strain score/3D IR failed for {activity_id}: {e}")

            # --- Store metrics in DB ---
            if pm_result is not None:
                db.store_activity_metrics(activity_id, {
                    "cp_used": current_cp,
                    "normalized_power": pm_result.normalized_power,
                    "intensity_factor": pm_result.intensity_factor,
                    "tss": pm_result.tss,
                    "variability_index": pm_result.variability_index,
                    "w_prime_capacity": wp_result.w_prime_capacity if wp_result else None,
                    "w_prime_min_balance": wp_result.min_balance_pct if wp_result else None,
                    "decoupling_drift": dc_result.drift_pct if dc_result else None,
                    "duration_sec": float(duration),
                })

            # Track last activity date for decay
            if act_date is not None:
                last_activity_date = act_date

            # Carry forward W' capacity for next activity
            if wp_result is not None and wp_result.w_prime_capacity:
                current_w_prime = wp_result.w_prime_capacity * 1000.0
        # For each dual-sensor ride, ratio = power_tss / hr_tss.
        # The median ratio scales HR TSS to match power TSS.
        # Banister TRIMP (derived from running) overestimates cycling load,
        # so the calibration factor is typically < 1.0.
        if hr_calibration_pairs:
            ratios = [
                p["tss_power"] / p["hr_tss"]
                for p in hr_calibration_pairs
                if p["hr_tss"] > 0 and p["tss_power"] > 0
            ]
            if ratios:
                ratios.sort()
                n = len(ratios)
                cal_factor = ratios[n // 2] if n % 2 else (ratios[n // 2 - 1] + ratios[n // 2]) / 2
                # Clamp to reasonable bounds
                cal_factor = max(0.1, min(cal_factor, 3.0))
            else:
                cal_factor = 1.0
            db.store_hr_calibration(cal_factor, len(hr_calibration_pairs))
            logger.info(
                f"HR calibration factor: {cal_factor:.3f} "
                f"(median of {len(hr_calibration_pairs)} dual-sensor rides)"
            )

        # --- Training Load ---
        training_load_result = None
        training_load_history = []
        if tss_records:
            try:
                tl = compute_training_load(tss_records, current_cp)
                training_load_result = training_load_to_dict(tl)
                training_load_history = compute_training_load_history(tss_records)
            except Exception as e:
                logger.warning(f"Training load computation failed: {e}")

        # --- ML Model Training ---
        ml_result = {}
        features_df = None  # shared with individual-model training below
        try:
            wellness_dicts = [dict(r) for r in wellness_records]
            metrics_rows = db.conn.execute('SELECT * FROM activity_metrics').fetchall()
            activity_metrics_dicts = [dict(r) for r in metrics_rows]

            features_df = compute_features(
                wellness_dicts, activity_metrics_dicts, morning_checkins=None
            )

            model_path = VAULT / "data" / "recovery_model.json"
            model = IndividualRecoveryModel()

            if model.load(model_path):
                logger.info(f"Loaded existing model: {model.metrics.status} ({model.metrics.n_samples} samples)")
            else:
                logger.info("Starting fresh model (cold start)")

            if not features_df.empty:
                if "resting_hr" in features_df.columns:
                    targets = features_df["resting_hr"].shift(-1)
                    train_result = model.train(features_df, targets)
                    model.save(model_path)
                    ml_result = {"model": train_result, "features": len(features_df.columns)}
                    logger.info(f"ML model trained: {train_result}")
                else:
                    logger.info("No resting_hr data for ML training target")
            else:
                logger.info("No features available for ML training")

        except Exception as e:
            import traceback
            logger.warning(f"ML model training failed: {e}")
            logger.debug(traceback.format_exc())
            ml_result = {"error": str(e)}

        # --- Individualized Model (Rothschild approach) ---
        indiv_result = {}
        try:
            indiv_path = VAULT / "data" / "individual_model.json"
            indiv_model = IndividualizedModel()

            if indiv_model.load(indiv_path):
                logger.info(f"Loaded individual model: {indiv_model.metrics.status} ({indiv_model.metrics.n_samples} samples)")
            else:
                logger.info("Starting fresh individual model")

            if features_df is not None and not features_df.empty:
                if "resting_hr" in features_df.columns:
                    targets = features_df["resting_hr"].shift(-1)
                    train_result = indiv_model.train(features_df, targets)
                    indiv_model.save(indiv_path)
                    indiv_result = {"model": train_result, "weights": indiv_model.get_feature_importance()}
                    logger.info(f"Individual model trained: {train_result}")
        except Exception as e:
            logger.warning(f"Individual model training failed: {e}")
            indiv_result = {"error": str(e)}

        # --- Post-Ride Feedback Loop ---
        feedback_result = {}
        try:
            # Analyze most recent activity against a hypothetical plan
            if power_metrics_results:
                latest_pm = power_metrics_results[-1]
                planned_tss = 100.0  # Default planned TSS
                actual_tss = latest_pm.get("tss", 0)
                planned_zones = {"Z1": 20.0, "Z2": 50.0, "Z3": 15.0, "Z4": 10.0, "Z5": 5.0}
                actual_zones = latest_pm.get("time_in_zones", {})
                planned_intensity = 0.7
                actual_intensity = latest_pm.get("intensity_factor", 0)

                fb = analyze_post_ride_feedback(
                    planned_tss=planned_tss,
                    actual_tss=actual_tss,
                    planned_zones=planned_zones,
                    actual_zones=actual_zones,
                    planned_intensity=planned_intensity,
                    actual_intensity=actual_intensity,
                    decoupling_drift=dc_result.drift_pct if dc_result else None,
                    w_prime_balance=wp_result.min_balance_pct if wp_result else None,
                )
                feedback_result = feedback_to_dict(fb)
                if fb.plan_mutated:
                    logger.info(f"Feedback: {fb.reason}")
        except Exception as e:
            logger.warning(f"Feedback loop failed: {e}")

    # Bake ML prediction + prescription engine into the saved analysis so every
    # prompt path (the coach chat reads latest_analysis.json) sees them.
    ml_prediction = _compute_ml_prediction(readiness_dict)
    prescription_engine_result = _compute_prescription_engine(
        readiness_dict, training_load_result
    )

    result = {
        "cp": current_cp,
        "readiness": readiness_dict,
        "training_load": training_load_result,
        "training_load_history": training_load_history,
        "power_metrics": power_metrics_results,
        "recent_activities": activity_dicts[-14:],
        "w_prime": w_prime_results,
        "durability": durability_results,
        "decoupling": decoupling_results,
        "thresholds": thresholds_results,
        "ml_model": ml_result,
        "strain_scores": strain_score_results,
        "pmax_estimates": pmax_results,
        "three_dim_ir": three_dim_model.to_dict(),
        "individual_model": indiv_result,
        "feedback": feedback_result,
        "ml_prediction": ml_prediction,
        "prescription_engine": prescription_engine_result,
    }

    # Save analytics result for the prompt builder
    result_path = VAULT / "data" / "latest_analysis.json"
    result_path.parent.mkdir(parents=True, exist_ok=True)
    with open(result_path, "w") as f:
        json.dump(result, f, indent=2)


    logger.info("Analytics complete")
    return result


def _compute_ml_prediction(readiness: dict) -> dict | None:
    """Predict today's readiness with the trained recovery model.

    Features are engineered over the last 30 days of wellness/activity
    history (z-scores, lags and EWMAs need history); the model predicts on
    the final row of that window.
    """
    ml_prediction = None
    try:
        model_path = VAULT / "data" / "recovery_model.json"
        if model_path.exists():
            model = IndividualRecoveryModel()
            if model.load(model_path):
                end_str = readiness.get("date") or datetime.now().strftime("%Y-%m-%d")
                end_dt = datetime.strptime(end_str, "%Y-%m-%d")
                start_str = (end_dt - timedelta(days=30)).strftime("%Y-%m-%d")
                with CyclingDB(DB_PATH) as db:
                    wellness = [dict(r) for r in db.get_wellness(oldest=start_str, newest=end_str)]
                    metrics = db.get_activity_metrics_by_date(oldest=start_str, newest=end_str)

                features_df = compute_features(wellness, metrics)
                if not features_df.empty:
                    pred = model.predict(features_df.tail(1))
                    ml_prediction = {
                        "predicted_prs": pred.predicted_prs,
                        "confidence": pred.confidence,
                        "limiting_factor": pred.limiting_factor,
                        "status": model.metrics.status,
                        "n_samples": model.metrics.n_samples,
                    }
                    logger.info(f"ML prediction: PRS={pred.predicted_prs:.1f} "
                               f"(confidence={pred.confidence:.2f}, "
                               f"limiting={pred.limiting_factor})")
    except Exception as e:
        logger.warning(f"ML prediction failed: {e}")
    return ml_prediction


def _compute_prescription_engine(readiness: dict, training_load: dict) -> dict | None:
    """Run the 3-index prescription engine with guardrails for today."""
    prescription_engine_result = None
    try:
        inp = PrescriptionInput(
            rmssd=readiness.get("rmssd"),
            rmssd_baseline=readiness.get("rmssd_mean"),
            rmssd_std=readiness.get("rmssd_std"),
            resting_hr=readiness.get("resting_hr"),
            rhr_baseline=readiness.get("rhr_mean"),
            rhr_std=readiness.get("rhr_std"),
            ctl=training_load.get("ctl"),
            atl=training_load.get("atl"),
            acwr=training_load.get("acwr"),
            planned_tss=80.0,  # default
        )

        output = generate_prescription(inp)
        prescription_engine_result = {
            "readiness_assessment": output.readiness_assessment,
            "daily_plan": output.daily_plan,
            "safety_notes": output.safety_notes,
        }
        logger.info(f"Prescription engine: score={output.readiness_assessment.get('composite_score', 'N/A')}")
    except Exception as e:
        logger.warning(f"Prescription engine failed: {e}")
    return prescription_engine_result


def run_prescribe(analysis: dict | None = None) -> str:
    """Generate a training prescription via the LLM."""
    logger.info("Building prompt and generating prescription...")

    # Load analysis if not provided
    if analysis is None:
        result_path = VAULT / "data" / "latest_analysis.json"
        if not result_path.exists():
            logger.error("No analysis found; run --analyze first")
            raise SystemExit(1)
        with open(result_path, "r") as f:
            analysis = json.load(f)

    # Enrich analysis with ML and engine results. run_analyze bakes both into
    # latest_analysis.json; this guard covers stripped/stale analysis dicts
    # (the background-sync worker passes only ftp/readiness/training_load).
    if "ml_prediction" not in analysis:
        analysis["ml_prediction"] = _compute_ml_prediction(analysis.get("readiness") or {})
    if "prescription_engine" not in analysis:
        analysis["prescription_engine"] = _compute_prescription_engine(
            analysis.get("readiness") or {}, analysis.get("training_load") or {}
        )

    # Build the prompt with full analysis context
    prompt = build_system_prompt(
        readiness=analysis.get("readiness"),
        recent_activities=analysis.get("recent_activities"),
        thresholds=analysis.get("thresholds"),
        w_prime=analysis.get("w_prime"),
        durability=analysis.get("durability"),
        decoupling=analysis.get("decoupling"),
        analysis=analysis,
    )

    logger.info(f"Prompt length: {len(prompt)} chars")

    # Generate prescription
    prescription = generate_with_retries(prompt)
    logger.info(f"Prescription generated: {len(prescription)} chars")

    # Save prescription
    presc_path = VAULT / "data" / "today_prescription.txt"
    with open(presc_path, "w") as f:
        f.write(prescription)

    return prescription


def main():
    # Re-exec under venv Python if available (only when run as entry point)
    _venv_python = VENV_DIR / "bin" / "python"
    if _venv_python.exists() and _venv_python != Path(sys.executable):
        if not os.environ.get("_CYCLING_REEXEC"):
            os.environ["_CYCLING_REEXEC"] = "1"
            os.execv(str(_venv_python), [str(_venv_python), "-m", "src.main"] + sys.argv[1:])

    parser = argparse.ArgumentParser(description="Cycling AI Agent Pipeline")
    parser.add_argument("--ingest", action="store_true", help="Run data ingestion only")
    parser.add_argument("--analyze", action="store_true", help="Run analytics only")
    parser.add_argument("--prescribe", action="store_true", help="Generate prescription only")
    parser.add_argument("--visualize", action="store_true", help="Launch the Streamlit dashboard")
    parser.add_argument("--sync-routes", action="store_true", help="Sync route data from FIT files")
    parser.add_argument("--verbose", action="store_true", help="Enable debug logging")
    args = parser.parse_args()

    run_all = not any([args.ingest, args.analyze, args.prescribe, args.visualize, args.sync_routes])

    if args.visualize:
        import socket, subprocess
        # Bind to first LAN interface (192.168.x.x or 10.x.x.x), not public
        import ipaddress
        lan_ip = "127.0.0.1"  # fallback
        try:
            import subprocess as sp
            out = sp.check_output(["hostname", "-I"], text=True).strip()
            for ip in out.split():
                try:
                    addr = ipaddress.ip_address(ip)
                    if addr.is_private and not addr.is_loopback:
                        lan_ip = ip
                        break
                except ValueError:
                    pass
        except Exception:
            logger.debug("Failed to detect LAN IP address", exc_info=True)
        subprocess.run([
            sys.executable, "-m", "streamlit", "run",
            str(PROJECT_ROOT / "src" / "visualize.py"),
            "--server.headless", "true",
            "--server.address", lan_ip,
            "--browser.gatherUsageStats", "false",
        ])
        return

    if args.sync_routes:
        logging.basicConfig(level=logging.INFO, format=LOG_FORMAT)
        db = CyclingDB(DB_PATH)
        raw = config.raw_dir() / "fit"
        counts = sync_routes_from_fit(db, raw)
        db.close()
        print(f"Route sync complete: {counts}")
        return

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format=LOG_FORMAT,
    )

    if run_all or args.ingest:
        run_ingest()

    if run_all or args.analyze:
        analysis = run_analyze()
    else:
        analysis = None

    if run_all or args.prescribe:
        if analysis is None:
            result_path = VAULT / "data" / "latest_analysis.json"
            if result_path.exists():
                with open(result_path, "r") as f:
                    analysis = json.load(f)
        if analysis:
            run_prescribe(analysis)
        else:
            logger.warning("No analysis available for prescription; run --analyze first")



if __name__ == "__main__":
    main()