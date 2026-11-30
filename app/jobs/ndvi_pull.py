from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import date, datetime, timezone
import logging
import os
import random
import time
from typing import Any

import httpx
import numpy as np
from pyproj import Transformer
import rasterio
from rasterio.enums import Resampling
from rasterio.windows import Window, from_bounds
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from app.jobs.daily_pull import MetricSpec, SiteRow, load_metric_specs, load_sites

logger = logging.getLogger("soilence.ndvi_pull")

EARTH_SEARCH_STAC_URL = "https://earth-search.aws.element84.com/v1/search"
SENTINEL_COLLECTION = "sentinel-2-l2a"
PATCH_HALF_SIZE_M = 250.0  # 500m x 500m window centered on site coordinate
MIN_CLEAR_FRACTION = 0.50  # Require >= 50% clear land pixels after SCL masking

# Sentinel-2 L2A Scene Classification Layer (SCL) classes:
# 4 = Vegetation, 5 = Not Vegetated (bare soil), 7 = Unclassified (low-prob cloud)
# Excluded: 0 NoData, 1 Saturated/Defective, 2 Dark/Shadows, 3 Cloud Shadows,
#           6 Water, 8 Cloud Medium, 9 Cloud High, 10 Thin Cirrus, 11 Snow/Ice
CLEAR_LAND_SCL_CLASSES = (4, 5, 7)


@dataclass(frozen=True)
class NdviObservation:
    observed_at: datetime
    value: float
    quality_flag: str
    clear_fraction: float
    item_id: str


def build_stac_search_payload(
    *,
    lon: float,
    lat: float,
    start_date: date,
    end_date: date,
    max_cloud_cover: float = 40.0,
    limit: int = 20,
) -> dict[str, Any]:
    """Builds an Earth Search v1 STAC POST /search payload for a site coordinate."""
    return {
        "collections": [SENTINEL_COLLECTION],
        "intersects": {"type": "Point", "coordinates": [lon, lat]},
        "datetime": f"{start_date.isoformat()}T00:00:00Z/{end_date.isoformat()}T23:59:59Z",
        "query": {"eo:cloud_cover": {"lt": max_cloud_cover}},
        "limit": limit,
    }


def extract_band_scale_offset(asset: dict[str, Any]) -> tuple[float, float]:
    """Reads radiometric scale and offset from STAC raster:bands metadata (handles PB 04.00+ offset)."""
    raster_bands = asset.get("raster:bands")
    if isinstance(raster_bands, list) and raster_bands:
        band_meta = raster_bands[0]
        if isinstance(band_meta, dict):
            scale = float(band_meta.get("scale", 0.0001))
            offset = float(band_meta.get("offset", 0.0))
            return scale, offset
    return 0.0001, 0.0


def compute_patch_ndvi(
    *,
    red_dn: np.ndarray,
    nir_dn: np.ndarray,
    scl: np.ndarray,
    red_scale_offset: tuple[float, float] = (0.0001, 0.0),
    nir_scale_offset: tuple[float, float] = (0.0001, 0.0),
    min_clear_fraction: float = MIN_CLEAR_FRACTION,
) -> tuple[float, float] | None:
    """Pure function: masks clouds/snow/water via SCL and returns (median_ndvi, clear_fraction)."""
    if red_dn.size == 0 or red_dn.shape != nir_dn.shape or red_dn.shape != scl.shape:
        return None

    clear_mask = np.isin(scl, CLEAR_LAND_SCL_CLASSES)
    clear_fraction = float(np.mean(clear_mask))
    if clear_fraction < min_clear_fraction:
        return None

    red_scale, red_offset = red_scale_offset
    nir_scale, nir_offset = nir_scale_offset

    red_refl = np.maximum(0.0, red_dn[clear_mask].astype(np.float64) * red_scale + red_offset)
    nir_refl = np.maximum(0.0, nir_dn[clear_mask].astype(np.float64) * nir_scale + nir_offset)

    denom = nir_refl + red_refl
    valid = denom > 0.0
    if not np.any(valid):
        return None

    ndvi_vals = (nir_refl[valid] - red_refl[valid]) / denom[valid]
    ndvi_vals = np.clip(ndvi_vals, -1.0, 1.0)
    return round(float(np.median(ndvi_vals)), 4), round(clear_fraction, 3)


def search_stac_items(
    client: httpx.Client,
    *,
    lon: float,
    lat: float,
    start_date: date,
    end_date: date,
    max_cloud_cover: float,
    max_attempts: int = 4,
) -> list[dict[str, Any]]:
    payload = build_stac_search_payload(
        lon=lon,
        lat=lat,
        start_date=start_date,
        end_date=end_date,
        max_cloud_cover=max_cloud_cover,
    )
    for attempt in range(1, max_attempts + 1):
        try:
            resp = client.post(EARTH_SEARCH_STAC_URL, json=payload, timeout=30.0)
            if resp.status_code in (429, 500, 502, 503, 504):
                if attempt == max_attempts:
                    resp.raise_for_status()
                sleep_s = (2 ** attempt) + random.uniform(0.2, 0.8)
                logger.warning("stac_retry status=%d attempt=%d sleep_s=%.2f", resp.status_code, attempt, sleep_s)
                time.sleep(sleep_s)
                continue
            resp.raise_for_status()
            return resp.json().get("features", [])
        except httpx.TransportError as exc:
            if attempt == max_attempts:
                raise
            sleep_s = (2 ** attempt) + random.uniform(0.2, 0.8)
            logger.warning("stac_transport_retry err=%s attempt=%d sleep_s=%.2f", exc, attempt, sleep_s)
            time.sleep(sleep_s)
    return []


def read_item_ndvi(
    item: dict[str, Any],
    *,
    lon: float,
    lat: float,
    ndvi_spec: MetricSpec,
) -> NdviObservation | None:
    """Reads a 500m x 500m COG patch from red, nir, and scl assets for one STAC item."""
    props = item.get("properties", {})
    dt_raw = props.get("datetime")
    assets = item.get("assets", {})
    if not dt_raw or not all(k in assets for k in ("red", "nir", "scl")):
        return None

    observed_at = datetime.fromisoformat(dt_raw.replace("Z", "+00:00")).astimezone(timezone.utc)
    red_href = assets["red"]["href"]
    nir_href = assets["nir"]["href"]
    scl_href = assets["scl"]["href"]

    red_so = extract_band_scale_offset(assets["red"])
    nir_so = extract_band_scale_offset(assets["nir"])

    with rasterio.open(red_href) as red_src:
        transformer = Transformer.from_crs("EPSG:4326", red_src.crs, always_xy=True)
        cx, cy = transformer.transform(lon, lat)
        bounds = (
            cx - PATCH_HALF_SIZE_M,
            cy - PATCH_HALF_SIZE_M,
            cx + PATCH_HALF_SIZE_M,
            cy + PATCH_HALF_SIZE_M,
        )
        full_win = Window(0, 0, red_src.width, red_src.height)
        red_win = from_bounds(*bounds, transform=red_src.transform).intersection(full_win)
        if red_win.width < 5 or red_win.height < 5:
            return None

        red_dn = red_src.read(1, window=red_win)
        target_shape = red_dn.shape

        with rasterio.open(nir_href) as nir_src:
            nir_win = from_bounds(*bounds, transform=nir_src.transform).intersection(
                Window(0, 0, nir_src.width, nir_src.height)
            )
            nir_dn = nir_src.read(1, window=nir_win, out_shape=target_shape, resampling=Resampling.nearest)

        with rasterio.open(scl_href) as scl_src:
            scl_win = from_bounds(*bounds, transform=scl_src.transform).intersection(
                Window(0, 0, scl_src.width, scl_src.height)
            )
            scl_dn = scl_src.read(1, window=scl_win, out_shape=target_shape, resampling=Resampling.nearest)

    computed = compute_patch_ndvi(
        red_dn=red_dn,
        nir_dn=nir_dn,
        scl=scl_dn,
        red_scale_offset=red_so,
        nir_scale_offset=nir_so,
    )
    if computed is None:
        return None

    ndvi_val, clear_fraction = computed
    qflag = "OK" if (ndvi_spec.min_valid <= ndvi_val <= ndvi_spec.max_valid) else "OUT_OF_RANGE"
    return NdviObservation(
        observed_at=observed_at,
        value=ndvi_val,
        quality_flag=qflag,
        clear_fraction=clear_fraction,
        item_id=str(item.get("id", "")),
    )


def upsert_ndvi_observations(
    session: Session,
    *,
    site_id: int,
    observations: list[NdviObservation],
) -> tuple[int, int, int]:
    """Selective upsert into observations for source='sentinel_eo', metric='ndvi'."""
    inserted = 0
    updated = 0
    unchanged = 0

    stmt = text(
        """
        INSERT INTO observations (site_id, source, metric, device_id, observed_at, value, quality_flag)
        VALUES (:site_id, 'sentinel_eo', 'ndvi', NULL, :observed_at, :value, :quality_flag)
        ON CONFLICT ON CONSTRAINT uq_observations_natural_key
        DO UPDATE SET
            value = EXCLUDED.value,
            quality_flag = EXCLUDED.quality_flag,
            ingested_at = now()
        WHERE observations.value IS DISTINCT FROM EXCLUDED.value
           OR observations.quality_flag IS DISTINCT FROM EXCLUDED.quality_flag
        RETURNING (xmax = 0) AS was_inserted
        """
    )

    for obs in observations:
        res = session.execute(
            stmt,
            {
                "site_id": site_id,
                "observed_at": obs.observed_at,
                "value": obs.value,
                "quality_flag": obs.quality_flag,
            },
        ).first()
        if res is None:
            unchanged += 1
        elif res.was_inserted:
            inserted += 1
        else:
            updated += 1

    return inserted, updated, unchanged


def run_ndvi_pull(
    *,
    database_url: str,
    start_date: date,
    end_date: date,
    site_code: str | None = "fi-joensuu",
    max_cloud_cover: float = 40.0,
    dry_run: bool = False,
) -> None:
    engine = create_engine(database_url, pool_pre_ping=True, future=True)

    with engine.connect() as conn:
        specs = load_metric_specs(conn)
        ndvi_spec = specs.get("ndvi")
        if ndvi_spec is None:
            raise RuntimeError("Metric 'ndvi' missing from metrics table")
        sites: list[SiteRow] = load_sites(conn, site_code)

    if not sites:
        raise ValueError(f"No matching sites found for site_code={site_code!r}")

    gdal_env = {
        "GDAL_DISABLE_READDIR_ON_OPEN": "EMPTY_DIR",
        "CPL_VSIL_CURL_ALLOWED_EXTENSIONS": ".tif,.tiff",
        "AWS_NO_SIGN_REQUEST": "YES",
    }

    with rasterio.Env(**gdal_env), httpx.Client() as client:
        for site in sites:
            items = search_stac_items(
                client,
                lon=site.lon,
                lat=site.lat,
                start_date=start_date,
                end_date=end_date,
                max_cloud_cover=max_cloud_cover,
            )

            # Deduplicate overlapping MGRS tiles acquired at the exact same UTC timestamp
            by_timestamp: dict[datetime, NdviObservation] = {}
            cloudy_skipped = 0

            for idx, item in enumerate(items, start=1):
                obs = read_item_ndvi(item, lon=site.lon, lat=site.lat, ndvi_spec=ndvi_spec)
                if obs is None:
                    cloudy_skipped += 1
                    logger.info("ndvi_scene_skipped site=%s scene=%d/%d reason=cloudy_or_snow", site.code, idx, len(items))
                    continue
                logger.info(
                    "ndvi_scene_ok site=%s scene=%d/%d observed_at=%s ndvi=%.4f clear=%.2f",
                    site.code, idx, len(items), obs.observed_at.isoformat(), obs.value, obs.clear_fraction,
                )
                existing = by_timestamp.get(obs.observed_at)
                if existing is None or obs.clear_fraction > existing.clear_fraction:
                    by_timestamp[obs.observed_at] = obs

            deduped = [by_timestamp[ts] for ts in sorted(by_timestamp.keys())]

            if dry_run:
                logger.info(
                    "ndvi_dry_run site=%s stac_items=%d clear_scenes=%d cloudy_skipped=%d sample=%s",
                    site.code,
                    len(items),
                    len(deduped),
                    cloudy_skipped,
                    [(o.observed_at.isoformat(), o.value, o.clear_fraction) for o in deduped[:5]],
                )
                continue

            with Session(engine) as session:
                with session.begin():
                    ins, upd, unch = upsert_ndvi_observations(
                        session,
                        site_id=site.id,
                        observations=deduped,
                    )

            logger.info(
                "ndvi_site_complete site=%s stac_items=%d clear_scenes=%d cloudy_skipped=%d inserted=%d updated=%d unchanged=%d",
                site.code,
                len(items),
                len(deduped),
                cloudy_skipped,
                ins,
                upd,
                unch,
            )


def main() -> int:
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    logging.getLogger("rasterio.session").setLevel(logging.WARNING)
    parser = argparse.ArgumentParser(description="Pull Sentinel-2 L2A NDVI via Element 84 Earth Search STAC.")
    parser.add_argument("--site", type=str, default="fi-joensuu", help="Site code (default: fi-joensuu)")
    parser.add_argument("--all-sites", action="store_true", help="Pull for all seeded sites")
    parser.add_argument("--start-date", type=date.fromisoformat, default=date(2026, 6, 1))
    parser.add_argument("--end-date", type=date.fromisoformat, default=date(2026, 8, 31))
    parser.add_argument("--max-cloud-cover", type=float, default=40.0)
    parser.add_argument("--dry-run", action="store_true", help="Compute NDVI without writing to DB")
    args = parser.parse_args()

    database_url = os.getenv("DATABASE_URL")
    if not database_url:
        logger.error("DATABASE_URL is not set")
        return 1

    target_site = None if args.all_sites else args.site
    try:
        run_ndvi_pull(
            database_url=database_url,
            start_date=args.start_date,
            end_date=args.end_date,
            site_code=target_site,
            max_cloud_cover=args.max_cloud_cover,
            dry_run=args.dry_run,
        )
    except Exception:
        logger.exception("ndvi_pull_failed")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())