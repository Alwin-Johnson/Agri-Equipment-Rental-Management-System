"""Real Hindi voice notes through the real AI: Gemini, and Groq with Gemini switched off.

Calls the live APIs, so it is skipped unless you ask for it:
    PowerShell: $env:LIVE_AI_TESTS=1; uv run pytest tests/test_ai_hindi.py -v
    bash:       LIVE_AI_TESTS=1 uv run pytest tests/test_ai_hindi.py -v

The AI cache used here is a temporary folder that is deleted when the tests finish,
so every run asks the AI again instead of reusing old answers.
"""
import os
import shutil
import tempfile
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from ai import ai
from core.management.commands.seed_demo import seed_farmers, seed_fleet
from make_hindi_clips import CLIP_DIR, CLIPS

pytestmark = pytest.mark.skipif(
    not os.environ.get("LIVE_AI_TESTS"), reason="calls the real AI; set LIVE_AI_TESTS=1 to run",
)


@pytest.fixture(scope="module")
def cache_root():
    folder = Path(tempfile.mkdtemp(prefix="ai_cache_test_"))
    yield folder
    shutil.rmtree(folder)  # all tests done: throw the cache away


@pytest.fixture
def demo_data(db):
    # Villages and machine types are what the AI prompt is built from.
    seed_farmers()
    seed_fleet()


@pytest.mark.parametrize("provider", ["gemini", "groq"])
@pytest.mark.parametrize("clip", CLIPS, ids=[clip["file"] for clip in CLIPS])
def test_hindi_voice_note(demo_data, cache_root, monkeypatch, clip, provider):
    path = CLIP_DIR / clip["file"]
    if not path.exists():
        pytest.skip("clip missing: run uv run python tests/make_hindi_clips.py")

    # One cache folder per provider, so the Groq run can't reuse Gemini's answer.
    monkeypatch.setattr(ai, "CACHE_DIR", cache_root / provider)
    if provider == "groq":
        monkeypatch.setattr(ai, "ask_gemini", raise_error)

    draft = ai.voice_to_booking(path.read_bytes())
    print(provider, clip["file"], draft)

    assert draft["machine_type_code"] == clip["machine"]
    assert draft["area_unit"] == clip["unit"]
    if clip["area"] is None:
        assert draft["area_value"] is None
    else:
        assert draft["area_value"] == Decimal(clip["area"])
    if clip["village"] is None:
        assert draft["village_name"] is None
    else:
        assert (draft["village_name"] or "").lower() == clip["village"].lower()
    if clip["days_ahead"] is None:
        assert draft["preferred_from"] is None
    else:
        assert draft["preferred_from"] == date.today() + timedelta(days=clip["days_ahead"])
    assert draft["raw_message"]


def raise_error(*args, **kwargs):
    raise RuntimeError("Gemini switched off for this test, so Groq answers")
