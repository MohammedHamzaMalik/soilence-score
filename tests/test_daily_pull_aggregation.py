from datetime import datetime, timezone
import pytest

from app.jobs.daily_pull import (
    DailyObservation,
    MetricSpec,
    UnitsMismatchError,
    UtcOffsetGuardError,
    aggregate_hourly_payload,
)

METRICS_SPECS = {
    "soil_moisture_0_7cm": MetricSpec(code="soil_moisture_0_7cm", unit="m3/m3", min_valid=0.0, max_valid=1.0),
    "soil_temp_c": MetricSpec(code="soil_temp_c", unit="C", min_valid=-50.0, max_valid=60.0),
    "precip_mm": MetricSpec(code="precip_mm", unit="mm", min_valid=0.0, max_valid=500.0),
}


def _make_payload(
    *,
    utc_offset_seconds: int = 0,
    moisture_unit: str = "m³/m³",
    temp_unit: str = "°C",
    precip_unit: str = "mm",
    moisture_vals: list[float | None] | None = None,
    temp_vals: list[float | None] | None = None,
    precip_vals: list[float | None] | None = None,
) -> dict:
    times = [f"2026-07-15T{hour:02d}:00" for hour in range(24)]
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
        moisture_vals=[0.20] * 12 + [0.30] * 12,  # mean = 0.25
        temp_vals=[16.0] * 12 + [20.0] * 12,      # mean = 18.0
        precip_vals=[0.5] * 24,                   # sum = 12.0
    )

    result = aggregate_hourly_payload(payload, METRICS_SPECS)

    assert result.discarded_incomplete == 0
    by_metric = {row.metric: row for row in result.rows}
    assert set(by_metric.keys()) == {"soil_moisture_0_7cm", "soil_temp_c", "precip_mm"}

    expected_ts = datetime(2026, 7, 15, 0, 0, tzinfo=timezone.utc)
    assert by_metric["soil_moisture_0_7cm"] == DailyObservation(
        metric="soil_moisture_0_7cm",
        observed_at=expected_ts,
        value=0.25,
        quality_flag="OK",
    )
    assert by_metric["soil_temp_c"].value == pytest.approx(18.0)
    assert by_metric["precip_mm"].value == pytest.approx(12.0)


def test_2_nineteen_of_24_mean_day_is_discarded_per_variable():
    moisture_19 = [0.25] * 19 + [None] * 5  # < 20 -> discard
    temp_20 = [15.0] * 20 + [None] * 4      # == 20 -> keep
    precip_24 = [0.1] * 24                  # == 24 -> keep

    payload = _make_payload(
        moisture_vals=moisture_19,
        temp_vals=temp_20,
        precip_vals=precip_24,
    )

    result = aggregate_hourly_payload(payload, METRICS_SPECS)

    by_metric = {row.metric: row for row in result.rows}
    assert "soil_moisture_0_7cm" not in by_metric
    assert "soil_temp_c" in by_metric
    assert "precip_mm" in by_metric
    assert result.discarded_incomplete == 1


def test_3_twenty_three_of_24_precipitation_day_is_discarded():
    precip_23 = [1.0] * 23 + [None]          # < 24 -> discard sum
    moisture_23 = [0.22] * 23 + [None]       # >= 20 -> keep mean

    payload = _make_payload(
        moisture_vals=moisture_23,
        precip_vals=precip_23,
    )

    result = aggregate_hourly_payload(payload, METRICS_SPECS)

    by_metric = {row.metric: row for row in result.rows}
    assert "precip_mm" not in by_metric
    assert "soil_moisture_0_7cm" in by_metric
    assert "soil_temp_c" in by_metric
    assert result.discarded_incomplete == 1


def test_4_nonzero_utc_offset_aborts():
    payload = _make_payload(utc_offset_seconds=7200)

    with pytest.raises(UtcOffsetGuardError, match="utc_offset_seconds"):
        aggregate_hourly_payload(payload, METRICS_SPECS)


def test_5_units_mismatch_aborts():
    payload = _make_payload(precip_unit="inch")

    with pytest.raises(UnitsMismatchError, match="precipitation"):
        aggregate_hourly_payload(payload, METRICS_SPECS)


def test_6_out_of_range_value_kept_with_quality_flag():
    payload = _make_payload(moisture_vals=[1.25] * 24)

    result = aggregate_hourly_payload(payload, METRICS_SPECS)

    by_metric = {row.metric: row for row in result.rows}
    assert by_metric["soil_moisture_0_7cm"].value == pytest.approx(1.25)
    assert by_metric["soil_moisture_0_7cm"].quality_flag == "OUT_OF_RANGE"