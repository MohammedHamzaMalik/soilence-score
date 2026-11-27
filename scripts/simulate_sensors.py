from datetime import datetime, timedelta, timezone
import os
import uuid
import httpx

API_URL = os.environ.get("API_URL", "http://localhost:8000")
API_KEY = os.environ.get("SENSOR_API_KEY", "dev-sensor-key-01")


def send(payload: dict, idem_key: str) -> None:
    res = httpx.post(
        f"{API_URL}/readings",
        json=payload,
        headers={"X-API-Key": API_KEY, "Idempotency-Key": idem_key},
        timeout=30.0,
    )
    print(f"[{idem_key}] -> {res.status_code} replay={res.headers.get('X-Idempotent-Replay')} {res.json()}")


def main() -> None:
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    stale_iso = (datetime.now(timezone.utc) - timedelta(hours=48)).strftime("%Y-%m-%dT%H:%M:%SZ")

    # 1. Valid multi-metric reading
    k1 = f"sim-{uuid.uuid4()}"
    valid_payload = {
        "site_code": "fi-joensuu",
        "device_id": "probe-urban-01",
        "observed_at": now_iso,
        "readings": [
            {"metric": "soil_moisture_0_7cm", "value": 0.27},
            {"metric": "soil_temp_c", "value": 14.5},
            {"metric": "precip_mm", "value": 1.2},
        ],
    }
    send(valid_payload, k1)

    # 2. Exact replay (same key + body)
    send(valid_payload, k1)

    # 3. Conflicting value (new key, same timestamp/device, different moisture)
    k2 = f"sim-{uuid.uuid4()}"
    conflict_payload = {
        **valid_payload,
        "readings": [{"metric": "soil_moisture_0_7cm", "value": 0.39}],
    }
    send(conflict_payload, k2)

    # 4. Out-of-range reading (flagged OUT_OF_RANGE, not dropped)
    k3 = f"sim-{uuid.uuid4()}"
    oor_payload = {
        "site_code": "fi-joensuu",
        "device_id": "probe-urban-01",
        "observed_at": (datetime.now(timezone.utc) - timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "readings": [{"metric": "soil_moisture_0_7cm", "value": -0.12}],
    }
    send(oor_payload, k3)

    # 5. Stale reading (48h old -> flagged STALE_INGEST)
    k4 = f"sim-{uuid.uuid4()}"
    stale_payload = {
        "site_code": "fi-helsinki",
        "device_id": "probe-urban-02",
        "observed_at": stale_iso,
        "readings": [{"metric": "soil_moisture_0_7cm", "value": 0.22}],
    }
    send(stale_payload, k4)


if __name__ == "__main__":
    main()