from datetime import date, timedelta
import pytest
from sqlalchemy import text

from app.scoring import (
    SCORE_PARAMS,
    compute_weekly_score_from_series,
    get_site_weekly_scores,
)


def _week_rows(
    week_start: date,
    *,
    num_days: int = 7,
    moisture: float = 0.25,
    precip: float = 2.0,
    temp: float = 15.0,
) -> list[dict]:
    rows = []
    for offset in range(num_days):
        d = week_start + timedelta(days=offset)
        rows.extend(
            [
                {"day": d, "metric": "soil_moisture_0_7cm", "value": moisture, "quality_flag": "OK"},
                {"day": d, "metric": "precip_mm", "value": precip, "quality_flag": "OK"},
                {"day": d, "metric": "soil_temp_c", "value": temp, "quality_flag": "OK"},
            ]
        )
    return rows


def test_1_small_baseline_drops_components_and_lowers_confidence():
    ws = date(2026, 7, 13)
    res = compute_weekly_score_from_series(
        site_code="fi-joensuu",
        site_name="Grid cell at Joensuu",
        week_start=ws,
        reanalysis_rows=_week_rows(ws),
        baseline_weekly_moisture=[0.25] * (SCORE_PARAMS["min_baseline_samples"] - 1),
        baseline_weekly_precip=[14.0] * (SCORE_PARAMS["min_baseline_samples"] - 1),
        ndvi_values=[],
    )
    assert res.score == pytest.approx(100.0)
    assert res.components["components_missing"] == ["moisture", "precip"]
    assert res.confidence < 1.0


def test_2_frozen_week_four_or_more_days_returns_none():
    ws = date(2026, 12, 7)
    rows = []
    for offset in range(7):
        d = ws + timedelta(days=offset)
        temp_val = -2.5 if offset < 4 else 2.0
        rows.extend(
            [
                {"day": d, "metric": "soil_moisture_0_7cm", "value": 0.12, "quality_flag": "OK"},
                {"day": d, "metric": "precip_mm", "value": 1.0, "quality_flag": "OK"},
                {"day": d, "metric": "soil_temp_c", "value": temp_val, "quality_flag": "OK"},
            ]
        )

    res = compute_weekly_score_from_series(
        site_code="fi-sodankyla",
        site_name="Grid cell at Sodankylä",
        week_start=ws,
        reanalysis_rows=rows,
        baseline_weekly_moisture=[0.25] * 60,
        baseline_weekly_precip=[14.0] * 60,
        ndvi_values=[],
    )
    assert res.score is None
    assert res.frozen_days_excluded == 4
    assert res.components["reason"] == "frozen_period"


def test_3_median_week_lands_near_50th_percentile():
    ws = date(2026, 7, 13)
    base_moist = [0.10 + i * 0.005 for i in range(61)]
    base_precip = [float(i) * 0.5 for i in range(57)]

    res = compute_weekly_score_from_series(
        site_code="fi-joensuu",
        site_name="Grid cell at Joensuu",
        week_start=ws,
        reanalysis_rows=_week_rows(ws, moisture=0.25, precip=2.0, temp=15.0),
        baseline_weekly_moisture=base_moist,
        baseline_weekly_precip=base_precip,
        ndvi_values=[],
    )
    assert res.score is not None
    assert res.components["moisture_percentile"] == pytest.approx(50.0, abs=1.0)
    assert res.components["precip_percentile"] == pytest.approx(50.0, abs=1.0)
    assert res.score >= 90.0


def test_4_monotonicity_drier_and_less_rain_score_lower():
    ws = date(2026, 7, 13)
    base_moist = [0.10 + i * 0.005 for i in range(61)]
    base_precip = [float(i) * 0.5 for i in range(57)]

    median_week = compute_weekly_score_from_series(
        site_code="fi-joensuu",
        site_name="Grid cell at Joensuu",
        week_start=ws,
        reanalysis_rows=_week_rows(ws, moisture=0.25, precip=2.0, temp=15.0),
        baseline_weekly_moisture=base_moist,
        baseline_weekly_precip=base_precip,
        ndvi_values=[],
    )
    drier_week = compute_weekly_score_from_series(
        site_code="fi-joensuu",
        site_name="Grid cell at Joensuu",
        week_start=ws,
        reanalysis_rows=_week_rows(ws, moisture=0.14, precip=2.0, temp=15.0),
        baseline_weekly_moisture=base_moist,
        baseline_weekly_precip=base_precip,
        ndvi_values=[],
    )
    less_rain_week = compute_weekly_score_from_series(
        site_code="fi-joensuu",
        site_name="Grid cell at Joensuu",
        week_start=ws,
        reanalysis_rows=_week_rows(ws, moisture=0.25, precip=0.2, temp=15.0),
        baseline_weekly_moisture=base_moist,
        baseline_weekly_precip=base_precip,
        ndvi_values=[],
    )

    assert drier_week.score < median_week.score
    assert less_rain_week.score < median_week.score


def test_5_partial_week_under_4_days_returns_none_and_6_days_drops_precip():
    ws = date(2026, 8, 31)
    base_moist = [0.10 + i * 0.005 for i in range(61)]
    base_precip = [float(i) * 0.5 for i in range(57)]

    # 2 usable days -> partial_week
    res_2d = compute_weekly_score_from_series(
        site_code="fi-joensuu",
        site_name="Grid cell at Joensuu",
        week_start=ws,
        reanalysis_rows=_week_rows(ws, num_days=2),
        baseline_weekly_moisture=base_moist,
        baseline_weekly_precip=base_precip,
        ndvi_values=[],
    )
    assert res_2d.score is None
    assert res_2d.components["reason"] == "partial_week"

    # 5 usable days -> scored, but precip dropped because < 7 days
    res_5d = compute_weekly_score_from_series(
        site_code="fi-joensuu",
        site_name="Grid cell at Joensuu",
        week_start=ws,
        reanalysis_rows=_week_rows(ws, num_days=5),
        baseline_weekly_moisture=base_moist,
        baseline_weekly_precip=base_precip,
        ndvi_values=[],
    )
    assert res_5d.score is not None
    assert "precip" in res_5d.components["components_missing"]
    assert res_5d.components["precip_percentile"] is None


def test_6_out_of_range_row_excluded_from_daily_average(db_session):
    site_id = db_session.execute(text("SELECT id FROM sites WHERE code = 'fi-joensuu'")).scalar_one()

    for yr in range(2020, 2025):
        for day_num in range(5, 25):
            db_session.execute(
                text(
                    """
                    INSERT INTO observations (site_id, source, metric, observed_at, value, quality_flag)
                    VALUES
                        (:sid, 'daily_pull', 'soil_moisture_0_7cm', :ts, 0.25, 'OK'),
                        (:sid, 'daily_pull', 'precip_mm', :ts, 2.0, 'OK'),
                        (:sid, 'daily_pull', 'soil_temp_c', :ts, 16.0, 'OK')
                    """
                ),
                {"sid": site_id, "ts": f"{yr}-07-{day_num:02d}T00:00:00Z"},
            )

    for day_num in range(13, 20):
        db_session.execute(
            text(
                """
                INSERT INTO observations (site_id, source, metric, device_id, observed_at, value, quality_flag)
                VALUES
                    (:sid, 'daily_pull', 'soil_moisture_0_7cm', NULL, :ts, 0.25, 'OK'),
                    (:sid, 'daily_pull', 'precip_mm', NULL, :ts, 2.0, 'OK'),
                    (:sid, 'daily_pull', 'soil_temp_c', NULL, :ts, 16.0, 'OK')
                """
            ),
            {"sid": site_id, "ts": f"2026-07-{day_num:02d}T00:00:00Z"},
        )

    db_session.execute(
        text(
            """
            INSERT INTO observations (site_id, source, metric, device_id, observed_at, value, quality_flag)
            VALUES (:sid, 'daily_pull', 'soil_moisture_0_7cm', 'outlier-dev', '2026-07-13T00:00:00Z', 9.99, 'OUT_OF_RANGE')
            """
        ),
        {"sid": site_id},
    )
    db_session.commit()

    scores = get_site_weekly_scores(db_session, site_code="fi-joensuu", limit_weeks=4)
    target = next(s for s in scores if s["week_start"] == "2026-07-13")
    assert target["components"]["moisture_percentile"] == pytest.approx(50.0, abs=2.0)