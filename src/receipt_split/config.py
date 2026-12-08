"""Deployment paths shared by web and command-line entry points."""

import os
from pathlib import Path


def data_dir() -> Path:
    return Path(os.environ.get("RECEIPT_SPLIT_DATA_DIR", "data"))


def database_path() -> Path:
    return Path(os.environ.get("RECEIPT_SPLIT_DB_PATH", data_dir() / "ledger.sqlite"))
