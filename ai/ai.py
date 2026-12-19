"""Hindi voice note -> booking draft, hour-meter photo -> reading.

Public functions: voice_to_booking(audio) and read_hour_meter(photo).

Gemini is tried first; if it fails for any reason we try Groq.
If both fail we raise AIUnavailable and the bot falls back to buttons / a typed reading.
Each result is saved on disk by file hash, so the same file never costs a second API call.

Inputs are what Telegram sends: voice notes are always OGG, photos always JPEG.
These functions block on the network and read the database. From the async bot
call them as `await sync_to_async(voice_to_booking)(audio_bytes)`.
"""
import base64
import hashlib
import json
import logging
import os
from datetime import date
from decimal import Decimal, InvalidOperation

from django.conf import settings
from google import genai
from google.genai import types
from groq import Groq

from bookings.models import Booking
from core.models import MachineType, Village
from core.voice_aliases import split_aliases

log = logging.getLogger(__name__)

GEMINI_MODEL = "gemini-3.5-flash-lite"  
GROQ_STT_MODEL = "whisper-large-v3"
GROQ_MODEL = "qwen/qwen3.8-27b"

CACHE_DIR = settings.MEDIA_ROOT / "ai_cache"  # media/ is already gitignored
TIMEOUT_SECONDS = 30  # a judge is watching: fail over fast rather than hang


class AIUnavailable(Exception):
    """Both Gemini and Groq failed. Caller falls back to buttons / typed reading."""


# The JSON shape Gemini must answer in.
BOOKING_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "machine_type_code": {"type": "STRING", "nullable": True},
        "area_value": {"type": "NUMBER", "nullable": True},
        "area_unit": {"type": "STRING", "nullable": True},
        "village_name": {"type": "STRING", "nullable": True},
        "preferred_from": {"type": "STRING", "nullable": True},
        "preferred_to": {"type": "STRING", "nullable": True},
        "raw_message": {"type": "STRING"},
    },
    "required": [
        "machine_type_code", "area_value", "area_unit", "village_name",
        "preferred_from", "preferred_to", "raw_message",
    ],
}

METER_SCHEMA = {
    "type": "OBJECT",
    "properties": {"reading": {"type": "NUMBER", "nullable": True}},
    "required": ["reading"],
}

VOICE_PROMPT = """A farmer sent this voice note (Hindi or Hinglish) to book a farm machine.
Today is {today:%Y-%m-%d} ({today:%A}).

Return JSON with these keys:
- machine_type_code: one of these codes, or null if unclear:
{machines}
  Use the listed alternative names to recognize equipment. Return its canonical code.
  If the farmer mentions a task that is already finished, identify the equipment for the requested task.
- area_value, area_unit: the number and unit exactly as said; area_unit is "BIGHA" or "ACRE". Do not convert.
- village_name: the village if said, spelled like one of: {villages}. Otherwise null.
- preferred_from, preferred_to: YYYY-MM-DD. Resolve aaj, kal (= tomorrow), parson, weekdays and
  "agle hafte" relative to today. A single day means preferred_from = preferred_to.
- raw_message: what the farmer said, in Devanagari.
Use null for anything the farmer did not say. Never guess."""

# Whisper often mishears the land units in rural Hindi; seen in tests/test_ai_hindi.py.
GROQ_TRANSCRIPT_NOTE = """
You get a speech-to-text transcript of the voice note, not the audio, so words may be misspelt:
एकड़ can appear as हेकड, एकर or एकड (= ACRE); बीघा can appear as भीखा, बीगा or बिघा (= BIGHA)."""

METER_PROMPT = """This photo shows a tractor or harvester hour meter (engine hours).
Read the digits left to right. The LAST digit is tenths of an hour (often a red or white drum,
or after a decimal point): put a decimal point before it, do not add it again.
Example: drums 0 0 4 5 7 [3] mean 457.3. Leading zeros do not count.
Return JSON {"reading": number}. If the digits are not clearly readable, return {"reading": null}. Never guess."""


def voice_to_booking(audio):
    """Voice note -> dict of Booking fields, ready for A's booking service.

    Keys: machine_type_code, area_value (Decimal), area_unit, village_name,
    preferred_from / preferred_to (date), raw_message. Anything unclear is None,
    so the bot asks for it with buttons.
    """
    today = date.today()
    prompt = build_voice_prompt(today)
    # Dates and the editable catalog affect the meaning of the same recording.
    cache_key = "voice:" + hashlib.sha256(prompt.encode("utf-8")).hexdigest()

    result = read_cache(cache_key, audio)
    if result is None:
        try:
            result = ask_gemini(prompt, audio, "audio/ogg", BOOKING_SCHEMA)
        except Exception as error:
            log.warning("Gemini failed, trying Groq: %r", error)
            try:
                result = groq_voice(prompt, audio)
            except Exception as error:
                raise AIUnavailable(str(error)) from error
        save_cache(cache_key, audio, result)

    return clean_draft(result)


def read_hour_meter(photo):
    """Hour-meter photo -> Decimal reading, or None if unreadable (bot then asks for a typed reading)."""
    result = read_cache("meter", photo)
    if result is None:
        try:
            result = ask_gemini(METER_PROMPT, photo, "image/jpeg", METER_SCHEMA)
        except Exception as error:
            log.warning("Gemini failed, trying Groq: %r", error)
            try:
                result = groq_photo(photo)
            except Exception as error:
                raise AIUnavailable(str(error)) from error
        save_cache("meter", photo, result)

    reading = to_decimal(result.get("reading"))
    if reading is not None and reading >= 0:
        return reading
    return None


def build_voice_prompt(today):
    def with_aliases(label, aliases):
        names = split_aliases(aliases)
        return f"{label} (also called: {', '.join(names)})" if names else label

    machines = [f"  {with_aliases(f'{m.code}: {m.name}', m.voice_aliases)}" for m in MachineType.objects.all()]
    villages = [with_aliases(v.name, v.voice_aliases) for v in Village.objects.all()]
    return VOICE_PROMPT.format(today=today, machines="\n".join(machines), villages=", ".join(villages))


def clean_draft(data):
    """AI output is untrusted: keep only real machine codes, units, dates and positive areas."""
    draft = {
        "machine_type_code": None,
        "area_value": None,
        "area_unit": None,
        "village_name": data.get("village_name"),
        "preferred_from": None,
        "preferred_to": None,
        "raw_message": data.get("raw_message") or "",
    }

    code = data.get("machine_type_code")
    if isinstance(code, str) and code.strip():
        if MachineType.objects.filter(code=code).exists():
            draft["machine_type_code"] = code
        else:
            matches = [
                mt.code for mt in MachineType.objects.all()
                if code.strip().lower() in {alias.lower() for alias in split_aliases(mt.voice_aliases)}
            ]
            if len(matches) == 1:
                draft["machine_type_code"] = matches[0]

    if data.get("area_unit") in Booking.AreaUnit.values:
        draft["area_unit"] = data["area_unit"]

    area = to_decimal(data.get("area_value"))
    if area is not None and area > 0:
        draft["area_value"] = area

    for key in ["preferred_from", "preferred_to"]:
        try:
            draft[key] = date.fromisoformat(data.get(key))
        except (TypeError, ValueError):
            pass  # missing or not a date: stays None

    return draft


def to_decimal(value):
    """The AI may send a number as 12, 12.5 or "12". Anything that isn't a real number is None."""
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        return None
    if number.is_finite():
        return number
    return None


# ponytail: one JSON file per hash; a DB table if we ever need to query or expire them.
def cache_path(kind, data):
    digest = hashlib.sha256(kind.encode() + data).hexdigest()
    return CACHE_DIR / (digest + ".json")


def read_cache(kind, data):
    path = cache_path(kind, data)
    if path.exists():
        return json.loads(path.read_text("utf-8"))
    return None


def save_cache(kind, data, result):
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cache_path(kind, data).write_text(json.dumps(result, ensure_ascii=False), "utf-8")


def ask_gemini(prompt, data, mime_type, schema):
    client = genai.Client(
        api_key=os.environ["GEMINI_API_KEY"].strip(),  # a stray space in .env breaks the request
        http_options=types.HttpOptions(timeout=TIMEOUT_SECONDS * 1000),
    )
    response = client.models.generate_content(
        model=GEMINI_MODEL,
        contents=[types.Part.from_bytes(data=data, mime_type=mime_type), prompt],
        config=types.GenerateContentConfig(
            response_mime_type="application/json", response_schema=schema, temperature=0,
        ),
    )
    return json.loads(response.text)


def groq_client():
    return Groq(api_key=os.environ["GROQ_API_KEY"].strip(), timeout=TIMEOUT_SECONDS, max_retries=1)


def groq_voice(prompt, audio):
    client = groq_client()
    transcript = client.audio.transcriptions.create(
        file=("voice.ogg", audio), model=GROQ_STT_MODEL, language="hi",
    ).text
    response = client.chat.completions.create(
        model=GROQ_MODEL,
        temperature=0,
        response_format={"type": "json_object"},
        messages=[
            {"role": "system", "content": prompt + GROQ_TRANSCRIPT_NOTE},
            {"role": "user", "content": transcript},
        ],
    )
    result = json.loads(response.choices[0].message.content)
    result["raw_message"] = transcript  # keep Whisper's words, not the LLM's retelling
    return result


def groq_photo(photo):
    data_url = "data:image/jpeg;base64," + base64.b64encode(photo).decode()
    response = groq_client().chat.completions.create(
        model=GROQ_MODEL,
        temperature=0,
        response_format={"type": "json_object"},
        messages=[{"role": "user", "content": [
            {"type": "text", "text": METER_PROMPT},
            {"type": "image_url", "image_url": {"url": data_url}},
        ]}],
    )
    return json.loads(response.choices[0].message.content)
