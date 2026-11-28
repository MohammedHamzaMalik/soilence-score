# ADR 001: PostGIS Spatial Representation and Natural Series Identity

- **Status:** Accepted
- **Date:** 2026-11-26

## Context

Soilence Score ingests time-series data from two distinct paradigms:
1. Gridded daily reanalysis / Earth Observation pulls (`daily_pull`, `sentinel_eo`) with no physical probe identifier (`device_id IS NULL`).
2. High-frequency field sensor pushes (`sensor_api`) where multiple probes at different depths may report from the same monitored site.

Early schema designs risked three failure modes:
- Wide metric columns requiring schema migrations whenever metrics are added or dropped (such as optional Day 5 `ndvi`).
- Duplicate rows on batch re-runs because standard SQL `UNIQUE` constraints treat `NULL` device IDs as distinct.
- Hardcoded physical range checks scattered across application workers.

## Decision

1. **Spatial column (`sites.location`):** Store coordinates as `GEOMETRY(Point, 4326)` with a GIST index (`idx_sites_location`). WGS84 (`SRID 4326`) exports directly via `ST_AsGeoJSON` for Leaflet rendering while supporting meter-accurate spatial queries via `location::geography`. Sites are seeded deterministically by human-readable `code` (e.g., `fi-joensuu`).
2. **Metadata-driven `metrics` table:** Store canonical `code`, `unit`, `min_valid`, and `max_valid` in `metrics` and enforce a foreign key from `observations.metric`. Depth is encoded in the metric identifier (`soil_moisture_0_7cm`).
3. **Null-safe natural uniqueness:** Enforce `UNIQUE NULLS NOT DISTINCT (site_id, source, metric, device_id, observed_at)` (PostgreSQL 15+) on `observations`.
4. **Strict referential integrity:** Enforce `ON DELETE RESTRICT` on all foreign keys (`site_id`, `metric`, `ingest_request_id`) and `CHECK` constraints on `source` and `quality_flag`.

## Consequences

- **Positive:** Re-running batch pulls with `device_id IS NULL` conflicts deterministically on `uq_observations_natural_key`, enabling selective `IS DISTINCT FROM` upserts. Adding `ndvi` requires zero DDL changes. Range validation reads directly from `metrics`.
- **Negative:** Requires PostgreSQL 15+ (verified on both PostGIS 16 in Docker/CI and Neon PostgreSQL).