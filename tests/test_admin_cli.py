from __future__ import annotations

import json
from pathlib import Path

from receipt_split.admin_cli import main
from receipt_split.auth import AuthStore
from receipt_split.ledger import Ledger
from receipt_split.ledger_cli import main as ledger_main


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
