# Conditions Index (Prototype) — Scoring & Quality Methodology

## 1. Purpose and Scope

This document defines the **Conditions Index (Prototype)** implemented in `app/scoring.py`. It is an explainable, site-relative environmental conditions index (`0–100`) designed to evaluate weekly root-zone moisture, precipitation adequacy, and thermal conditions across monitored grid cells while surfacing data completeness and quality explicitly.

**Important scope distinction:** This index is a transparent prototype built on public reanalysis data (`ERA5-Land` and `ERA5` via Open-Meteo) and simulated sensor streams. It is **not** Soilence's proprietary production Score.

---

## 2. Data Sources and Spatial Resolution

| Source Key | Upstream Dataset | Spatial Resolution | Temporal Granularity | Role in Pipeline |
| :--- | :--- | :--- | :--- | :--- |
| `daily_pull` | Open-Meteo Archive (`era5_land` for `0–7 cm` soil moisture & soil temperature; `era5` for precipitation) | ~9 km (`0.1°`) grid cell | Hourly aggregated to UTC calendar days (`00:00:00Z`) | Primary continuous baseline (`2016–2025`) and weekly index input |
| `sensor_api` | `POST /readings` JSON ingestion API (exercised via `scripts/simulate_sensors.py`) | Point probe (`device_id`) | Event timestamp (`TIMESTAMPTZ`, UTC) | Stored with quality flags and conflict tracking; displayed as raw series only until a device accumulates 8 weeks of history |
| `sentinel_eo` | Element 84 Earth Search STAC (`sentinel-2-l2a`) *(optional)* | 10 m optical surface reflectance | Exact STAC acquisition timestamp | Optional vegetation component (`ndvi`) when available |

### Urban Grid-Cell Limitation
A ~9 km reanalysis grid cell over a city (such as Helsinki, Tampere, or Joensuu) averages paved surfaces, buildings, water bodies, and urban green space into one cell. Reanalysis cannot resolve an individual city park or street-tree pit—which is the primary engineering motivation for supporting point-sensor ingestion alongside gridded Earth Observation / reanalysis data.

---

## 3. Timestamp Contract and Aggregation Rules

All timestamps are stored as `TIMESTAMPTZ` in UTC:

1. **`daily_pull`:** Requested with `timezone=GMT` (enforcing `utc_offset_seconds == 0`). Hourly arrays are grouped by UTC calendar date and stored at `YYYY-MM-DDT00:00:00Z`, representing **the UTC calendar day**:
   - `soil_moisture_0_7cm` (`m3/m3`): daily arithmetic mean, requiring at least **20 of 24** valid hours (`min_hours = 20`).
   - `soil_temp_c` (`C`): daily arithmetic mean, requiring at least **20 of 24** valid hours (`min_hours = 20`).
   - `precip_mm` (`mm`): daily sum, requiring all **24 of 24** valid hours (`min_hours = 24`) so partial days are never biased low.
2. **`sensor_api`:** Preserves the exact UTC event timestamp sent by the device. Naive timestamps without timezone offsets and timestamps more than 5 minutes in the future are rejected (`422 Unprocessable Entity`).
3. **`sentinel_eo`:** Preserves the exact UTC acquisition `datetime` from the STAC item without midnight truncation so multiple same-day passes never collide.

---

## 4. Quality Flags and Precedence

Every observation is validated at ingestion against physical bounds stored in the `metrics` table (`soil_moisture_0_7cm`: `[0.0, 1.0]`, `soil_temp_c`: `[-50.0, 60.0]`, `precip_mm`: `[0.0, 500.0]`, `ndvi`: `[-1.0, 1.0]`):

- **`OUT_OF_RANGE`:** Value falls outside `[min_valid, max_valid]`. Persisted for auditability, but excluded via `WHERE quality_flag IN ('OK', 'STALE_INGEST')` before daily/weekly aggregation.
- **`STALE_INGEST`:** Applied **only** to `sensor_api` when `ingested_at - observed_at > 24 hours`. Never applied to `daily_pull` or `sentinel_eo` historical backfills. Stale-but-in-range readings remain eligible for aggregation.
- **`OK`:** Within physical bounds and ingestion latency threshold.

**Precedence when multiple conditions apply:** `OUT_OF_RANGE` > `STALE_INGEST` > `OK`.

**Gap handling:** Missing observations are never stored as synthetic placeholder rows. Gaps are measured at score time by comparing observed slots against expected weekly slots (`7 days × 3 core metrics = 21 slots`) and reflected directly in `confidence`.

**Optional Sentinel-2 NDVI cloud masking:** When `sentinel_eo` is active, pixels classified by the Scene Classification Layer (SCL) as cloud, cloud shadow, or snow are dropped rather than stored, feeding missingness into confidence instead of contaminating vegetation scores.

---

## 5. Source Selection Policy

- **Reanalysis-only scoring in prototype:** Although `POST /readings` ingests and validates `sensor_api` observations, `get_site_weekly_scores` currently scores `daily_pull` (and optional `sentinel_eo`) exclusively. Mixing a point probe and a ~9 km reanalysis cell day-by-day—or scoring a point sensor against an ERA5-Land baseline before the probe has at least 8 weeks of its own history—creates artificial step jumps.
- **Per-site, per-week lock:** Once sensor-history thresholds are met in production, source selection is locked **per site per ISO week** (never switched mid-week) and returned in `source_used`.

---

## 6. Site-Relative Percentile Normalization

Soil hydraulic properties vary widely by soil texture in the IFS/HTESSEL land-surface table: permanent wilting points range from `0.059 m3/m3` (coarse) to `0.335 m3/m3` (very fine), while organic soils saturate at `0.766 m3/m3`. Consequently, a single raw volumetric moisture threshold cannot be applied across sites:
- In our `2026-06-01` to `2026-08-31` dataset, `fi-oulu` reaches `0.7528 m3/m3` (consistent with an organic-class ERA5-Land grid cell, inferred from the HYPRES `0.766` saturation ceiling rather than a direct soil-class lookup), whereas `fi-joensuu` averages `0.3264 m3/m3`.

To eliminate soil-texture bias, each week (`Monday–Sunday` UTC) is ranked against that specific site's **2016–2025 (`May 15 – Sep 15`)** historical distribution:
- Rolling 7-day windows are constructed from the site's `2016–2025` daily observations (`7-day mean` for `soil_moisture_0_7cm`, `7-day sum` for `precip_mm`).
- Only baseline windows whose midpoint Day-of-Year (DOY) falls within **±7 days** of the target week's midpoint DOY are included (excluding the target week's own year for out-of-sample historical checks).
- At least `min_baseline_samples = 30` historical windows are required to compute a percentile rank.

### Anomaly Scoring Limitation (Chronic Aridity)
Because every site is normalized against its own 10-year history, **an anomaly index cannot detect chronic baseline drought**. For example, `us-sacramento` averages `0.1174 m3/m3` moisture and `0.8 mm` total rainfall across June–August 2026—dry enough to approach wilting thresholds for finer soils—yet scores near the middle of its own historical summer distribution because Sacramento summers are consistently dry.

---

## 7. Weekly Index Formula and `SCORE_PARAMS`

All model constants are centralized in `SCORE_PARAMS` (`app/scoring.py`):

```python
    SCORE_PARAMS = {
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
```

### Step-by-Step Computation

1. **Frozen-ground exclusion:** ERA5-Land tracks liquid volumetric soil moisture; soil freeze-up causes liquid water values to drop even when total water is unchanged. Any day with `soil_temp_c <= 0.0 °C` is excluded from liquid moisture averaging (`frozen_days_excluded`). If `frozen_days > 3` (`4` or more days in the week), the week returns `score = null` with `components.reason = "frozen_period"`.
2. **Partial-week guard:** If `usable_days < 4`, the week returns `score = null` with `components.reason = "partial_week"`.
3. **Component subscores (`0–100`):**
   - **Moisture (`moisture_subscore`):** From unfrozen-day mean moisture percentile `P_m`:
     `max(0, 100 - |P_m - 55.0| * 1.6)`
   - **Precipitation (`precip_subscore`):** Computed only when all `7` days of precipitation are present (`required_precip_days = 7`). From 7-day sum percentile `P_p`:
     `max(0, 100 - |P_p - 50.0| * 1.4)`
   - **Thermal (`thermal_subscore`):** From weekly mean `soil_temp_c` (`T`): `100.0` when `5.0 <= T <= 22.0 °C`; decreases by `6.0` points per `°C` below `5.0 °C` or above `22.0 °C` (floored at `0.0`).
   - **Optional NDVI (`ndvi_subscore`):** When `sentinel_eo` rows exist in the week, `clamp(((mean_ndvi + 0.1) / 0.9) * 100, 0, 100)`.
4. **Missing-component reweighting (no neutral fallbacks):** If a component lacks observations or has `< 30` baseline samples, it is omitted, appended to `components_missing`, and the remaining active weights are renormalized to sum to `1.0`.
5. **Confidence (`0.0–1.0`):**
   `confidence = round(obs_completeness * baseline_completeness, 2)`
   where `obs_completeness = min(1.0, usable_slots / 21)` and `baseline_completeness` is the mean of `min(1.0, baseline_samples / 30)` across moisture and precipitation.