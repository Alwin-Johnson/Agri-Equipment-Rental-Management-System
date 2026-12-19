"""Real Hindi voice notes through the real AI: Gemini, and Groq with Gemini switched off.

The voice notes in tests/hindi_clips/ are rural Malwa-style Hindi ("chaiye", "riyo hoon",
"mhaare"), the way a farmer near Indore talks. They were recorded once with a text-to-speech
voice and saved as Telegram-style OGG, so these tests need no speech service of their own.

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

CLIP_DIR = Path(__file__).parent / "hindi_clips"

# Each clip: what the farmer says, and what voice_to_booking must get out of it.
# days_ahead: 1 = kal (tomorrow), 2 = parson, None = no date said.
CLIPS = [
    {
        "file": "rotavator_kal_simrol.ogg",
        "text": "राम राम भाई साब। म्हारे को कल बारह बीघा खेत में रोटावेटर चइये, सिमरोल से बोल रियो हूँ।",
        "machine": "tractor", "area": "12", "unit": "BIGHA", "village": "Simrol", "days_ahead": 1,
    },
    {
        "file": "seed_drill_parson.ogg",
        "text": "भैया परसों साढ़े तीन एकड़ में बुवाई करनी है, सीड ड्रिल भिजवा दो।",
        "machine": "seed-drill", "area": "3.5", "unit": "ACRE", "village": None, "days_ahead": 2,
    },
    {
        "file": "harvester_kampel.ogg",
        "text": "हार्वेस्टर चइये गेहूँ की कटाई के वास्ते, बीस बीघा है, कम्पेल गाँव में।",
        "machine": "combine", "area": "20", "unit": "BIGHA", "village": "Kampel", "days_ahead": None,
    },
    {
        "file": "straw_reaper_dudhiya.ogg",
        "text": "कटाई हो गई है, अब भूसा बनाने वाली मशीन चइये। आठ एकड़ है, दूधिया से हूँ।",
        "machine": "straw-reaper", "area": "8", "unit": "ACRE", "village": "Dudhiya", "days_ahead": None,
    },
    {
        "file": "no_details.ogg",
        "text": "हाँ जी नमस्ते, मशीन के बारे में पूछना था, बाद में फोन करता हूँ।",
        "machine": None, "area": None, "unit": None, "village": None, "days_ahead": None,
    },
]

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
