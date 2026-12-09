from pathlib import Path
from types import SimpleNamespace

import pytest

from receipt_split.extractor import SYSTEM_PROMPT, extract_expense
from receipt_split.models import ExpenseDraft


def test_prompt_preserves_toronto_year_month_day_dates():
    assert "26/10/14" in SYSTEM_PROMPT
    assert "2026-10-14" in SYSTEM_PROMPT


@pytest.mark.parametrize("payer_id", [None, "BenTest"])
def test_extraction_passes_selected_payer_separately_from_note_and_uploader(monkeypatch, tmp_path: Path, payer_id):
    photo = tmp_path / "receipt.png"
    photo.write_bytes(b"\x89PNG\r\n\x1a\nreceipt")
    requests = []
    result = ExpenseDraft(payer_id=payer_id)

    def parse(**kwargs):
        requests.append(kwargs)
        return SimpleNamespace(output_parsed=result, to_json=lambda: '{"id":"test-response"}')

    monkeypatch.setattr("receipt_split.extractor.load_dotenv", lambda *_args, **_kwargs: None)
    monkeypatch.setattr("receipt_split.extractor.OpenAI", lambda: SimpleNamespace(responses=SimpleNamespace(parse=parse)))
    draft, raw = extract_expense(photo, "我和 BenTest 平分。", "AmyTest", ["AmyTest", "BenTest"], payer_id=payer_id)

    assert draft is result
    assert raw == {"id": "test-response"}
    messages = requests[0]["input"]
    system_text = messages[0]["content"][0]["text"]
    if payer_id is None:
        assert system_text == SYSTEM_PROMPT
    else:
        assert 'Selected payer ID supplied by the application: "BenTest"' in system_text
    user_text = messages[1]["content"][0]["text"]
    assert "Uploader ID: AmyTest\n" in user_text
    assert "Note: 我和 BenTest 平分。\n" in user_text
    assert len(messages[1]["content"]) == 2


def test_unknown_selected_payer_is_rejected_before_creating_api_client(monkeypatch, tmp_path: Path):
    photo = tmp_path / "receipt.png"
    photo.write_bytes(b"test")
    monkeypatch.setattr("receipt_split.extractor.OpenAI", lambda: pytest.fail("invalid input must not call the API"))
    with pytest.raises(ValueError, match="payer_id must be included in members"):
        extract_expense(photo, "平分", "AmyTest", ["AmyTest"], payer_id="Unknown")
