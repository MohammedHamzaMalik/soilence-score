from __future__ import annotations

import argparse
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import logging
import os
import random
import sys
import time
from typing import Any

import httpx
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Connection

logger = logging.getLogger("soilence.daily_pull")

OPEN_METEO_ARCHIVE_URL = "https://archive-api.open-meteo.com/v1/archive"
ERA5_PUBLICATION_LAG_DAYS = 5
DEFAULT_TRAILING_DAYS = 14

VARIABLE_CONFIG: dict[str, dict[str, Any]] = {
    "soil_moisture_0_to_7cm": {
        "metric": "soil_moisture_0_7cm",
        "agg": "mean",
        "min_hours": 20,
        "decimals": 4,
    },
    "soil_temperature_0_to_7cm": {
        "metric": "soil_temp_c",
        "agg": "mean",
        "min_hours": 20,
        "decimals": 2,
    },
    "precipitation": {
        "metric": "precip_mm",
        "agg": "sum",
        "min_hours": 24,
        "decimals": 2,
    },
}

UNIT_ALIASES: dict[str, str] = {
    "m³/m³": "m3/m3",
    "m3/m3": "m3/m3",
    "°C": "C",
    "C": "C",
    "mm": "mm",
}


class GuardError(RuntimeError):
    """Raised when an external API contract or data completeness invariant fails."""


class UtcOffsetGuardError(GuardError):
    pass


class UnitsMismatchError(GuardError):
    pass


@dataclass(frozen=True)
class MetricSpec:
    code: str
    unit: str
    min_valid: float
    max_valid: float


@dataclass(frozen=True)
class DailyObservation:
    metric: str
    observed_at: datetime
    value: float
    quality_flag: str


@dataclass(frozen=True)
class AggregationResult:
    rows: list[DailyObservation]
    discarded_incomplete: int

@dataclass(frozen=True)
class SiteRow:
    id: Any
    code: str
    lat: float
    lon: float   

def _normalize_unit(raw_unit: str | None) -> str | None:
    if raw_unit is None:
        return None
    return UNIT_ALIASES.get(raw_unit, raw_unit)


def aggregate_hourly_payload(
    payload: dict[str, Any],
    metrics_specs: dict[str, MetricSpec],
) -> AggregationResult:
    """Pure function: validates guards and aggregates hourly Open-Meteo arrays into daily UTC rows."""
    utc_offset = payload.get("utc_offset_seconds")
    if utc_offset != 0:
        raise UtcOffsetGuardError(f"Expected utc_offset_seconds=0, got {utc_offset!r}")

    hourly_units = payload.get("hourly_units")
    if not isinstance(hourly_units, dict):
        raise UnitsMismatchError("Missing hourly_units object in Open-Meteo response")

    for api_var, cfg in VARIABLE_CONFIG.items():
        metric_code = cfg["metric"]
        spec = metrics_specs.get(metric_code)
        if spec is None:
            raise UnitsMismatchError(f"Missing MetricSpec for {metric_code!r}")

        actual_unit = _normalize_unit(hourly_units.get(api_var))
        if actual_unit != spec.unit:
            raise UnitsMismatchError(
                f"Unit mismatch for {api_var} ({metric_code}): expected {spec.unit!r}, got {hourly_units.get(api_var)!r}"
            )

    hourly = payload.get("hourly")
    if not isinstance(hourly, dict) or "time" not in hourly:
        raise GuardError("Missing hourly time series in Open-Meteo response")

    for api_var in VARIABLE_CONFIG:
        if api_var not in hourly or not isinstance(hourly[api_var], list):
            raise GuardError(f"Missing variable {api_var!r} in Open-Meteo hourly payload")

    times: list[str] = hourly["time"]
    buckets: dict[str, dict[str, list[float]]] = defaultdict(lambda: defaultdict(list))

    for idx, ts_str in enumerate(times):
        day_key = ts_str[:10]
        day_bucket = buckets[day_key]  # Ensure all-null days still register for discard counting
        for api_var in VARIABLE_CONFIG:
            series = hourly[api_var]
            if idx < len(series) and series[idx] is not None:
                day_bucket[api_var].append(float(series[idx]))

    rows: list[DailyObservation] = []
    discarded_incomplete = 0

    for day_key in sorted(buckets.keys()):
        observed_at = datetime.fromisoformat(f"{day_key}T00:00:00+00:00").astimezone(timezone.utc)
        for api_var, cfg in VARIABLE_CONFIG.items():
            values = buckets[day_key].get(api_var, [])
            if len(values) < cfg["min_hours"]:
                discarded_incomplete += 1
                continue

            raw_agg = (sum(values) / len(values)) if cfg["agg"] == "mean" else sum(values)
            agg_value = round(raw_agg, cfg["decimals"])

            spec = metrics_specs[cfg["metric"]]
            quality_flag = "OK" if (spec.min_valid <= agg_value <= spec.max_valid) else "OUT_OF_RANGE"

            rows.append(
                DailyObservation(
                    metric=spec.code,
                    observed_at=observed_at,
                    value=agg_value,
                    quality_flag=quality_flag,
                )
            )

    if not rows:
        raise GuardError("Zero usable observations aggregated from payload")

    if len(buckets) > 1:
        produced_metrics = {r.metric for r in rows}
        for cfg in VARIABLE_CONFIG.values():
            if cfg["metric"] not in produced_metrics:
                raise GuardError(f"Zero usable rows produced for metric {cfg['metric']!r}")

    return AggregationResult(rows=rows, discarded_incomplete=discarded_incomplete)


def fetch_open_meteo_with_retry(
    client: httpx.Client,
    *,
    lat: float,
    lon: float,
    start_date: date,
    end_date: date,
    max_attempts: int = 5,
) -> dict[str, Any]:
    def _get_model(model_name: str, hourly_vars: list[str]) -> dict[str, Any]:
        params = {
            "latitude": lat,
            "longitude": lon,
            "start_date": start_date.isoformat(),
            "end_date": end_date.isoformat(),
            "models": model_name,
            "hourly": ",".join(hourly_vars),
            "timezone": "GMT",
        }
        for attempt in range(1, max_attempts + 1):
            try:
                response = client.get(OPEN_METEO_ARCHIVE_URL, params=params, timeout=30.0)
                if response.status_code in (429, 500, 502, 503, 504):
                    if attempt == max_attempts:
                        response.raise_for_status()
                    sleep_s = (2 ** (attempt - 1)) + random.uniform(0.1, 0.5)
                    logger.warning(
                        "open_meteo_retry model=%s status=%d attempt=%d sleep_s=%.2f",
                        model_name,
                        response.status_code,
                        attempt,
                        sleep_s,
                    )
                    time.sleep(sleep_s)
                    continue
                response.raise_for_status()
                return response.json()
            except httpx.TransportError as exc:
                if attempt == max_attempts:
                    raise
                sleep_s = (2 ** (attempt - 1)) + random.uniform(0.1, 0.5)
                logger.warning(
                    "open_meteo_transport_retry model=%s error=%s attempt=%d sleep_s=%.2f",
                    model_name,
                    exc,
                    attempt,
                    sleep_s,
                )
                time.sleep(sleep_s)
        raise RuntimeError("Unreachable retry state")

    soil_payload = _get_model("era5_land", ["soil_moisture_0_to_7cm", "soil_temperature_0_to_7cm"])
    precip_payload = _get_model("era5", ["precipitation"])

    if soil_payload.get("utc_offset_seconds") != 0 or precip_payload.get("utc_offset_seconds") != 0:
        raise UtcOffsetGuardError("Non-zero utc_offset_seconds in Open-Meteo response")

    soil_payload["hourly_units"]["precipitation"] = precip_payload["hourly_units"]["precipitation"]
    soil_payload["hourly"]["precipitation"] = precip_payload["hourly"]["precipitation"]
    return soil_payload


def load_metrics_specs(conn: Connection) -> dict[str, MetricSpec]:
    rows = conn.execute(text("SELECT code, unit, min_valid, max_valid FROM metrics")).all()
    return {
        row.code: MetricSpec(
            code=row.code,
            unit=row.unit,
            min_valid=float(row.min_valid),
            max_valid=float(row.max_valid),
        )
        for row in rows
    }


def load_sites(conn: Connection, site_code: str | None) -> list[SiteRow]:
    query = """
        SELECT id, code, ST_Y(location) AS lat, ST_X(location) AS lon
        FROM sites
    """
    params: dict[str, Any] = {}
    if site_code:
        query += " WHERE code = :code"
        params["code"] = site_code
    query += " ORDER BY code"

    rows = conn.execute(text(query), params).all()
    if site_code and not rows:
        raise GuardError(f"Unknown site_code: {site_code!r}")
    return [SiteRow(id=r.id, code=r.code, lat=float(r.lat), lon=float(r.lon)) for r in rows]  

load_metric_specs = load_metrics_specs  # alias for ndvi_pull

def upsert_observations(
    conn: Connection,
    site_id: int,
    observations: list[DailyObservation],
) -> tuple[int, int, int]:
    """Batch selective upsert into observations; returns (inserted, updated, unchanged)."""
    if not observations:
        return 0, 0, 0

    stmt = text(
        """
        WITH incoming (metric, observed_at, value, quality_flag) AS (
            SELECT * FROM UNNEST(
                CAST(:metrics AS text[]),
                CAST(:observed_ats AS timestamptz[]),
                CAST(:values AS double precision[]),
                CAST(:quality_flags AS text[])
            )
        ),
        upserted AS (
            INSERT INTO observations (site_id, source, metric, device_id, observed_at, value, quality_flag)
            SELECT :site_id, 'daily_pull', i.metric, NULL, i.observed_at, i.value, i.quality_flag
            FROM incoming i
            ON CONFLICT ON CONSTRAINT uq_observations_natural_key
            DO UPDATE SET
                value = EXCLUDED.value,
                quality_flag = EXCLUDED.quality_flag,
                ingested_at = now()
            WHERE observations.value IS DISTINCT FROM EXCLUDED.value
               OR observations.quality_flag IS DISTINCT FROM EXCLUDED.quality_flag
            RETURNING (xmax = 0) AS was_inserted
        )
        SELECT
            COALESCE(COUNT(*) FILTER (WHERE was_inserted), 0) AS inserted,
            COALESCE(COUNT(*) FILTER (WHERE NOT was_inserted), 0) AS updated
        FROM upserted
        """
    )

    row = conn.execute(
        stmt,
        {
            "site_id": site_id,
            "metrics": [o.metric for o in observations],
            "observed_ats": [o.observed_at for o in observations],
            "values": [o.value for o in observations],
            "quality_flags": [o.quality_flag for o in observations],
        },
    ).one()

    inserted = int(row.inserted)
    updated = int(row.updated)
    unchanged = len(observations) - inserted - updated
    return inserted, updated, unchanged

def verify_completeness(database_url: str) -> None:
    """Fails with GuardError if any (site, metric) series has fewer or more than expected rows."""
    engine = create_engine(database_url, pool_pre_ping=True, future=True)
    checks = [
        (
            "baseline_2016_2025",
            1240,
            """
            SELECT s.code, m.metric, COUNT(o.id) AS n
            FROM sites s
            CROSS JOIN (VALUES ('soil_moisture_0_7cm'),('soil_temp_c'),('precip_mm')) m(metric)
            LEFT JOIN observations o ON o.site_id = s.id AND o.metric = m.metric
              AND o.source = 'daily_pull'
              AND o.observed_at >= TIMESTAMPTZ '2016-01-01 00:00:00+00'
              AND o.observed_at < TIMESTAMPTZ '2026-01-01 00:00:00+00'
            GROUP BY 1, 2
            HAVING COUNT(o.id) <> 1240
            ORDER BY 1, 2
            """,
        ),
        (
            "summer_2026",
            92,
            """
            SELECT s.code, m.metric, COUNT(o.id) AS n
            FROM sites s
            CROSS JOIN (VALUES ('soil_moisture_0_7cm'),('soil_temp_c'),('precip_mm')) m(metric)
            LEFT JOIN observations o ON o.site_id = s.id AND o.metric = m.metric
              AND o.source = 'daily_pull'
              AND o.observed_at >= TIMESTAMPTZ '2026-06-01 00:00:00+00'
              AND o.observed_at <= TIMESTAMPTZ '2026-08-31 23:59:59+00'
            GROUP BY 1, 2
            HAVING COUNT(o.id) <> 92
            ORDER BY 1, 2
            """,
        ),
    ]

    failures: list[str] = []
    with engine.connect() as conn:
        for period_name, expected, sql in checks:
            bad_rows = conn.execute(text(sql)).all()
            for row in bad_rows:
                failures.append(f"{period_name} {row.code} {row.metric}: got {row.n}, expected {expected}")

    if failures:
        for msg in failures:
            logger.error("completeness_gate_failed %s", msg)
        raise GuardError(f"Completeness gate failed ({len(failures)} short series)")

    logger.info("completeness_gate_passed baseline=1240x24 summer_2026=92x24")

def run_pull(
    *,
    database_url: str,
    date_windows: list[tuple[date, date]],
    site_code: str | None = None,
    transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    engine = create_engine(database_url, pool_pre_ping=True, future=True)
    totals: dict[str, Any] = {"inserted": 0, "updated": 0, "unchanged": 0, "discarded": 0, "failed_sites": []}

    with engine.connect() as conn:
        metrics_specs = load_metrics_specs(conn)
        sites = load_sites(conn, site_code)

    with httpx.Client(transport=transport) as client:
        for site in sites:
            try:
                site_rows: list[DailyObservation] = []
                site_discarded = 0
                for win_start, win_end in date_windows:
                    payload = fetch_open_meteo_with_retry(
                        client,
                        lat=site.lat,
                        lon=site.lon,
                        start_date=win_start,
                        end_date=win_end,
                    )
                    agg = aggregate_hourly_payload(payload, metrics_specs)
                    site_rows.extend(agg.rows)
                    site_discarded += agg.discarded_incomplete

                with engine.begin() as write_conn:
                    ins, upd, unch = upsert_observations(write_conn, site.id, site_rows)

                totals["inserted"] += ins
                totals["updated"] += upd
                totals["unchanged"] += unch
                totals["discarded"] += site_discarded

                logger.info(
                    "site_pull_complete site=%s windows=%d inserted=%d updated=%d unchanged=%d discarded=%d",
                    site.code,
                    len(date_windows),
                    ins,
                    upd,
                    unch,
                    site_discarded,
                )
            except Exception as exc:
                totals["failed_sites"].append(site.code)
                logger.exception("site_pull_failed site=%s error=%s", site.code, exc)

    logger.info(
        "daily_pull_summary inserted=%d updated=%d unchanged=%d discarded=%d failed=%d",
        totals["inserted"],
        totals["updated"],
        totals["unchanged"],
        totals["discarded"],
        len(totals["failed_sites"]),
    )

    if totals["failed_sites"]:
        raise RuntimeError(f"Daily pull failed for sites: {', '.join(totals['failed_sites'])}")

    return totals


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")

    parser = argparse.ArgumentParser(description="Pull ERA5-Land daily soil & weather series from Open-Meteo.")
    parser.add_argument("--site", default=None, help="Optional single site_code (e.g., fi-joensuu)")
    parser.add_argument("--start-date", default=None, help="Start date YYYY-MM-DD (UTC)")
    parser.add_argument("--end-date", default=None, help="End date YYYY-MM-DD (UTC)")
    parser.add_argument(
        "--baseline",
        action="store_true",
        help="Pull May 15 - Sep 15 for years 2016-2025 (one request per year per site)",
    )
    parser.add_argument(
        "--verify-completeness",
        action="store_true",
        help="Verify all 24 site-metric series have 1240 baseline rows and 92 summer_2026 rows",
    )
    args = parser.parse_args()

    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        logger.error("DATABASE_URL environment variable is required")
        return 1

    if args.baseline:
        date_windows = [(date(yr, 5, 15), date(yr, 9, 15)) for yr in range(2016, 2026)]
    else:
        today_utc = datetime.now(timezone.utc).date()
        end_date = (
            date.fromisoformat(args.end_date)
            if args.end_date
            else (today_utc - timedelta(days=ERA5_PUBLICATION_LAG_DAYS))
        )
        start_date = (
            date.fromisoformat(args.start_date)
            if args.start_date
            else (end_date - timedelta(days=DEFAULT_TRAILING_DAYS - 1))
        )
        date_windows = [(start_date, end_date)]

    try:
        if args.verify_completeness:
            verify_completeness(database_url)
            return 0
        run_pull(
            database_url=database_url,
            date_windows=date_windows,
            site_code=args.site,
        )
    except Exception:
        logger.exception("daily_pull_failed")
        return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())