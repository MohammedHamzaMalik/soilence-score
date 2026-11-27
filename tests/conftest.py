import os
from pathlib import Path
import subprocess
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

TEST_DB_URL = os.environ.get(
    "TEST_DATABASE_URL",
    "postgresql+psycopg://postgres:postgres@localhost:5432/soilence_test",
)
os.environ["DATABASE_URL"] = TEST_DB_URL
os.environ["API_KEYS_JSON"] = '{"test-sensor-key-01":"test-client"}'

from app.main import app  # noqa: E402


@pytest.fixture(scope="session", autouse=True)
def setup_test_database():
    admin_url = TEST_DB_URL.rsplit("/", 1)[0] + "/postgres"
    target_db = TEST_DB_URL.rsplit("/", 1)[1]
    admin_engine = create_engine(admin_url, isolation_level="AUTOCOMMIT", future=True)
    with admin_engine.connect() as conn:
        exists = conn.execute(
            text("SELECT 1 FROM pg_database WHERE datname = :db"), {"db": target_db}
        ).first()
        if not exists:
            conn.execute(text(f'CREATE DATABASE "{target_db}"'))

    subprocess.run(["alembic", "upgrade", "head"], check=True)
    seed_sql = Path("seeds/seed_data.sql").read_text(encoding="utf-8")
    engine = create_engine(TEST_DB_URL, future=True)
    with engine.begin() as conn:
        conn.execute(text(seed_sql))


@pytest.fixture
def db_session():
    engine = create_engine(TEST_DB_URL, future=True)
    Session = sessionmaker(bind=engine, future=True)
    with Session() as session:
        session.execute(
            text("TRUNCATE TABLE observation_conflicts, observations, ingest_requests RESTART IDENTITY CASCADE")
        )
        session.commit()
        yield session


@pytest.fixture
def client(db_session):
    with TestClient(app) as test_client:
        yield test_client