from datetime import date, datetime, timezone
import json
import httpx
import pytest
from sqlalchemy import text

from app.jobs.daily_pull import (
    DailyObservation,
    GuardError,
    MetricSpec,
    UnitsMismatchError,
    UtcOffsetGuardError,
    aggregate_hourly_payload,
    run_pull,
)

METRICS_SPECS = {
    "soil_moisture_0_7cm": MetricSpec(code="soil_moisture_0_7cm", unit="m3/m3", min_valid=0.0, max_valid=1.0),
    "soil_temp_c": MetricSpec(code="soil_temp_c", unit="C", min_valid=-50.0, max_valid=60.0),
    "precip_mm": MetricSpec(code="precip_mm", unit="mm", min_valid=0.0, max_valid=500.0),
}


def _make_payload(
    *,
    day_str: str = "2026-07-15",
    utc_offset_seconds: int = 0,
    moisture_unit: str = "m³/m³",
    temp_unit: str = "°C",
    precip_unit: str = "mm",
    moisture_vals: list[float | None] | None = None,
    temp_vals: list[float | None] | None = None,
    precip_vals: list[float | None] | None = None,
) -> dict:
    times = [f"{day_str}T{hour:02d}:00" for hour in range(24)]
    return {
        "utc_offset_seconds": utc_offset_seconds,
        "hourly_units": {
            "time": "iso8601",
            "soil_moisture_0_to_7cm": moisture_unit,
            "soil_temperature_0_to_7cm": temp_unit,
            "precipitation": precip_unit,
        },
        "hourly": {
            "time": times,
            "soil_moisture_0_to_7cm": moisture_vals if moisture_vals is not None else [0.24] * 24,
            "soil_temperature_0_to_7cm": temp_vals if temp_vals is not None else [18.0] * 24,
            "precipitation": precip_vals if precip_vals is not None else [0.5] * 24,
        },
    }


def test_1_complete_day_produces_all_three_metrics():
    payload = _make_payload(
        moisture_vals=[0.20] * 12 + [0.30] * 12,
        temp_vals=[16.0] * 12 + [20.0] * 12,
        precip_vals=[0.5] * 24,
    )
    result = aggregate_hourly_payload(payload, METRICS_SPECS)

    assert result.discarded_incomplete == 0
    by_metric = {row.metric: row for row in result.rows}
    assert by_metric["soil_moisture_0_7cm"] == DailyObservation(
        metric="soil_moisture_0_7cm",
        observed_at=datetime(2026, 7, 15, 0, 0, tzinfo=timezone.utc),
        value=0.25,
        quality_flag="OK",
    )
    assert by_metric["soil_temp_c"].value == pytest.approx(18.0)
    assert by_metric["precip_mm"].value == pytest.approx(12.0)


def test_2_nineteen_of_24_mean_day_is_discarded_per_variable():
    payload = _make_payload(
        moisture_vals=[0.25] * 19 + [None] * 5,
        temp_vals=[15.0] * 20 + [None] * 4,
        precip_vals=[0.1] * 24,
    )
    result = aggregate_hourly_payload(payload, METRICS_SPECS)

    by_metric = {row.metric: row for row in result.rows}
    assert "soil_moisture_0_7cm" not in by_metric
    assert "soil_temp_c" in by_metric
    assert "precip_mm" in by_metric
    assert result.discarded_incomplete == 1


def test_3_twenty_three_of_24_precipitation_day_is_discarded():
    payload = _make_payload(
        moisture_vals=[0.22] * 23 + [None],
        precip_vals=[1.0] * 23 + [None],
    )
    result = aggregate_hourly_payload(payload, METRICS_SPECS)

    by_metric = {row.metric: row for row in result.rows}
    assert "precip_mm" not in by_metric
    assert "soil_moisture_0_7cm" in by_metric
    assert result.discarded_incomplete == 1


def test_4_nonzero_utc_offset_aborts():
    with pytest.raises(UtcOffsetGuardError):
        aggregate_hourly_payload(_make_payload(utc_offset_seconds=7200), METRICS_SPECS)


def test_5_units_mismatch_aborts():
    with pytest.raises(UnitsMismatchError):
        aggregate_hourly_payload(_make_payload(precip_unit="inch"), METRICS_SPECS)


def test_6_out_of_range_value_kept_with_quality_flag():
    result = aggregate_hourly_payload(_make_payload(moisture_vals=[1.25] * 24), METRICS_SPECS)
    by_metric = {row.metric: row for row in result.rows}
    assert by_metric["soil_moisture_0_7cm"].value == pytest.approx(1.25)
    assert by_metric["soil_moisture_0_7cm"].quality_flag == "OUT_OF_RANGE"


def test_7_three_day_window_with_all_null_last_day_reports_3_discarded():
    times = [
        f"2026-07-{day:02d}T{hour:02d}:00"
        for day in (15, 16, 17)
        for hour in range(24)
    ]
    payload = {
        "utc_offset_seconds": 0,
        "hourly_units": {
            "soil_moisture_0_to_7cm": "m³/m³",
            "soil_temperature_0_to_7cm": "°C",
            "precipitation": "mm",
        },
        "hourly": {
            "time": times,
            "soil_moisture_0_to_7cm": [0.25] * 48 + [None] * 24,
            "soil_temperature_0_to_7cm": [18.0] * 48 + [None] * 24,
            "precipitation": [0.2] * 48 + [None] * 24,
        },
    }
    result = aggregate_hourly_payload(payload, METRICS_SPECS)
    assert len(result.rows) == 6
    assert result.discarded_incomplete == 3


def test_8_missing_variable_raises():
    payload = _make_payload()
    del payload["hourly"]["precipitation"]
    with pytest.raises(GuardError, match="precipitation"):
        aggregate_hourly_payload(payload, METRICS_SPECS)


def test_9_zero_usable_rows_raises():
    payload = _make_payload(
        moisture_vals=[None] * 24,
        temp_vals=[None] * 24,
        precip_vals=[None] * 24,
    )
    with pytest.raises(GuardError, match="Zero usable observations"):
        aggregate_hourly_payload(payload, METRICS_SPECS)


def test_10_and_11_database_idempotency_and_selective_update(db_session):
    from tests.conftest import TEST_DB_URL

    moisture_val = 0.24

    def handler(request: httpx.Request) -> httpx.Response:
        body = _make_payload(day_str="2026-07-15", moisture_vals=[moisture_val] * 24)
        return httpx.Response(200, content=json.dumps(body).encode("utf-8"))

    transport = httpx.MockTransport(handler)
    windows = [(date(2026, 7, 15), date(2026, 7, 15))]

    # Run 1: initial insert (3 metrics for fi-joensuu)
    r1 = run_pull(database_url=TEST_DB_URL, date_windows=windows, site_code="fi-joensuu", transport=transport)
    assert r1["inserted"] == 3
    assert r1["updated"] == 0
    assert db_session.execute(text("SELECT COUNT(*) FROM observations")).scalar_one() == 3

    # Run 2: identical response -> 0 inserted, 0 updated, 3 unchanged
    r2 = run_pull(database_url=TEST_DB_URL, date_windows=windows, site_code="fi-joensuu", transport=transport)
    assert r2["inserted"] == 0
    assert r2["updated"] == 0
    assert r2["unchanged"] == 3
    assert db_session.execute(text("SELECT COUNT(*) FROM observations")).scalar_one() == 3

    # Run 3: change 1 value -> 0 inserted, 1 updated, 2 unchanged
    moisture_val = 0.31
    r3 = run_pull(database_url=TEST_DB_URL, date_windows=windows, site_code="fi-joensuu", transport=transport)
    assert r3["inserted"] == 0
    assert r3["updated"] == 1
    assert r3["unchanged"] == 2

    stored = db_session.execute(
        text("SELECT value FROM observations WHERE metric = 'soil_moisture_0_7cm'")
    ).scalar_one()
    assert stored == pytest.approx(0.31)