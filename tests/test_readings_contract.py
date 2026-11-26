from datetime import datetime, timezone
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.main import app  # Endpoint not yet implemented -> fails on 404/ImportError


@pytest.fixture
def headers():
    return {
        "X-API-Key": "test-sensor-key-01",
        "Idempotency-Key": "idem-001",
    }


def _payload(observed_at: str, moisture: float = 0.28, temp: float = 4.2) -> dict:
    return {
        "site_code": "fi-joensuu-01",
        "device_id": "probe-01",
        "observed_at": observed_at,
        "readings": [
            {"metric": "soil_moisture_0_7cm", "value": moisture},
            {"metric": "soil_temp_c", "value": temp},
        ],
    }


def test_1_new_multi_metric_reading_created(client: TestClient, db_session, headers):
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    res = client.post("/readings", json=_payload(now_iso), headers=headers)

    assert res.status_code == 201
    body = res.json()
    assert body["idempotency_key"] == "idem-001"
    assert len(body["results"]) == 2
    assert all(r["status"] == "ACCEPTED" for r in body["results"])
    assert all(r["quality_flag"] == "OK" for r in body["results"])

    obs_count = db_session.execute(text("SELECT COUNT(*) FROM observations")).scalar_one()
    req_count = db_session.execute(text("SELECT COUNT(*) FROM ingest_requests")).scalar_one()
    assert obs_count == 2
    assert req_count == 1


def test_2_exact_replay_returns_stored_response_without_new_rows(client: TestClient, db_session, headers):
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    payload = _payload(now_iso)

    first = client.post("/readings", json=payload, headers=headers)
    assert first.status_code == 201

    replay = client.post("/readings", json=payload, headers=headers)
    assert replay.status_code == 201
    assert replay.headers.get("X-Idempotent-Replay") == "true"
    assert replay.json() == first.json()

    obs_count = db_session.execute(text("SELECT COUNT(*) FROM observations")).scalar_one()
    assert obs_count == 2


def test_3_same_idempotency_key_with_different_body_returns_409(client: TestClient, db_session, headers):
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    first = client.post("/readings", json=_payload(now_iso, moisture=0.28), headers=headers)
    assert first.status_code == 201

    mutated = client.post("/readings", json=_payload(now_iso, moisture=0.35), headers=headers)
    assert mutated.status_code == 409
    assert mutated.json()["detail"]["code"] == "IDEMPOTENCY_KEY_CONFLICT"

    obs_count = db_session.execute(text("SELECT COUNT(*) FROM observations")).scalar_one()
    conflict_count = db_session.execute(text("SELECT COUNT(*) FROM observation_conflicts")).scalar_one()
    assert obs_count == 2
    assert conflict_count == 0


def test_4_conflicting_value_under_new_key_preserves_original_and_logs_conflict(
    client: TestClient, db_session, headers
):
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    first = client.post("/readings", json=_payload(now_iso, moisture=0.28, temp=4.2), headers=headers)
    assert first.status_code == 201
    orig_obs_id = first.json()["results"][0]["observation_id"]

    # New idempotency key, same natural key (site, source, metric, device, observed_at), different moisture
    rival_headers = {**headers, "Idempotency-Key": "idem-002"}
    second = client.post("/readings", json=_payload(now_iso, moisture=0.41, temp=4.2), headers=rival_headers)
    assert second.status_code == 201

    results_by_metric = {r["metric"]: r for r in second.json()["results"]}
    assert results_by_metric["soil_moisture_0_7cm"]["status"] == "CONFLICT_RECORDED"
    assert results_by_metric["soil_moisture_0_7cm"]["observation_id"] == orig_obs_id
    assert results_by_metric["soil_moisture_0_7cm"]["conflict_id"] is not None
    assert results_by_metric["soil_temp_c"]["status"] == "NOOP_DUPLICATE"

    # Original observation value and quality_flag must remain untouched
    orig_row = db_session.execute(
        text("SELECT value, quality_flag FROM observations WHERE id = :id"),
        {"id": orig_obs_id},
    ).one()
    assert orig_row.value == pytest.approx(0.28)
    assert orig_row.quality_flag == "OK"

    conflict_row = db_session.execute(
        text("SELECT rival_value FROM observation_conflicts WHERE observation_id = :id"),
        {"id": orig_obs_id},
    ).one()
    assert conflict_row.rival_value == pytest.approx(0.41)


def test_5_out_of_range_reading_is_persisted_with_flag(client: TestClient, db_session, headers):
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    # soil_moisture_0_7cm valid bounds in metrics table: [0.0, 1.0]; -0.15 is out-of-range
    res = client.post("/readings", json=_payload(now_iso, moisture=-0.15, temp=4.2), headers=headers)

    assert res.status_code == 201
    results_by_metric = {r["metric"]: r for r in res.json()["results"]}
    assert results_by_metric["soil_moisture_0_7cm"]["status"] == "ACCEPTED"
    assert results_by_metric["soil_moisture_0_7cm"]["quality_flag"] == "OUT_OF_RANGE"
    assert results_by_metric["soil_temp_c"]["quality_flag"] == "OK"

    flagged = db_session.execute(
        text("SELECT quality_flag FROM observations WHERE metric = 'soil_moisture_0_7cm'")
    ).scalar_one()
    assert flagged == "OUT_OF_RANGE"