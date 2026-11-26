"""initial schema

Revision ID: 0001_initial_schema
Revises:
Create Date: 2026-11-26 00:00:00.000000
"""
from alembic import op

revision = "0001_initial_schema"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS postgis;")

    op.execute(
        """
        CREATE TABLE sites (
            id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            code        VARCHAR(32) UNIQUE NOT NULL,
            name        TEXT NOT NULL,
            region      TEXT NOT NULL,
            location    GEOMETRY(Point, 4326) NOT NULL,
            metadata    JSONB NOT NULL DEFAULT '{}'::jsonb,
            created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
        );
        CREATE INDEX idx_sites_location ON sites USING GIST (location);
        """
    )

    op.execute(
        """
        CREATE TABLE metrics (
            code         VARCHAR(64) PRIMARY KEY,
            unit         VARCHAR(16) NOT NULL,
            min_valid    DOUBLE PRECISION NOT NULL,
            max_valid    DOUBLE PRECISION NOT NULL,
            description  TEXT NOT NULL,
            CONSTRAINT chk_metrics_bounds CHECK (min_valid < max_valid)
        );
        """
    )

    op.execute(
        """
        CREATE TABLE ingest_requests (
            id               UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            client_id        VARCHAR(64) NOT NULL,
            idempotency_key  VARCHAR(128) NOT NULL,
            request_hash     CHAR(64) NOT NULL,
            response_status  INTEGER NOT NULL,
            response_body    JSONB NOT NULL,
            received_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
            CONSTRAINT uq_ingest_requests_client_key UNIQUE (client_id, idempotency_key)
        );
        """
    )

    op.execute(
        """
        CREATE TABLE observations (
            id                 BIGSERIAL PRIMARY KEY,
            site_id            UUID NOT NULL REFERENCES sites(id) ON DELETE RESTRICT,
            source             VARCHAR(32) NOT NULL,
            metric             VARCHAR(64) NOT NULL REFERENCES metrics(code) ON DELETE RESTRICT,
            device_id          VARCHAR(64),
            observed_at        TIMESTAMPTZ NOT NULL,
            value              DOUBLE PRECISION NOT NULL,
            quality_flag       VARCHAR(32) NOT NULL DEFAULT 'OK',
            ingest_request_id  UUID REFERENCES ingest_requests(id) ON DELETE RESTRICT,
            ingested_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
            CONSTRAINT chk_observations_source CHECK (
                source IN ('daily_pull', 'sensor_api', 'sentinel_eo')
            ),
            CONSTRAINT chk_observations_quality_flag CHECK (
                quality_flag IN ('OK', 'OUT_OF_RANGE', 'STALE_INGEST')
            ),
            CONSTRAINT uq_observations_natural_key UNIQUE NULLS NOT DISTINCT (
                site_id, source, metric, device_id, observed_at
            )
        );
        CREATE INDEX idx_observations_site_metric_time
            ON observations (site_id, metric, observed_at DESC);
        """
    )

    op.execute(
        """
        CREATE TABLE observation_conflicts (
            id                 BIGSERIAL PRIMARY KEY,
            observation_id     BIGINT NOT NULL REFERENCES observations(id) ON DELETE RESTRICT,
            ingest_request_id  UUID NOT NULL REFERENCES ingest_requests(id) ON DELETE RESTRICT,
            rival_value        DOUBLE PRECISION NOT NULL,
            rival_quality_flag VARCHAR(32) NOT NULL,
            detected_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
            CONSTRAINT chk_conflicts_quality_flag CHECK (
                rival_quality_flag IN ('OK', 'OUT_OF_RANGE', 'STALE_INGEST')
            )
        );
        CREATE INDEX idx_observation_conflicts_obs_id ON observation_conflicts (observation_id);
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS observation_conflicts;")
    op.execute("DROP TABLE IF EXISTS observations;")
    op.execute("DROP TABLE IF EXISTS ingest_requests;")
    op.execute("DROP TABLE IF EXISTS metrics;")
    op.execute("DROP TABLE IF EXISTS sites;")