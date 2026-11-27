from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import text

from app.main import app


@pytest.fixture
def headers():
    return {
        "X-API-Key": "test-sensor-key-01",
        "Idempotency-Key": "idem-001",
    }


def _payload(
    observed_at: str,
    *,
    site_code: str = "fi-joensuu",
    device_id: str = "sim-probe-01",
    moisture: float = 0.28,
    temp: float = 4.2,
) -> dict:
    return {
        "site_code": site_code,
        "device_id": device_id,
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

    assert db_session.execute(text("SELECT COUNT(*) FROM observations")).scalar_one() == 2
    assert db_session.execute(text("SELECT COUNT(*) FROM ingest_requests")).scalar_one() == 1


def test_2_exact_replay_returns_stored_response_without_new_rows(client: TestClient, db_session, headers):
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    payload = _payload(now_iso)

    first = client.post("/readings", json=payload, headers=headers)
    assert first.status_code == 201

    # Equivalent UTC offset (+00:00 vs Z) must normalize to the same canonical hash
    alt_ts_payload = {**payload, "observed_at": now_iso.replace("Z", "+00:00")}
    replay = client.post("/readings", json=alt_ts_payload, headers=headers)
    assert replay.status_code == 201
    assert replay.headers.get("X-Idempotent-Replay") == "true"
    assert replay.json() == first.json()

    assert db_session.execute(text("SELECT COUNT(*) FROM observations")).scalar_one() == 2


def test_3_same_idempotency_key_with_different_body_returns_409(client: TestClient, db_session, headers):
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    first = client.post("/readings", json=_payload(now_iso, moisture=0.28), headers=headers)
    assert first.status_code == 201

    mutated = client.post("/readings", json=_payload(now_iso, moisture=0.35), headers=headers)
    assert mutated.status_code == 409
    assert mutated.json()["detail"]["code"] == "IDEMPOTENCY_KEY_CONFLICT"

    assert db_session.execute(text("SELECT COUNT(*) FROM observations")).scalar_one() == 2
    assert db_session.execute(text("SELECT COUNT(*) FROM observation_conflicts")).scalar_one() == 0


def test_4_conflicting_value_under_new_key_preserves_original_and_logs_conflict(
    client: TestClient, db_session, headers
):
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    first = client.post("/readings", json=_payload(now_iso, moisture=0.28, temp=4.2), headers=headers)
    assert first.status_code == 201
    orig_obs_id = first.json()["results"][0]["observation_id"]

    rival_headers = {**headers, "Idempotency-Key": "idem-002"}
    second = client.post("/readings", json=_payload(now_iso, moisture=0.41, temp=4.2), headers=rival_headers)
    assert second.status_code == 201

    results_by_metric = {r["metric"]: r for r in second.json()["results"]}
    assert results_by_metric["soil_moisture_0_7cm"]["status"] == "CONFLICT_RECORDED"
    assert results_by_metric["soil_moisture_0_7cm"]["observation_id"] == orig_obs_id
    assert results_by_metric["soil_moisture_0_7cm"]["conflict_id"] is not None
    assert results_by_metric["soil_temp_c"]["status"] == "NOOP_DUPLICATE"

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
    res = client.post("/readings", json=_payload(now_iso, moisture=-0.15, temp=4.2), headers=headers)

    assert res.status_code == 201
    results_by_metric = {r["metric"]: r for r in res.json()["results"]}
    assert results_by_metric["soil_moisture_0_7cm"]["status"] == "ACCEPTED"
    assert results_by_metric["soil_moisture_0_7cm"]["quality_flag"] == "OUT_OF_RANGE"
    assert results_by_metric["soil_temp_c"]["quality_flag"] == "OK"


@pytest.mark.parametrize("bad_key", [None, "wrong-key", "avain-ääkköset-🔑"])
def test_6_missing_wrong_or_non_ascii_api_key_returns_401(client: TestClient, db_session, bad_key):
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    raw_headers: list[tuple[bytes, bytes]] = [(b"idempotency-key", b"idem-auth")]
    if bad_key is not None:
        raw_headers.append((b"x-api-key", bad_key.encode("utf-8")))

    res = client.post("/readings", json=_payload(now_iso), headers=raw_headers)
    assert res.status_code == 401
    assert db_session.execute(text("SELECT COUNT(*) FROM observations")).scalar_one() == 0
    assert db_session.execute(text("SELECT COUNT(*) FROM ingest_requests")).scalar_one() == 0


def test_7a_unknown_site_code_returns_422(client: TestClient, db_session, headers):
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    res = client.post("/readings", json=_payload(now_iso, site_code="fi-unknown"), headers=headers)
    assert res.status_code == 422
    assert res.json()["detail"]["code"] == "UNKNOWN_SITE"
    assert db_session.execute(text("SELECT COUNT(*) FROM ingest_requests")).scalar_one() == 0


def test_7b_unknown_metric_returns_422(client: TestClient, db_session, headers):
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    bad = _payload(now_iso)
    bad["readings"] = [{"metric": "soil_salinity_ppm", "value": 120.0}]
    res = client.post("/readings", json=bad, headers=headers)
    assert res.status_code == 422
    assert res.json()["detail"]["code"] == "UNKNOWN_METRIC"
    assert db_session.execute(text("SELECT COUNT(*) FROM ingest_requests")).scalar_one() == 0


def test_7c_naive_timestamp_returns_422(client: TestClient, db_session, headers):
    res = client.post("/readings", json=_payload("2026-11-26T12:00:00"), headers=headers)
    assert res.status_code == 422
    assert db_session.execute(text("SELECT COUNT(*) FROM ingest_requests")).scalar_one() == 0


def test_7d_missing_idempotency_key_returns_422(client: TestClient, db_session):
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    res = client.post("/readings", json=_payload(now_iso), headers={"X-API-Key": "test-sensor-key-01"})
    assert res.status_code == 422
    assert res.json()["detail"]["code"] == "MISSING_IDEMPOTENCY_KEY"
    assert db_session.execute(text("SELECT COUNT(*) FROM ingest_requests")).scalar_one() == 0


def test_7e_empty_readings_returns_422(client: TestClient, db_session, headers):
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    bad = {**_payload(now_iso), "readings": []}
    res = client.post("/readings", json=bad, headers=headers)
    assert res.status_code == 422
    assert db_session.execute(text("SELECT COUNT(*) FROM ingest_requests")).scalar_one() == 0


def test_7f_more_than_50_readings_returns_422(client: TestClient, db_session, headers):
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    bad = {
        **_payload(now_iso),
        "readings": [{"metric": "soil_moisture_0_7cm", "value": 0.2}] * 51,
    }
    res = client.post("/readings", json=bad, headers=headers)
    assert res.status_code == 422
    assert db_session.execute(text("SELECT COUNT(*) FROM ingest_requests")).scalar_one() == 0


def test_7g_future_timestamp_over_5min_returns_422(client: TestClient, db_session, headers):
    future_iso = (datetime.now(timezone.utc) + timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
    res = client.post("/readings", json=_payload(future_iso), headers=headers)
    assert res.status_code == 422
    assert db_session.execute(text("SELECT COUNT(*) FROM ingest_requests")).scalar_one() == 0


def test_8_stale_reading_48h_ago_flagged_stale_ingest(client: TestClient, db_session, headers):
    stale_iso = (datetime.now(timezone.utc) - timedelta(hours=48)).strftime("%Y-%m-%dT%H:%M:%SZ")
    res = client.post("/readings", json=_payload(stale_iso, moisture=0.25, temp=6.0), headers=headers)

    assert res.status_code == 201
    assert all(r["quality_flag"] == "STALE_INGEST" for r in res.json()["results"])


def test_9_stale_and_out_of_range_precedence(client: TestClient, db_session, headers):
    stale_iso = (datetime.now(timezone.utc) - timedelta(hours=48)).strftime("%Y-%m-%dT%H:%M:%SZ")
    res = client.post("/readings", json=_payload(stale_iso, moisture=-0.20, temp=6.0), headers=headers)

    assert res.status_code == 201
    by_metric = {r["metric"]: r for r in res.json()["results"]}
    assert by_metric["soil_moisture_0_7cm"]["quality_flag"] == "OUT_OF_RANGE"
    assert by_metric["soil_temp_c"]["quality_flag"] == "STALE_INGEST"


def test_10a_parallel_same_key_and_body(db_session, headers):
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    payload = _payload(now_iso)

    def send_req():
        with TestClient(app) as c:
            return c.post("/readings", json=payload, headers=headers)

    with ThreadPoolExecutor(max_workers=2) as pool:
        r1, r2 = [f.result() for f in [pool.submit(send_req), pool.submit(send_req)]]

    assert r1.status_code == 201
    assert r2.status_code == 201
    assert r1.json() == r2.json()
    assert db_session.execute(text("SELECT COUNT(*) FROM observations")).scalar_one() == 2
    assert db_session.execute(text("SELECT COUNT(*) FROM ingest_requests")).scalar_one() == 1


def test_10b_parallel_different_keys_same_natural_key(db_session, headers):
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def send_req(idem_key: str, moisture: float):
        with TestClient(app) as c:
            return c.post(
                "/readings",
                json=_payload(now_iso, moisture=moisture, temp=4.2),
                headers={**headers, "Idempotency-Key": idem_key},
            )

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(send_req, "idem-par-1", 0.25)
        f2 = pool.submit(send_req, "idem-par-2", 0.38)
        r1, r2 = f1.result(), f2.result()

    assert r1.status_code == 201
    assert r2.status_code == 201
    assert db_session.execute(text("SELECT COUNT(*) FROM observations")).scalar_one() == 2
    assert db_session.execute(text("SELECT COUNT(*) FROM observation_conflicts")).scalar_one() == 1


def test_11_all_noop_duplicate_returns_200(client: TestClient, headers):
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    payload = _payload(now_iso)

    r1 = client.post("/readings", json=payload, headers=headers)
    assert r1.status_code == 201

    r2 = client.post("/readings", json=payload, headers={**headers, "Idempotency-Key": "idem-noop"})
    assert r2.status_code == 200
    assert all(r["status"] == "NOOP_DUPLICATE" for r in r2.json()["results"])