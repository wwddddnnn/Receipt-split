"""Maintainer-only commands for member accounts."""

from __future__ import annotations

import argparse
from getpass import getpass
from pathlib import Path

from .auth import AuthStore
from .config import database_path
from .ledger import Ledger


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Maintain receipt-split member accounts.")
    subparsers = parser.add_subparsers(dest="command", required=True)
    provision = subparsers.add_parser("provision", help="create or update a member login")
    provision.add_argument("--database", type=Path, default=database_path())
    provision.add_argument("--member-id", required=True)
    provision.add_argument("--display-name", required=True)
    reset = subparsers.add_parser("reset-password", help="reset an existing member password")
    reset.add_argument("--database", type=Path, default=database_path())
    reset.add_argument("--member-id", required=True)
    delete = subparsers.add_parser("delete", help="delete a member with no receipt references and their sessions")
    delete.add_argument("--database", type=Path, default=database_path())
    delete.add_argument("--member-id", required=True)
    args = parser.parse_args(argv)
    if args.command == "delete":
        if not args.database.is_file():
            parser.error("database does not exist")
    else:
        password = getpass("Password: ")
        confirmation = getpass("Confirm password: ")
        if password != confirmation:
            parser.error("passwords do not match")
    try:
        args.database.parent.mkdir(parents=True, exist_ok=True)
        with Ledger(args.database):
            pass
        with AuthStore(args.database) as store:
            if args.command == "provision":
                store.provision_member(args.member_id, args.display_name, password)
            elif args.command == "reset-password":
                store.reset_password(args.member_id, password)
            else:
                store.delete_member(args.member_id)
    except ValueError as error:
        parser.error(str(error))
    if args.command == "delete":
        print(f"Deleted member {args.member_id}.")
    else:
        print(f"Updated credentials for {args.member_id}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
