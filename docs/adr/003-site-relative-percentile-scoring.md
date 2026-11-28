# ADR 003: Site-Relative Rolling Percentile Scoring Over Fixed Moisture Thresholds

- **Status:** Accepted
- **Date:** 2026-11-27

## Context

In the ECMWF IFS/HTESSEL soil model used by ERA5-Land, hydraulic parameters vary substantially across soil textures: wilting points span `0.059 m3/m3` (coarse) to `0.335 m3/m3` (very fine), and organic soils saturate at `0.766 m3/m3`. Across our 8 seeded sites in Summer 2026, `fi-oulu` averaged `0.6183 m3/m3` while `fi-helsinki` averaged `0.2013 m3/m3`. Applying fixed volumetric moisture thresholds across all sites would label healthy mineral soils as dry and saturated organic cells as flooded.

## Decision

1. **Site-relative rolling 7-day baselines:** Score each site's weekly moisture (`7-day mean`) and precipitation (`7-day sum`) as percentile ranks against that site's own `2016–2025` (`May 15 – Sep 15`) rolling 7-day distributions within `±7` days of the target week's midpoint Day-of-Year (`min_baseline_samples = 30`).
2. **Active-season frozen-ground cutoff:** Exclude days where `soil_temp_c <= 0.0 °C` from liquid soil moisture calculations, and return `score = null` (`reason: "frozen_period"`) when 4 or more days in a week are frozen.
3. **Explicit anomaly framing:** Name the metric **Conditions Index (Prototype)** and document that site-relative normalization measures departure from local seasonal norms rather than absolute plant-available water.

## Consequences

- **Positive:** Soil-texture differences across Finnish coastal, inland, and high-porosity organic grid cells are normalized without requiring proprietary soil-survey maps. Historical drought events (such as Joensuu in late July 2018, dropping to the `1.5th` moisture percentile) are clearly surfaced.
- **Negative:** Chronically arid climates (such as Sacramento in summer, averaging `0.1174 m3/m3` and `0.8 mm` rain) score near normal relative to their own dry baseline, requiring raw series alongside the index in the UI.