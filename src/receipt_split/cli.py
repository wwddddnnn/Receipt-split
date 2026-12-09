"""Command-line interface for phase-one model extraction and evaluation."""

from __future__ import annotations

import argparse
from datetime import UTC, datetime
import json
from pathlib import Path
import sqlite3
import sys
import time
import uuid
from typing import Any

from pydantic import ValidationError

from .auth import AuthStore
from .config import database_path
from .extractor import DEFAULT_MODEL, PROMPT_VERSION, extract_expense
from .models import ExpenseDraft


def _json_default(value: Any) -> Any:
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    if hasattr(value, "to_json"):
        return json.loads(value.to_json())
    raise TypeError(f"not JSON serializable: {type(value).__name__}")


def _write_json(path: Path, value: Any) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, default=_json_default) + "\n")


def _run_dir(root: Path) -> Path:
    run_id = f"{datetime.now(UTC):%Y%m%dT%H%M%SZ}-{uuid.uuid4().hex[:8]}"
    directory = root / run_id
    directory.mkdir(parents=True, exist_ok=False)
    return directory


def _output_dir(runs_dir: Path, requested_dir: Path | None) -> Path:
    """Create one immutable output directory for a CLI run."""
    if requested_dir is None:
        return _run_dir(runs_dir)
    requested_dir.mkdir(parents=True, exist_ok=False)
    return requested_dir


def _evaluate(actual: Any, expected: Any, path: str = "") -> list[dict[str, Any]]:
    differences: list[dict[str, Any]] = []
    if isinstance(expected, dict):
        if not isinstance(actual, dict):
            return [{"field": path or "$", "expected": expected, "actual": actual}]
        for key, expected_value in expected.items():
            child_path = f"{path}.{key}" if path else key
            if key not in actual:
                differences.append({"field": child_path, "expected": expected_value, "actual": "<missing>"})
            else:
                differences.extend(_evaluate(actual[key], expected_value, child_path))
    elif isinstance(expected, list):
        if path == "individual_charges" and isinstance(actual, list):
            expected = sorted(
                expected,
                key=lambda charge: (charge.get("member_id", ""), charge.get("amount_cents", 0)),
            )
            actual = sorted(
                actual,
                key=lambda charge: (charge.get("member_id", ""), charge.get("amount_cents", 0)),
            )
        elif path == "remainder_member_ids" and isinstance(actual, list):
            expected = sorted(expected, key=lambda value: json.dumps(value, ensure_ascii=False, sort_keys=True))
            actual = sorted(actual, key=lambda value: json.dumps(value, ensure_ascii=False, sort_keys=True))
        elif path == "needs_clarification" and isinstance(actual, list):
            expected = sorted(
                clarification.get("field", "") for clarification in expected
            )
            actual = sorted(
                clarification.get("field", "") for clarification in actual
            )
        if actual != expected:
            differences.append({"field": path, "expected": expected, "actual": actual})
    elif actual != expected:
        differences.append({"field": path, "expected": expected, "actual": actual})
    return differences


def _parse_members(raw: str) -> list[str]:
    members = [member.strip() for member in raw.split(",") if member.strip()]
    if not members:
        raise argparse.ArgumentTypeError("provide at least one member ID")
    return members


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Extract an editable receipt expense draft.")
    parser.add_argument("photo", type=Path, nargs="?", help="local JPG or PNG receipt")
    parser.add_argument(
        "--photo",
        dest="extra_photos",
        type=Path,
        action="append",
        default=[],
        help="receipt image; repeat for a multi-image receipt",
    )
    parser.add_argument("--note", required=True, help="split instruction shown with the receipt")
    parser.add_argument("--uploader", required=True, help="uploader/member ID used for 'I/me'")
    parser.add_argument("--payer", help="selected payer/member ID; overrides payer statements in the note")
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--database", type=Path, help="read members from this ledger (default: the web database)")
    source.add_argument("--members", type=_parse_members, help="explicit comma-separated fixture IDs for standalone extraction/evaluation")
    parser.add_argument("--model", default=DEFAULT_MODEL, help=f"vision model (default: {DEFAULT_MODEL})")
    parser.add_argument(
        "--runs-dir",
        type=Path,
        default=Path("runs"),
        help="parent directory for timestamped standalone runs",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        help="exact empty output directory (used by pytest live-case evaluations)",
    )
    parser.add_argument("--expected", type=Path, help="optional expected draft JSON used only for evaluation")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    photos = ([args.photo] if args.photo is not None else []) + args.extra_photos
    if not photos:
        parser.error("provide a receipt image as a positional argument or with --photo")
    if args.members is None:
        member_database = args.database or database_path()
        if not member_database.is_file():
            parser.error("the database does not exist; provision members with receipt-split-admin")
        try:
            with AuthStore(member_database) as store:
                args.members = [member.member_id for member in store.members()]
        except sqlite3.Error as error:
            parser.error(f"could not read members from the database: {error}")
        if not args.members:
            parser.error("the database has no active members; provision members with receipt-split-admin")
        if args.uploader not in args.members:
            parser.error("uploader must be an active member in the database")
    if args.payer is not None and args.payer not in args.members:
        parser.error("payer must be included in members")
    artifacts = _output_dir(args.runs_dir, args.output_dir)
    metadata = {
        "started_at": datetime.now(UTC).isoformat(),
        "photos": [str(photo) for photo in photos],
        "note": args.note,
        "uploader_id": args.uploader,
        "selected_payer_id": args.payer,
        "members": args.members,
        "model": args.model,
        "prompt_version": PROMPT_VERSION,
    }
    _write_json(artifacts / "run.json", metadata)
    started = time.perf_counter()
    try:
        draft, raw_response = extract_expense(
            photos, args.note, args.uploader, args.members, model=args.model, payer_id=args.payer
        )
    except Exception as error:
        elapsed_ms = round((time.perf_counter() - started) * 1000)
        _write_json(artifacts / "error.json", {"error_type": type(error).__name__, "message": str(error), "elapsed_ms": elapsed_ms})
        print(f"Extraction failed; diagnostic artifact: {artifacts.resolve()}", file=sys.stderr)
        return 1

    elapsed_ms = round((time.perf_counter() - started) * 1000)
    _write_json(artifacts / "raw_response.json", raw_response)
    _write_json(artifacts / "draft.json", draft.model_dump(mode="json"))
    _write_json(artifacts / "timing.json", {"elapsed_ms": elapsed_ms, "model": args.model, "prompt_version": PROMPT_VERSION})
    print(json.dumps(draft.model_dump(mode="json"), ensure_ascii=False, indent=2))
    print(f"Artifacts: {artifacts.resolve()}", file=sys.stderr)

    if args.expected:
        try:
            expected = json.loads(args.expected.read_text())
            ExpenseDraft.model_validate(expected)
        except (OSError, json.JSONDecodeError, ValidationError) as error:
            print(f"Invalid expected-answer file: {error}", file=sys.stderr)
            return 2
        differences = _evaluate(draft.model_dump(mode="json"), expected)
        report = {"passed": not differences, "differences": differences}
        _write_json(artifacts / "evaluation.json", report)
        if differences:
            print("Evaluation failed; see evaluation.json", file=sys.stderr)
            return 3
        print("Evaluation passed.", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
