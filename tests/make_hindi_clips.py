"""Make Hindi test voice notes with ElevenLabs: uv run python tests/make_hindi_clips.py

The texts are rural Malwa-style Hindi, the way a farmer near Indore talks on the phone
("chaiye", "riyo hoon", "mhaare"). tests/test_ai_hindi.py sends them through the AI.

Needs ELEVENLABS_API_KEY in .env and ffmpeg. A clip already on disk is skipped, so credits
are spent only once; delete a clip to make it again. The clips are committed, so the
tests run without an ElevenLabs key.
"""
import json
import os
import subprocess
import urllib.error
import urllib.request
from pathlib import Path

import environ

CLIP_DIR = Path(__file__).parent / "hindi_clips"
FALLBACK_VOICE = "JBFqnCBsd6RMkjVDRZzb"  # ElevenLabs premade voice, used if we can't list voices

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


def pick_voice(key):
    """Prefer a Hindi or Indian voice from the account; any voice can speak Hindi with multilingual v2."""
    request = urllib.request.Request("https://api.elevenlabs.io/v1/voices", headers={"xi-api-key": key})
    try:
        voices = json.load(urllib.request.urlopen(request))["voices"]
    except urllib.error.HTTPError:
        return FALLBACK_VOICE, "premade fallback"
    for voice in voices:
        description = (voice["name"] + json.dumps(voice.get("labels") or {})).lower()
        if "hindi" in description or "indian" in description:
            return voice["voice_id"], voice["name"]
    return voices[0]["voice_id"], voices[0]["name"]


def speak(key, voice_id, text):
    request = urllib.request.Request(
        f"https://api.elevenlabs.io/v1/text-to-speech/{voice_id}?output_format=mp3_44100_128",
        data=json.dumps({"text": text, "model_id": "eleven_multilingual_v2"}).encode(),
        headers={"xi-api-key": key, "Content-Type": "application/json"},
    )
    return urllib.request.urlopen(request).read()


def save_as_telegram_voice(mp3, path):
    # Telegram voice notes are OGG/Opus, mono, 48 kHz: make ours the same.
    subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-y", "-i", "pipe:0",
         "-ac", "1", "-ar", "48000", "-c:a", "libopus", "-b:a", "32k", str(path)],
        input=mp3, check=True,
    )


def main():
    environ.Env.read_env(Path(__file__).parent.parent / ".env")
    key = os.environ.get("ELEVENLABS_API_KEY")
    if not key:
        raise SystemExit("Add ELEVENLABS_API_KEY to .env first.")

    CLIP_DIR.mkdir(exist_ok=True)
    voice_id, voice_name = pick_voice(key)
    print("voice:", voice_name)
    for clip in CLIPS:
        path = CLIP_DIR / clip["file"]
        if path.exists():
            print("skip (already made):", path.name)
            continue
        save_as_telegram_voice(speak(key, voice_id, clip["text"]), path)
        print("made:", path.name)


if __name__ == "__main__":
    main()
