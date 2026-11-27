from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import logging
import os
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.auth import require_client_id
from app.db import get_db
from app.scoring import get_site_weekly_scores

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
logger = logging.getLogger("soilence.api")

app = FastAPI(title="Soilence Conditions Index API", version="0.1.0")

origins = [o.strip() for o in os.environ.get("CORS_ORIGINS", "http://localhost:5500").split(",") if o.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["*"],
)


class ReadingItem(BaseModel):
    metric: str = Field(min_length=1, max_length=64)
    value: float


class ReadingsPayload(BaseModel):
    site_code: str = Field(min_length=1, max_length=32)
    device_id: str = Field(min_length=1, max_length=64)
    observed_at: datetime
    readings: list[ReadingItem] = Field(min_length=1, max_length=50)

    @field_validator("observed_at")
    @classmethod
    def require_timezone_and_not_future(cls, v: datetime) -> datetime:
        if v.tzinfo is None or v.utcoffset() is None:
            raise ValueError("NAIVE_TIMESTAMP: observed_at must include timezone offset")
        utc_dt = v.astimezone(timezone.utc)
        if utc_dt > datetime.now(timezone.utc) + timedelta(minutes=5):
            raise ValueError("FUTURE_TIMESTAMP: observed_at cannot be more than 5 minutes in the future")
        return utc_dt


def _canonical_request_hash(payload: ReadingsPayload) -> str:
    canonical = {
        "site_code": payload.site_code,
        "device_id": payload.device_id,
        "observed_at": payload.observed_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "readings": [
            {"metric": r.metric, "value": r.value}
            for r in sorted(payload.readings, key=lambda x: x.metric)
        ],
    }
    encoded = json.dumps(canonical, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


@app.get("/health")
def health() -> dict[str, str]:
    """Liveness-only check for cron-job.org; never touches Neon so compute stays scaled to zero."""
    return {"status": "ok"}


@app.get("/health/db")
def health_db(db: Session = Depends(get_db)) -> dict[str, str]:
    """On-demand database readiness check (do not schedule)."""
    db.execute(text("SELECT 1"))
    return {"status": "ok", "db": "connected"}


@app.get("/sites")
def list_sites(db: Session = Depends(get_db)) -> dict[str, Any]:
    rows = db.execute(
        text(
            """
            SELECT code, name, region, metadata, ST_AsGeoJSON(location)::json AS geometry
            FROM sites
            ORDER BY code
            """
        )
    ).all()
    return {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "geometry": row.geometry,
                "properties": {
                    "code": row.code,
                    "name": row.name,
                    "region": row.region,
                    "metadata": row.metadata,
                },
            }
            for row in rows
        ],
    }


@app.get("/scores")
def site_scores(
    site_code: str = Query(..., min_length=1, max_length=32),
    weeks: int = Query(default=12, ge=1, le=52),
    start_date: date | None = Query(default=None),
    end_date: date | None = Query(default=None),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    scores = get_site_weekly_scores(
        db,
        site_code=site_code,
        limit_weeks=weeks,
        start_date=start_date,
        end_date=end_date,
    )
    if not scores:
        exists = db.execute(text("SELECT 1 FROM sites WHERE code = :c"), {"c": site_code}).first()
        if not exists:
            raise HTTPException(status_code=404, detail={"code": "UNKNOWN_SITE", "message": "Unknown site_code"})
    return {"site_code": site_code, "scores": scores}


@app.post("/readings")
def ingest_readings(
    payload: ReadingsPayload,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    client_id: str = Depends(require_client_id),
    db: Session = Depends(get_db),
) -> JSONResponse:
    if not idempotency_key or not idempotency_key.strip():
        raise HTTPException(
            status_code=422,
            detail={"code": "MISSING_IDEMPOTENCY_KEY", "message": "Idempotency-Key header is required."},
        )

    site_row = db.execute(
        text("SELECT id FROM sites WHERE code = :code"),
        {"code": payload.site_code},
    ).first()
    if not site_row:
        raise HTTPException(
            status_code=422,
            detail={"code": "UNKNOWN_SITE", "message": f"Unknown site_code: {payload.site_code}"},
        )

    metric_codes = [r.metric for r in payload.readings]
    if len(metric_codes) != len(set(metric_codes)):
        raise HTTPException(
            status_code=422,
            detail={"code": "DUPLICATE_METRIC_IN_PAYLOAD", "message": "Duplicate metrics in single payload."},
        )

    metric_rows = db.execute(
        text("SELECT code, min_valid, max_valid FROM metrics WHERE code = ANY(:codes)"),
        {"codes": metric_codes},
    ).all()
    metrics_by_code = {m.code: (float(m.min_valid), float(m.max_valid)) for m in metric_rows}
    missing_metrics = set(metric_codes) - set(metrics_by_code.keys())
    if missing_metrics:
        raise HTTPException(
            status_code=422,
            detail={"code": "UNKNOWN_METRIC", "message": f"Unknown metrics: {sorted(missing_metrics)}"},
        )

    req_hash = _canonical_request_hash(payload)
    now_utc = datetime.now(timezone.utc)
    is_stale = (now_utc - payload.observed_at) > timedelta(hours=24)

    try:
        inserted_req = db.execute(
            text(
                """
                INSERT INTO ingest_requests (client_id, idempotency_key, request_hash, response_status, response_body)
                VALUES (:client_id, :idem_key, :req_hash, 0, '{}'::jsonb)
                ON CONFLICT (client_id, idempotency_key) DO NOTHING
                RETURNING id
                """
            ),
            {"client_id": client_id, "idem_key": idempotency_key, "req_hash": req_hash},
        ).first()

        if inserted_req is None:
            existing_req = db.execute(
                text(
                    """
                    SELECT request_hash, response_status, response_body
                    FROM ingest_requests
                    WHERE client_id = :client_id AND idempotency_key = :idem_key
                    """
                ),
                {"client_id": client_id, "idem_key": idempotency_key},
            ).one()

            if existing_req.request_hash != req_hash:
                db.rollback()
                raise HTTPException(
                    status_code=409,
                    detail={
                        "code": "IDEMPOTENCY_KEY_CONFLICT",
                        "message": "Idempotency-Key already used with a different request payload.",
                    },
                )

            db.commit()
            return JSONResponse(
                status_code=existing_req.response_status,
                content=existing_req.response_body,
                headers={"X-Idempotent-Replay": "true"},
            )

        ingest_request_id = str(inserted_req.id)
        results: list[dict[str, Any]] = []

        for item in payload.readings:
            min_v, max_v = metrics_by_code[item.metric]
            if item.value < min_v or item.value > max_v:
                q_flag = "OUT_OF_RANGE"
            elif is_stale:
                q_flag = "STALE_INGEST"
            else:
                q_flag = "OK"

            ins_obs = db.execute(
                text(
                    """
                    INSERT INTO observations (
                        site_id, source, metric, device_id, observed_at,
                        value, quality_flag, ingest_request_id, ingested_at
                    )
                    VALUES (
                        :site_id, 'sensor_api', :metric, :device_id, :observed_at,
                        :value, :quality_flag, :req_id, :ingested_at
                    )
                    ON CONFLICT ON CONSTRAINT uq_observations_natural_key DO NOTHING
                    RETURNING id
                    """
                ),
                {
                    "site_id": site_row.id,
                    "metric": item.metric,
                    "device_id": payload.device_id,
                    "observed_at": payload.observed_at,
                    "value": item.value,
                    "quality_flag": q_flag,
                    "req_id": ingest_request_id,
                    "ingested_at": now_utc,
                },
            ).first()

            if ins_obs is not None:
                results.append(
                    {
                        "metric": item.metric,
                        "status": "ACCEPTED",
                        "observation_id": int(ins_obs.id),
                        "quality_flag": q_flag,
                    }
                )
            else:
                existing_obs = db.execute(
                    text(
                        """
                        SELECT id, value
                        FROM observations
                        WHERE site_id = :site_id
                          AND source = 'sensor_api'
                          AND metric = :metric
                          AND device_id = :device_id
                          AND observed_at = :observed_at
                        """
                    ),
                    {
                        "site_id": site_row.id,
                        "metric": item.metric,
                        "device_id": payload.device_id,
                        "observed_at": payload.observed_at,
                    },
                ).one()

                if float(existing_obs.value) == item.value:
                    results.append(
                        {
                            "metric": item.metric,
                            "status": "NOOP_DUPLICATE",
                            "observation_id": int(existing_obs.id),
                            "quality_flag": None,
                        }
                    )
                else:
                    conflict_row = db.execute(
                        text(
                            """
                            INSERT INTO observation_conflicts (
                                observation_id, ingest_request_id, rival_value, rival_quality_flag, detected_at
                            )
                            VALUES (:obs_id, :req_id, :rival_val, :rival_flag, :detected_at)
                            RETURNING id
                            """
                        ),
                        {
                            "obs_id": existing_obs.id,
                            "req_id": ingest_request_id,
                            "rival_val": item.value,
                            "rival_flag": q_flag,
                            "detected_at": now_utc,
                        },
                    ).one()

                    results.append(
                        {
                            "metric": item.metric,
                            "status": "CONFLICT_RECORDED",
                            "observation_id": int(existing_obs.id),
                            "conflict_id": int(conflict_row.id),
                            "quality_flag": None,
                        }
                    )

        all_noop = all(r["status"] == "NOOP_DUPLICATE" for r in results)
        final_status = 200 if all_noop else 201
        response_body = {
            "ingest_request_id": ingest_request_id,
            "idempotency_key": idempotency_key,
            "results": results,
        }

        db.execute(
            text(
                """
                UPDATE ingest_requests
                SET response_status = :status, response_body = CAST(:body AS jsonb)
                WHERE id = :id
                """
            ),
            {"status": final_status, "body": json.dumps(response_body), "id": ingest_request_id},
        )
        db.commit()
    except HTTPException:
        db.rollback()
        raise
    except Exception:
        db.rollback()
        raise

    logger.info(
        "readings_ingested client=%s site=%s status=%d count=%d",
        client_id,
        payload.site_code,
        final_status,
        len(results),
    )
    return JSONResponse(status_code=final_status, content=response_body)