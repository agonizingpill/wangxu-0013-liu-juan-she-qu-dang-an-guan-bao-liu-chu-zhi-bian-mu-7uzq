"""HTTP surface checks for the review batch API (requires httpx + Postgres)."""
from __future__ import annotations

import pytest

pytest.importorskip("httpx")

from psycopg.types.json import Jsonb  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from core.db import transaction  # noqa: E402
from core.passwords import encode_password  # noqa: E402
from main import app  # noqa: E402


def _seed_api_data():
    with transaction() as conn:
        conn.execute(
            "INSERT INTO users(username,password,role) VALUES "
            "('review-admin',%s,'admin'),('review-viewer',%s,'viewer')",
            (encode_password("admin-pass-123"), encode_password("viewer-pass-123")),
        )
        conn.execute(
            "INSERT INTO record_series (code,title,custodian) VALUES "
            "('API-EVENT','接口繁忙系列','活动秘书组'),"
            "('API-FOUND','接口永久卡片','理事秘书处') ON CONFLICT (code) DO NOTHING"
        )
        boxes = [
            ("API-E-01", "API-EVENT", "活动预约 报名签到 名额确认 回执 活动预约 报名签到 名额确认 回执"),
            ("API-E-02", "API-EVENT", "设备? 活动场次说明 长段内容 重复扫描 同一句抄两遍 同一句抄两遍"),
            ("API-E-03", "API-EVENT", "活动预约 志愿者排班 场地申请 回执"),
            ("API-F-01", "API-FOUND", "创馆章程 建馆决议 捐赠名录"),
            ("API-F-02", "API-FOUND", "章程原件 决议原件 永久保存"),
        ]
        for accession, series, description in boxes:
            conn.execute(
                "INSERT INTO archive_boxes "
                "(accession,series_code,description,closed_on,seal,shelf) "
                "VALUES (%s,%s,%s,'2018-05-01',%s,'测试架') "
                "ON CONFLICT (accession) DO NOTHING",
                (accession, series, description, f"API-SEAL-{accession}"),
            )
        for accession, category in (("API-E-01", "short"), ("API-E-02", "short"),
                                   ("API-E-03", "short"), ("API-F-01", "permanent"),
                                   ("API-F-02", "permanent")):
            conn.execute(
                "INSERT INTO catalog_assessments "
                "(accession,category,confidence,scores,training_digest,training_count,matched_terms) "
                "VALUES (%s,%s,0.92,%s,%s,18,5) "
                "ON CONFLICT DO NOTHING",
                (accession, category, Jsonb({category: 0.92}), "b" * 64),
            )


def _token(client: TestClient, username: str, password: str) -> dict[str, str]:
    response = client.post("/auth/login", json={"username": username, "password": password})
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


def test_review_batch_api_create_idempotent_read_and_permissions(clean_db):
    _seed_api_data()
    with TestClient(app) as client:
        # Unauthenticated access is rejected.
        assert client.get("/review-batches").status_code == 401

        admin = _token(client, "review-admin", "admin-pass-123")
        viewer = _token(client, "review-viewer", "viewer-pass-123")

        # Viewers (auditors) may read but not generate.
        assert client.get("/review-batches", headers=viewer).status_code == 200
        forbidden = client.post(
            "/review-batches", json={"batch_no": "RB-API-1", "seats": 3}, headers=viewer
        )
        assert forbidden.status_code == 403

        created = client.post(
            "/review-batches",
            json={"batch_no": "RB-API-1", "seats": 3, "series": ["API-EVENT", "API-FOUND"]},
            headers=admin,
        )
        assert created.status_code == 201, created.text
        body = created.json()
        assert body["status"] == "completed"
        assert len(body["checklist"]) == 3
        assert body["seat_limit"] == 3
        selected = {item["accession"] for item in body["checklist"]}
        # Both short permanent cards are protected even with only 3 seats and
        # the busy event series cannot take all seats.
        assert {"API-F-01", "API-F-02"} <= selected
        assert sum(1 for i in body["checklist"] if i["series_code"] == "API-EVENT") < 3

        # Same key is idempotent: 200 and the same roster, no extra rows.
        again = client.post(
            "/review-batches",
            json={"batch_no": "RB-API-1", "seats": 3, "series": ["API-EVENT", "API-FOUND"]},
            headers=admin,
        )
        assert again.status_code == 200, again.text
        assert {i["accession"] for i in again.json()["checklist"]} == selected

        detail = client.get("/review-batches/RB-API-1", headers=admin)
        assert detail.status_code == 200
        assert len(detail.json()["checklist"]) == 3

        checklist = client.get("/review-batches/RB-API-1/checklist", headers=viewer)
        assert checklist.status_code == 200
        doc = checklist.json()
        assert len(doc["checklist"]) == 3
        assert doc["batch_no"] == "RB-API-1"

        listed = client.get("/review-batches", headers=admin)
        assert any(b["batch_no"] == "RB-API-1" for b in listed.json()["batches"])

        # Resume endpoint is a no-op success for a completed batch.
        resumed = client.post("/review-batches/RB-API-1/resume", headers=admin)
        assert resumed.status_code == 200
        assert len(resumed.json()["checklist"]) == 3

        missing = client.get("/review-batches/RB-NOPE", headers=admin)
        assert missing.status_code == 404


def test_alternate_request_keys_and_one_shot_endpoint(clean_db):
    _seed_api_data()
    with TestClient(app) as client:
        admin = _token(client, "review-admin", "admin-pass-123")
        response = client.post(
            "/review/checklist",
            json={"batch_no": "RB-API-ALT", "seat_limit": 2, "series_codes": ["API-FOUND"]},
            headers=admin,
        )
        assert response.status_code == 201, response.text
        body = response.json()
        assert body["seat_limit"] == 2
        assert {i["series_code"] for i in body["checklist"]} == {"API-FOUND"}
        assert len(body["checklist"]) == 2
        # Permanent lane carries the ordered risk lines from the card.
        first = body["checklist"][0]
        assert first["risk_lines"] and all(isinstance(line, str) for line in first["risk_lines"])


def test_validation_rejects_bad_seat_count(clean_db):
    _seed_api_data()
    with TestClient(app) as client:
        admin = _token(client, "review-admin", "admin-pass-123")
        response = client.post(
            "/review-batches", json={"batch_no": "RB-API-BAD", "seats": 0}, headers=admin
        )
        assert response.status_code == 422
