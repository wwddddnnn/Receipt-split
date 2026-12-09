from __future__ import annotations

import json
from pathlib import Path

import pytest

from receipt_split.admin_cli import main
from receipt_split.auth import AuthStore
from receipt_split.ledger import Ledger, ReceiptPhoto, ReceiptProvenance
from receipt_split.ledger_cli import main as ledger_main
from receipt_split.models import Clarification, ExpenseDraft, IndividualCharge


def test_provision_uses_web_database_environment(monkeypatch, tmp_path: Path):
    database_path = tmp_path / "data" / "ledger.sqlite"
    database_path.parent.mkdir()
    with Ledger(database_path) as ledger:
        ledger.seed_members(["CindyTest"])
    monkeypatch.setenv("RECEIPT_SPLIT_DB_PATH", str(database_path))
    monkeypatch.setattr("receipt_split.admin_cli.getpass", lambda _: "a-safe-password")

    assert main(["provision", "--member-id", "CindyTest", "--display-name", "Cindy"]) == 0

    with AuthStore(database_path) as store:
        assert store.authenticate("CindyTest", "a-safe-password") is not None


def test_provision_initializes_database_and_ledger_commands_share_data_dir(monkeypatch, tmp_path: Path, capsys):
    data_root = tmp_path / "new-data"
    monkeypatch.delenv("RECEIPT_SPLIT_DB_PATH", raising=False)
    monkeypatch.setenv("RECEIPT_SPLIT_DATA_DIR", str(data_root))
    monkeypatch.setattr("receipt_split.admin_cli.getpass", lambda _: "a-safe-password")

    assert main(["provision", "--member-id", "NewMember", "--display-name", "新成员"]) == 0
    with AuthStore(data_root / "ledger.sqlite") as store:
        assert store.authenticate("NewMember", "a-safe-password").display_name == "新成员"
        assert len(store.members()) == 1

    capsys.readouterr()
    assert ledger_main(["monthly", "2026-11"]) == 0
    assert json.loads(capsys.readouterr().out)["balances_cents"] == {"NewMember": 0}


def test_delete_member_removes_only_their_account_and_sessions(monkeypatch, tmp_path: Path, capsys):
    database = tmp_path / "ledger.sqlite"
    with Ledger(database) as ledger:
        ledger.seed_members(["Target", "Other"])
    with AuthStore(database) as store:
        target_token = store.create_session("Target")
        other_token = store.create_session("Other")
    monkeypatch.setenv("RECEIPT_SPLIT_DB_PATH", str(database))
    monkeypatch.setattr("receipt_split.admin_cli.getpass", lambda _: pytest.fail("delete must not prompt for passwords"))

    assert main(["delete", "--member-id", "Target"]) == 0
    assert "Deleted member Target" in capsys.readouterr().out
    with AuthStore(database) as store:
        assert [item.member_id for item in store.members()] == ["Other"]
        assert store.session_member(target_token) is None
        assert store.session_member(other_token).member_id == "Other"
        assert store.connection.execute("SELECT COUNT(*) FROM sessions WHERE member_id = 'Target'").fetchone()[0] == 0


@pytest.mark.parametrize("reference", ["payer_id", "uploader_id", "created_by", "updated_by", "share", "draft_remainder", "draft_charge"])
def test_delete_refuses_receipt_references_and_preserves_sessions(monkeypatch, tmp_path: Path, capsys, reference):
    database = tmp_path / "ledger.sqlite"
    draft = ExpenseDraft(receipt_date="2026-12-01", total_cents=100, subtotal_cents=100,
                         payer_id="Owner", remainder_member_ids=["Owner"])
    uploader = "Owner"
    if reference == "payer_id":
        draft.payer_id = "Target"
    elif reference == "uploader_id":
        uploader = "Target"
    elif reference in {"share", "draft_remainder"}:
        draft.remainder_member_ids = ["Target"]
    elif reference == "draft_charge":
        draft.individual_charges = [IndividualCharge(member_id="Target", amount_cents=100)]
        draft.remainder_member_ids = []
    if reference.startswith("draft_"):
        draft.needs_clarification = [Clarification(field="total_cents", reason="check amount")]

    with Ledger(database) as ledger:
        ledger.seed_members(["Target", "Owner"])
        receipt = ledger.confirm_receipt(draft, note="test", submission_id="test", provenance=ReceiptProvenance(
            uploader_id=uploader, photos=[ReceiptPhoto(image_bytes=b"test", mime_type="image/png")],
            raw_model_response={}, extractor_model="test", prompt_version="test",
        ))
        if reference in {"created_by", "updated_by"}:
            ledger.connection.execute(f"UPDATE receipts SET {reference} = ? WHERE receipt_id = ?", ("Target", receipt.receipt_id))
            ledger.connection.commit()
    with AuthStore(database) as store:
        token = store.create_session("Target")
    monkeypatch.setattr("receipt_split.admin_cli.getpass", lambda _: pytest.fail("delete must not prompt for passwords"))

    with pytest.raises(SystemExit, match="2"):
        main(["delete", "--database", str(database), "--member-id", "Target"])
    assert "member is referenced by receipts" in capsys.readouterr().err
    with AuthStore(database) as store:
        assert store.session_member(token).member_id == "Target"
        assert {item.member_id for item in store.members()} == {"Owner", "Target"}
        assert store.connection.execute("SELECT COUNT(*) FROM receipts").fetchone()[0] == 1


def test_delete_reports_missing_member(tmp_path: Path, capsys):
    database = tmp_path / "ledger.sqlite"
    with Ledger(database):
        pass
    with pytest.raises(SystemExit, match="2"):
        main(["delete", "--database", str(database), "--member-id", "Unknown"])
    assert "member does not exist" in capsys.readouterr().err


def test_delete_does_not_create_missing_database(tmp_path: Path, capsys):
    database = tmp_path / "missing.sqlite"
    with pytest.raises(SystemExit, match="2"):
        main(["delete", "--database", str(database), "--member-id", "Unknown"])
    assert "database does not exist" in capsys.readouterr().err
    assert not database.exists()
