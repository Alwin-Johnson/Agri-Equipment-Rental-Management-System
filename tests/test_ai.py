from decimal import Decimal
from unittest.mock import patch

import pytest

from ai import ai


@pytest.fixture(autouse=True)
def cache_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(ai, "CACHE_DIR", tmp_path)


def test_meter_falls_back_to_groq_then_serves_from_cache():
    with patch.object(ai, "ask_gemini", side_effect=RuntimeError("429")) as gemini, \
         patch.object(ai, "groq_photo", return_value={"reading": 1234.5}) as groq:
        assert ai.read_hour_meter(b"photo") == Decimal("1234.5")
        assert ai.read_hour_meter(b"photo") == Decimal("1234.5")
    assert gemini.call_count == 1 and groq.call_count == 1  # second call never left the laptop


def test_both_fail_raises_and_caches_nothing():
    with patch.object(ai, "ask_gemini", side_effect=RuntimeError("down")), \
         patch.object(ai, "groq_photo", side_effect=RuntimeError("down")):
        with pytest.raises(ai.AIUnavailable):
            ai.read_hour_meter(b"photo")
    with patch.object(ai, "ask_gemini", return_value={"reading": 7.0}):
        assert ai.read_hour_meter(b"photo") == Decimal("7.0")


def test_voice_draft_keeps_real_values_and_drops_made_up_ones(machine_type, village):
    machine_type.voice_aliases = "बोनी मशीन"
    machine_type.save(update_fields=["voice_aliases"])
    village.voice_aliases = "स्थानीय नाम"
    village.save(update_fields=["voice_aliases"])
    gemini_says = {
        "machine_type_code": "बोनी मशीन", "area_value": "12", "area_unit": "BIGHA",
        "village_name": "Simrol", "preferred_from": "2026-12-20", "preferred_to": "kal",
        "raw_message": "कल मेरे 12 बीघा में सीड ड्रिल चाहिए",
    }
    with patch.object(ai, "ask_gemini", return_value=gemini_says) as gemini:
        draft = ai.voice_to_booking(b"voice")
    assert "बोनी मशीन" in gemini.call_args.args[0]
    assert "स्थानीय नाम" in gemini.call_args.args[0]
    assert draft["machine_type_code"] == "seed-drill"
    assert draft["area_value"] == Decimal("12") and draft["area_unit"] == "BIGHA"
    assert str(draft["preferred_from"]) == "2026-12-20" and draft["preferred_to"] is None

    made_up = dict(gemini_says)
    made_up["machine_type_code"] = "jet-ski"
    made_up["area_unit"] = "HECTARE"
    made_up["area_value"] = "baarah"
    with patch.object(ai, "ask_gemini", return_value=made_up):
        draft = ai.voice_to_booking(b"other voice")
    assert draft["machine_type_code"] is None and draft["area_unit"] is None
    assert draft["area_value"] is None
