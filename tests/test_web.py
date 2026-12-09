from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path

from fastapi.testclient import TestClient
import pytest

from receipt_split.models import Clarification, ExpenseDraft
from receipt_split.auth import AuthStore
from receipt_split.extractor import PROMPT_VERSION
from receipt_split.web import create_app


PNG_ONE = b"\x89PNG\r\n\x1a\npage-one"
PNG_TWO = b"\x89PNG\r\n\x1a\npage-two"
SUBMISSION_ID = "0c7d96d9-e86d-4dfb-9e9b-39b470baf7dd"


def _complete_draft() -> ExpenseDraft:
    return ExpenseDraft(
        receipt_date="2026-11-17",
        total_cents=6_000,
        subtotal_cents=6_000,
        payer_id="CindyTest",
        remainder_member_ids=["AmyTest", "BenTest"],
    )


@contextmanager
def _client(monkeypatch, tmp_path: Path, extractor):
    monkeypatch.setenv("RECEIPT_SPLIT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("RECEIPT_SPLIT_DB_PATH", str(tmp_path / "data" / "ledger.sqlite"))
    monkeypatch.setattr("receipt_split.web.extract_expense", extractor)
    database_path = tmp_path / "data" / "ledger.sqlite"
    with TestClient(create_app()) as client:
        with AuthStore(database_path) as store:
            for member_id in ("AmyTest", "BenTest", "CindyTest", "DanTest"):
                store.provision_member(member_id, member_id.removesuffix("Test"), f"{member_id}-password")
        yield client


def _login(client: TestClient, member_id: str = "CindyTest"):
    response = client.post("/auth/login", json={"member_id": member_id, "password": f"{member_id}-password"})
    assert response.status_code == 200
    return response


def _submission(client: TestClient, submission_id: str = SUBMISSION_ID):
    return client.post(
        "/receipts",
        data={"payer_id": "CindyTest", "note": "AmyTest and BenTest split this."},
        files=[
            ("photos", ("page-1.png", PNG_ONE, "image/png")),
            ("photos", ("page-2.png", PNG_TWO, "image/png")),
        ],
        headers={"Idempotency-Key": submission_id},
    )


@pytest.mark.parametrize("legacy_members", [None, "EnvOnly,EnvOnly"])
def test_startup_does_not_seed_members_from_defaults_or_environment(monkeypatch, tmp_path: Path, legacy_members):
    monkeypatch.setenv("RECEIPT_SPLIT_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("RECEIPT_SPLIT_DB_PATH", str(tmp_path / "ledger.sqlite"))
    if legacy_members is None:
        monkeypatch.delenv("RECEIPT_SPLIT_MEMBERS", raising=False)
    else:
        monkeypatch.setenv("RECEIPT_SPLIT_MEMBERS", legacy_members)

    for _ in range(2):
        with TestClient(create_app()) as client:
            assert client.get("/healthz").status_code == 200
            with AuthStore(tmp_path / "ledger.sqlite") as store:
                assert store.members(include_inactive=True) == []


def test_members_added_after_startup_work_in_upload_preview_and_save(monkeypatch, tmp_path: Path):
    seen = []

    def extractor(_photos, _note, uploader, members, **_kwargs):
        seen.append((uploader, members))
        return ExpenseDraft(
            receipt_date="2026-11-17", total_cents=100, subtotal_cents=100,
            payer_id="NewMember", remainder_member_ids=["NewMember"],
        ), {}

    monkeypatch.setenv("RECEIPT_SPLIT_MEMBERS", "EnvOnly")
    with _client(monkeypatch, tmp_path, extractor) as client:
        with AuthStore(tmp_path / "data" / "ledger.sqlite") as store:
            store.provision_member("NewMember", "新成员", "NewMember-password")
            store.connection.execute("UPDATE members SET is_active = 0 WHERE member_id = 'DanTest'")
            store.connection.commit()
        _login(client, "NewMember")
        listed = client.get("/members").json()["members"]
        assert {item["member_id"] for item in listed} == {"AmyTest", "BenTest", "CindyTest", "NewMember"}

        for payer in ("EnvOnly", "DanTest", "Missing"):
            response = client.post("/receipts", data={"payer_id": payer, "note": "split"},
                                   files={"photos": ("receipt.png", PNG_ONE, "image/png")})
            assert response.status_code == 422
            assert response.json()["error"]["code"] == "unknown_payer"
        assert seen == []

        response = client.post("/receipts", data={"payer_id": "NewMember", "note": "I paid"},
                               files={"photos": ("receipt.png", PNG_ONE, "image/png")})
        assert response.status_code == 201
        original = response.json()
        assert seen == [("NewMember", [item["member_id"] for item in listed])]
        assert original["shares"] == {"NewMember": 100}

        with AuthStore(tmp_path / "data" / "ledger.sqlite") as store:
            store.provision_member("LaterMember", "更晚加入", "LaterMember-password")
        payload = {
            "version": original["version"], "receipt_date": "2026-11-17",
            "total_cents": 100, "subtotal_cents": 100, "payer_id": "LaterMember",
            "note": "updated", "individual_charges": [], "remainder_member_ids": ["LaterMember"],
        }
        receipt_id = original["receipt_id"]
        preview = client.post(f"/receipts/{receipt_id}/preview", json=payload)
        assert preview.status_code == 200
        assert preview.json() == {"LaterMember": 100}
        saved = client.put(f"/receipts/{receipt_id}", json=payload)
        assert saved.status_code == 200
        assert saved.json()["shares"] == preview.json()
        payload["payer_id"] = "EnvOnly"
        assert client.post(f"/receipts/{receipt_id}/preview", json=payload).status_code == 422


def test_settlement_uses_current_database_names_for_inactive_members(monkeypatch, tmp_path: Path):
    with _client(monkeypatch, tmp_path, lambda *_args, **_kwargs: (_complete_draft(), {})) as client:
        _login(client)
        assert _submission(client).status_code == 201
        with AuthStore(tmp_path / "data" / "ledger.sqlite") as store:
            store.connection.execute("UPDATE members SET display_name = '改名后', is_active = 0 WHERE member_id = 'AmyTest'")
            store.connection.commit()
        assert "AmyTest" not in {item["member_id"] for item in client.get("/members").json()["members"]}
        settlement = client.get("/settlements/2026-11").json()
        assert next(item for item in settlement["balances"] if item["member_id"] == "AmyTest")["display_name"] == "改名后"
        assert next(item for item in settlement["transfers"] if item["counterparty_member_id"] == "AmyTest")["counterparty_display_name"] == "改名后"


def test_receipt_upload_extracts_multiple_images_and_confirms(monkeypatch, tmp_path: Path):
    def extractor(*_args, **_kwargs):
        return _complete_draft(), {"response_id": "test-response"}

    with _client(monkeypatch, tmp_path, extractor) as client:
        assert client.get("/members").status_code == 401
        _login(client)
        assert client.get("/members").json() == {"members": [
            {"member_id": "AmyTest", "display_name": "Amy"},
            {"member_id": "BenTest", "display_name": "Ben"},
            {"member_id": "CindyTest", "display_name": "Cindy"},
            {"member_id": "DanTest", "display_name": "Dan"},
        ]}
        response = _submission(client)
        assert response.status_code == 201
        body = response.json()
        assert body["status"] == "confirmed"
        assert body["submission_id"] == SUBMISSION_ID
        assert body["note"] == "AmyTest and BenTest split this."
        assert body["created_by"] == "CindyTest"
        assert body["shares"] == {"AmyTest": 3000, "BenTest": 3000}
        assert len(body["photo_urls"]) == 2
        assert client.get(body["photo_urls"][0]).content == PNG_ONE
        assert client.get(body["photo_urls"][1]).content == PNG_TWO
        settlement = client.get("/settlements/2026-11").json()
        assert settlement["my_balance_cents"] == 6000
        assert settlement["my_member_id"] == "CindyTest"
        assert {item["member_id"] for item in settlement["balances"]} == {"AmyTest", "BenTest", "CindyTest"}
        assert "DanTest" not in {item["member_id"] for item in settlement["balances"]}
        assert {item["counterparty_member_id"] for item in settlement["transfers"]} == {"AmyTest", "BenTest"}

        client.post("/auth/logout")
        _login(client, "DanTest")
        assert client.get("/receipts").json()["items"] == []
        assert client.get(f"/receipts/{body['receipt_id']}").status_code == 404
        assert client.get(body["photo_urls"][0]).status_code == 404

    database = sqlite3.connect(tmp_path / "data" / "ledger.sqlite")
    row = database.execute(
        "SELECT status, note, photo_paths_json, raw_model_response_json FROM receipts"
    ).fetchone()
    assert row[0] == "confirmed"
    assert row[1] == "AmyTest and BenTest split this."
    assert row[2].count("objects/") == 2
    assert row[3] == '{"response_id":"test-response"}'


@pytest.mark.parametrize("selected_payer,note,unclear_total", [
    (None, "我和 AmyTest 平分。", False),
    ("BenTest", "我和 AmyTest 平分。", False),
    ("BenTest", "我垫付，我和 AmyTest 平分。", False),
    ("BenTest", "我和 AmyTest 平分。", True),
])
def test_selected_payer_is_sent_to_model_and_authoritative_without_payer_note(monkeypatch, tmp_path: Path, selected_payer, note, unclear_total):
    seen = []
    payer_id = selected_payer or "CindyTest"

    def extractor(_photos, supplied_note, uploader, members, **kwargs):
        seen.append((supplied_note, uploader, members, kwargs["payer_id"]))
        draft = _complete_draft()
        draft.remainder_member_ids = ["CindyTest", "AmyTest"]
        draft.payer_id = None
        draft.needs_clarification = [Clarification(field="payer_id", reason="No payer in note.")]
        if unclear_total:
            draft.needs_clarification.append(Clarification(field="total_cents", reason="Check total."))
        return draft, {"response_id": "selected-payer"}

    with _client(monkeypatch, tmp_path, extractor) as client:
        _login(client)
        data = {"note": note}
        if selected_payer is not None:
            data["payer_id"] = selected_payer
        response = client.post("/receipts", data=data, files={"photos": ("receipt.png", PNG_ONE, "image/png")})
        assert response.status_code == 201
        body = response.json()
        assert seen == [(note, "CindyTest", ["AmyTest", "BenTest", "CindyTest", "DanTest"], payer_id)]
        assert body["payer_id"] == payer_id
        assert body["uploader_id"] == "CindyTest"
        assert body["remainder_member_ids"] == ["CindyTest", "AmyTest"]
        assert body["status"] == ("pending" if unclear_total else "confirmed")
        assert body["needs_clarification"] == ([{"field": "total_cents", "reason": "Check total."}] if unclear_total else [])
        assert body["shares"] == ({} if unclear_total else {"AmyTest": 3000, "CindyTest": 3000})

    with sqlite3.connect(tmp_path / "data" / "ledger.sqlite") as database:
        assert database.execute("SELECT prompt_version FROM receipts").fetchone()[0] == PROMPT_VERSION


def test_extraction_error_returns_json_and_service_stays_available(monkeypatch, tmp_path: Path):
    def extractor(*_args, **_kwargs):
        raise RuntimeError("model timeout")

    with _client(monkeypatch, tmp_path, extractor) as client:
        _login(client)
        response = _submission(client)
        assert response.status_code == 502
        assert response.json()["error"]["code"] == "extraction_failed"
        assert client.get("/healthz").json() == {"status": "ok"}

    database = sqlite3.connect(tmp_path / "data" / "ledger.sqlite")
    assert database.execute("SELECT COUNT(*) FROM receipts").fetchone()[0] == 0


def test_unconfirmed_model_draft_is_saved_as_pending_receipt(monkeypatch, tmp_path: Path):
    def extractor(*_args, **_kwargs):
        draft = _complete_draft()
        draft.needs_clarification = [
            Clarification(field="total_cents", reason="The total is unclear.")
        ]
        return draft, {"response_id": "unclear"}

    with _client(monkeypatch, tmp_path, extractor) as client:
        _login(client)
        response = _submission(client)
        assert response.status_code == 201
        assert response.json()["status"] == "pending"
        assert response.json()["needs_clarification"] == [{"field": "total_cents", "reason": "The total is unclear."}]

    database = sqlite3.connect(tmp_path / "data" / "ledger.sqlite")
    assert database.execute("SELECT status FROM receipts").fetchone()[0] == "pending"


def test_login_failure_does_not_leak_whether_account_exists(monkeypatch, tmp_path: Path):
    def extractor(*_args, **_kwargs):
        return _complete_draft(), {"response_id": "unused"}

    with _client(monkeypatch, tmp_path, extractor) as client:
        for member_id, password in (("CindyTest", "incorrect"), ("Unknown", "incorrect")):
            response = client.post("/auth/login", json={"member_id": member_id, "password": password})
            assert response.status_code == 401
            assert response.json()["error"]["message"] == "账号或密码错误"


def test_receipt_edit_recalculates_shares_and_rejects_stale_version(monkeypatch, tmp_path: Path):
    def extractor(*_args, **_kwargs):
        return _complete_draft(), {"response_id": "edit-test"}

    with _client(monkeypatch, tmp_path, extractor) as client:
        _login(client)
        original = _submission(client).json()
        payload = {
            "version": original["version"], "receipt_date": "2026-12-01", "total_cents": 6000,
            "subtotal_cents": 5000,
            "payer_id": "AmyTest", "note": "edited note",
            "individual_charges": [{"member_id": "AmyTest", "amount_cents": 1000}],
            "remainder_member_ids": ["BenTest"],
        }
        assert client.post(f"/receipts/{original['receipt_id']}/preview", json=payload).json() == {"AmyTest": 1200, "BenTest": 4800}
        saved = client.put(f"/receipts/{original['receipt_id']}", json=payload)
        assert saved.status_code == 200
        assert saved.json()["subtotal_cents"] == 5000
        assert saved.json()["shares"] == {"AmyTest": 1200, "BenTest": 4800}
        assert saved.json()["version"] == original["version"] + 1
        assert client.put(f"/receipts/{original['receipt_id']}", json=payload).status_code == 409


def test_receipt_edit_can_save_incomplete_draft_before_confirmation(monkeypatch, tmp_path: Path):
    def extractor(*_args, **_kwargs):
        draft = _complete_draft()
        draft.needs_clarification = [Clarification(field="total_cents", reason="The total is unclear.")]
        return draft, {"response_id": "draft-edit"}

    with _client(monkeypatch, tmp_path, extractor) as client:
        _login(client)
        original = _submission(client).json()
        assert original["status"] == "pending"
        draft = client.put(f"/receipts/{original['receipt_id']}/draft", json={
            "version": original["version"], "receipt_date": None, "total_cents": None,
            "subtotal_cents": None,
            "payer_id": None, "note": "come back later", "individual_charges": [], "remainder_member_ids": [],
        })
        assert draft.status_code == 200
        assert draft.json()["status"] == "pending"
        assert {item["field"] for item in draft.json()["needs_clarification"]} >= {"total_cents", "payer_id"}


def test_receipt_edit_rejects_subtotal_above_paid_total(monkeypatch, tmp_path: Path):
    def extractor(*_args, **_kwargs):
        return _complete_draft(), {"response_id": "subtotal-validation"}

    with _client(monkeypatch, tmp_path, extractor) as client:
        _login(client)
        original = _submission(client).json()
        response = client.post(f"/receipts/{original['receipt_id']}/preview", json={
            "version": original["version"], "receipt_date": "2026-11-17", "total_cents": 6000,
            "subtotal_cents": 6001, "payer_id": "CindyTest", "note": "invalid subtotal",
            "individual_charges": [], "remainder_member_ids": ["AmyTest", "BenTest"],
        })
        assert response.status_code == 422
        assert response.json()["error"]["code"] == "invalid_receipt"


def test_receipt_confirmation_falls_back_to_created_date_and_allows_empty_subtotal(monkeypatch, tmp_path: Path):
    def extractor(*_args, **_kwargs):
        return _complete_draft(), {"response_id": "optional-fields"}

    with _client(monkeypatch, tmp_path, extractor) as client:
        _login(client)
        original = _submission(client).json()
        response = client.put(f"/receipts/{original['receipt_id']}", json={
            "version": original["version"], "receipt_date": None, "total_cents": 6000,
            "subtotal_cents": None, "payer_id": "CindyTest", "note": "no date or subtotal",
            "individual_charges": [], "remainder_member_ids": ["AmyTest", "BenTest"],
        })
        assert response.status_code == 200
        assert response.json()["receipt_date"]
        assert response.json()["subtotal_cents"] is None
        assert response.json()["shares"] == {"AmyTest": 3000, "BenTest": 3000}


def test_confirmed_receipt_cannot_be_saved_as_draft(monkeypatch, tmp_path: Path):
    def extractor(*_args, **_kwargs):
        return _complete_draft(), {"response_id": "state-test"}

    with _client(monkeypatch, tmp_path, extractor) as client:
        _login(client)
        original = _submission(client).json()
        response = client.put(f"/receipts/{original['receipt_id']}/draft", json={
            "version": original["version"], "receipt_date": None, "total_cents": None,
            "subtotal_cents": None,
            "payer_id": None, "note": "", "individual_charges": [], "remainder_member_ids": [],
        })
        assert response.status_code == 409
        assert response.json()["error"]["code"] == "receipt_state_conflict"


def test_receipt_list_is_paginated_summary_and_respects_participants(monkeypatch, tmp_path: Path):
    def extractor(*_args, **_kwargs):
        return _complete_draft(), {"response_id": "list-test"}

    with _client(monkeypatch, tmp_path, extractor) as client:
        _login(client)
        first = _submission(client).json()
        second = _submission(client, "0bd0c2a5-460a-432a-8cdd-a0d225738a74").json()
        response = client.get("/receipts?month=2026-11&status=confirmed&page=1&page_size=1")
        assert response.status_code == 200
        page = response.json()
        assert page["total"] == 2
        assert page["items"][0]["receipt_id"] == second["receipt_id"]
        assert set(page["items"][0]) == {"receipt_id", "status", "receipt_date", "total_cents", "payer_id", "payer_display_name", "note_summary", "updated_at", "clarification_count"}
        assert "photo_urls" not in page["items"][0]
        assert "shares" not in page["items"][0]

        client.post("/auth/logout")
        _login(client, "AmyTest")
        assert client.get("/receipts").json()["total"] == 2
        client.post("/auth/logout")
        _login(client, "DanTest")
        assert client.get("/receipts").json()["items"] == []


def test_pending_draft_is_visible_to_named_draft_participant(monkeypatch, tmp_path: Path):
    def extractor(*_args, **_kwargs):
        draft = _complete_draft()
        draft.needs_clarification = [Clarification(field="total_cents", reason="The total is unclear.")]
        return draft, {"response_id": "pending-participant"}

    with _client(monkeypatch, tmp_path, extractor) as client:
        _login(client)
        _submission(client)
        client.post("/auth/logout")
        _login(client, "AmyTest")
        page = client.get("/receipts?status=pending").json()
        assert page["total"] == 1
        assert page["items"][0]["status"] == "pending"
