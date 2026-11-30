from datetime import date
import numpy as np
import pytest

from app.jobs.ndvi_pull import (
    build_stac_search_payload,
    compute_patch_ndvi,
    extract_band_scale_offset,
)


def test_stac_payload_uses_sentinel_2_l2a_and_utc_range():
    payload = build_stac_search_payload(
        lon=29.7636,
        lat=62.6010,
        start_date=date(2026, 6, 1),
        end_date=date(2026, 8, 31),
        max_cloud_cover=35.0,
    )
    assert payload["collections"] == ["sentinel-2-l2a"]
    assert payload["intersects"] == {"type": "Point", "coordinates": [29.7636, 62.6010]}
    assert payload["datetime"] == "2026-06-01T00:00:00Z/2026-08-31T23:59:59Z"
    assert payload["query"] == {"eo:cloud_cover": {"lt": 35.0}}


def test_extract_band_scale_offset_reads_raster_bands():
    assert extract_band_scale_offset({"raster:bands": [{"scale": 0.0001, "offset": -0.1}]}) == (0.0001, -0.1)
    assert extract_band_scale_offset({}) == (0.0001, 0.0)


def test_compute_patch_ndvi_masks_clouds_and_computes_median():
    # 10x10 patch: 80 vegetation pixels (SCL=4), 20 high-prob cloud pixels (SCL=9)
    scl = np.full((10, 10), 4, dtype=np.uint8)
    scl[:2, :] = 9

    # Healthy vegetation on clear pixels: Red = 0.05 (DN 1500 w/ -0.1 offset), NIR = 0.45 (DN 5500)
    # Expected NDVI = (0.45 - 0.05) / (0.45 + 0.05) = 0.40 / 0.50 = 0.80
    red_dn = np.full((10, 10), 1500, dtype=np.uint16)
    nir_dn = np.full((10, 10), 5500, dtype=np.uint16)
    # Corrupt cloudy pixels with bright white reflectance that would otherwise ruin NDVI
    red_dn[:2, :] = 9500
    nir_dn[:2, :] = 9500

    res = compute_patch_ndvi(
        red_dn=red_dn,
        nir_dn=nir_dn,
        scl=scl,
        red_scale_offset=(0.0001, -0.1),
        nir_scale_offset=(0.0001, -0.1),
    )
    assert res is not None
    ndvi_val, clear_frac = res
    assert clear_frac == pytest.approx(0.80)
    assert ndvi_val == pytest.approx(0.80, abs=1e-4)


def test_compute_patch_ndvi_drops_mostly_cloudy_or_snow_patch():
    # 70% cloud/snow (SCL 9 & 11), only 30% clear -> below 50% threshold -> returns None
    scl = np.full((10, 10), 9, dtype=np.uint8)
    scl[:2, :] = 11
    scl[7:, :] = 4

    red_dn = np.full((10, 10), 2000, dtype=np.uint16)
    nir_dn = np.full((10, 10), 5000, dtype=np.uint16)

    assert compute_patch_ndvi(red_dn=red_dn, nir_dn=nir_dn, scl=scl) is None