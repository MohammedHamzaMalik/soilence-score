from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any
from sqlalchemy import text
from sqlalchemy.orm import Session

SCORE_PARAMS: dict[str, Any] = {
    "min_baseline_samples": 30,
    "min_usable_days": 4,
    "required_precip_days": 7,
    "max_frozen_days": 3,
    "frozen_temp_threshold_c": 0.0,
    "optimal_moisture_pct": 55.0,
    "moisture_slope": 1.6,
    "optimal_precip_pct": 50.0,
    "precip_slope": 1.4,
    "temp_optimal_min_c": 5.0,
    "temp_optimal_max_c": 22.0,
    "temp_slope": 6.0,
    "weights_3_metric": {"moisture": 0.55, "precip": 0.30, "thermal": 0.15},
    "weights_4_metric": {"moisture": 0.45, "precip": 0.25, "thermal": 0.15, "ndvi": 0.15},
}


@dataclass(frozen=True)
class WeeklySiteScore:
    site_code: str
    site_name: str
    week_start: str
    score: float | None
    confidence: float
    source_used: str
    frozen_days_excluded: int
    components: dict[str, Any]


def _percentile_rank(value: float, baseline: list[float]) -> float | None:
    if len(baseline) < SCORE_PARAMS["min_baseline_samples"]:
        return None
    below = sum(1 for x in baseline if x < value)
    equal = sum(1 for x in baseline if x == value)
    return round(((below + 0.5 * equal) / len(baseline)) * 100.0, 2)


def _doy_distance(doy_a: int, doy_b: int) -> int:
    diff = abs(doy_a - doy_b)
    return min(diff, 365 - diff)


def compute_weekly_score_from_series(
    *,
    site_code: str,
    site_name: str,
    week_start: date,
    reanalysis_rows: list[dict[str, Any]],
    baseline_weekly_moisture: list[float],
    baseline_weekly_precip: list[float],
    ndvi_values: list[float],
) -> WeeklySiteScore:
    """Pure weekly Conditions Index (0-100) + confidence (0-1) over reanalysis observations."""
    active_rows = [r for r in reanalysis_rows if r["quality_flag"] in ("OK", "STALE_INGEST")]

    by_day_metric: dict[tuple[date, str], float] = {}
    for row in active_rows:
        by_day_metric[(row["day"], row["metric"])] = float(row["value"])

    days = [week_start + timedelta(days=offset) for offset in range(7)]
    frozen_days = 0
    usable_days = 0
    unfrozen_moisture: list[float] = []
    precip_days: list[float] = []
    temp_days: list[float] = []

    for d in days:
        temp = by_day_metric.get((d, "soil_temp_c"))
        moist = by_day_metric.get((d, "soil_moisture_0_7cm"))
        precip = by_day_metric.get((d, "precip_mm"))

        if temp is not None or moist is not None or precip is not None:
            usable_days += 1
        if temp is not None:
            temp_days.append(temp)
        if precip is not None:
            precip_days.append(precip)

        if temp is not None and temp <= SCORE_PARAMS["frozen_temp_threshold_c"]:
            frozen_days += 1
            continue
        if moist is not None:
            unfrozen_moisture.append(moist)

    expected_slots = 21  # 7 days * 3 core metrics
    usable_slots = len(unfrozen_moisture) + len(temp_days) + len(precip_days)
    obs_completeness = min(1.0, usable_slots / expected_slots)

    moist_base_factor = min(1.0, len(baseline_weekly_moisture) / SCORE_PARAMS["min_baseline_samples"])
    precip_base_factor = min(1.0, len(baseline_weekly_precip) / SCORE_PARAMS["min_baseline_samples"])
    baseline_completeness = (moist_base_factor + precip_base_factor) / 2.0
    confidence = round(obs_completeness * baseline_completeness, 2)

    if frozen_days > SCORE_PARAMS["max_frozen_days"]:
        return WeeklySiteScore(
            site_code=site_code,
            site_name=site_name,
            week_start=week_start.isoformat(),
            score=None,
            confidence=confidence,
            source_used="daily_pull",
            frozen_days_excluded=frozen_days,
            components={"reason": "frozen_period", "frozen_days": frozen_days},
        )

    if usable_days < SCORE_PARAMS["min_usable_days"]:
        return WeeklySiteScore(
            site_code=site_code,
            site_name=site_name,
            week_start=week_start.isoformat(),
            score=None,
            confidence=confidence,
            source_used="daily_pull",
            frozen_days_excluded=frozen_days,
            components={"reason": "partial_week", "usable_days": usable_days},
        )

    if baseline_completeness <= 0.0:
        return WeeklySiteScore(
            site_code=site_code,
            site_name=site_name,
            week_start=week_start.isoformat(),
            score=None,
            confidence=0.0,
            source_used="daily_pull",
            frozen_days_excluded=frozen_days,
            components={"reason": "out_of_baseline_season"},
        )
    
    base_weights = (
        dict(SCORE_PARAMS["weights_4_metric"]) if ndvi_values else dict(SCORE_PARAMS["weights_3_metric"])
    )
    subscores: dict[str, float] = {}
    components_missing: list[str] = []

    # 1. Moisture percentile (rolling 7-day baseline; missing obs or small baseline drops component)
    moist_pct: float | None = None
    if unfrozen_moisture:
        mean_moist = sum(unfrozen_moisture) / len(unfrozen_moisture)
        moist_pct = _percentile_rank(mean_moist, baseline_weekly_moisture)
        if moist_pct is not None:
            subscores["moisture"] = max(
                0.0,
                100.0 - abs(moist_pct - SCORE_PARAMS["optimal_moisture_pct"]) * SCORE_PARAMS["moisture_slope"],
            )
        else:
            components_missing.append("moisture")
    else:
        components_missing.append("moisture")

    # 2. Precipitation adequacy (requires all 7 days + >=30 baseline samples; otherwise drops component)
    precip_pct: float | None = None
    if len(precip_days) == SCORE_PARAMS["required_precip_days"]:
        weekly_precip = sum(precip_days)
        precip_pct = _percentile_rank(weekly_precip, baseline_weekly_precip)
        if precip_pct is not None:
            subscores["precip"] = max(
                0.0,
                100.0 - abs(precip_pct - SCORE_PARAMS["optimal_precip_pct"]) * SCORE_PARAMS["precip_slope"],
            )
        else:
            components_missing.append("precip")
    else:
        components_missing.append("precip")

    # 3. Thermal comfort
    mean_temp: float | None = None
    if temp_days:
        mean_temp = sum(temp_days) / len(temp_days)
        if SCORE_PARAMS["temp_optimal_min_c"] <= mean_temp <= SCORE_PARAMS["temp_optimal_max_c"]:
            subscores["thermal"] = 100.0
        elif mean_temp < SCORE_PARAMS["temp_optimal_min_c"]:
            subscores["thermal"] = max(
                0.0, 100.0 - (SCORE_PARAMS["temp_optimal_min_c"] - mean_temp) * SCORE_PARAMS["temp_slope"]
            )
        else:
            subscores["thermal"] = max(
                0.0, 100.0 - (mean_temp - SCORE_PARAMS["temp_optimal_max_c"]) * SCORE_PARAMS["temp_slope"]
            )
    else:
        components_missing.append("thermal")

    # 4. Optional NDVI
    if ndvi_values:
        mean_ndvi = sum(ndvi_values) / len(ndvi_values)
        subscores["ndvi"] = max(0.0, min(100.0, ((mean_ndvi + 0.1) / 0.9) * 100.0))

    active_weight_sum = sum(base_weights[k] for k in subscores)
    if active_weight_sum <= 0.0:
        return WeeklySiteScore(
            site_code=site_code,
            site_name=site_name,
            week_start=week_start.isoformat(),
            score=None,
            confidence=confidence,
            source_used="daily_pull",
            frozen_days_excluded=frozen_days,
            components={"reason": "no_usable_components", "components_missing": components_missing},
        )

    final_score = round(
        sum(subscores[k] * (base_weights[k] / active_weight_sum) for k in subscores),
        1,
    )

    return WeeklySiteScore(
        site_code=site_code,
        site_name=site_name,
        week_start=week_start.isoformat(),
        score=final_score,
        confidence=confidence,
        source_used="daily_pull",
        frozen_days_excluded=frozen_days,
        components={
            "usable_days": usable_days,
            "moisture_percentile": moist_pct,
            "moisture_subscore": round(subscores["moisture"], 1) if "moisture" in subscores else None,
            "precip_percentile": precip_pct,
            "precip_subscore": round(subscores["precip"], 1) if "precip" in subscores else None,
            "mean_soil_temp_c": round(mean_temp, 2) if mean_temp is not None else None,
            "thermal_subscore": round(subscores["thermal"], 1) if "thermal" in subscores else None,
            "ndvi_subscore": round(subscores["ndvi"], 1) if "ndvi" in subscores else None,
            "components_missing": components_missing,
        },
    )


def _build_rolling_7day_baselines(
    baseline_rows: list[Any],
) -> tuple[list[tuple[int, float]], list[tuple[int, float]]]:
    """Builds (mid_doy, rolling_7d_mean_moisture) and (mid_doy, rolling_7d_sum_precip) from 2016-2025 daily rows."""
    by_metric_day: dict[str, dict[date, float]] = defaultdict(dict)
    for row in baseline_rows:
        by_metric_day[row.metric][row.day] = float(row.value)

    moist_map = by_metric_day["soil_moisture_0_7cm"]
    precip_map = by_metric_day["precip_mm"]

    moist_windows: list[tuple[int, float]] = []
    for d in sorted(moist_map.keys()):
        window_days = [d + timedelta(days=i) for i in range(7)]
        if all(wd in moist_map for wd in window_days):
            mid_doy = (d + timedelta(days=3)).timetuple().tm_yday
            moist_windows.append((mid_doy, sum(moist_map[wd] for wd in window_days) / 7.0))

    precip_windows: list[tuple[int, float]] = []
    for d in sorted(precip_map.keys()):
        window_days = [d + timedelta(days=i) for i in range(7)]
        if all(wd in precip_map for wd in window_days):
            mid_doy = (d + timedelta(days=3)).timetuple().tm_yday
            precip_windows.append((mid_doy, sum(precip_map[wd] for wd in window_days)))

    return moist_windows, precip_windows


def get_site_weekly_scores(
    db: Session,
    site_code: str,
    limit_weeks: int = 12,
    start_date: date | None = None,
    end_date: date | None = None,
) -> list[dict[str, Any]]:
    site = db.execute(
        text("SELECT id, code, name FROM sites WHERE code = :code"),
        {"code": site_code},
    ).first()
    if not site:
        return []

    query = """
        SELECT
            source,
            metric,
            (observed_at AT TIME ZONE 'UTC')::date AS day,
            AVG(value) AS value,
            MIN(quality_flag) AS quality_flag
        FROM observations
        WHERE site_id = :site_id
          AND source IN ('daily_pull', 'sentinel_eo')
          AND quality_flag IN ('OK', 'STALE_INGEST')
    """
    params: dict[str, Any] = {"site_id": site.id}

    if start_date is not None:
        query += " AND observed_at >= :start_ts"
        params["start_ts"] = f"{start_date.isoformat()}T00:00:00+00:00"
    else:
        query += " AND observed_at >= TIMESTAMPTZ '2026-01-01 00:00:00+00'"

    if end_date is not None:
        query += " AND observed_at <= :end_ts"
        params["end_ts"] = f"{end_date.isoformat()}T23:59:59+00:00"

    query += """
        GROUP BY source, metric, (observed_at AT TIME ZONE 'UTC')::date
        ORDER BY day ASC
    """

    rows = db.execute(text(query), params).all()
    if not rows:
        return []

    all_days = sorted({r.day for r in rows})
    week_starts = sorted({d - timedelta(days=d.weekday()) for d in all_days})[-limit_weeks:]

    baseline_rows = db.execute(
        text(
            """
            SELECT metric, (observed_at AT TIME ZONE 'UTC')::date AS day, value
            FROM observations
            WHERE site_id = :site_id
              AND source = 'daily_pull'
              AND quality_flag = 'OK'
              AND observed_at >= TIMESTAMPTZ '2016-01-01 00:00:00+00'
              AND observed_at < TIMESTAMPTZ '2026-01-01 00:00:00+00'
            """
        ),
        {"site_id": site.id},
    ).all()

    results: list[dict[str, Any]] = []
    for ws in week_starts:
        we = ws + timedelta(days=6)
        target_doy = (ws + timedelta(days=3)).timetuple().tm_yday

        filtered_baseline = [b for b in baseline_rows if b.day.year != ws.year]
        moist_windows, precip_windows = _build_rolling_7day_baselines(filtered_baseline)

        base_moist = [val for doy, val in moist_windows if _doy_distance(doy, target_doy) <= 7]
        base_precip = [val for doy, val in precip_windows if _doy_distance(doy, target_doy) <= 7]

        week_rows = [
            {
                "source": r.source,
                "metric": r.metric,
                "day": r.day,
                "value": float(r.value),
                "quality_flag": r.quality_flag,
            }
            for r in rows
            if ws <= r.day <= we
        ]
        reanalysis_rows = [r for r in week_rows if r["source"] == "daily_pull"]
        ndvi_vals = [r["value"] for r in week_rows if r["source"] == "sentinel_eo" and r["metric"] == "ndvi"]

        scored = compute_weekly_score_from_series(
            site_code=site.code,
            site_name=site.name,
            week_start=ws,
            reanalysis_rows=reanalysis_rows,
            baseline_weekly_moisture=base_moist,
            baseline_weekly_precip=base_precip,
            ndvi_values=ndvi_vals,
        )
        results.append(scored.__dict__)

    return results