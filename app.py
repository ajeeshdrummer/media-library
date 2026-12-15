"""AJ Library - a single-file Flask app for Vercel.

Public page: type or paste text, pick a language and a voice, press Play to hear it.
Text is translated into the chosen language, then spoken with a Gemini TTS voice.
Audio is returned in the HTTP response (base64 in JSON), so nothing is stored.
Admin page at /admin turns each public option on or off and edits the text,
colours, contact details and the daily limit.

Environment variables:
  GEMINI_API_KEY    required - your Google AI Studio API key
  ADMIN_PASSWORD    required for /admin - the password for the admin page
  APP_SETTINGS      optional - JSON settings that survive restarts (see the admin page)
  TEXT_MODEL        optional - default gemini-3.8-flash
  TTS_MODEL         optional - default gemini-3.8-flash-tts
  GEMINI_API_BASE   optional - default https://generativelanguage.googleapis.com/v1beta
"""

import base64
import calendar
import email.utils
import hashlib
import hmac
import io
import json
import os
import re
import time
import threading
import queue
import urllib.error
import urllib.request
import urllib.parse
import concurrent.futures
import xml.etree.ElementTree as ET
from html import escape as html_escape
from html import unescape as html_unescape
import wave

from flask import Flask, Response, redirect, request, session, url_for

APP_TITLE = "AJ Library"
# The one place the public address lives. Change SITE_URL here, or set it in Vercel, and
# the canonical links, the Open Graph tags, robots.txt and sitemap.xml all follow.
SITE_URL = (os.environ.get("SITE_URL") or "https://media-library-flax.vercel.app").rstrip("/")

MAX_CHARS = 1000
MAX_BODY_BYTES = 20000

API_BASE = (os.environ.get("GEMINI_API_BASE") or "https://generativelanguage.googleapis.com/v1beta").rstrip("/")
TEXT_MODEL = (os.environ.get("TEXT_MODEL") or "gemini-3.8-flash").strip()
# Flash-Lite TTS first: Google's free tier counts requests, not minutes of audio, and Lite
# allows far more requests a day than Flash. Flash is the fallback if Lite is unavailable.
TTS_MODEL = (os.environ.get("TTS_MODEL") or "gemini-3.8-flash-lite-tts").strip()

SETTINGS_PATH = os.environ.get("SETTINGS_PATH") or "/tmp/aj_tts_settings.json"
USAGE_PATH = os.environ.get("USAGE_PATH") or "/tmp/aj_tts_usage.json"
DAY_OFFSET = 5 * 3600 + 1800  # the counter rolls over at midnight in India

LANGUAGES = [
    ("en-IN", "English", "lang_en"),
    ("ml-IN", "Malayalam", "lang_ml"),
    ("ta-IN", "Tamil", "lang_ta"),
    ("kn-IN", "Kannada", "lang_kn"),
    ("te-IN", "Telugu", "lang_te"),
    ("hi-IN", "Hindi", "lang_hi"),
]

# The 30 prebuilt Gemini TTS voices. Name, then how Google describes it.
VOICES = [
    ("Achernar", "Female, soft"),
    ("Achird", "Male, friendly"),
    ("Algenib", "Male, gravelly"),
    ("Algieba", "Male, smooth"),
    ("Alnilam", "Male, firm"),
    ("Aoede", "Female, breezy"),
    ("Autonoe", "Female, bright"),
    ("Callirrhoe", "Female, easy-going"),
    ("Charon", "Male, informative"),
    ("Despina", "Female, smooth"),
    ("Enceladus", "Male, breathy"),
    ("Erinome", "Female, clear"),
    ("Fenrir", "Male, excitable"),
    ("Gacrux", "Female, mature"),
    ("Iapetus", "Male, clear"),
    ("Kore", "Female, firm"),
    ("Laomedeia", "Female, upbeat"),
    ("Leda", "Female, youthful"),
    ("Orus", "Male, firm"),
    ("Pulcherrima", "Female, forward"),
    ("Puck", "Male, upbeat"),
    ("Rasalgethi", "Male, informative"),
    ("Sadachbia", "Male, lively"),
    ("Sadaltager", "Male, knowledgeable"),
    ("Schedar", "Male, even"),
    ("Sulafat", "Female, warm"),
    ("Umbriel", "Male, easy-going"),
    ("Vindemiatrix", "Female, gentle"),
    ("Zephyr", "Female, bright"),
    ("Zubenelgenubi", "Male, casual"),
]

VOICE_NAMES = [v[0] for v in VOICES]
LANG_NAMES = [l[1] for l in LANGUAGES]
LANG_CODES = [l[0] for l in LANGUAGES]

DEFAULT_SETTINGS = {
    "site_open": True,
    "site_name": "AJ Library",
    "welcome": "Type or paste any text, choose a language and a voice, then press Play to hear it.",
    "closed_message": "This site is being updated. Please come back soon.",
    "show_banner": False,
    "banner_text": "",
    "show_language": True,
    "show_voice": True,
    "show_play": True,
    "show_download": True,
    "show_donate": False,
    "lang_en": True,
    "lang_ml": True,
    "lang_ta": True,
    "lang_kn": True,
    "lang_te": True,
    "lang_hi": True,
    "default_language": "en-IN",
    "default_voice": "Achird",
    "play_color": "#FFD400",
    "download_color": "#FF3B30",
    "daily_cap": 0,
    "instagram": "",
    "telegram": "",
    "feedback_number": "+919633997151",
    "jamendo_client_id": "",
    "mail": "ajeeshdrummer@gmail.com",
    "donate_label": "Donate",
    "donate_note": "If this app helps you, you can support it here.",
    "donate_url": "",
    "show_engine": True,
    "engine_device": True,
    "engine_gemini": True,
    "engine_free": True,
    "engine_eleven": False,
    "engine_microsoft": True,
    "azure_key": "",
    "azure_region": "",
    "default_engine": "device",
    "eleven_key": "",
    "eleven_model": "eleven_multilingual_v2",
    "eleven_voice": "",
    "show_projects": True,
    "show_tone": True,
    "projects": [
        {
            "id": "photobot",
            "title": "Image Describer on Telegram",
            "description": "Send a photo and hear what is in it.",
            "url": "https://t.me/aj_photo_describer_bot",
            "label": "Open on Telegram",
            "on": True,
        }
    ],
}

SWITCH_GROUPS = [
    ("Site", [("site_open", "Site is open"), ("show_banner", "Announcement banner")]),
    (
        "What visitors see",
        [
            ("show_language", "Language select"),
            ("show_voice", "Voice select"),
            ("show_play", "Play button"),
            ("show_download", "Download button"),

            ("show_projects", "My Projects page"),
            ("show_tone", "Tone page"),
            ("show_engine", "Engine selector"),
        ],
    ),
    (
        "Speech engines",
        [
            ("engine_device", "The device's own voices (free, no limit)"),
            ("engine_gemini", "Gemini voices"),
            ("engine_free", "Free voices, no key"),
            ("engine_eleven", "ElevenLabs voices"),
            ("engine_microsoft", "Microsoft Edge voices (no key needed)"),
        ],
    ),
    (
        "Languages shown to visitors",
        [
            ("lang_en", "English"),
            ("lang_ml", "Malayalam"),
            ("lang_ta", "Tamil"),
            ("lang_kn", "Kannada"),
            ("lang_te", "Telugu"),
            ("lang_hi", "Hindi"),
        ],
    ),
]

TEXT_FIELDS = [
    ("closed_message", "Message when the site is off", "Shown when the Site is open switch is off"),
    ("banner_text", "Announcement text", "Shown in a bar at the top when the banner switch is on"),
    ("default_language", "Default language", "One of: " + ", ".join(LANG_CODES)),
    ("default_voice", "Default voice", "A voice name such as Achird or Kore"),
    ("play_color", "Play button colour", "A colour code such as #FFD400 for yellow"),
    ("download_color", "Download button colour", "A colour code such as #FF3B30 for red"),
    ("daily_cap", "Speeches allowed per day", "A whole number, or 0 for no limit"),
    ("default_engine", "Default engine", "One of: device, gemini, free, eleven"),
    ("eleven_key", "ElevenLabs API key", "Leave blank to keep ElevenLabs switched off"),
    ("azure_key", "Azure Speech key (not needed for Edge voices)", "Leave blank. Only for a paid Azure Speech resource."),
    ("azure_region", "Azure Speech region (not needed for Edge voices)", "Leave blank. Only for a paid Azure Speech resource."),
    ("eleven_model", "ElevenLabs model", "eleven_multilingual_v2 or eleven_turbo_v2_5"),
    ("eleven_voice", "ElevenLabs voice ID", "The voice ID from your ElevenLabs account"),
    ("jamendo_client_id", "Jamendo client ID", "Leave blank to hide Jamendo. Openverse does not need a client ID."),
    ("feedback_number", "Feedback WhatsApp number", "Public destination. Enter the number with country code only after approving its publication."),
    ("donate_label", "Donate button text", "Text on the donate button"),
    ("donate_note", "Donate note", "One line shown above the donate button"),
    ("donate_url", "Donate link", "Payment or support link. Leave blank to hide the button."),
]

SWITCH_KEYS = [item for _group, items in SWITCH_GROUPS for item in items]
TEXT_KEYS = [(key, label) for key, label, _hint in TEXT_FIELDS]
TEXT_HINTS = dict((key, hint) for key, _label, hint in TEXT_FIELDS)


def clean_secret(raw):
    """Tidy a value pasted from a phone keyboard.

    Strips stray spaces, quotes, backticks and a leading NAME= from things like
    "GEMINI_API_KEY=AIza...", which is how a pasted env value often arrives.
    """
    if not raw:
        return ""
    value = str(raw).replace("\ufeff", "").strip()
    if "=" in value and value.split("=", 1)[0].strip().upper().endswith(("KEY", "TOKEN", "PASSWORD", "SECRET")):
        value = value.split("=", 1)[1]
    for bad in ('"', "'", "`", "\u201c", "\u201d", "\u2018", "\u2019"):
        value = value.replace(bad, "")
    value = re.sub(r"\s+", "", value)
    return value


API_KEY = clean_secret(os.environ.get("GEMINI_API_KEY"))
ADMIN_PASSWORD = clean_secret(os.environ.get("ADMIN_PASSWORD"))


def _as_bool(value, default):
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("1", "true", "yes", "on"):
            return True
        if low in ("0", "false", "no", "off"):
            return False
    return default


def colour_or(value, fallback):
    """Return a safe #rrggbb colour, or the fallback when the value is unusable."""
    text = str(value or "").strip()
    if re.match(r"^#[0-9a-fA-F]{6}$", text):
        return text.upper()
    if re.match(r"^#[0-9a-fA-F]{3}$", text):
        return ("#" + text[1] * 2 + text[2] * 2 + text[3] * 2).upper()
    names = {
        "yellow": "#FFD400",
        "red": "#FF3B30",
        "green": "#45E08A",
        "blue": "#4DA3FF",
        "orange": "#FF9F1C",
        "purple": "#C08CFF",
        "pink": "#FF5DA2",
        "white": "#FFFFFF",
        "black": "#000000",
    }
    if text.lower() in names:
        return names[text.lower()]
    return fallback


def ink_on(colour):
    """Black or white text, whichever reads better on this background."""
    value = colour.lstrip("#")
    try:
        red, green, blue = int(value[0:2], 16), int(value[2:4], 16), int(value[4:6], 16)
    except Exception:
        return "#000000"
    luminance = (0.299 * red + 0.587 * green + 0.114 * blue) / 255.0
    return "#000000" if luminance > 0.55 else "#FFFFFF"


def clean_projects(value):
    """Keep a tidy list of project cards, whatever arrives from the form or the env var."""
    projects = []
    if isinstance(value, list):
        for item in value[:30]:
            if not isinstance(item, dict):
                continue
            title = str(item.get("title") or "").strip()[:120]
            url = str(item.get("url") or "").strip()[:400]
            if not title or not url:
                continue
            projects.append(
                {
                    "id": str(item.get("id") or "").strip()[:24] or ("p" + str(len(projects) + 1)),
                    "title": title,
                    "description": str(item.get("description") or "").strip()[:300],
                    "url": url,
                    "label": str(item.get("label") or "").strip()[:60],
                    "on": _as_bool(item.get("on"), True),
                }
            )
    return projects


def _clean_settings(settings):
    """Keep every setting inside the values the app can actually use."""
    settings["play_color"] = colour_or(settings.get("play_color"), DEFAULT_SETTINGS["play_color"])
    settings["download_color"] = colour_or(settings.get("download_color"), DEFAULT_SETTINGS["download_color"])
    if settings.get("default_language") not in LANG_CODES:
        settings["default_language"] = "en-IN"
    if settings.get("default_voice") not in VOICE_NAMES:
        settings["default_voice"] = "Achird"
    if settings.get("default_engine") not in ENGINE_NAMES:
        settings["default_engine"] = "microsoft"
    try:
        cap = int(str(settings.get("daily_cap") or "0").strip())
    except Exception:
        cap = 0
    settings["daily_cap"] = max(0, min(5000, cap))
    for key in ("site_name", "welcome", "closed_message", "banner_text", "donate_label", "donate_note"):
        if not isinstance(settings.get(key), str):
            settings[key] = DEFAULT_SETTINGS.get(key, "")
    if not settings.get("site_name"):
        settings["site_name"] = DEFAULT_SETTINGS["site_name"]
    settings["projects"] = clean_projects(settings.get("projects"))
    return settings


def _merge_settings(base, extra):
    merged = dict(base)
    if not isinstance(extra, dict):
        return merged
    for key, _label in SWITCH_KEYS:
        if key in extra:
            merged[key] = _as_bool(extra[key], merged.get(key, True))
    for key, _label in TEXT_KEYS:
        if key in extra and isinstance(extra[key], (str, int, float)):
            merged[key] = str(extra[key]).strip()
    if "projects" in extra:
        merged["projects"] = extra["projects"]
    return _clean_settings(merged)


def load_settings():
    """Settings from APP_SETTINGS, overlaid by whatever the admin page last saved."""
    settings = dict(DEFAULT_SETTINGS)
    raw = os.environ.get("APP_SETTINGS")
    if raw:
        try:
            settings = _merge_settings(settings, json.loads(raw))
        except Exception:
            pass
    try:
        with open(SETTINGS_PATH, "r", encoding="utf-8") as handle:
            settings = _merge_settings(settings, json.load(handle))
    except Exception:
        pass
    return _clean_settings(settings)


def save_settings(values):
    """Write settings for this running server. Returns True when the file was written."""
    payload = json.dumps(values, ensure_ascii=False, indent=2)
    try:
        with open(SETTINGS_PATH, "w", encoding="utf-8") as handle:
            handle.write(payload)
        return True
    except Exception:
        return False


def permanent_line(values):
    """The one line to paste into Vercel as APP_SETTINGS to make settings permanent."""
    keep = {}
    for key, _label in SWITCH_KEYS:
        keep[key] = bool(values.get(key))
    for key, _label in TEXT_KEYS:
        if key not in ("eleven_key", "azure_key"):
            keep[key] = values.get(key, "")
    keep["projects"] = values.get("projects") or []
    return json.dumps(keep, ensure_ascii=False, separators=(",", ":"))


ENGINE_NAMES = {
    "device": "Device voice",
    "gemini": "Gemini",
    "eleven": "ElevenLabs",
    "microsoft": "Microsoft Edge voices",
    "free": "Free voices (no key for speech)",
}
# The labels on the Text to Speech page, where a visitor has to be able to tell the
# free unlimited device voice from the cloud voices that cost a daily count.
ENGINE_LABELS = {
    "device": "Device voice",
    "gemini": "Gemini voice",
    "eleven": "ElevenLabs voice",
    "microsoft": "Microsoft Edge voice",
    "free": "Free standard voice",
}
# Microsoft Edge neural voices. They come from the same service the Edge browser reads
# pages with, so they need no key and no account. Male first, then female.
# Short names for the status line, where a long label would be read out twice.
ENGINE_SHORT = {
    "device": "Device voice",
    "gemini": "Gemini",
    "eleven": "ElevenLabs",
    "microsoft": "Microsoft Edge",
    "free": "Google standard voice",
}

AZURE_VOICES = {
    "en-IN": [("en-IN-PrabhatNeural", "Prabhat (male)"), ("en-IN-NeerjaNeural", "Neerja (female)")],
    "ml-IN": [("ml-IN-MidhunNeural", "Midhun (male)"), ("ml-IN-SobhanaNeural", "Sobhana (female)")],
    "ta-IN": [("ta-IN-ValluvarNeural", "Valluvar (male)"), ("ta-IN-PallaviNeural", "Pallavi (female)")],
    "kn-IN": [("kn-IN-GaganNeural", "Gagan (male)"), ("kn-IN-SapnaNeural", "Sapna (female)")],
    "te-IN": [("te-IN-MohanNeural", "Mohan (male)"), ("te-IN-ShrutiNeural", "Shruti (female)")],
    "hi-IN": [("hi-IN-MadhurNeural", "Madhur (male)"), ("hi-IN-SwaraNeural", "Swara (female)")],
}


def pick_default(preference, choices):
    return preference if preference in choices else (choices[0] if choices else "")


def engine_voices(engine, language="en-IN"):
    if engine == "device":
        # The device voices live in the visitor's browser, so the list is filled in there.
        return [("auto", "Device voice for this language")]
    if engine == "free":
        return [("auto", "Standard voice for this language")]
    if engine == "eleven":
        return [("auto", "Configured ElevenLabs voice")]
    if engine == "microsoft":
        return AZURE_VOICES.get(language, [])
    if engine == "gemini":
        return [(name, name) for name, _profile in VOICES]
    return []


def engine_key(settings, name):
    return (settings.get(name.lower()) or os.environ.get(name, "")).strip()


def azure_region(settings):
    region = (settings.get("azure_region") or os.environ.get("AZURE_SPEECH_REGION", "")).strip().lower()
    return region if re.fullmatch(r"[a-z][a-z0-9]{1,29}", region) else ""


def available_engines(settings):
    enabled = {
        "device": settings.get("engine_device", True),
        "gemini": settings.get("engine_gemini", True),
        "eleven": settings.get("engine_eleven") and engine_key(settings, "ELEVEN_KEY") and re.fullmatch(r"[A-Za-z0-9_-]{1,100}", settings.get("eleven_voice", "")),
        "microsoft": settings.get("engine_microsoft", True),
        "free": settings.get("engine_free", True),
    }
    return [engine for engine in ENGINE_NAMES if enabled[engine]]


def enabled_languages(settings):
    return [item for item in LANGUAGES if settings.get(item[2], True)]


def today_key():
    return time.strftime("%Y-%m-%d", time.gmtime(time.time() + DAY_OFFSET))


def ip_hash(address):
    """A short scrambled name for a visitor's IP, so counts stay anonymous."""
    clean = (address or "").split(",")[0].strip() or "unknown"
    return hashlib.sha256(("aj-tts-visitor:" + clean).encode("utf-8")).hexdigest()[:16]


def read_usage():
    """Counts, the last 50 attempts, per-language totals and approximate visitor numbers."""
    data = {
        "day": today_key(),
        "count": 0,
        "total": 0,
        "log": [],
        "by_lang": {},
        "visits_today": 0,
        "visits_total": 0,
        "downloads": 0,
        "ips": {},
    }
    try:
        with open(USAGE_PATH, "r", encoding="utf-8") as handle:
            stored = json.load(handle)
    except Exception:
        return data
    if not isinstance(stored, dict):
        return data
    data["total"] = int(stored.get("total") or 0)
    data["downloads"] = int(stored.get("downloads") or 0)
    data["visits_total"] = int(stored.get("visits_total") or 0)
    if stored.get("day") == data["day"]:
        data["count"] = int(stored.get("count") or 0)
        data["visits_today"] = int(stored.get("visits_today") or 0)
    if isinstance(stored.get("log"), list):
        data["log"] = [row for row in stored["log"] if isinstance(row, dict)][:50]
    if isinstance(stored.get("by_lang"), dict):
        data["by_lang"] = dict(
            (str(key), int(value)) for key, value in stored["by_lang"].items() if str(value).isdigit()
        )
    if isinstance(stored.get("ips"), dict):
        for key, value in list(stored["ips"].items())[-500:]:
            if isinstance(value, list) and len(value) >= 3:
                data["ips"][str(key)] = [int(value[0]), int(value[1]), int(value[2])]
    return data


def write_usage(data):
    try:
        with open(USAGE_PATH, "w", encoding="utf-8") as handle:
            json.dump(data, handle)
    except Exception:
        pass
    return data


def _touch(data, address, position):
    key = ip_hash(address)
    row = data["ips"].get(key) or [0, 0, 0]
    row[position] += 1
    data["ips"][key] = row
    return data


def record_visit(address):
    data = read_usage()
    data["visits_total"] += 1
    data["visits_today"] += 1
    _touch(data, address, 0)
    return write_usage(data)


def record_download(address):
    data = read_usage()
    data["downloads"] += 1
    _touch(data, address, 2)
    return write_usage(data)


def record_usage(language, voice, chars, status, address=""):
    """Add one attempt to the usage record. status is 'made' or 'blocked'."""
    data = read_usage()
    data["log"].insert(
        0,
        {
            "t": int(time.time()),
            "lang": str(language or ""),
            "voice": str(voice or ""),
            "chars": int(chars or 0),
            "status": status,
        },
    )
    data["log"] = data["log"][:50]
    if status == "made":
        data["count"] += 1
        data["total"] += 1
        name = str(language or "Unknown")
        data["by_lang"][name] = data["by_lang"].get(name, 0) + 1
        if address:
            _touch(data, address, 1)
    return write_usage(data)


def summary(data):
    """The numbers the admin page shows, worked out from the visitor table."""
    makers = 0
    downloaders = 0
    for row in data["ips"].values():
        if row[1] > 0:
            makers += 1
        if row[2] > 0:
            downloaders += 1
    return {
        "visitors_all": len(data["ips"]),
        "visitors_today": data["visits_today"],
        "visits_total": data["visits_total"],
        "makers": makers,
        "downloaders": downloaders,
        "downloads": data["downloads"],
        "speeches_today": data["count"],
        "speeches_total": data["total"],
    }


def stamp(epoch):
    """A short readable time in India time, such as 13 Dec, 8:41 pm."""
    try:
        parts = time.gmtime(int(epoch) + DAY_OFFSET)
        hour = parts.tm_hour
        suffix = "am" if hour < 12 else "pm"
        hour12 = hour % 12 or 12
        return time.strftime("%d %b", parts) + ", %d:%02d %s" % (hour12, parts.tm_min, suffix)
    except Exception:
        return "unknown time"


MSG = {
    "no_key": ("The Gemini key is missing or was not accepted, so the Gemini voice cannot be made. "
               "Tell the developer to check GEMINI_API_KEY. The free standard voice and the Microsoft voice "
               "still work."),
    "empty": "Type or paste some text first.",
    "too_long": "That text is too long. Please use %d characters or fewer." % MAX_CHARS,
    "quota": "The free limit is used up for now. Please try again later.",
    "busy": "The speech service is busy. Please try again in a moment.",
    "network": "Could not reach the speech service. Check your internet connection.",
    "translation": "Could not translate the text. Please try again.",
    "speech": "Could not make the audio. Please try again.",
    "timeout": "That took too long. Please try a shorter text.",
    "off": "This option is turned off right now.",
    "closed": "The site is being updated right now. Please come back soon.",
    "cap": "This app has reached its daily limit (%d). Please try again tomorrow.",
    "admin_off": "The admin page is switched off. Set ADMIN_PASSWORD in Vercel to turn it on.",
    "no_setup": "This engine is not set up. Choose another engine.",
    "edge_setup": "The Microsoft voices are not installed on this server. Choose another engine.",
    "edge_fail": "Microsoft could not make the audio just now. Please try again, or choose another engine.",
    "eleven_setup": "ElevenLabs is not set up. Choose another engine.",
    "eleven_key": "ElevenLabs refused the key. Choose another engine.",
}

TRANSLATE_SYSTEM = (
    "You are a careful translation engine. You receive one piece of text and a target "
    "language. Reply with the translation only: no notes, no quotes, no explanation, "
    "no romanisation. Keep names, numbers, punctuation and line breaks as they are. "
    "If the text is already in the target language, reply with the same text unchanged."
)

# The TTS model to try first, then the documented older one if the name is refused.
TTS_FALLBACK_MODEL = (os.environ.get("TTS_FALLBACK_MODEL") or "gemini-3.8-flash-tts").strip()
TEXT_FALLBACK_MODEL = (os.environ.get("TEXT_FALLBACK_MODEL") or "gemini-3.5-flash-lite").strip()
DEBUG = clean_secret(os.environ.get("GEMINI_DEBUG")) in ("1", "true", "yes", "on")

# Keep the whole request short so Vercel always gets an answer back.
TOTAL_BUDGET = 20.0
TRANSLATE_TIMEOUT = 8.0
TTS_FIRST_TIMEOUT = 15.0
TTS_LATER_TIMEOUT = 6.0


def _post_json(url, payload, timeout, trace, label):
    """POST JSON and return (parsed, kind, status). Never logs the key or headers."""
    data = json.dumps(payload).encode("utf-8")
    request_obj = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json", "x-goog-api-key": API_KEY},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request_obj, timeout=timeout) as response:
            body = response.read().decode("utf-8", "replace")
        trace.append({"try": label, "status": 200})
        return json.loads(body), None, 200
    except urllib.error.HTTPError as exc:
        try:
            text = exc.read(4096).decode("utf-8", "replace").replace(API_KEY, "[redacted]") if API_KEY else ""
        except Exception:
            text = ""
        trace.append({"try": label, "status": exc.code, "body": text[:300]})
        return None, "http", exc.code
    except urllib.error.URLError as exc:
        trace.append({"try": label, "status": 0, "body": str(getattr(exc, "reason", exc))[:300]})
        return None, "network", 0
    except Exception as exc:
        trace.append({"try": label, "status": 0, "body": str(exc)[:300]})
        return None, "unknown", 0


def _get_bytes(url, timeout):
    request_obj = urllib.request.Request(url, headers={"x-goog-api-key": API_KEY})
    with urllib.request.urlopen(request_obj, timeout=timeout) as response:
        return response.read()


def _error_message(kind, code):
    if kind == "network":
        return MSG["network"]
    if code == 401:
        return MSG["no_key"]
    if code in (429, 403):
        return MSG["quota"]
    if code in (500, 502, 503, 504, 499):
        return MSG["busy"]
    if kind == "http":
        return MSG["speech"]
    return MSG["speech"]


def _blocks(response):
    """Every content block from either API shape."""
    found = []
    for step in response.get("steps") or []:
        if isinstance(step, dict):
            for block in step.get("content") or []:
                if isinstance(block, dict):
                    found.append(block)
    for candidate in response.get("candidates") or []:
        if isinstance(candidate, dict):
            for part in (candidate.get("content") or {}).get("parts") or []:
                if isinstance(part, dict):
                    found.append(part)
    for block in response.get("outputs") or []:
        if isinstance(block, dict):
            found.append(block)
    return found


def _text_from(response):
    parts = []
    for block in _blocks(response):
        if block.get("type") == "text" and isinstance(block.get("text"), str):
            parts.append(block["text"])
        elif isinstance(block.get("text"), str) and "inlineData" not in block:
            parts.append(block["text"])
    return "".join(parts).strip()


def _audio_from(response, deadline):
    """Return (base64_data, mime, sample_rate) from either API shape, or (None, '', 0)."""
    for block in _blocks(response):
        inline = block.get("inlineData") or block.get("inline_data")
        if isinstance(inline, dict) and inline.get("data"):
            return inline["data"], inline.get("mimeType") or inline.get("mime_type") or "", 24000
        if block.get("type") == "audio":
            if block.get("data"):
                return block["data"], block.get("mime_type") or "", block.get("sample_rate") or 24000
            uri = block.get("uri")
            if uri:
                try:
                    if urllib.parse.urlsplit(uri).hostname == "generativelanguage.googleapis.com" and uri.startswith("https://") and deadline > time.time():
                        return base64.b64encode(_get_bytes(uri, _left(deadline, 6))).decode("ascii"), block.get("mime_type") or "", 24000
                except Exception:
                    return None, "", 0
    return None, "", 0


def _left(deadline, want):
    """The timeout to use: the wanted one, or whatever is left of the budget."""
    return max(0.001, min(want, deadline - time.time()))


FREE_TRANSLATE = "https://clients5.google.com/translate_a/t"
FREE_UA = "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X)"
FREE_TRANSLATE_CHUNK = 400

# When a provider says its free quota is gone, stop asking for a while, so the next
# visitor gets audio straight away instead of waiting through the same refusal.
_QUOTA_REST = {"tts": 0.0, "text": 0.0}
QUOTA_REST_SECONDS = 600


def _resting(name):
    return _QUOTA_REST.get(name, 0.0) > time.time()


def _rest(name):
    _QUOTA_REST[name] = time.time() + QUOTA_REST_SECONDS


def free_translate(text, language_code, trace, deadline):
    """Translate with no key at all, used when the text model is out of quota."""
    pieces = _chunks(text, FREE_TRANSLATE_CHUNK)
    done = []
    for piece in pieces:
        remaining = deadline - time.time()
        if remaining < 2:
            break
        query = urllib.parse.urlencode(
            {"client": "dict-chrome-ex", "sl": "auto", "tl": language_code.split("-")[0], "q": piece}
        )
        request_obj = urllib.request.Request(
            FREE_TRANSLATE + "?" + query, headers={"User-Agent": FREE_UA, "Accept": "application/json"}
        )
        try:
            with urllib.request.urlopen(request_obj, timeout=min(8.0, remaining)) as response:
                raw = response.read().decode("utf-8", "replace")
            trace.append({"try": "free:translate", "status": 200})
        except Exception as exc:
            trace.append({"try": "free:translate", "status": 0, "body": str(exc)[:200]})
            return None
        try:
            data = json.loads(raw)
        except ValueError:
            return None
        parts = []
        if isinstance(data, list):
            for row in data:
                if isinstance(row, list) and row and isinstance(row[0], str):
                    parts.append(row[0])
                elif isinstance(row, str):
                    parts.append(row)
        piece_out = " ".join(part.strip() for part in parts if part.strip()).strip()
        if not piece_out:
            return None
        done.append(piece_out)
    if len(done) != len(pieces):
        return None
    return " ".join(done).strip() or None


def _gemini_translate(text, language_name, language_code, trace, deadline):
    """Ask the text model for the text in the chosen language."""
    prompt = "Target language: %s (%s)\n\nText to translate:\n%s" % (language_name, language_code, text)

    payload = {"model": TEXT_MODEL, "input": prompt, "system_instruction": TRANSLATE_SYSTEM,
               "generation_config": {"temperature": 0.1}}
    response, kind, code = _post_json(API_BASE + "/interactions", payload, _left(deadline, TRANSLATE_TIMEOUT), trace, "text:interactions:" + TEXT_MODEL)
    if response is not None:
        translated = _text_from(response)
        if translated:
            return translated, None
    if kind == "http" and code in (429, 403):
        _rest("text")
        return None, _error_message(kind, code)

    for model in (TEXT_MODEL, TEXT_FALLBACK_MODEL):
        if time.time() >= deadline:
            return None, MSG["timeout"]
        payload = {
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "systemInstruction": {"parts": [{"text": TRANSLATE_SYSTEM}]},
            "generationConfig": {"temperature": 0.1},
        }
        url = API_BASE + "/models/" + model + ":generateContent"
        response, kind, code = _post_json(url, payload, _left(deadline, TRANSLATE_TIMEOUT), trace, "text:generateContent:" + model)
        if response is not None:
            translated = _text_from(response)
            if translated:
                return translated, None
        if kind == "http" and code in (429, 403):
            _rest("text")
            return None, _error_message(kind, code)
    return None, MSG["translation"]


def translate_text(text, language_name, language_code, trace, deadline):
    """Translate with the text model, then with the keyless endpoint if that fails."""
    error = MSG["translation"]
    if API_KEY and not _resting("text"):
        translated, error = _gemini_translate(text, language_name, language_code, trace, deadline)
        if translated:
            return translated, None
    elif API_KEY:
        error = MSG["quota"]
    else:
        error = MSG["no_key"]
    spare = free_translate(text, language_code, trace, deadline)
    if spare:
        return spare, None
    return None, error


def _wrap_pcm(pcm_bytes, sample_rate):
    """Turn headerless 16-bit mono PCM into a WAV file so browsers can play it."""
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as writer:
        writer.setnchannels(1)
        writer.setsampwidth(2)
        writer.setframerate(int(sample_rate or 24000))
        writer.writeframes(pcm_bytes)
    return buffer.getvalue()


def decode_audio(data, mime, sample_rate):
    """Return (audio_bytes, mime_type, file_extension, seconds) or (None, ...)."""
    try:
        raw = base64.b64decode(data or "", validate=False)
    except Exception:
        return None, None, None, 0
    if not raw:
        return None, None, None, 0
    mime = (mime or "").lower()
    if "mp3" in mime or "mpeg" in mime:
        return raw, "audio/mpeg", "mp3", 0
    if "wav" in mime or raw[:4] == b"RIFF":
        seconds = 0
        try:
            with wave.open(io.BytesIO(raw), "rb") as reader:
                if reader.getframerate():
                    seconds = int(reader.getnframes() / reader.getframerate())
        except Exception:
            pass
        return raw, "audio/wav", "wav", seconds
    if "ogg" in mime:
        return raw, "audio/ogg", "ogg", 0
    wrapped = _wrap_pcm(raw, sample_rate or 24000)
    return wrapped, "audio/wav", "wav", int(len(raw) / 2 / float(sample_rate or 24000))


def _tts_payloads(text, voice):
    """Every request shape worth trying, most likely first. Each is a documented shape."""
    structured = [
        {
            "type": "user_input",
            "content": [
                {
                    "type": "text",
                    "text": text,
                    "annotations": [{"type": "speech_metadata", "style": "clear and natural"}],
                }
            ],
        }
    ]
    speech_config = {"speech_config": [{"voice": voice}]}
    return [
        (
            "interactions:wav",
            API_BASE + "/interactions",
            {"model": TTS_MODEL, "input": structured, "response_format": {"type": "audio"},
             "generation_config": speech_config},
        ),
        (
            "interactions:mp3-plain",
            API_BASE + "/interactions",
            {
                "model": TTS_MODEL,
                "input": structured,
                "response_format": {"type": "audio", "mime_type": "audio/mp3"},
                "generation_config": speech_config,
            },
        ),
        (
            "interactions:mp3",
            API_BASE + "/interactions",
            {
                "model": TTS_MODEL,
                "input": structured,
                "response_format": {"type": "audio", "mime_type": "audio/mp3", "delivery": "inline"},
                "generation_config": speech_config,
            },
        ),
        (
            "generateContent:" + TTS_MODEL,
            API_BASE + "/models/" + TTS_MODEL + ":generateContent",
            {
                "contents": [{"role": "user", "parts": [{"text": text}]}],
                "generationConfig": {
                    "responseModalities": ["AUDIO"],
                    "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": voice}}},
                },
            },
        ),
        (
            "generateContent:" + TTS_FALLBACK_MODEL,
            API_BASE + "/models/" + TTS_FALLBACK_MODEL + ":generateContent",
            {
                "contents": [{"role": "user", "parts": [{"text": text}]}],
                "generationConfig": {
                    "responseModalities": ["AUDIO"],
                    "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": voice}}},
                },
            },
        ),
    ]


def synthesize_speech(text, voice, trace, deadline):
    """Ask Gemini for spoken audio, within the time budget, preserving the deployed payload order."""
    if not API_KEY:
        return None, None, None, 0, MSG["no_key"]
    if _resting("tts"):
        return None, None, None, 0, MSG["quota"]
    last_error = MSG["speech"]
    for index, (label, url, payload) in enumerate(_tts_payloads(text, voice)):
        remaining = deadline - time.time()
        if remaining < 3:
            last_error = MSG["timeout"]
            break
        cap = TTS_FIRST_TIMEOUT if index == 0 else TTS_LATER_TIMEOUT
        response, kind, code = _post_json(url, payload, min(cap, remaining), trace, label)
        if response is None:
            if kind == "network":
                return None, None, None, 0, MSG["network"]
            if kind == "http" and code in (429, 401, 403):
                _rest("tts")
                return None, None, None, 0, _error_message(kind, code)
            if str(code) == "0" and "timed out" in str(trace[-1].get("body", "")).lower():
                last_error = MSG["timeout"]
            else:
                last_error = _error_message(kind, code)
            continue
        data, mime, rate = _audio_from(response, deadline)
        if not data:
            continue
        audio, out_mime, ext, seconds = decode_audio(data, mime, rate)
        if audio:
            return audio, out_mime, ext, seconds, None
    return None, None, None, 0, last_error


FREE_TTS = "https://translate.google.com/translate_tts"
FREE_CHUNK = 170


def _chunks(text, size):
    """Split text into pieces a free endpoint will accept, on spaces where possible."""
    pieces = []
    remaining = text.strip()
    while remaining:
        if len(remaining) <= size:
            pieces.append(remaining)
            break
        cut = remaining.rfind(" ", 0, size)
        if cut < size // 2:
            cut = size
        pieces.append(remaining[:cut].strip())
        remaining = remaining[cut:].strip()
    return [piece for piece in pieces if piece]


def free_speech(text, language_code, trace, deadline):
    """Free voices, no key: one short request per chunk, then the mp3 pieces joined."""
    parts = []
    for index, piece in enumerate(_chunks(text, FREE_CHUNK)[:10]):
        remaining = deadline - time.time()
        if remaining < 2:
            break
        query = urllib.parse.urlencode(
            {"ie": "UTF-8", "client": "tw-ob", "tl": language_code.split("-")[0], "q": piece, "idx": str(index), "total": "1"}
        )
        url = FREE_TTS + "?" + query
        request_obj = urllib.request.Request(
            url, headers={"User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X)", "Accept": "audio/mpeg"}
        )
        try:
            with urllib.request.urlopen(request_obj, timeout=min(8.0, remaining)) as response:
                chunk = response.read()
            trace.append({"try": "free:chunk" + str(index), "status": 200, "body": str(len(chunk)) + " bytes"})
            if chunk:
                parts.append(chunk)
        except Exception as exc:
            trace.append({"try": "free:chunk" + str(index), "status": 0, "body": str(exc)[:200]})
    if len(parts) != len(_chunks(text, FREE_CHUNK)) or not parts:
        return None, None, None, 0, "Free voices could not finish the audio. Try a shorter passage."
    audio = b"".join(parts)
    return audio, "audio/mpeg", "mp3", 0, None


ELEVEN_URL = "https://api.elevenlabs.io/v1/text-to-speech/"


def eleven_speech(text, settings, trace, deadline):
    """ElevenLabs voices, only when a key and a voice ID are set in admin."""
    key = engine_key(settings, "ELEVEN_KEY")
    voice = (settings.get("eleven_voice") or "").strip()
    model = (settings.get("eleven_model") or "eleven_multilingual_v2").strip()
    if not key or not voice:
        return None, None, None, 0, MSG["eleven_setup"]
    body = json.dumps({"text": text, "model_id": model}).encode("utf-8")
    request_obj = urllib.request.Request(
        ELEVEN_URL + urllib.parse.quote(voice) + "?output_format=mp3_44100_128",
        data=body,
        headers={"xi-api-key": key, "Content-Type": "application/json", "Accept": "audio/mpeg"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request_obj, timeout=min(9.0, max(2.0, deadline - time.time()))) as response:
            audio = response.read()
        trace.append({"try": "eleven", "status": 200, "body": str(len(audio)) + " bytes"})
        if not audio:
            return None, None, None, 0, MSG["speech"]
        return audio, "audio/mpeg", "mp3", 0, None
    except urllib.error.HTTPError as exc:
        try:
            detail = exc.read().decode("utf-8", "replace")
        except Exception:
            detail = ""
        trace.append({"try": "eleven", "status": exc.code, "body": detail[:300]})
        if exc.code in (401, 403):
            return None, None, None, 0, MSG["eleven_key"]
        if exc.code == 429:
            return None, None, None, 0, MSG["quota"]
        return None, None, None, 0, MSG["speech"]
    except Exception as exc:
        trace.append({"try": "eleven", "status": 0, "body": str(exc)[:200]})
        return None, None, None, 0, MSG["network"]


# Microsoft is quick on a short sentence (about a second) and slower in proportion to the
# text, so its slice grows with the text. What it must not do is eat the whole wait: the
# free standard voice needs time left over, or a stall returns nothing at all.
EDGE_SLICE_BASE = 3.0      # seconds for the connection and the first words
EDGE_SLICE_PER_CHAR = 0.02 # Microsoft's own cost grows with the text
EDGE_FALLBACK_ROOM = 3.0   # seconds kept back so the free voice can still speak
EDGE_SLICE_MAX = 8.0       # a long passage still gets a bounded wait
EDGE_CONNECT_TIMEOUT = 4   # seconds allowed for the websocket handshake
EDGE_RECEIVE_TIMEOUT = 8   # seconds allowed for each read from the websocket
EDGE_RETRIES = 1           # one fresh attempt inside the package, no long backoff


def edge_speech(text, language, voice, trace, deadline):
    """Microsoft Edge neural voices, no key and no account.

    The edge-tts package speaks to the same service the Edge browser reads pages with.
    It is imported here so the rest of the app keeps working if it is not installed.
    """
    try:
        import asyncio
        import edge_tts
    except Exception:
        trace.append({"try": "edge", "status": 0, "body": "edge-tts is not installed"})
        return None, None, None, 0, MSG["edge_setup"]
    # Give Microsoft a slice sized to the text, and keep enough of the wait for the free
    # standard voice. Before this, one stalled connection used the whole budget and the
    # request came back with no audio at all.
    room = deadline - time.time() - EDGE_FALLBACK_ROOM
    want = min(EDGE_SLICE_BASE + len(text) * EDGE_SLICE_PER_CHAR, EDGE_SLICE_MAX)
    budget = max(1.5, min(want, room))
    stop_at = time.time() + budget

    async def collect():
        audio = bytearray()
        finished = False
        try:
            talker = edge_tts.Communicate(
                text, voice,
                connect_timeout=EDGE_CONNECT_TIMEOUT,
                receive_timeout=EDGE_RECEIVE_TIMEOUT,
                max_retries=EDGE_RETRIES,
                retry_delay=0.25,
            )
        except TypeError:
            # An older edge-tts without these settings still works, just with its own
            # timeouts, and the wait below still bounds it.
            talker = edge_tts.Communicate(text, voice)
        async for chunk in talker.stream():
            if chunk.get("type") == "audio":
                audio.extend(chunk.get("data") or b"")
            if time.time() > stop_at:
                break
        else:
            finished = True
        return bytes(audio), finished

    try:
        audio, finished = asyncio.run(asyncio.wait_for(collect(), timeout=budget))
    except asyncio.TimeoutError:
        trace.append({"try": "edge:" + voice, "status": 0, "body": "timed out after %.1fs" % budget})
        return None, None, None, 0, MSG["edge_fail"]
    except Exception as exc:
        trace.append({"try": "edge:" + voice, "status": 0, "body": str(exc)[:200]})
        return None, None, None, 0, MSG["edge_fail"]
    if not audio:
        return None, None, None, 0, MSG["edge_fail"]
    if not finished:
        # Half a reading is worse than a different voice: never hand back a cut-off clip.
        trace.append({"try": "edge:" + voice, "status": 0, "body": "stopped early after %d bytes" % len(audio)})
        return None, None, None, 0, MSG["edge_fail"]
    trace.append({"try": "edge:" + voice, "status": 200, "body": str(len(audio)) + " bytes"})
    return audio, "audio/mpeg", "mp3", 0, None


_NETWORK_SLOTS = threading.BoundedSemaphore(16)


def bounded_generate(action, deadline):
    # urllib's timeout is a socket timeout, not a wall-clock limit.
    # Bound the user-facing wait even if a provider trickles a response.
    if not _NETWORK_SLOTS.acquire(blocking=False):
        return None, None, None, 0, MSG['busy']
    result = queue.Queue(maxsize=1)
    def run():
        try:
            result.put_nowait(action())
        except Exception:
            result.put_nowait((None, None, None, 0, MSG['speech']))
        finally:
            _NETWORK_SLOTS.release()
    try:
        threading.Thread(target=run, daemon=True).start()
    except RuntimeError:
        _NETWORK_SLOTS.release()
        return None, None, None, 0, MSG['busy']
    try:
        return result.get(timeout=max(0, deadline - time.time()))
    except queue.Empty:
        return None, None, None, 0, MSG['timeout']


BASE_CSS = """
*,*::before,*::after{box-sizing:border-box}
html{-webkit-text-size-adjust:100%}
body{margin:0;background:#000;color:#fff;font-family:system-ui,-apple-system,"Segoe UI",Roboto,"Noto Sans Malayalam",sans-serif;font-size:18px;line-height:1.55}
/* One accent colour per section, all checked against the black and near-black surfaces
   at WCAG AA or better (worst is 8.6:1). Colour never carries meaning on its own: the
   current tab keeps its aria-current, its box and its underline, and every heading says
   its own name in words. */
/* One accent for headings, the header rule and section names: teal. Yellow is kept for
   actions, so a button always means "this does something". */
body{--accent:#4FE0D8;--action:#FFD400}
.aj-top{height:8px;background:linear-gradient(90deg,#FFD400 0%,#FF5DA2 33%,#4DA3FF 66%,#45E08A 100%)}
.aj-wrap{max-width:760px;margin:0 auto;padding:22px 18px 60px}
.aj-head{margin:0 0 10px;padding-bottom:4px;border-bottom:3px solid var(--accent)}
h1{font-size:clamp(1.9rem,7vw,2.7rem);line-height:1.15;margin:0 0 10px;color:#FFD400;letter-spacing:.2px}
.aj-lead{font-size:1.12rem;color:#DDE7F3;margin:0}
.aj-card{background:#0C0C0C;border:2px solid #262626;border-radius:18px;padding:18px;margin:0 0 20px}
.aj-card h2{font-size:1.25rem;margin:0 0 14px;color:var(--accent)}
main h2,main h1{color:var(--accent)}
h1.aj-page-title{font-size:clamp(1.7rem,7vw,2.1rem);margin:0 0 14px;line-height:1.15}
label{display:block;font-weight:700;font-size:1.08rem;color:#F2F7FF;margin:0 0 8px}
.aj-hint{color:#A9BCD0;font-size:.98rem;margin:8px 0 0}
textarea,input[type=password],input[type=text],input[type=url],input[type=email],select{width:100%;background:#000;color:#fff;border:3px solid #3C4A5A;border-radius:14px;padding:14px;font-size:1.12rem;font-family:inherit;line-height:1.5}
textarea{min-height:170px;resize:vertical}
textarea::placeholder,input::placeholder{color:#8A9AAB;opacity:1}
select{min-height:56px}
input[type=password],input[type=text],input[type=url],input[type=email]{min-height:56px}
input[type=file]{min-height:56px;width:100%;background:#000;color:#fff;border:3px solid #3C4A5A;border-radius:14px;padding:10px;font-size:1rem;font-family:inherit}
input[type=file]::file-selector-button{min-height:44px;margin-right:10px;padding:8px 12px;border-radius:10px;border:2px solid #3C4A5A;background:#101820;color:#fff;font-size:1rem;font-family:inherit}
textarea:focus,input:focus,select:focus{outline:none;border-color:#4DA3FF}
textarea:focus-visible,input:focus-visible,select:focus-visible,button:focus-visible,a:focus-visible,summary:focus-visible{outline:none;box-shadow:0 0 0 3px #000,0 0 0 7px #FFFFFF}
.aj-field{margin:0 0 20px}
/* Public action buttons are always the one action colour, so yellow always means "press me". */
#aj-play,#aj-download,.aj-play,.aj-request,.aj-footer a.aj-btn{background:var(--action)!important;color:#101010!important}
.aj-btn{display:flex;flex-direction:column;align-items:center;justify-content:center;gap:2px;width:100%;min-height:56px;padding:14px 18px;font-size:1.18rem;font-weight:800;font-family:inherit;border-radius:14px;border:3px solid transparent;cursor:pointer;text-align:center;text-decoration:none;line-height:1.3}
.aj-btn+.aj-btn{margin-top:14px}
.aj-play{background:#FFD400;color:#000}
.aj-download{background:#FF3B30;color:#fff}
.aj-contact{background:#101820;color:#fff;border-color:var(--accent)}
.aj-donate{background:#45E08A;color:#04220F}
.aj-btn[aria-disabled=true],.aj-btn:disabled{opacity:.55;cursor:not-allowed}
.aj-status{margin:16px 0 0;padding:14px 16px;border-left:8px solid var(--accent);background:#0A1622;border-radius:10px;font-size:1.05rem;white-space:pre-line;min-height:60px}
.aj-status[data-kind=error]{border-left-color:#FF3B30;background:#1F0A0A}
.aj-status[data-kind=ok]{border-left-color:#45E08A;background:#04170C}
.aj-status:empty,.aj-alert:empty{min-height:0;padding:0;border-left-width:0;background:transparent;margin:0}
audio{width:100%;margin-top:16px;min-height:56px}
details{background:#101820;border:3px solid #4DA3FF;border-radius:14px;padding:0}
summary{list-style:none;cursor:pointer;min-height:56px;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:2px;padding:14px 18px;font-weight:800;font-size:1.18rem;text-align:center}
summary::-webkit-details-marker{display:none}
.aj-links{padding:0 18px 16px;margin:0;list-style:none}
.aj-links li{margin:0 0 12px}
.aj-links a{display:block;min-height:52px;padding:12px 14px;border-radius:12px;background:#000;border:2px solid #2E4256;color:#9BD3FF;font-size:1.08rem;text-decoration:underline;word-break:break-word}
.aj-note{color:#A9BCD0;font-size:.98rem;margin:10px 0 0}
.aj-foot{color:#8A9AAB;font-size:.95rem;margin-top:28px;text-align:center}
.aj-off{color:#FFB4B4}
a{color:#9BD3FF}
.aj-counter{color:#8A9AAB;font-size:.95rem;margin:6px 0 0}
.aj-switch{display:flex;align-items:center;gap:12px;margin:0 0 12px;font-weight:600;min-height:56px;padding:6px 4px;border-radius:10px}
.aj-switch input{width:30px;height:30px;flex:0 0 auto;accent-color:#45E08A}
.aj-switch label{margin:0}
.aj-saved{margin:16px 0 0;padding:14px 16px;border-left:8px solid #45E08A;background:#04170C;border-radius:10px}
.aj-warn{margin:16px 0 0;padding:14px 16px;border-left:8px solid #FFD400;background:#1A1500;border-radius:10px}
pre{white-space:pre-wrap;word-break:break-all;background:#000;border:2px solid #2E4256;border-radius:12px;padding:12px;color:#C9E3FF;font-size:.92rem}

.aj-banner{background:#1B1400;border:2px solid #FFD400;border-radius:16px;padding:14px 16px;margin:0 0 20px}
.aj-banner p{margin:6px 0 0;color:#FFE9A8;font-size:1.05rem}
.aj-banner-label{font-weight:800;color:#FFD400;text-transform:uppercase;letter-spacing:.08em;font-size:.85rem}
textarea.aj-short{min-height:84px}
input[type=number]{width:100%;background:#000;color:#fff;border:3px solid #3C4A5A;border-radius:14px;padding:14px;font-size:1.12rem;min-height:56px}
input[type=number]:focus-visible{outline:none;box-shadow:0 0 0 3px #000,0 0 0 7px #FFFFFF}
.aj-card p + .aj-field{margin-top:18px}
.aj-log{margin:10px 0 0;padding:0 0 0 4px;list-style:none}
.aj-log li{padding:10px 0;border-bottom:1px solid #222;font-size:1rem;line-height:1.45;word-break:break-word}
h3{font-size:1.05rem;margin:18px 0 0;color:#9FB3C8}
.aj-skip{position:absolute;left:-9999px;top:0;background:#FFD400;color:#000;padding:14px 18px;border-radius:0 0 12px 0;font-weight:800;z-index:9}
.aj-skip:focus{left:0;outline:none;box-shadow:0 0 0 3px #000,0 0 0 7px #FFFFFF}
.aj-alert{margin:16px 0 0;padding:14px 16px;border-left:8px solid #FF3B30;background:#1F0A0A;border-radius:10px;font-size:1.05rem;white-space:pre-line}
.aj-card h2{font-size:1.2rem;margin:0 0 14px;color:var(--accent)}
.aj-nav{margin:0 0 18px}
.aj-nav ul{list-style:none;margin:0;padding:0;display:flex;gap:12px;flex-wrap:wrap}
.aj-nav a{display:inline-flex;align-items:center;min-height:52px;padding:10px 16px;border:2px solid #4DA3FF;border-radius:12px;color:#9BD3FF;text-decoration:none;font-weight:700}
.aj-project h3{font-size:1.2rem;margin:0 0 8px;color:var(--accent)}
.aj-project-open{background:var(--accent);color:#001018;margin-top:12px;text-decoration:none}
.aj-visually-hidden{position:absolute;width:1px;height:1px;overflow:hidden;clip:rect(0 0 0 0);white-space:nowrap}
.aj-project-edit{border:2px solid #262626;border-radius:14px;padding:14px;margin:0 0 16px}
.aj-project-edit legend{font-weight:800;padding:0 6px;color:var(--accent)}
.aj-inline-form{margin:0 0 10px}
.aj-nav{margin:0}
.aj-headtop{display:grid;grid-template-columns:40px minmax(0,1fr) 40px;align-items:center;gap:8px}
.aj-headtop .aj-topavatar{margin:0}
.aj-head-balance{display:block;width:40px;height:1px}
.aj-brand{text-align:center;min-width:0}
.aj-brand h1,.aj-brand-name{font-size:clamp(1.4rem,5.6vw,1.8rem);margin:0;line-height:1.08;font-weight:800}
.aj-meta{display:flex;flex-wrap:wrap;justify-content:center;align-items:baseline;gap:0 14px;margin:0}
/* The title rises and fades in once, the byline follows 180ms later, and the title keeps a
   very slow, low glow in the section colour. Only opacity and transform move, so nothing
   reflows and the tab bar cannot jump. The words are in the page from the first byte, so a
   screen reader reads them before any of this runs. With reduced motion on, none of it runs
   and the final state is simply there. */
@keyframes ajRise{from{opacity:0;transform:translateY(8px)}to{opacity:1;transform:translateY(0)}}
@keyframes ajGlow{
  0%,100%{text-shadow:0 0 10px color-mix(in srgb, var(--accent) 12%, transparent)}
  50%{text-shadow:0 0 24px color-mix(in srgb, var(--accent) 30%, transparent)}
}
.aj-head h1{animation:ajRise .6s ease-out both,ajGlow 14s ease-in-out 1.2s infinite}
.aj-head .aj-byline{animation:ajRise .6s ease-out .18s both}
@media (prefers-reduced-motion:reduce){
  .aj-head h1,.aj-head .aj-byline{animation:none}
  .aj-head h1{text-shadow:none}
}
.aj-byline{margin:0;font-size:.84rem}
.aj-meta .aj-users{margin:0;font-size:.9rem}
.aj-home-tagline{margin:0 0 14px;text-align:center;color:#cfd6e2;font-size:1.02rem}
.aj-home-grid{display:grid;grid-template-columns:1fr;gap:12px;margin:16px 0 22px}
@media(min-width:560px){.aj-home-grid{grid-template-columns:1fr 1fr}}
/* The strip stays on one row and scrolls sideways, so the header stays short. The scroll
   box is focusable and named, so a keyboard or screen reader user can move along it. */
.aj-nav-scroll{padding:2px 2px 0;overflow-x:auto;overflow-y:hidden;-webkit-overflow-scrolling:touch;scrollbar-width:thin}
.aj-nav-scroll:focus-visible{outline:none;box-shadow:0 0 0 3px #000,0 0 0 7px #FFFFFF}
.aj-nav ul{display:flex;flex-wrap:nowrap;justify-content:flex-start;gap:6px;margin:0;padding:0;width:max-content}
.aj-tone-row{align-items:flex-start}
.aj-tone-actions{display:flex;flex-wrap:wrap;gap:8px}
.aj-tone-actions .aj-btn{min-width:96px}
.aj-subtabs-here{display:inline-flex;align-items:center;min-height:52px;padding:10px 16px;border:2px solid var(--accent);border-radius:12px;font-weight:700;color:#fff;background:#171b24}
.aj-nav-soon{display:inline-flex;align-items:center;justify-content:center;min-width:50px;min-height:50px;padding:6px 8px;border:2px dashed #3a3f4a;border-radius:12px;color:#8b93a1;font-size:clamp(.70rem,2.6vw,.84rem)}
.aj-nav a{justify-content:center;border-color:transparent;text-align:center;padding:6px 8px;min-width:50px;min-height:50px;color:#e0e4eb;font-size:clamp(.70rem,2.6vw,.84rem);line-height:1.2}
.aj-nav a[aria-current=page]{background:#171b24;border-color:var(--accent);color:#fff;text-decoration:underline;text-underline-offset:4px}
@media(max-width:360px){.aj-nav ul{column-gap:3px}.aj-nav a{padding-inline:5px;font-size:.70rem}}
.aj-tool-readout{font-size:2.4rem;font-weight:800;margin:4px 0 2px;color:var(--accent);font-variant-numeric:tabular-nums;line-height:1.1}
.aj-tool-sub{color:#A9BCD0;margin:0 0 18px;font-size:.98rem}
.aj-meter{height:14px;background:#101820;border:2px solid #3C4A5A;border-radius:8px;overflow:hidden;margin:0 0 18px}
.aj-meter span{display:block;height:100%;width:0;background:linear-gradient(90deg,#45E08A,#FFD400,#FF3B30)}
.aj-stats{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px;margin:0}
.aj-stats div{background:#101820;border:2px solid #262626;border-radius:12px;padding:12px}
.aj-stats dt{color:#A9BCD0;font-size:.95rem}
.aj-stats dd{margin:4px 0 0;font-size:1.5rem;font-weight:800;color:var(--accent)}
.aj-qr{width:100%;max-width:280px;height:auto;display:block;margin:14px auto;background:#fff;border-radius:12px}
.aj-cc-boxes{margin:16px 0;padding:16px;border-radius:12px;border:2px solid #3C4A5A}
.aj-cc-boxes p{margin:0 0 10px}
.aj-cc-boxes p:last-child{margin:0}
.aj-cc-large{font-size:1.5rem;font-weight:700}
input[type=color]{width:100%;height:52px;padding:4px;background:#000;border:3px solid #3C4A5A;border-radius:12px}
input[type=checkbox]{width:22px;height:22px;margin:0 10px 0 0;vertical-align:middle;accent-color:#4DA3FF}
.aj-topavatar{margin:2px 0 8px}
.aj-avatar-mini{width:40px;height:40px;border-radius:50%;object-fit:cover;object-position:50% 45%;border:2px solid #4DA3FF;background:#0C0C0C;display:block}
.aj-profile{display:flex;justify-content:center;margin:4px 0 14px}
.aj-avatar{width:128px;height:128px;max-width:100%;border-radius:50%;object-fit:cover;object-position:50% 45%;border:3px solid #4DA3FF;background:#0C0C0C;display:block}
@media(max-width:340px){.aj-avatar{width:120px;height:120px}}
.aj-subtabs{display:flex;flex-wrap:wrap;gap:10px;margin:0 0 16px}
.aj-subtabs a{display:inline-flex;align-items:center;justify-content:center;min-height:50px;padding:8px 22px;border:2px solid #3C4A5A;border-radius:12px;color:#e0e4eb;font-weight:700;font-size:1.05rem;text-decoration:none}
.aj-subtabs a[aria-current=page]{background:#171b24;border-color:var(--accent);color:#fff;text-decoration:underline;text-underline-offset:4px}
.aj-brand h1,.aj-brand-name{color:#f6f8fc;letter-spacing:-.04em}
.aj-byline{color:#aab6c7;margin:5px 0 0;font-size:.97rem}
.aj-users{color:#bcc8d6;margin:0 0 4px;font-size:.9rem;line-height:1.35;overflow-wrap:normal;word-break:normal}
[hidden]{display:none!important}
.aj-two{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px}
.aj-two .aj-btn{margin:0;font-size:1rem;padding:10px 4px}
.aj-actions{margin-bottom:18px}
.aj-home-copy{max-width:60ch;color:#e0e4eb;line-height:1.7}
.aj-home-copy p{margin:0 0 1.15em}
.aj-request{margin:6px 0 24px;min-height:64px;font-size:1.3rem;background:var(--accent);color:#001018;border-color:#001018}
.aj-feature-list{list-style:none;margin:0;padding:0;max-width:70ch}
.aj-feature-list li{margin:0 0 20px;padding:2px 0 2px 16px;border-left:6px solid var(--accent)}
.aj-feature-name{display:block;font-size:1.12rem;font-weight:800;color:var(--accent);margin:0 0 4px}
.aj-feature-text{margin:0;color:#e0e4eb;line-height:1.6}
.aj-social{display:flex;flex-wrap:wrap;gap:12px;margin:0}
.aj-btn.aj-social-btn{flex:1 1 calc(50% - 6px);max-width:calc(50% - 6px);min-height:56px;margin:0;font-size:1.05rem;background:#101820;color:#fff;border-color:var(--accent)}
.aj-social-off{opacity:.68;border-style:dashed;color:#e6ebf1;cursor:not-allowed}
.aj-social-heading{margin:30px 0 14px}
.aj-admin-title{font-size:1.6rem;margin:10px 0 18px;color:var(--accent);text-align:center}
.aj-admin-quiet{margin:40px 0 0}
.aj-btn.aj-admin-login{width:100%;min-height:56px;margin:0;font-size:1.1rem;background:#101820;color:#d7dee6;border-color:#3c4a5a}
.aj-contact-details{margin:22px 0 0}
.aj-contact-line{display:flex;flex-direction:column;align-items:flex-start;gap:2px;margin:0 0 14px;color:#e0e4eb}
.aj-contact-line strong{color:var(--accent);font-size:1rem}
.aj-contact-line a{display:inline-flex;align-items:center;min-height:50px;color:var(--accent);font-size:1.1rem}
.aj-contact-line span{display:inline-flex;align-items:center;min-height:50px}
.aj-contact-off{opacity:.55}
.aj-choices>div{min-width:0}
.aj-choices select{min-width:0;padding-inline:8px;font-size:1rem}
.aj-footer{margin-top:24px;border-top:1px solid #30333b;padding-top:12px;display:flex;flex-wrap:wrap;align-items:center;gap:2px 18px}
.aj-footer-link{display:inline-flex;align-items:center;min-height:52px;text-underline-offset:4px;padding-inline:6px}
.aj-wrap input[type=tel]{width:100%;min-height:56px;padding:14px;background:#000;color:#fff;border:3px solid #3c4a5a;border-radius:14px;font:inherit}
.aj-switch label{flex:1;min-height:52px;display:flex;align-items:center}
.aj-project-edit{min-width:0}
.aj-music-list{list-style:none;margin:18px 0 0;padding:0}
.aj-music-row{display:grid;grid-template-columns:44px minmax(0,1fr) 148px;gap:8px;align-items:start;padding:14px 0;border-top:1px solid #30333b}
.aj-music-art{width:44px;height:44px;position:relative;display:grid;place-items:center;background:#172134;color:#b8d6ff;border-radius:6px;overflow:hidden}
.aj-music-art img{position:absolute;inset:0;object-fit:cover}
.aj-music-meta{min-width:0;overflow-wrap:anywhere}
.aj-music-meta h3{color:#f5f6f9;font-size:1rem;line-height:1.3;margin:0}
.aj-music-meta p{color:#aab6c7;font-size:.85rem;line-height:1.35;margin:4px 0}
.aj-music-credit{display:flex;gap:2px 5px;flex-wrap:wrap;font-size:.68rem;line-height:1.2}
.aj-music-credit a{display:inline-flex;align-items:center;min-height:50px}
.aj-music-actions{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:4px}
.aj-music-actions .aj-btn{min-height:52px;min-width:0;padding:2px;margin:0;font-size:.75rem;border-width:1px}
.aj-music-actions .aj-download{color:#000}
.aj-music-empty:empty{margin:0}
#music-next{min-height:2px}
.aj-music-status:not(:empty){background:#111a28;padding:8px;color:#f0f6ff}
@media(max-width:350px){.aj-wrap{padding-inline:12px}.aj-music-row{grid-template-columns:36px minmax(0,1fr) 138px;gap:6px}.aj-music-art,.aj-music-art img{width:36px;height:36px}.aj-music-actions .aj-btn{font-size:.7rem}}
.aj-music-row.aj-artist-row{grid-template-columns:44px minmax(0,1fr) 96px;align-items:center}
.aj-artist-heading{margin:20px 0 0;font-size:1.1rem;color:var(--accent)}
.aj-row-media{position:relative;width:44px;height:44px;transition:width .22s ease,height .22s ease}
.aj-row-media .aj-music-art{position:absolute;inset:0}
.aj-row-media .aj-music-art img{width:100%;height:100%}
.aj-row-video{position:absolute;inset:0;background:#000;border-radius:6px;overflow:hidden}
.aj-row-video iframe{position:absolute;inset:0;width:100%;height:100%;border:0}
.aj-artist-player{margin:14px 0 6px;background:#0d1420;border:1px solid #30333b;border-radius:12px;padding:8px}
.aj-artist-player[hidden]{display:none}
.aj-row-fallback{display:inline-block;margin:8px 0 0;min-height:50px;line-height:1.3;text-align:center}
.aj-music-row.aj-pdf-row{grid-template-columns:52px minmax(0,1fr) 94px;align-items:center}
.aj-pdf-cover{width:52px;height:68px;background:#172134;border-radius:6px;overflow:hidden}
.aj-pdf-cover img{width:100%;height:100%;object-fit:cover}
.aj-pdf-actions{display:flex;flex-direction:column;gap:8px}
.aj-pdf-actions .aj-btn{min-height:50px;padding:8px 6px;font-size:.92rem;text-align:center;display:flex;align-items:center;justify-content:center}
.aj-pdf-actions .aj-dl{background:#101820;color:#fff;border-color:#4DA3FF}
@media(max-width:350px){.aj-music-row.aj-pdf-row{grid-template-columns:44px minmax(0,1fr) 86px}.aj-pdf-cover{width:44px;height:58px}}

.aj-yt{display:block;width:100%;aspect-ratio:16/9;border:0;border-radius:8px;background:#000}
.aj-yt-wrap{position:relative;width:100%;aspect-ratio:16/9;min-height:200px;background:#000;border-radius:8px;overflow:hidden;margin:0 0 4px}
.aj-yt-wrap iframe,.aj-yt-wrap>div{position:absolute;inset:0;width:100%;height:100%;border:0}
.aj-artist-fallback{display:inline-block;margin:10px 0 4px;min-height:50px;line-height:1.3;text-align:center}
@media(max-width:350px){.aj-music-row.aj-artist-row{grid-template-columns:36px minmax(0,1fr) 88px}}
.aj-music-row.aj-radio-row{grid-template-columns:44px minmax(0,1fr) 70px;align-items:center}
.aj-book-active{background:#111a28}
.aj-radio-row .aj-btn{padding:6px;font-size:.8rem;min-height:52px}
.aj-radio-row .aj-music-meta p{margin:3px 0 0;font-size:.82rem;line-height:1.35}
@media(max-width:350px){.aj-music-row.aj-radio-row{grid-template-columns:36px minmax(0,1fr) 70px}}
.aj-download-format{margin:18px 0 0}
.aj-download-format .aj-btn{background:#101820;color:#fff;border-color:#4DA3FF;font-size:1.05rem}
.aj-download-format .aj-btn[aria-pressed=true]{background:#FFD400;color:#000;border-color:#FFD400}
.aj-download-linkrow{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:10px;align-items:stretch}
.aj-download-paste{width:auto;min-width:104px;margin:0;padding:10px 14px;background:#101820;color:#fff;border-color:#4DA3FF;font-size:1.05rem}
.aj-download-paste-status:empty{margin:0;min-height:0}
.aj-download-start{margin-top:14px}
.aj-download-message:empty{margin:0;min-height:0}
.aj-download-maintenance{color:#A9BCD0;font-size:.9rem;margin:14px 0 0}
.aj-metro{max-width:640px}
.aj-metro label{display:block;font-weight:700;margin:16px 0 6px;color:#f5f6f9}
.aj-metro-beat{display:flex;align-items:center;gap:10px;font-size:1.15rem;font-weight:800;color:#f5f6f9;margin:16px 0 4px}
.aj-metro-dot{width:22px;height:22px;border-radius:50%;background:#2b3444;display:inline-block}
.aj-metro-dot.flash{background:#FFD400;box-shadow:0 0 0 6px rgba(255,212,0,.22)}
.aj-metro-toggle{margin-top:8px}
.aj-metro-bpm-row{display:grid;grid-template-columns:56px minmax(0,1fr) 56px;gap:10px;align-items:stretch}
.aj-metro-bpm-row .aj-btn{margin:0;min-height:56px;background:#101820;color:#fff;border-color:#4DA3FF;font-size:1.4rem}
.aj-metro-tap{margin-top:12px;background:#101820;color:#fff;border-color:#4DA3FF}
.aj-tone{max-width:640px}
.aj-tone label{display:block;font-weight:700;margin:16px 0 6px;color:#f5f6f9}
.aj-tone-pair{display:grid;grid-template-columns:minmax(0,1fr) 96px;gap:10px}
.aj-tone-readout{font-size:1.15rem;font-weight:800;color:#f5f6f9;margin:12px 0 4px}
.aj-tone-safety{border-left:8px solid #FFD400;background:#191500;padding:10px 12px;border-radius:8px;color:#ffe98a;margin:14px 0 0}
.aj-tone input[type=range]{width:100%;min-height:44px;accent-color:#FFD400}
.aj-tone-toggle{margin-top:12px}
.aj-tone-scale,.aj-tone-sweep{background:#101820;color:#fff;border-color:#4DA3FF}
.aj-tone-scale{margin-top:12px}
.aj-tone-sweep{margin-top:12px}
.aj-songs-choices{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px;margin:14px 0 6px}
.aj-songs-choices label{display:block;font-weight:700;margin:0 0 6px;color:#f5f6f9;font-size:.95rem;line-height:1.2}
.aj-songs-choices select{width:100%;min-width:0;font-size:.95rem;padding:10px 8px;text-overflow:ellipsis}
@media(max-width:350px){.aj-songs-choices{gap:8px}.aj-songs-choices select{font-size:.85rem;padding:8px 6px}.aj-songs-choices label{font-size:.85rem}}
.aj-metro .aj-metro-switch{display:flex;align-items:center;gap:10px;min-height:52px;margin:10px 0 0}
.aj-metro .aj-metro-switch label{margin:0;font-weight:600}
.aj-metro-switch input{width:26px;height:26px;flex:0 0 auto;accent-color:#45E08A}
.aj-metro input[type=range]{width:100%;min-height:44px;accent-color:#FFD400}
.aj-metro-caption{font-weight:700;margin:18px 0 6px;color:#f5f6f9}
.aj-metro-presets{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:8px}
.aj-metro-presets .aj-btn{margin:0;min-height:52px;background:#101820;color:#fff;border-color:#4DA3FF;font-size:.95rem}
@media(max-width:350px){.aj-metro-presets{grid-template-columns:repeat(2,minmax(0,1fr))}}
@media (min-width:700px){.aj-wrap{padding:30px 24px 70px}}
.aj-news-tools{display:flex;flex-wrap:wrap;gap:10px;margin:16px 0 0}
.aj-news-tools .aj-btn{width:auto;flex:1 1 160px;min-width:0;margin:0;min-height:56px;font-size:1.02rem;padding:10px 12px}
.aj-news-tools .aj-btn,.aj-news-top .aj-btn{background:var(--action)!important;color:#101010!important}
.aj-news-tools .aj-btn.aj-news-stop{background:#101820!important;color:#fff!important;border-color:#4DA3FF}
.aj-news-list{list-style:none;margin:20px 0 0;padding:0}
.aj-news-list[aria-busy=true]{opacity:.65}
.aj-news-row{padding:16px 0;border-top:1px solid #30333b}
.aj-news-top{display:flex;gap:10px;align-items:flex-start}
.aj-news-top h3{flex:1 1 auto;min-width:0;margin:0;font-size:1.04rem;line-height:1.35;color:#F2F7FF;overflow-wrap:anywhere}
.aj-news-top .aj-btn{flex:0 0 auto;width:auto;min-width:76px;min-height:48px;margin:0;padding:8px 12px;font-size:.92rem}
.aj-news-meta{color:#A9BCD0;font-size:.92rem;margin:6px 0 0}
.aj-news-sum{color:#C9D6E4;font-size:.98rem;margin:6px 0 0;overflow-wrap:anywhere}
@media(max-width:350px){.aj-news-top .aj-btn{min-width:62px;font-size:.85rem;padding:8px 8px}}
@media (prefers-reduced-motion:reduce){*{transition:none!important;animation:none!important}}
"""

PUBLIC_JS = """
(function(){
  var form=document.getElementById('aj-form');
  if(!form){return;}
  var textEl=document.getElementById('aj-text');
  var langEl=document.getElementById('aj-lang');
  var engineEl=document.getElementById('aj-engine');
  var voiceDataEl=document.getElementById('aj-voice-data');
  var voiceEl=document.getElementById('aj-voice');
  var playBtn=document.getElementById('aj-play');
  var dlBtn=document.getElementById('aj-download');
  var statusEl=document.getElementById('aj-status');
  var alertEl=document.getElementById('aj-alert');
  var audioEl=document.getElementById('aj-audio');
  var counter=document.getElementById('aj-counter');
  var direct=document.getElementById('aj-direct');
  var directLabel=document.getElementById('aj-direct-label');
  var deviceHint=document.getElementById('aj-device-hint');
  var cloudHint=document.getElementById('aj-cloud-hint');
  var blobUrl=null, lastName='aj-speech', busy=false, unlocked=false;

  var cloudEngine=form.getAttribute('data-cloud-engine')||'';
  var synth=window.speechSynthesis||null;
  var deviceOk=!!(synth&&window.SpeechSynthesisUtterance);
  var deviceVoices=[];
  var speaking=false;

  var SILENT='data:audio/wav;base64,UklGRiQAAABXQVZFZm10IBAAAAABAAEAgD4AAAB9AAACABAAZGF0YQAAAAA=';

  function isDevice(){return !!(engineEl&&engineEl.value==='device');}
  function langLabel(){
    if(!langEl){return 'this language';}
    if(langEl.options&&langEl.options.length){return langEl.options[langEl.selectedIndex].text||langEl.value;}
    return langEl.value||'this language';
  }
  function stopSpeech(){
    speaking=false;
    if(synth){try{synth.cancel();}catch(e){}}
  }
  function loadDeviceVoices(){
    if(!deviceOk){return;}
    try{var list=synth.getVoices();if(list&&list.length){deviceVoices=list;}}catch(e){}
  }
  function deviceListFor(code){
    var want=(code||'').toLowerCase(), base=want.split('-')[0], exact=[], loose=[];
    for(var i=0;i<deviceVoices.length;i++){
      var v=deviceVoices[i], vl=(v.lang||'').toLowerCase();
      if(vl===want){exact.push(v);}
      else if(base&&vl.split('-')[0]===base){loose.push(v);}
    }
    return exact.concat(loose);
  }
  function setStatus(message,kind){
    if(kind==='error'){
      if(alertEl){alertEl.textContent=message;}
      if(statusEl){statusEl.textContent='';}
      return;
    }
    if(alertEl){alertEl.textContent='';}
    statusEl.textContent=message;
    statusEl.removeAttribute('data-kind');
    if(kind){statusEl.setAttribute('data-kind',kind);}
  }
  function beacon(){
    try{
      fetch('/api/event',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({type:'download'})});
    }catch(e){}
  }
  function setBusy(value){
    busy=value;
    if(playBtn){playBtn.setAttribute('aria-disabled',String(value));}
    if(dlBtn){dlBtn.disabled=value;}
    for(var control of [textEl,langEl,voiceEl,engineEl,direct]) {
      if(control && (control.type!=='hidden') && (control!==engineEl||engineEl.value)) control.disabled=value;
    }
  }
  function unlock(){
    if(unlocked||!audioEl){return;}
    unlocked=true;
    try{audioEl.src=SILENT;var p=audioEl.play();if(p&&p.catch){p.catch(function(){});}}catch(e){}
  }
  function syncDirect(){if(directLabel) directLabel.hidden=!(engineEl&&engineEl.value==='free');}
  function syncHints(){
    var device=isDevice();
    if(deviceHint) deviceHint.hidden=!device;
    if(cloudHint) cloudHint.hidden=device;
  }
  function downloadLabel(){
    if (!dlBtn) return;
    dlBtn.textContent = 'Download the voice';
    var hint = document.getElementById('aj-save-hint');
    if (hint) { hint.hidden = !isDevice(); }
  }
  function invalidateAudio(){
    stopSpeech();
    downloadLabel();
    if (blobUrl) { URL.revokeObjectURL(blobUrl); blobUrl=null; }
    if (audioEl) { audioEl.pause(); audioEl.removeAttribute('src'); audioEl.hidden=true; }
    if (statusEl) statusEl.textContent='';
  }
  function fillDeviceVoices(){
    if(!voiceEl) return;
    var list=deviceListFor(langEl?langEl.value:'');
    var current=voiceEl.value;
    voiceEl.replaceChildren();
    if(list.length){
      for(var i=0;i<list.length;i++){
        var v=list[i];
        voiceEl.add(new Option(v.name+' ('+v.lang+')', v.voiceURI));
      }
      var picked=false;
      for(var j=0;j<list.length;j++){ if(list[j].voiceURI===current){ voiceEl.value=current; picked=true; } }
      if(!picked) voiceEl.value=list[0].voiceURI;
    } else {
      voiceEl.add(new Option(deviceOk?'Device voice for this language':'No device voice in this browser','auto'));
    }
  }
  function refreshVoices(quiet) {
    invalidateAudio();
    syncDirect();
    syncHints();
    if (!engineEl || !voiceEl || !voiceDataEl) return;
    if (engineEl.value === 'device') {
      fillDeviceVoices();
      if (!quiet) {
        var n = voiceEl.options.length;
        if (deviceVoices.length) setStatus('Voice list updated. ' + n + (n === 1 ? ' device voice.' : ' device voices.'));
        else setStatus('The device voices are not listed yet. Press Play and this browser will use the best voice it has for ' + langLabel() + '.');
      }
      return;
    }
    var map=JSON.parse(voiceDataEl.textContent);
    var list=(map[engineEl.value]||{})[langEl.value]||[];
    var current=voiceEl.value;
    voiceEl.replaceChildren();
    for (var entry of list) voiceEl.add(new Option(entry[1], entry[0]));
    var choices=list.map(function(entry){return entry[0];});
    if (choices.includes(current)) voiceEl.value=current;
    else if (choices.includes(voiceDataEl.dataset.default)) voiceEl.value=voiceDataEl.dataset.default;
    if (!quiet) setStatus('Voice list updated. '+list.length+(list.length===1?' voice.':' voices.'));
  }
  syncDirect();
  syncHints();
  textEl.addEventListener('input', invalidateAudio);
  if(voiceEl) voiceEl.addEventListener('change', invalidateAudio);
  if(direct) direct.addEventListener('change', invalidateAudio);
  if (engineEl) engineEl.addEventListener('change', function(){ refreshVoices(false); downloadLabel(); });
  if (langEl) langEl.addEventListener('change', function(){ refreshVoices(false); });
  if(textEl&&counter){
    textEl.addEventListener('input',function(){counter.textContent=textEl.value.length+' of '+textEl.maxLength+' characters';});
  }
  function payload(mode,engineOverride,voiceOverride){
    return JSON.stringify({
      text:textEl?textEl.value:'',
      language:langEl?langEl.value:'en-IN',
      engine:engineOverride||(engineEl?engineEl.value:''),
      voice:(typeof voiceOverride==='string')?voiceOverride:(voiceEl?voiceEl.value:''),
      read_as_written:!!(direct&&!directLabel.hidden&&direct.checked),
      mode:mode
    });
  }
  function ask(mode,engineOverride,voiceOverride){
    return fetch('/api/speak',{method:'POST',headers:{'Content-Type':'application/json'},body:payload(mode,engineOverride,voiceOverride)})
      .then(function(r){return r.json().catch(function(){return {ok:false,message:'Something went wrong. Please try again.'};});})
      .catch(function(){return {ok:false,message:'Could not reach the server. Check your internet connection.'};});
  }
  function toBlob(data,mime){
    var binary=atob(data),len=binary.length,bytes=new Uint8Array(len);
    for(var i=0;i<len;i++){bytes[i]=binary.charCodeAt(i);}
    return new Blob([bytes],{type:mime||'audio/mpeg'});
  }
  function saveBlob(data){
    var blob=toBlob(data.audio,data.mime);
    var url=URL.createObjectURL(blob);
    var a=document.createElement('a');
    a.href=url;a.download=data.filename||'aj-speech.mp3';document.body.appendChild(a);a.click();document.body.removeChild(a);
    setTimeout(function(){URL.revokeObjectURL(url);},20000);
  }
  function speakOnDevice(){
    var value=textEl?textEl.value.trim():'';
    if(!value){setStatus('Type or paste some text first.','error');if(textEl){textEl.focus();}return;}
    if(speaking){stopSpeech();setStatus('Stopped reading.','');return;}
    loadDeviceVoices();
    var list=deviceListFor(langEl?langEl.value:'');
    var chosen=null;
    for(var i=0;i<list.length;i++){ if(voiceEl&&list[i].voiceURI===voiceEl.value){chosen=list[i];break;} }
    if(!chosen&&list.length){chosen=list[0];}
    if(!chosen&&deviceVoices.length){
      setStatus('This device has no ' + langLabel() + ' voice, so it cannot read this text aloud. Choose a cloud voice to hear it.','error');
      return;
    }
    stopSpeech();
    var utterance;
    try{
      utterance=new SpeechSynthesisUtterance(value);
      utterance.lang=(chosen&&chosen.lang)||(langEl?langEl.value:'');
      if(chosen){try{utterance.voice=chosen;}catch(e){}}
      utterance.onstart=function(){
        speaking=true;
        setStatus('Reading on this device' + (chosen?(' with '+chosen.name):(' with the best voice this browser has for ' + langLabel())) + '. Nothing is sent over the internet.','ok');
      };
      utterance.onend=function(){speaking=false;setStatus('Finished reading.','ok');};
      utterance.onerror=function(event){
        speaking=false;
        var why=event&&event.error?event.error:'';
        if(why==='language-unavailable'||why==='voice-unavailable'||why==='synthesis-failed'||why==='synthesis-unavailable'){
          setStatus('This device could not speak ' + langLabel() + ' with its own voice. Choose a cloud voice to hear it.','error');
        } else {
          setStatus('The device voice stopped before the end' + (why?(' ('+why+')'):'') + '. Choose a cloud voice to try again.','error');
        }
      };
      setStatus('Starting the device voice.','');
      synth.speak(utterance);
    }
    catch(e){
      speaking=false;
      setStatus('This device could not start its own voice. Choose a cloud voice to hear it.','error');
    }
  }
  if(form){
    form.addEventListener('submit',function(event){
      event.preventDefault();
      if(busy){return;}
      if(isDevice()){
        if(!deviceOk){setStatus('This browser cannot use the device voice. Choose a cloud voice instead.','error');return;}
        speakOnDevice();
        return;
      }
      unlock();
      var value=textEl?textEl.value.trim():'';
      if(!value){setStatus('Type or paste some text first.','error');if(textEl){textEl.focus();}return;}
      setBusy(true);
      setStatus('Working. This can take a few seconds.','');
      ask('play').then(function(data){
        setBusy(false);
        if(!data.ok){setStatus(data.message||'Something went wrong. Please try again.','error');return;}
        var blob=toBlob(data.audio,data.mime);
        if(blobUrl){URL.revokeObjectURL(blobUrl);}
        blobUrl=URL.createObjectURL(blob);
        lastName=data.filename||'aj-speech.mp3';
        if(audioEl){audioEl.hidden=false;audioEl.src=blobUrl;var p=audioEl.play();if(p&&p.catch){p.catch(function(){});}}
        // The same audio that was just played is what the download saves, so the button
        // can say exactly how big the file is before he presses it.
        if (dlBtn) { dlBtn.textContent = 'Download the voice (' + Math.max(1, Math.round(blob.size / 1024)) + ' KB)'; }
        var msg=(data.message||'Audio ready.')+' Spoken in '+data.language+'. Voice '+data.voice+'.'+(data.engine_name?(' Engine: '+data.engine_name+'.'):'')+' Press Download the voice to keep this as a file.';
        setStatus(msg,'ok');
      });
    });
  }
  if(dlBtn){
    dlBtn.addEventListener('click',function(){
      if(busy){return;}
      if(blobUrl){
        var a=document.createElement('a');
        a.href=blobUrl;a.download=lastName;document.body.appendChild(a);a.click();document.body.removeChild(a);
        beacon();
        setStatus('Download started. The audio file is saving to your phone.','ok');
        return;
      }
      unlock();
      var value=textEl?textEl.value.trim():'';
      if(!value){setStatus('Type or paste some text first.','error');return;}
      if(isDevice()){
        if(!cloudEngine){
          setStatus('The device voice cannot be saved as a file, and no cloud voice is switched on, so no file can be made.','error');
          return;
        }
        setBusy(true);
        setStatus('The device voice cannot be saved as a file. Making the file with a cloud voice instead. This one counts against the daily limit.','');
        ask('download',cloudEngine,'').then(function(data){
          setBusy(false);
          if(!data.ok){setStatus(data.message||'Something went wrong. Please try again.','error');return;}
          saveBlob(data);
          setStatus('Download started. This file was made with a cloud voice, because the device voice cannot be saved.','ok');
        });
        return;
      }
      setBusy(true);
      setStatus('Making the file. This can take a few seconds.','');
      ask('download').then(function(data){
        setBusy(false);
        if(!data.ok){setStatus(data.message||'Something went wrong. Please try again.','error');return;}
        saveBlob(data);
        setStatus('Download started. The audio file is saving to your phone.','ok');
      });
    });
  }

  // Device voices: the list often arrives late, and on iOS it can be empty until the
  // first interaction, so it is loaded again on voiceschanged, after short delays and
  // at the moment Play is pressed.
  loadDeviceVoices();
  if(deviceOk){
    // Late-arriving voices must only fill the voice list. They must never stop a reading
    // that is already playing or wipe the status message while it is being read out.
    var voicesReady=function(){
      loadDeviceVoices();
      if(isDevice()&&voiceEl&&(!deviceVoices.length||voiceEl.options.length<deviceVoices.length)) fillDeviceVoices();
    };
    try{ synth.addEventListener('voiceschanged',voicesReady); }catch(e){}
    try{ synth.onvoiceschanged=voicesReady; }catch(e){}
    setTimeout(voicesReady,600);
    setTimeout(voicesReady,1800);
  } else {
    var deviceOption=engineEl?engineEl.querySelector('option[value="device"]'):null;
    if(deviceOption){deviceOption.disabled=true;}
    if(isDevice()){
      if(cloudEngine){
        engineEl.value=cloudEngine;
        refreshVoices(true);
        setStatus('This browser cannot use the device voice, so the cloud voices will be used instead.','');
      } else {
        setStatus('This browser cannot use the device voice, and no cloud voice is switched on.','error');
      }
    }
  }
  if(isDevice()){refreshVoices(true);}
  downloadLabel();
})();
"""


def esc(value):
    return html_escape(str(value), quote=True)


def project_url(value):
    try:
        u = urllib.parse.urlsplit((value or '').strip())
        if u.scheme in ('http', 'https') and u.hostname and not u.username and not u.password and not re.search(r'[\s\\]', value):
            return u.geturl()
    except ValueError:
        pass
    return ''


# Every public page: its path and its own one-line description. Nothing here claims
# anything the page does not do.
PAGE_PATHS = {
    'home': '/', 'speech': '/tts', 'tracks': '/tracks', 'music': '/music', 'songs': '/songs', 'artist': '/artist',
    'radio': '/radio', 'news': '/news', 'books': '/books', 'pdfbooks': '/pdf-books', 'kids': '/kids', 'download': '/download',
    'tools': '/tools',
    'metronome': '/metronome', 'tone': '/tone', 'about': '/about', 'developer': '/developer',
    'projects': '/projects', 'feedback': '/feedback', 'admin': '/admin',
    'tuner': '/tools/tuner', 'tap': '/tools/tap', 'decibel': '/tools/decibel',
    'recorder': '/tools/recorder', 'timer': '/tools/timer', 'words': '/tools/words',
    'password': '/tools/password', 'qr': '/tools/qr', 'convert': '/tools/converter', 'images': '/tools/images',
    'audiocut': '/tools/audio-cut', 'denoise': '/tools/noise',
    'contrast': '/tools/contrast', 'dictate': '/tools/speech',
}
PAGE_META = {
    'home': 'Text to speech, Internet Archive music and songs, radio, books, children\'s stories and a set of '
            'browser tools, all free and with no account.',
    'speech': 'Turn text into speech in English, Malayalam, Hindi, Tamil, Telugu or Kannada. The phone own '
              'voice is free and unlimited; the cloud voices sound better and are limited by a daily count.',
    'tracks': 'Music World: Tracks, openly licensed music you can download, and Songs, Christian songs from '
              'the Internet Archive, plus the metronome, tuner and tone generator.',
    'artist': 'Pick a language and an artist, then play their songs inside this page. Hindi, Malayalam and '
              'Tamil to start with.',
    'music': 'Play free, openly licensed music from independent artists, and download a track where its licence '
             'allows it.',
    'songs': 'Christian songs from the Internet Archive in 23 languages, including Malayalam, Tamil, Hindi and '
             'English. Pick a language and press Play.',
    'radio': 'Live radio stations by language, played in your browser. Pick a language and press Play.',
    'news': 'Today\'s headlines in Malayalam, English, Tamil, Kannada, Telugu or Hindi, from newspapers that '
            'publish free news feeds. Listen to one headline or to all of them, read aloud in the language '
            'you choose.',
    'books': 'Free public-domain audiobooks from LibriVox, streamed from the Internet Archive, playing one '
             'section after another.',
    'pdfbooks': 'PDF books in Malayalam, English, Hindi and Tamil from the Internet Archive. Pick a language, '
                'then open or download the PDF.',
    'kids': 'Children\'s stories and songs: LibriVox recordings, plus Malayalam children\'s stories and songs '
            'from the Internet Archive.',
    'download': 'A page for saving video or audio from a link. It is under maintenance at the moment.',
    'tools': 'Small tools that run in your own browser: tap tempo, a decibel meter, a recorder, a stopwatch '
              'and timer, a word counter, a password generator, a QR code maker, a unit converter, a contrast '
              'checker and speech to text.',
    'metronome': 'A steady metronome from 20 to 300 beats per minute, with beat counts and subdivisions, running '
                 'in your browser.',
    'tone': 'A tone generator with notes, octaves, wave shapes, scale playback and a hearing sweep.',
    'tuner': 'A tuner that listens to one note and shows the nearest note and whether it is sharp or flat. '
             'Nothing is recorded.',
    'tap': 'Tap a button in time and read the tempo in beats per minute.',
    'decibel': 'A rough loudness reading from the microphone, with a plain warning that it is not a calibrated '
               'instrument.',
    'recorder': 'Record from the microphone, play it back and download the file. The recording stays on your '
                'device.',
    'timer': 'A stopwatch and a countdown timer with an alarm, both running in your browser.',
    'words': 'Count the words and characters in your text and see how long it takes to read.',
    'password': 'Make a random password with the length and character types you choose, then copy it.',
    'qr': 'Turn a link or any text into a QR code you can scan or download.',
    'images': 'Make a PDF from photos or screenshots, and compress, resize or change the format of an image. '
              'Everything happens in your own browser; nothing is uploaded.',
    'convert': 'Convert length, weight, volume, area, speed, time, data and temperature.',
    'contrast': 'Check the contrast between two colours and see whether the pair passes WCAG AA or AAA.',
    'dictate': 'Dictate with the speech engine built into your browser, then copy the text.',
    'about': 'What AJ Library is, who made it, and how it handles your text.',
    'developer': 'Who makes AJ Library, how the site is built, and the admin login for the person who runs it.',
    'projects': 'Small side projects by Ajeesh, including an image describer that runs on Telegram.',
    'feedback': 'Suggest a feature or report a problem with AJ Library. Every message is read.',
}
OG_IMAGE = SITE_URL + '/avatar.jpg'


def _head(title, key='', description='', noindex=False):
    path = PAGE_PATHS.get(key, '/')
    url = SITE_URL + ('' if path == '/' else path)
    parts = ['<!doctype html><html lang="en"><head><meta charset="utf-8">',
             '<meta name="viewport" content="width=device-width,initial-scale=1">',
             '<meta name="theme-color" content="#000000">',
             '<title>' + esc(title) + '</title>']
    if description:
        parts.append('<meta name="description" content="' + esc(description) + '">')
    if noindex:
        parts.append('<meta name="robots" content="noindex, nofollow">')
    else:
        parts.append('<link rel="canonical" href="' + esc(url) + '">')
        parts.append('<meta property="og:type" content="website">')
        parts.append('<meta property="og:site_name" content="' + esc(APP_TITLE) + '">')
        parts.append('<meta property="og:title" content="' + esc(title) + '">')
        parts.append('<meta property="og:description" content="' + esc(description) + '">')
        parts.append('<meta property="og:url" content="' + esc(url) + '">')
        parts.append('<meta property="og:image" content="' + esc(OG_IMAGE) + '">')
        parts.append('<meta name="twitter:card" content="summary">')
        parts.append('<meta name="twitter:title" content="' + esc(title) + '">')
        parts.append('<meta name="twitter:description" content="' + esc(description) + '">')
        parts.append('<meta name="twitter:image" content="' + esc(OG_IMAGE) + '">')
    parts.append('<style>' + BASE_CSS + '</style></head>')
    return ''.join(parts)


# His photo, cropped to the face and embedded, so the page needs no second request and
# no outside host. 256x256 JPEG, about 8 KB before encoding.
AVATAR_JPEG_B64 = (
    "/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAAYEBAUEBAYFBQUGBgYHCQ4JCQgICRINDQoOFRIWFhUSFBQXGiEcFxgfGRQUHScd"
    "HyIjJSUlFhwpLCgkKyEkJST/2wBDAQYGBgkICREJCREkGBQYJCQkJCQkJCQkJCQkJCQkJCQkJCQkJCQkJCQkJCQkJCQkJCQk"
    "JCQkJCQkJCQkJCQkJCT/wgARCAEAAQADASIAAhEBAxEB/8QAGwAAAgMBAQEAAAAAAAAAAAAAAAECBAUDBgf/xAAZAQEAAwEB"
    "AAAAAAAAAAAAAAAAAQIDBAX/2gAMAwEAAhADEAAAAdpt8miG4JsAbE2CbEDABkkmCGhKSREYJMlFSRFSRFSRNjrYBgxiYAwB"
    "ggBgmCGSQ0IYhJgkwipKSUkRjNEmnWwxgDAABgDBrJoy9FzwaqPW9PJ6hrgyB1giKTEpxkk0JSQk0SadbDGAMQwAkRwNHElR"
    "yq3Dat55kJjXsYkj6Zz8Np5z9D6eV61nazs3TRa6zgJNCUkJMGDrYaYNMAiOpnZErnmOlHWOXPmtK9ISmc3OBO1XIbtLMuw9"
    "h6znm420+YRCAkkwSYDCthgAA6Vzzsq/lYVdosdJ6FNczRvWMtsjj6zpWcG7pNGRX3OKPDdNDG6+X2+Fk6MV+lieUtNAAJMA"
    "HW4DQgBfMvp3yXRx71NXRvdu74PQj0hM7OAiUUpqc1C9OHj/AG/nNcsfYxPQb830RiwswAAEADTrcaYJoPmn0zBvHzraxPRX"
    "v6CPStxdljtn95WiHSJUXzRDhPhrj0yNjNvn5XfxPSdHN7loxliBiIMQlsK3YMAAQj5ftdOttOmZeo49GXwhrdOFraxvQcfZ"
    "h+f3sffnrW131xuXM3Zyt4X6D476dvyyB5yk0JxYxBOSKatoGIggE+V61tGvRW46PPLoyoanXSlfSjZx2ycb09PfkxJaM71q"
    "XO8KKHrvCe725WNKiaEmgAOgimrEoltMYNPjr9ijTqudONjPYjKMSX/KXpaVLEta82j1rTrafBcr51fY+d9HpzSUlOaTQgAT"
    "CSCmoDiSSaWAVvO+pwK7LtTnl02o5OHpTbWDsXrwlzyNMPdVPP6+du0I9JpsalK9bCSamqTQgAAS0ymo04OUWlgiVK3JPke3"
    "Lll14vLeuaRlx05Ttl0tyrfn87udeMY2NTD9VOVi1XsTkJxBMIgwTSWNU1GODBpHx6CmBk+X38Nt0s593PfjS9BGXn+25Qtn"
    "Trd+GmGz6PD3bc0+0JwE0CaENANJYPPVMEsAaaJVsTzetaHrfJerr0UKezTy6KcFU0ytV6nXTDvsVLlHmvc+HudvF9OcZcmg"
    "CgAhjEpMQAs9mJpadKV2Pz/I3zlRtXunHO18edNfZwp3/L9ehT1+NmJbudb4cuNzE1w4Tt1fW8u76rxFLC/1w+c+u5dNZiys"
    "CYxM/8QAKRAAAgICAQIHAAIDAQAAAAAAAQIAAwQREgUTEBQhIjAxQCAyFSNBcP/aAAgBAQABBQL/AMM1CdTuTuHa2K09P1Eh"
    "RblNGytEZZdVvdYcz1rzBs2jinunGFTyIas8kP42IRcjqKyxmWNksjNd7kv1DdzY5BMozO4r5PlsoPy8L5j2VCUbNX4AJeVZ"
    "8uwcWd4TNnwDaAslWW9UW3vjHzvaue7RX86y1jRGvwMwSPkmZGboWsObPOc5b/huK+4+QKKTduvAw7O0oCw/O7BENltxveyp"
    "rL+UcwwAzjNQzUCwjULkjDr7l6cdPlCuxW5r82X7lzHppS28ud7nDke3KaA0twTFw2leFqeTUzySCWYi8ba+22PaKnTq2q1t"
    "bLyh/X5uqZnbl1jWECKnpXXxVaQYleiFnGa8DGEzUIMLzpnrm/PlW927fqg5MlA0tQE1EU+G5ucpubl1fNbF4NOlemWBxHzX"
    "+xhMZfev14D+Jm/DOr9fqdIqD5Pz9Yp7WckxfWz/AJAs4zU1NQiFYRBMwQj16JYRl/P1jD8zjLOmpyaNcqHzaRcqsxbAZuc9"
    "TvLDkJDerQTPX/WfQ9EUeY/B1Gjy+b0waotJjq0spcRd7xd7mU5Ed2JHcMTmJW9gOUOWNudLw1rr/B1/iZgjhi328RXTZkqd"
    "8sjB4TDBWf8AOof1poa2zJd8ayvuPTVZsj3phYrZN4AUfg68RwQcUOtnYJb3Hk5qqmvS+vlBWaHudL53dqlAgGj061acv8PW"
    "W5W6nEQpOO4tWvACWrCoaduKs4QwA/5Mfh6qv+0HY8NQwAhlEt+2BEBgjGbmOu81fw9Rq3KvRAYJub4y3qlocZbcMjqllZxM"
    "5skf1PKMZuYSc7F+vwZOuwp1AZygMdlA83TQxvrvj3qi4d1XJtEbhM3MTQqX6/Ayhlycby8Uzcyczth8iy0vW4lONUoyak1o"
    "rKstxA4sBiVG166+2q/X4ctOdC+GcjFsejI2KbYUvnlslo+HeIKX3QvFTMIbI+/wfUB34XV9m3nBrfpO9qeYMbJne5liDA2p"
    "zlFfapT7/CRBOo1c6ok9ZZjFo2LZBh2NBjmuHcadOx+4xifgKnY8czqFXetTUR4H1FbcLKIWAj3R3la91sXqNQtifX4sm3sU"
    "YmznkSyidwrPNanmo2XPMxeVpqAQWHeV0zM8wg+vw5nXKMaW9Uszgp7WQGBjCMNxsdDGxoa9RK5Ws+gfdfTa1FyMLE+b78Gs"
    "SoZFVff48T9jDvgjJyjVmOrTts0ShoFAlzcVx02X+6Op34QxerY2VNfLk5tGIMvrN+RApMB991SFNcYjcGou2PBlM4tAph9s"
    "yLRYy+1Sw2aya66/SnOyMYYnU6Mlf5f/xAAlEQACAQMEAQQDAAAAAAAAAAAAAQIDETAQEiExQQQgIlETMlD/2gAIAQMBAT8B"
    "/s3z2ywp3FSsOmjYWRNWeFkFd+x6VFxhZS7Ll1oxkusVJfIkR5F0TZwPrFTjYsbS3BJCQ0SWGPh6Iv4POkmVMMJcWEOqlwKU"
    "2ybaYqlyTJd4URZ+JX3FlboqJfRaxN46fRFkhjY3zic0j0v6jp/Q1MluZtHL5YXU0o1NkiLuNDiVZqJ2RkKXs//EACURAAIB"
    "BAIBAwUAAAAAAAAAAAABAgMREjAhMRATIEEEIjJQUf/aAAgBAgEBPwH9PbchRMTEx2RXttbVGJKdiVU9VmbMmQeSMbaIEuEX"
    "8osUnZkutEXZlX8fFn4QiHZLrTUf2kR8EuymuDk+Sb0z6EzM7ZF2HIvfU/OLXJi+/CWp+FTb5HGKEk0OFhC1NHqcWLiY5XFr"
    "Y0Jl7iRbVCk2fUq0hS/osSyQ2enlDQlcjQfydFWnmh8CkZlKm5iVkVKSZKk17P/EADUQAAEDAQUGBAQFBQAAAAAAAAEAAhEh"
    "AxASMUEgIkBRYXETMDJSI0KBoRRigpGxBHCSweH/2gAIAQEABj8C/sdkVGfa/XiZUhao757KWlVc6uYUONbjFwCk1Co5v78H"
    "LjAW66fpRYyeu96VIhvRSKXdAmDVqaTlOiGH0vMKQuZW86mVEbAlrqnqmzwWEmicGsZGUSoM7UNMarUuObz/AKW7nkeq9W4P"
    "usTyfCFAB8yFnZswMHq4GqoIUAnuiWz5EOJjosNlqKwsMoWp3eUqOALiYhbrR+or4tOgu+9+W1Ca3QVKwNrqZRDiM6LFofPD"
    "Jgaqgwu+63nEm/JclRZKqqFldCmFQNBKYHfOfsqZefgZ6uakmb+p8uFZ8A86TdCE+UVFzXfRR57m9bh5k3Amd2vAP5P3hcPO"
    "DdHCvAYmiXsqO1xdyvqVnsZ7AdcXchwNo3ScQRPMqBdJKz2KXVuf2m4WtZPA2fuTOtVQVTt+CB/kg1oc13dAtr0Qm/DGJ3LQ"
    "I2dJH5V4paC0cjCjMaFFvMQms0+bsoAgcDZt1zTW8gqhS1YvCGLmt4BZRfiaDPdA2tkZGqFmxsC+0sTEudwTG+2mxkpOzksr"
    "5HuHBPPYobZU7Jd+fgg/9JQHLYlEN/py4DkgXNLCdCt2ykc1D24dkv0b/PBPkSjsbyOAd11UNA+q9ME7MRHBFpyKDg4nFzvh"
    "uawoTqpxGVuNN3qWIXYQY6qJngzzbW+QsoWQ/dUYqM+6rhC3qKLnP+nClmml1bo3T3u1VTfRNbrrwuPVt9Lqfyv+qt/iuyGX"
    "fhvwbd55zPJT5P4QjDhoDz4V9pyFO6YT1ulmah0i/O+ArQ/mK8N5+I37jgy2z+LaCnRNbaYWxNAmP5G+om6h2Xnqm2g0TXty"
    "IngZe5re5Vp4T8bJzvwnYyK9JVaXEqbhG/Z+0qMXhv8Aa7zviPr7RmsNl8JnTMqpk6kqmQQe0rop8jw2VUKlU6eSqsNnaU5G"
    "qa1z8NpqDSdv/8QAKBABAAICAQIGAwEBAQEAAAAAAQARITFBUWEQMEBxgZEgocHR8LFg/9oACAEBAAE/IalSpUr1FeFf/APn"
    "1KlSpUr1XdqUdLfSIMVdbLl1VcuU5E/8ZdLL+pZVhT2iH3KlSvxfPIpUJfBLBH65lJ2Gb4/cyUXTnM2QbUZHrFmpj9Tlu11i"
    "PXE3MnmVA1fMuN1eEOsuUr4RK9EuIEsWFcBohtlXCn0qIBB2MksOIl1Kbs9oQbR3LFK0MqvwdmOYgCAKPCwrDm6XiF8HccTI"
    "6opiyvewU4HfpEle6xe64/UfQUSzJHAXb0n6xkMIWUMVepVnbHWjLrmMgOOsZC1qAVLOTM3TN8fJpL8+7gx3dqlpQ6pj5R0N"
    "TVq/yc74ZizoQDRg6efUMvSUQufF/UAzt3SmNTp1ZT3e8sm4DbEzeJxnMIKZ3ZcDWMF+GY9B9W2GwELHR7QLe3rz6DQ6DcS3"
    "+1D7sQY+9CIaTB2lVdyL3FaGDNwUbmdV+pcjPEbrhK1EFQHYalaxfYVCyr+KCY7D18/kCyoKv4Ufv2lr6yYaJZnpElXAtV/U"
    "6mx/9sEXSAsMYDEVce4WS0UlIkttk5tdTgvRqMQAAUHne8MGlvol1PuYq5JvVmYGryQi03KMM1LtypAHisJcEseSfEw1Kvkg"
    "zy8/yDd+dsg2DkPiZwxQshomRqYaC+kBa1faGPA+Ay2hGY6rFS3mJqDGCvLKVNvPnVeOsHUij9zKZhhhl+AmpUSbRjZNUZiI"
    "puFgtFdY484jYtUJ/wB3h6w0IFRVy6YfjVaiHgzlzI95kfaB8X6Cz1GHPIipqXdqU5lIuBuGaExXCMSRAtj0066KUJ4MB4YK"
    "EjFFamuY+Ny/LJWhS+CzG8WvBGlFTHCMZZx6uZkMwvEeqqd1NXaCr1PZ8mM3mvt+d+Q+FriV96nsk/ZjNmeoe2uQ5X8JbeRT"
    "mtxrStX1HzKxlcKdIMEOYRPvFe7AT7XFlttg2I9i+Q37MNhyfpBKWEV0tmEjBoPwfLfDAGVh6TswkusLMU/ES/vYzK5oHaMU"
    "o7OkOKEaqWRIPoOJiAqF0QuXe5RQ3LIO0OvoaN6F85lFixAOJ0kyxh/yBmjw63EMp3wxpu0G/wDEAFvgN/xseav8atimN4NJ"
    "cNiTKwynbuHLlmZxtTSsQElKmSNpY50k19Dp9if4R2WxUwR2RhKHxOaMyzAc1ihO1uTiK7rtG6ePEmUxLur3eiEOIVURhxm/"
    "DOMBYtsV3iSyu1+ALWZBtTOszRB221BvFXHFmBWC339FgjYUwEX4PRMkJDd8mWgt9IrRmLkGmbIx0O7N8xKsdOsEJvZ3iWtQ"
    "hfLsXUI8zl6wUfRXMLwfBeLi8VJvTbli6us4YxyzrTKz+0S9fsTJCMybjAqYw0UYL9CWlwYw4SxjPGH2OJh8y+4LmhK4nsbR"
    "+aEXT8GUHX0mY+pnTJi4O73fhPmmfCnJNIY8/wDUutwFFwF/EDtgXb7xim/mH/4h5ai7xqL/AN3gHL6AFhijqEUBdC1XNd2L"
    "izNBzDrzc5zEMZYIZJa1hOs3PEajjmNbN5+P8sdwV+R8vnwHH238IkxVUvwwkl+ehsmu0deYV1f7lesFOTLOZ2QgKXWKSZUO"
    "/wB00/nXkX40HsYaPzBVtrhekPgMkFKY9YgiihjSe0q2RXmcsoOk5oKDlzZy/vtH5us/Fx5SUgOpUIHNRClmqUSKgtDEq3tE"
    "JcPI3A94T/KCv4TerHfZ2cI6P3g4QToLTx+zxKbJf8jr8HEvHhfg+F+ARRR8yHlXufuYnkXYupgEWAw0IxTp2lAIAF8TZiNx"
    "EJL3AC1CC9jbCVEvrMQr9pQirwitzLfX2chgK+CXZiSvwJ//2gAMAwEAAgADAAAAEMXtkps48eZMeyVTTv3qrpoy3+BM3y/Q"
    "Wr8mnsllD9yLd8TcDC42sjqlP/USIwRMGmy61rlJajozLi6Hit4cxaK/sgjPBGFKmkOaUDObj21MGwusqqaDEMJZAZtEX6dd"
    "7pUTXeN+fsuWta2bXZLA7E1sFABf45x17wBpWMsCsdbzJsz603c5irplxsx/9j/7ymB7vko+mf0ufv8AvtbXdI8PnqAaRNf8"
    "ce5r5rV4vNmUFvwdcJtLpjrNGPlvpMUercv/xAAhEQEBAQABBQADAQEAAAAAAAABABEhECAwMUFAUWGBof/aAAgBAwEBPxDw"
    "v4r+RttvlNzY2rLdszwrrL7RLm9vLB8n9VwxbvhZJAEvUttqPffkNI8ZH2GsuEyers3tzpuBYWhD3LRyEucw3h4MsgW/zoGt"
    "gxc3Er8syzx8K0/whhzIViigj10s6B87zoR+zZcTuPco446PLhfsmKTsO1Y7GkcEwPL/AKvigeV8/Gt0dHDZC3cLTsHcQh7m"
    "KP7fSE9STmMctkod71A1hPVu83IPqEaRMI7EY+5VLMEDxb1//8QAHxEBAQEBAAMAAwEBAAAAAAAAAQARIRAwMSBBUVBh/9oA"
    "CAECAQE/EP8AGDwT2jsRYkTixsz0htjcttJxsjWVXfQGvLA7AOWhyMchJ00b6MgKfmR1noyn7ZZDwXC+npxYmDZL9WyV5auD"
    "6TbU2/sPhY5QNSY23Or9B+e+E5PDgJXRvmYD5dpe+nsyySMCJA0eY730l3ZOxn8Qm72zEv1C+O+nNukM1ILCEkHqIY4zzluY"
    "Gso++pIU5ID/AMieQODctuEZP7JnPzRYE7qyA4uT+4KxmJXwntzkGEruXfO2ef/EACcQAQACAgEEAgMAAwEBAAAAAAEAESEx"
    "QRBRYXGBkSChscHR4fDx/9oACAEBAAE/EDoAhBAQIEqBUCEOlSpXRJUSJElSokSJjoSMJKgSpUCVAgSpUCUSiVAlRlRlXG/E"
    "plSnokSJEiRIkCBKlQJUCVA6nRv83okqJEqVEqJcqCJAgSoECVK/DjpUtOyL44l+8t0VHpUTokSJElRLiQOodTrXQJa1OJCJ"
    "Ki+VHf8A+y2owtKA8pqGIQ7ODpzDFsTjY3VU8y1JQ8sfEtbZ26TARE0eGL3M4sMxI4lRIJUSoxhCEOlfiLjZ3WAOWIhadU3k"
    "51rxUK9yWZ29bU9yqoSRbHOCQJcqA1Vj+eZQbC0aNinOOeYR16DWHS03erv/ALEJcbsGpuq/zAwWQo4zh/Y/cqACvvxKdRk7"
    "V2K8w0I7B/oD/ZnaOgyfuXqiRIxiRidCVKgSpUDoFzliI88tfEG8nGSl1vS1B94sinsDzktlBdL9L4HT6js0JJul2eot1R0r"
    "5+rjAAGq1erPO6lYbE7uR3KBGhVCxqN0J/64I4UuOy8JTfrmZgshoHz71C20uACns/8AXiC15xSle+x9RgwuxBF0Pl7b1LL1"
    "gt12z5w6GJE6PQgfgdaWiEgrDEVjtkDgmvlx7lZwU18A85WD1sBYDxxFSLq2nHrU4IVZjEEkLcbioDItx6gZWOC8lR6GVGua"
    "rQ1GCmqpWRQ61ymu0dEctLJhxMAZbfmJ7BHMBytV4M/5T65yhM5xX/Uu8RXFhVLt55D7AGDgGiMYxlR6EJX4lmBGC2LQt/z8"
    "RTRsZFmcW9x2iWTM1iv7UsujdIX5SWLzrtaPUVLoGaJihZN2yhkRvUV5Kd4SjHq4AHDzHzdDNV9vBqeC76Tanmntzt4Cn+rT"
    "kpbPa7Xj5jdgbtts8HeM/qDLo7vvZT3v3NESqwEelRiRJX4EOhBGKquIwFlGuVtEq+Dfjmbw5YYN93OeGIiLWOD4vvR6lA5t"
    "EHLwQaz/ALFaR6gVQqFmoHEqspyZzh+oXyiS4p31MDRkDFt7hORtWQJu+IDhU2KDhvV/wmUopXAC0vsgvwx0RRQ4d4uYx6JG"
    "VCHS+pLFlNng0ftv4gHSBfomUP8AW1ZWjsW3UepKazGtGgBTqpeLR3UeEPaXYgm6m8YSMVa9qZgYG9quZeA01mZAJ2AhQCMC"
    "mSL8hwvE3lIF3Z3/AHK6PKsBAVVYLLL+5haADoFivabYwsUEqgNS71K6sSVDoSulywpVF5jlG7F6B3Y6ROdkrHkc1RBwMVJ4"
    "I9hZCvKsyh9g1TxHIi0oyHFQUIbhnAZiyUSmqGiCl7wFK3+5g+WAyV3hY2BDdZljCtt1VVQKVVpn0P7Buxd5riG/wY9Tpx0Y"
    "lxVkYoglt0FP3TKpYUc9pUYpSDqaEs0y1FFxdxr2B6McSFxwO0VMsE7Za1UVnEvuUKuqh9ZTHuB8p6ukgOHRhuBC8NAvD91c"
    "agDKOWEI9XP5MYK/omfUaKZERUSQNc+YKRdUwQXwRNpxBO2ok3b7is0SssGZYUPhuJ3PqKrLCv1BuvUPnG65liBnA7jmRFqg"
    "F0vgagwDGNQely5fUh+CTaWG8JsNmfoMC6eLr1DAy1KoqsR7NsUWlQo4hYvp9CXCBMxW49koh47wqwo2RAhcIA4hN+kxB+E/"
    "cWuH53Bl/g9CEOlTHS03uw/1WfiIe+o2iIfLLlSVGD058ytFN4cysv3q3cTBl4rMvO0HYCFLvCXE14zBCFtPiZUmeY1I4Lgo"
    "F2ssQn4VsUd2Cmal9S5cWEOhKlRJgkWwdCsN6fTZ8TXrHfeg/wBw6CA45Y7G7yxFAvyf7hMGjw5hruzYJuMF8wUJC7G5RBLo"
    "Ul7A75yxNRS1bU225Dph0S1iesyzFXEKgOTgVTR3juJKjqXL6Fh0JX4PuNIAA4yqbfd/cECNo35P8VCgsYuvnxFohGKzMl6H"
    "gzAIYDUC04dX2lmrXKrua5fMSTQWPPzKFA14lGj5Vuql1bq0xd0ZfUzW4GgJBEVVjRTIkFVaFo7hdk5MFOQOT9wdHznlET+u"
    "GgGXnj5g1joVAQySugsqAh+Aw6DGXEwl4F78gxXzf6hnDX1QSsCGLSUTis0XD3IwCrdS3eLhWgs+I6QVgmk4hrux2hfqVvHZ"
    "bV3Z3mEIV1q7NQifCVK84qYuzTDGZaTvcRSSgpoqfGdTIttgY6MYnVhBgy5cvoFwzAARyqF/ToGdBcFvD1FKkvohiSTQai0n"
    "v9QaBujEsHKo2Cho2Rno9ya4jAIDxKtuMS7lL9+0QqGjUqVHEWPTjpcxLjFwgQIpIoL0gP8AJwiQ+QgUC61cQWsbl+WJg0LW"
    "KmA9vHaKbVDhyTYkJOZPMouA8xCly8hpKl+ip+Ez/JRXfonSox6PS5fQh0NzQ6mG62r9pMwEF3mioNM1zE2cbqGYEWFDYrY5"
    "0aaP6DDWBaBTHcgRdgU0+ggDeEVjMx21BVhqMmW2/U2a15mvwWJvb+r/AFCVroxjHq9HobhCExKAAkLupT8OZwgAoxqV0ufE"
    "JMnVSwKFalQCltqx3mSL23lH6pFbV8d2c06oXnmVJ2EXr47TIwvEEB8dWwQLB3yp3WUYxsosysqTYM5Ob/8Adpq6MYx/Belw"
    "3qEOnMx4ALqJS5wcztR2Z9DziIWGM5JVgF9EtyoCm33LUFyzdQAx2OI9VGZaru2+jUoGkua5mXvQMz5gkB5GuRLQqrI7gRLq"
    "yAZWue3zBS9zlW9cE+ASo9GP4nmeobhiB0xG41hAA3Rv9L9Ri5Rf5KUsKN+4/Y9u7BXRFmNqWaqbF+9SwxXuL9YlaSt2D7iw"
    "cSo3sitCdhirjlcpa9/+xOAs5rUvTAO4XL+qlUECiujjonSulRlQIQh01i4buni5QtIUncicFLfdz+mPiV0YYkl3NRSSY2PI"
    "wS4BR/AwIFNHvDGC3WBjrEEo39wnSi6VMJov6mHsrVVzUQTVfmZT418Tfeq62uGoxMypXROlYgQwTUQqGBAQGIsPEPxgB5Tr"
    "/MvjTs8/uJFNdmC2qKqhm4uBH3UUjK5s0VK6Pyufhlawazw+5SbNtdyU811jzNoeUSj/AFH9iyy9OKqGjox1EjCV03CEIZlY"
    "lw1b3Gqm+8ypBREAK3qcfoM9vcuhQOjm+/6hKiHAuiyXrLthe/bvCFuFc+f/AJGFlkzeqj9Qo6OPcqibOeTPaUKGWLtqpZYl"
    "sngih77lahp7i+mEtA9rBixj1ErEqVmIyoSsQ1LxUqsHD0QiHg8rA+/5FvOjatz9sdCXcNY8VXHwxqqBQiz5RKO+VdoP5u35"
    "lwPMhYTngioVku3iCzbysQJ7r5/5EVYMt8HsafhhPYTBLjOeiXGmpUqZlQqG5uUunE1KVsu4MzfjbDd861QfMCoMWjuyK5BT"
    "98wEo5A7OH+xgBHklkqnuG4kGd3iIK91uAFvdmrii2YV2Ct5lBXod4GbvzDL4UecxmUK1eByvCYldxl8Jr/Edy5fR0uYqyL0"
    "YwxjpdS6MwUvmGyz2jPJBF+6HtUPcvKF7q0vmDmlR338e5mjCQAs1yhsNkCVDvJYUeFMwf8AoRCjp6y8UJxdsrSreYbzsYAL"
    "lV7l7pUxVxblmyzl7PEIdYNoC9tr9PiKq+8SozDRnAQXHRdsFanmA9S5YZK8RIqCzKezj5qMceA/0D6KilzcohzlgplWAPN7"
    "WWEgsKjnN1VWOLUrcwQclmT2RkGOa5I+S2Km9/iHRPuah+5tbOJmlQRbQDKzPMV8QeJX4BlYCLWRZTj7h5XbLh2fuYMmtDr3"
    "L5poT0R16IoDkF3HNSXxdxe0UZmtyyFXBmf/2Q=="
)
AVATAR_MINI_HTML = ('<div class="aj-topavatar"><img class="aj-avatar-mini" alt="" width="40" height="40" '
                    'decoding="async" src="data:image/jpeg;base64,' + AVATAR_JPEG_B64 + '"></div>')
AVATAR_HTML = ('<div class="aj-profile"><img class="aj-avatar" alt="Ajeesh" width="128" height="128" '
               'decoding="async" src="data:image/jpeg;base64,' + AVATAR_JPEG_B64 + '"></div>')


TOOL_KEYS = {'metronome', 'tone', 'tuner', 'tap', 'decibel', 'recorder', 'timer', 'words',
             'password', 'qr', 'convert', 'contrast', 'dictate', 'images', 'audiocut', 'denoise'}


def _nav(settings, here):
    tabs = [('home', '/', 'Home'), ('ai', '/ai', 'AI Generator'),
            ('tracks', '/tracks', 'Music World'), ('radio', '/radio', 'Radio'), ('books', '/books', 'Book Library'), ('kids', '/kids', 'Kids'), ('news', '/news', 'News'), ('download', '/download', 'Download (soon)'), ('tools', '/tools', 'Tools')]
    current = ('tracks' if here in ('music', 'songs') else 'tools' if here in TOOL_KEYS
               else 'ai' if here == 'speech' else here)
    def entry(key, href, name):
        if key == 'download':
            # Not a working page yet, so it must not look live: no link, no tab stop.
            return ('<li><span class="aj-nav-soon" aria-disabled="true">' + name + '</span></li>')
        return ('<li><a href="' + href + '"' + (' aria-current="page"' if current == key else '') + '>'
                + name + '</a></li>')
    items = ''.join(entry(key, href, name) for key, href, name in tabs
                    if (key != 'tone' or settings.get('show_tone', True)))
    # One line, never wrapped. It scrolls sideways when it has to, and the scroll box is
    # focusable and named so a keyboard or screen reader user can reach and move it.
    return ('<nav class="aj-nav" aria-label="Main"><div class="aj-nav-scroll" role="region" '
            'aria-label="Main sections" tabindex="0"><ul>' + items + '</ul></div></nav>')


# A download is an action, so its control is a button. The file is handed over with a
# throwaway anchor, which the visitor never meets.
FILE_DOWNLOAD_JS = """
(function(){
  document.addEventListener('click', function(event){
    var button=event.target.closest ? event.target.closest('[data-file-download]') : null;
    if(!button){ return; }
    var url=button.getAttribute('data-file-download');
    if(!url){ return; }
    var a=document.createElement('a');
    a.href=url; a.download=''; a.rel='noopener';
    document.body.appendChild(a); a.click(); document.body.removeChild(a);
  });
})();
"""


NAV_PREFETCH_JS = """
(function(){
  var paths=%s, done={};
  function prefetch(href){
    if(!href||done[href]) return;
    done[href]=1;
    var link=document.createElement('link');
    link.rel='prefetch';link.as='document';link.href=href;
    document.head.appendChild(link);
  }
  function target(node){
    while(node&&node.nodeType!==1) node=node.parentNode;
    return node&&node.closest?node.closest('.aj-nav a'):null;
  }
  function hit(event){var a=target(event.target);if(a)prefetch(a.getAttribute('href'));}
  document.addEventListener('pointerover',hit,true);
  document.addEventListener('focusin',hit,true);
  document.addEventListener('touchstart',hit,{passive:true,capture:true});
  function warm(){paths.forEach(prefetch);}
  if(window.requestIdleCallback) requestIdleCallback(warm,{timeout:2500});
  else setTimeout(warm,1500);
})();
"""


def _prefetch_paths(settings, here):
    tabs = [('home', '/', 'Home'), ('ai', '/ai', 'AI Generator'),
            ('tracks', '/tracks', 'Music World'), ('radio', '/radio', 'Radio'), ('books', '/books', 'Book Library'),
            ('news', '/news', 'News'),
            ('download', '/download', 'Download'), ('tools', '/tools', 'Tools'),
            ('projects', '/projects', 'My Projects'),
            ('developer', '/developer', 'Developer')]
    return [href for key, href, _ in tabs if key != here and (key != 'projects' or settings['show_projects']) and (key != 'tone' or settings.get('show_tone', True))]


NAV_SCROLL_JS = """
(function(){
  var box=document.querySelector('.aj-nav-scroll');
  if(!box) return;
  var cur=box.querySelector('a[aria-current="page"]');
  if(!cur) return;
  function centre(){
    var b=box.getBoundingClientRect(), r=cur.getBoundingClientRect();
    var left=box.scrollLeft+(r.left-b.left)-(b.width-r.width)/2;
    box.scrollLeft=left>0?left:0;
  }
  centre();
  window.addEventListener('load', centre);
})();
"""


USERS_LINE = ('<p class="aj-users" id="aj-users" hidden>AJ Library Users '
              '<span id="aj-users-count"></span></p>')

USERS_JS = """
(function(){
  var box=document.getElementById('aj-users'), num=document.getElementById('aj-users-count');
  if(!box||!num||!window.fetch) return;
  var api='https://abacus.jasoncameron.dev', ns='ajlibrary', key='visitors', cookie='aj_users_seen';
  function show(n){ if(typeof n!=='number'||!isFinite(n)||n<0) return; num.textContent=Number(n).toLocaleString('en-IN'); box.hidden=false; }
  function stored(){ try{ return localStorage.getItem(cookie)||''; }catch(e){ return ''; } }
  function seen(){ return document.cookie.indexOf(cookie+'=1')>-1 || stored()==='1'; }
  function mark(){
    try{ var c=cookie+'=1;max-age=31536000;path=/;SameSite=Lax'; if(location.protocol==='https:'){ c+=';Secure'; } document.cookie=c; }catch(e){}
    try{ localStorage.setItem(cookie,'1'); }catch(e){}
  }
  function ask(path){
    return fetch(api+'/'+path+'/'+ns+'/'+key,{cache:'no-store',credentials:'omit',referrerPolicy:'no-referrer'})
      .then(function(r){ if(!r.ok){ throw new Error('http '+r.status); } return r.json(); })
      .then(function(d){ if(!d||typeof d.value!=='number'){ throw new Error('bad body'); } return d.value; });
  }
  if(seen()){ ask('get').then(show, function(){}); return; }
  ask('hit').then(function(n){ show(n); mark(); }, function(){});
})();
"""


SECTION_OF = {'music': 'tracks', 'songs': 'tracks', 'artist': 'tracks', 'speech': 'tts', 'ai': 'tts', 'pdfbooks': 'books',
              'about': 'home', 'feedback': 'developer'}
for _tool_key in TOOL_KEYS:
    SECTION_OF[_tool_key] = 'tools'
SECTION_NAMES = {'home': 'Home', 'tts': 'Text to Speech', 'tracks': 'Music World', 'radio': 'Radio',
                 'books': 'Book Library', 'kids': 'Kids', 'news': 'News', 'download': 'Download', 'tools': 'Tools',
                 'projects': 'My Projects', 'developer': 'Developer'}


def section_for(key):
    """Which top-level section a page belongs to, so it gets that section's colour."""
    if not key:
        return 'home'
    return SECTION_OF.get(key, key if key in SECTION_NAMES else 'home')


def start_page(settings, here, title):
    return (_head(APP_TITLE + ' | ' + title, here, PAGE_META.get(here, ''))
            + '<body data-sec="' + section_for(here) + '"><div class="aj-top" aria-hidden="true"></div>'
            '<a class="aj-skip" href="#aj-main">Skip to main content</a><div class="aj-wrap">'
            '<header class="aj-head">'
            '<div class="aj-headtop">' + AVATAR_MINI_HTML
            + '<div class="aj-brand"><p class="aj-brand-name">AJ Library</p></div>'
            '<span class="aj-head-balance" aria-hidden="true"></span></div>'
            '<div class="aj-meta"><p class="aj-byline">Developed by Ajeesh</p></div>'
            + _nav(settings, here) + '</header><main id="aj-main" tabindex="-1">'
            + ((HOME_TAGLINE_HTML + AVATAR_HTML) if here == 'home' else '')
            + '<script>' + (NAV_PREFETCH_JS % json.dumps(_prefetch_paths(settings, here))) + '</script>'
            '<script>' + NAV_SCROLL_JS + '</script>'
            '<script>' + FILE_DOWNLOAD_JS + '</script>'
            '<script>' + USERS_JS + '</script>')


def finish_page(script=''):
    return ('</main><footer class="aj-footer"><a class="aj-footer-link" href="/about">About this site</a>'
            '<a class="aj-footer-link" href="/feedback">Suggest a new feature</a>'
            + ('<a class="aj-footer-link" href="/projects">My Projects</a>'
               if load_settings().get('show_projects') else '')
            + '<a class="aj-footer-link" href="/developer">Developer</a></footer>'
            '</div>' + ('<script>' + script + '</script>' if script else '') + '</body></html>')


def closed_page(settings):
    return start_page(settings, '', 'Coming soon') + '<p class="aj-lead">' + esc(settings['closed_message'] or DEFAULT_SETTINGS['closed_message']) + '</p>' + finish_page()


HOME_INTRO_NAME = 'I am Ajeesh from Kerala.'
HOME_INTRO_INVITE = ('If you have an idea for a new feature, or an opinion about anything on this site, '
                     'send it to me.')
HOME_BUILT = (
    'I built this website myself, and I did all of the programming myself.',
    'Every page and every option has been built with screen reader accessibility given 100 per cent.',
    'The site works the same for people with visual impairment and for sighted people.',
)
# One entry per feature that really exists on the site: every top-level section, the two
# tabs inside Music World, the three music tools and the rest of the tools. The tone
# generator and My Projects are left out when their admin switch is off, so the list never
# describes something a visitor cannot open.
HOME_FEATURES = (
    ('Home',
     'This page: a short introduction, the button for sending me a new feature idea, and this list of '
     'everything the site has.'),
    ('Text to Speech',
     'Type or paste up to 1,000 characters, choose a language and a voice, then press Play to hear it and '
     'Download to save the audio as a file.'),
    ('Music World',
     'The music part of the site, with two tabs, Tracks and Songs, and the music tools under them: the '
     'Metronome, the Tuner and the Tone generator.'),
    ('Tracks',
     'Play free, openly licensed music and download a track where its licence allows it.'),
    ('Songs',
     'Christian songs in 23 languages, streamed from the Internet Archive. Pick a language and press Play.'),
    ('Metronome',
     'A steady click for practice and for playing live, with tempo, beats per bar and subdivisions.'),
    ('Tuner',
     'Listens to one note and shows the nearest note and whether it is sharp or flat. Nothing is recorded.'),
    ('Tone generator',
     'A tone generator with notes, octaves, wave shapes, scale playback and a hearing sweep.'),
    ('Radio',
     'Listen to live radio stations by language. Pick a language and press Play.'),
    ('Books',
     'Listen to free public-domain audiobooks read by LibriVox volunteers, one section after another.'),
    ('Kids',
     "Children's stories and songs: LibriVox recordings, plus Malayalam children's stories and songs from "
     'the Internet Archive.'),
    ('Download',
     'Paste a link from a social site or a music service, choose video or audio, and download it. This page '
     'is under maintenance at the moment.'),
    ('Tools',
     'The small tools that run in your own browser, each on its own page.'),
    ('Tap tempo',
     'Tap a button in time and read the tempo in beats per minute.'),
    ('Decibel meter',
     'Shows how loud a sound is from the microphone, as a rough reading. It is not calibrated and not a '
     'measuring instrument.'),
    ('Recorder',
     'Records from the microphone and keeps the file on your own device, ready to download.'),
    ('Stopwatch and timer',
     'A stopwatch and a countdown timer.'),
    ('Word counter',
     'Counts the words, the characters and the reading time of text you paste.'),
    ('Password generator',
     'Makes a random password of the length you choose, in your browser, and copies it.'),
    ('QR code generator',
     'Turns a link or any text into a QR code you can download.'),
    ('Unit converter',
     'Converts length, weight, volume, area, speed, time, data and temperature.'),
    ('Colour contrast checker',
     'Shows the contrast ratio between a text colour and a background colour.'),
    ('Speech to text',
     'Uses the speech engine built into your browser to turn your speech into text you can copy.'),
    ('My Projects',
     'The other projects I have made, with a link to open each one.'),
)
HOME_HIDDEN_FEATURES = {'Tone generator': 'show_tone', 'My Projects': 'show_projects'}


def home_feature_items(settings):
    """The walkthrough list. A feature whose admin switch is off is left out of the list."""
    items = []
    for name, text in HOME_FEATURES:
        switch = HOME_HIDDEN_FEATURES.get(name)
        if switch and not settings.get(switch, True):
            continue
        items.append('<li><strong class="aj-feature-name">' + esc(name) + '</strong>'
                     '<p class="aj-feature-text">' + esc(text) + '</p></li>')
    return ''.join(items)


def home_request_button(settings):
    """The full width Request New Feature button. It opens the same WhatsApp chat the
    feedback form uses, built from the feedback number the app already carries."""
    number = feedback_number(settings)
    if number:
        href = 'https://wa.me/' + number
        hint = ' (opens WhatsApp)'
    else:
        href = '/feedback'
        hint = ' (opens the feedback form)'
    return ('<a class="aj-btn aj-request" href="' + esc(href) + '">Suggest a new feature'
            '<span class="aj-visually-hidden">' + hint + '</span></a>')


HOME_TAGLINE_HTML = ('<p class="aj-home-tagline">Free Malayalam books, songs, radio and reading tools, '
                     'built to work with a screen reader.</p>')
HOME_CARDS = (
    ('Text to Speech', 'Type or paste words and hear them read aloud.', '/tts'),
    ('Book Library', 'Audio books and PDF books to read or download.', '/books'),
    ('Songs', 'Christian, Hindu and Muslim songs in many languages.', '/songs'),
    ('Radio', 'Live stations in six languages.', '/radio'),
    ('Kids', 'Stories and songs for children.', '/kids'),
    ('Tools', 'Fourteen free tools that run on your phone.', '/tools'),
)


def home_cards_html():
    return ('<div class="aj-home-grid">' + ''.join(
        '<section class="aj-card"><h3>' + esc(title) + '</h3>'
        '<p class="aj-note">' + esc(line) + '</p>'
        '<p><a class="aj-btn aj-play" href="' + href + '">Open ' + esc(title) + '</a></p></section>'
        for title, line, href in HOME_CARDS) + '</div>')


def landing_page(settings):
    built = ''.join('<p>' + esc(text) + '</p>' for text in HOME_BUILT)
    intro = ('<div class="aj-home-copy"><p>' + esc(HOME_INTRO_NAME) + '</p>'
             '<p>' + esc(HOME_INTRO_INVITE) + '</p></div>')
    return (start_page(settings, 'home', 'Home')
            + '<h1 class="aj-visually-hidden">AJ Library home</h1>' + intro + home_request_button(settings)
            + home_cards_html()
            + '<div class="aj-home-copy">' + built + '</div>'
            + '<ul class="aj-feature-list" role="list" aria-label="What this site has">'
            + home_feature_items(settings) + '</ul>' + finish_page())


def projects_page(settings):
    cards = []
    for project in settings['projects']:
        url = project_url(project['url'])
        if not project['on'] or not url:
            continue
        title = esc(project['title'])
        label = project['label'] or ('Open on Telegram' if urllib.parse.urlsplit(url).hostname == 't.me' else 'Open')
        cards.append('<article class="aj-card aj-project"><h3>' + title + '</h3>'
                     + ('<p>' + esc(project['description']) + '</p>' if project['description'] else '')
                     + '<a class="aj-btn aj-project-open" href="' + esc(url) + '">' + esc(label)
                     + '<span class="aj-visually-hidden">: ' + title + '</span></a></article>')
    return start_page(settings, 'projects', 'My Projects') + '<h2>My Projects</h2>' + (''.join(cards) or '<p>No projects are listed right now.</p>') + finish_page()


# The Artist tab is off the site for now at Ajeesh's request. Its page, data and player code
# stay in this file so it can be switched back on later by adding one line here.
TRACK_TABS = [('music', '/music', 'Tracks'), ('songs', '/songs', 'Songs'),
              ('tones', '/instrument-tones', 'Instrument tones')]


def track_tabs(here):
    """The two tabs inside Music World. Plain links, marked with aria-current, not fake ARIA tabs."""
    return ('<nav class="aj-subtabs" aria-label="Music World">' + ''.join(
        '<a href="' + href + '"' + (' aria-current="page"' if here == key else '') + '>' + name + '</a>'
        for key, href, name in TRACK_TABS) + '</nav>')


LIBRARY_TABS = [('books', '/books', 'Audio Books'), ('pdfbooks', '/pdf-books', 'PDF Books')]


def library_tabs(here):
    """The two tabs inside Book Library. Plain links marked with aria-current, not fake ARIA tabs."""
    return ('<nav class="aj-subtabs" aria-label="Book Library">' + ''.join(
        '<a href="' + href + '"' + (' aria-current="page"' if here == key else '') + '>' + name + '</a>'
        for key, href, name in LIBRARY_TABS) + '</nav>')


MUSIC_TOOLS = [('Metronome', '/metronome'), ('Tuner', '/tools/tuner'), ('Tone generator', '/tone')]


def music_tools_card(settings):
    """The three music tools, reachable from Music World as well as from the Tools page."""
    links = ''.join('<a href="' + href + '">' + esc(name) + '</a>'
                    for name, href in MUSIC_TOOLS
                    if name != 'Tone generator' or settings.get('show_tone', True))
    return ('<section class="aj-card"><h2>Music tools</h2>'
            '<p class="aj-note">These work on their own, without leaving the music pages.</p>'
            '<nav class="aj-subtabs" aria-label="Music tools">' + links + '</nav></section>')


def tracks_page(settings):
    return (start_page(settings, 'tracks', 'Music World') + '<h2>Music World</h2>'
            + track_tabs('tracks') + music_tools_card(settings) + finish_page())


SOCIAL_BUTTONS = (
    ('Instagram', 'instagram'),
    ('WhatsApp', 'feedback_number'),
    ('YouTube', 'youtube'),
    ('Facebook', 'facebook'),
    ('X', 'x'),
)


def social_href(key, settings):
    """The address for one social button, or an empty string when the app carries none.

    Nothing is guessed here. A button with no configured address is drawn inert rather
    than pointing somewhere that belongs to a stranger."""
    if key == 'feedback_number':
        number = feedback_number(settings)
        return ('https://wa.me/' + number) if number else ''
    value = (settings.get(key) or '').strip()
    if not value:
        return ''
    if re.match(r'^https?://', value, re.I):
        parts = urllib.parse.urlsplit(value)
        return value if parts.netloc and parts.scheme in ('http', 'https') else ''
    if key == 'instagram':
        handle = value.lstrip('@').strip('/')
        if re.fullmatch(r'[A-Za-z0-9._]{1,40}', handle):
            return 'https://www.instagram.com/' + handle + '/'
    return ''


def social_row(settings):
    """The Follow on social media buttons. A button with no address is inert and says so."""
    buttons = []
    for name, key in SOCIAL_BUTTONS:
        href = social_href(key, settings)
        if href:
            buttons.append('<a class="aj-btn aj-social-btn" href="' + esc(href) + '">' + esc(name) + '</a>')
        else:
            buttons.append('<span class="aj-btn aj-social-btn aj-social-off">' + esc(name)
                           + '<span class="aj-visually-hidden">, link not set yet</span></span>')
    return '<div class="aj-social">' + ''.join(buttons) + '</div>'


DEVELOPER_INTRO = (
    'I am Ajeesh and I developed this website.',
    'Thank you for taking the time to look around it.',
    'I would like to know what you thought: did you like the site, and was it useful to you? '
    'If something did not work, or you could not find what you needed, tell me that too.',
    'Every message reaches me, and it helps me make the site better.',
)


def contact_details(settings):
    """WhatsApp and the email address, written out in full and labelled, under the social row."""
    rows = []
    number = feedback_number(settings)
    if number:
        if number.startswith('91') and len(number) == 12:
            shown = '+91 ' + number[2:7] + ' ' + number[7:]
        else:
            shown = '+' + number
        rows.append('<p class="aj-contact-line"><strong>WhatsApp:</strong>'
                    '<a href="https://wa.me/' + number + '">' + esc(shown) + '</a></p>')
    else:
        rows.append('<p class="aj-contact-line aj-contact-off"><strong>WhatsApp:</strong>'
                    '<span>not set yet</span></p>')
    mail = (settings.get('mail') or '').strip()
    if mail and re.fullmatch(r'[^@\s]+@[^@\s]+\.[^@\s]+', mail):
        rows.append('<p class="aj-contact-line"><strong>Email:</strong>'
                    '<a href="mailto:' + esc(mail) + '">' + esc(mail) + '</a></p>')
    else:
        rows.append('<p class="aj-contact-line aj-contact-off"><strong>Email:</strong>'
                    '<span>not set yet</span></p>')
    return '<div class="aj-contact-details">' + ''.join(rows) + '</div>'


def developer_page(settings):
    intro = ''.join('<p>' + esc(text) + '</p>' for text in DEVELOPER_INTRO)
    return (start_page(settings, 'developer', 'Developer') + AVATAR_HTML
            + '<div class="aj-home-copy">' + intro + '</div>'
            + '<a class="aj-btn aj-request" href="/feedback">Suggest a new feature'
            + '<span class="aj-visually-hidden"> (opens the feedback form)</span></a>'
            + '<h2 class="aj-social-heading">Follow on social media</h2>'
            + social_row(settings)
            + contact_details(settings)
            + '<div class="aj-admin-quiet"><a class="aj-btn aj-admin-login" href="/admin">Login Admin</a></div>'
            + finish_page())


ABOUT_SECTIONS = (
    ('The site',
     'AJ Library is a small set of tools that run in a web browser: text to speech, songs and music '
     'from the Internet Archive, radio, books, a metronome and a tone generator. It is free to use '
     'and needs no account. Some tools are finished, others are still being tested, and the site '
     'runs on a temporary web address until it has its own domain.'),
    ('The person behind it',
     'AJ Library is made by Ajeesh, a drummer and musician from Kerala, India. He built it for his '
     'own use, so that the things he listens to and the tools he uses every day sit in one place '
     'and work with a screen reader. He is sharing it in case it is useful to someone else.'),
    ('Getting in touch',
     'The link at the bottom of every page opens a short form. Problems, ideas and requests all go '
     'to the same place, and every message is read.'),
)


PRIVACY_PARAGRAPHS = (
    'AJ Library does not keep a copy of the text you type. Your words are used to translate the text when '
    'a different language is chosen, and to make the audio, and then the site lets go of them. Nothing you '
    'type is stored, and no record of what it said is kept.',
    'It does keep counts. Each visit, each speech made and each download adds one to a number. Next to those '
    'numbers it stores a short scrambled code made from your IP address, at most 500 of them, so repeat '
    'visits are not counted as new people. The last 50 attempts are listed with the time, the language, the '
    'voice, how many characters were sent and whether it worked. The words themselves are never in that '
    'list. All of it sits in a temporary file on the server, which is lost when the server restarts, and it '
    'is what the admin page shows as usage.',
    'Your text does travel to other companies to make the audio. Translation and the free standard voice go '
    "to Google. The Microsoft Edge voices go to Microsoft. The Gemini voices go to Google's Gemini service. "
    'ElevenLabs is only used if it has been switched on with its own key. Those services make the audio on '
    'their own systems and may keep their own records. This site cannot see those records or delete them.',
    'The visitor number in the header comes from a third-party counting service, which is called once per '
    'browser. It sets a small cookie and a browser storage flag so the same person is not counted twice. The '
    'company that hosts the site may also keep its own standard request records, which the app does not '
    'control.',
    'The feedback form sends nothing to this site. It puts your words into a WhatsApp message on your own '
    'phone, and nothing leaves until you press send there.',
)


def about_page(settings):
    body = ''.join('<section class="aj-card"><h2>' + esc(title) + '</h2><p>' + esc(text) + '</p></section>'
                   for title, text in ABOUT_SECTIONS)
    privacy = ('<section class="aj-card"><h2>Privacy</h2>'
               + ''.join('<p>' + esc(text) + '</p>' for text in PRIVACY_PARAGRAPHS) + '</section>')
    return (start_page(settings, 'about', 'About') + '<h2>About this site</h2>' + USERS_LINE
            + body + privacy + finish_page())


def feedback_number(settings):
    value = settings.get('feedback_number', '').strip()
    return re.sub(r'[^0-9]', '', value) if re.fullmatch(r'\+?[1-9][0-9 ()-]{7,24}', value) and 8 <= len(re.sub(r'[^0-9]', '', value)) <= 15 else ''


FEEDBACK_JS = """
document.getElementById('feedback-form').addEventListener('submit', function (event) {
  event.preventDefault();
  var form = event.currentTarget;
  var names = ['first', 'last', 'email', 'phone', 'feedback'];
  var fields = names.map(function (name) { return form.elements.namedItem(name); });
  var values = fields.map(function (field) { return field.value.trim(); });
  for (var i of [0, 1, 4]) {
    if (!values[i]) { document.getElementById('feedback-alert').textContent = 'Enter your first name, last name and feedback.'; fields[i].focus(); return; }
  }
  var lines = ['AJ Library feature suggestion', 'Name: ' + values[0] + ' ' + values[1]];
  if (values[2]) lines.push('Email: ' + values[2]);
  if (values[3]) lines.push('Phone: ' + values[3]);
  lines.push('Feedback: ' + values[4]);
  window.location.assign('https://wa.me/' + form.dataset.number + '?text=' + encodeURIComponent(lines.join('\\n')));
});
"""


def feedback_page(settings):
    number = feedback_number(settings)
    body = ['<section class="aj-card"><h2>Suggest a new feature</h2>']
    if number:
        body.append('<p>Send opens WhatsApp with your draft. You can review it there before sending.</p>')
    else:
        body.append('<p role="status">Feedback via WhatsApp is not available yet.</p>')
    body.append('<form method="post" id="feedback-form" data-number="' + esc(number) + '">')
    for name, label, kind, auto, size, required in (
        ('first', 'First name', 'text', 'given-name', 60, True), ('last', 'Last name', 'text', 'family-name', 60, True),
        ('email', 'Email (optional)', 'email', 'email', 120, False), ('phone', 'Phone (optional)', 'tel', 'tel', 35, False),
    ):
        body.append(f'<div class="aj-field"><label for="fb-{name}">{label}</label><input id="fb-{name}" name="{name}" type="{kind}" autocomplete="{auto}" maxlength="{size}"' + (' required' if required else '') + '></div>')
    body.append('<label for="fb-feedback">Feedback</label><textarea id="fb-feedback" name="feedback" maxlength="600" required></textarea>'
                '<p class="aj-alert" id="feedback-alert" role="alert"></p><button class="aj-btn aj-project-open" type="submit"' + ('' if number else ' disabled') + '>Send</button></form></section>')
    return start_page(settings, 'feedback', 'Suggest a new feature') + ''.join(body) + finish_page(FEEDBACK_JS if number else '')


def select_box(id_, label, options, selected, disabled=False):
    return ('<div class="aj-field"><label for="' + id_ + '">' + label + '</label><select id="' + id_ + '"'
            + (' disabled' if disabled else '') + '>' + ''.join(
                '<option value="' + esc(value) + '"' + (' selected' if value == selected else '') + '>' + esc(text) + '</option>'
                for value, text in options) + '</select></div>')


PASTE_JS = r"""
(function(){
  // One Paste button, used by every text box that asks for it with data-paste-target.
  var buttons=document.querySelectorAll('[data-paste-target]');
  if(!buttons.length){ return; }
  function say(id, text){
    var node=id?document.getElementById(id):null;
    if(node){ node.textContent=text; }
  }
  function label(button){
    return button.getAttribute('data-paste-label')||'the box';
  }
  Array.prototype.forEach.call(buttons, function(button){
    button.addEventListener('click', function(){
      var box=document.getElementById(button.getAttribute('data-paste-target'));
      var statusId=button.getAttribute('data-paste-status')||'';
      if(!box){ return; }
      var name=label(button);
      if(!navigator.clipboard || !navigator.clipboard.readText){
        say(statusId, 'This phone did not allow reading the clipboard. Long-press ' + name + ' and choose Paste.');
        return;
      }
      navigator.clipboard.readText().then(function(text){
        text=(text||'');
        if(!text){ say(statusId, 'The clipboard is empty, so nothing was pasted.'); return; }
        var had=box.value && box.value.trim().length>0;
        if(had){
          var joiner=/\s$/.test(box.value) ? '' : ' ';
          box.value=box.value+joiner+text;
        } else {
          box.value=text;
        }
        var count=text.length;
        var message='Pasted ' + count + (count===1?' character':' characters') + '. '
            + (had?'The box already had words, so the clipboard was added after them.':'')
            + (box.maxLength>0 && box.value.length>box.maxLength?' The box now holds more than it can speak at once.':'');
        try{ box.dispatchEvent(new Event('input', {bubbles:true})); }catch(e){}
        box.focus();
        // The page's own input handler clears the status line, so the message is set after it.
        setTimeout(function(){ say(statusId, message); }, 40);
      }).catch(function(){
        say(statusId, 'This phone did not allow reading the clipboard. Long-press ' + name + ' and choose Paste.');
      });
    });
  });
})();
"""

def public_page(settings):
    languages = enabled_languages(settings) or LANGUAGES
    default_lang = pick_default(settings['default_language'], [row[0] for row in languages])
    engines = available_engines(settings)
    # A file needs a cloud voice. Prefer the ones that need no key, so a download works on a
    # fresh install: Microsoft Edge voices first, then the free standard voice.
    cloud_engine = next((name for name in ('microsoft', 'free', 'gemini', 'eleven')
                         if name in engines), '')
    # The device voice is the default. If the admin has switched it off, fall back to a cloud
    # voice that needs no key rather than to one that may have none.
    default_engine = settings['default_engine'] if settings['default_engine'] in engines else (
        cloud_engine or (engines[0] if engines else ''))
    device_on = 'device' in engines
    parts = [start_page(settings, 'speech', 'Text to Speech'), '<section class="aj-card"><h2>Text to Speech</h2>']
    if settings.get('show_banner') and settings.get('banner_text'):
        parts.append('<p class="aj-banner"><strong>Announcement:</strong> ' + esc(settings['banner_text']) + '</p>')
    parts.append('<p>Type or paste text, listen to it as audio, and download it.</p>'
                 '<form id="aj-form" novalidate data-cloud-engine="' + esc(cloud_engine) + '">'
                 '<div class="aj-field"><label for="aj-text">Text to speak</label>'
                 f'<textarea id="aj-text" rows="6" maxlength="{MAX_CHARS}" aria-describedby="aj-text-hint"></textarea>'
                 f'<p class="aj-hint" id="aj-text-hint">Up to {MAX_CHARS} characters</p>'
                 f'<p class="aj-counter" id="aj-counter" aria-hidden="true">0 of {MAX_CHARS} characters</p>'
                 '<p><button class="aj-btn" type="button" id="aj-paste" data-paste-target="aj-text" '
                 'data-paste-status="aj-status" data-paste-label="the text box" '
                 'aria-describedby="aj-paste-help">Paste</button></p>'
                 '<p class="aj-hint" id="aj-paste-help">Puts whatever is on your clipboard into the box above. '
                 'If the box already has words, they are kept and the clipboard goes after them.</p>'
                 '</div>')
    parts.append('<div class="aj-two aj-actions">')
    for key, id_, label, colour, kind in (('show_play', 'aj-play', 'Play', settings['play_color'], 'submit'),
                                              ('show_download', 'aj-download', 'Download the voice', settings['download_color'], 'button')):
        if settings[key]:
            parts.append(f'<button class="aj-btn" id="{id_}" type="{kind}" style="background:{colour};color:{ink_on(colour)}"' + ('' if engines else ' disabled') + f'>{label}</button>')
    parts.append('</div>')
    parts.append('<p class="aj-hint" id="aj-save-hint" hidden>The device voice cannot be saved as a file. '
                 'Choose a cloud voice to download.</p>')
    parts.append('<div class="aj-two aj-choices">')
    parts.append(select_box('aj-lang', 'Language', [(code, name) for code, name, _ in languages], default_lang)
                 if settings['show_language'] else '<input type="hidden" id="aj-lang" value="' + esc(default_lang) + '">')
    if settings['show_voice']:
        parts.append(select_box('aj-voice', 'Voice', engine_voices(default_engine, default_lang), settings['default_voice']))
    parts.append('</div>')
    if settings['show_engine']:
        groups = []
        if device_on:
            groups.append('<optgroup label="On this device: free and unlimited">'
                          '<option value="device"' + (' selected' if default_engine == 'device' else '') + '>'
                          + esc(ENGINE_LABELS['device']) + '</option></optgroup>')
        others = [name for name in engines if name != 'device']
        if others:
            groups.append('<optgroup label="Cloud voices: higher quality, daily limit">'
                          + ''.join('<option value="' + esc(name) + '"'
                                    + (' selected' if name == default_engine else '') + '>'
                                    + esc(ENGINE_LABELS[name]) + '</option>' for name in others)
                          + '</optgroup>')
        parts.append('<div class="aj-field"><label for="aj-engine">Engine</label>'
                     '<select id="aj-engine"' + ('' if groups else ' disabled') + '>'
                     + (''.join(groups) or '<option value="">No engines are available</option>')
                     + '</select></div>')
    else:
        parts.append('<input type="hidden" id="aj-engine" value="' + esc(default_engine) + '">')
    parts.append('<p class="aj-hint" id="aj-device-hint"' + ('' if default_engine == 'device' else ' hidden') + '>'
                 'The device voice is free and unlimited. It reads your text exactly as you typed it, without '
                 'translating it. The phone does not hand its own speech to the page as audio, so a device-voice '
                 'clip cannot be saved as a file. Choose Gemini, Google or Microsoft Edge to download the '
                 'voice.</p>')
    parts.append('<p class="aj-hint" id="aj-cloud-hint"' + (' hidden' if default_engine == 'device' else '') + '>'
                 'Cloud voices sound better and are limited by a daily count. They translate the text into the '
                 'chosen language first, then speak it. On Google free tier the text may be used to improve '
                 'their products; the paid tier does not do that.</p>')
    if 'free' in engines:
        parts.append('<label id="aj-direct-label" class="aj-switch" hidden><input type="checkbox" id="aj-direct">'
                     'My text is already in the selected language. Read it without translation.</label>')
    data = {engine: {code: engine_voices(engine, code) for code, _, _ in languages}
            for engine in engines if engine != 'device'}
    parts.append('<script type="application/json" id="aj-voice-data" data-default="' + esc(settings['default_voice']) + '">'
                 + json.dumps(data).replace('<', '\\u003c') + '</script>')
    parts.append('<div class="aj-alert" id="aj-alert" role="alert"></div>'
                 '<div class="aj-status" id="aj-status" role="status" aria-live="polite" aria-atomic="true"></div>'
                 '<audio id="aj-audio" controls hidden preload="none" aria-label="Speech audio player"></audio></form></section>')
    return ''.join(parts) + finish_page(PUBLIC_JS + PASTE_JS)


# Read-only music sources. Audio goes directly from the source to the browser.
MUSIC_TIMEOUT = 4.0
MUSIC_MAX_PAGES = 12
_MUSIC_SLOTS = threading.BoundedSemaphore(24)
OPEN_LICENSES = {'by': 'CC BY', 'by-sa': 'CC BY-SA', 'by-nd': 'CC BY-ND', 'cc0': 'CC0', 'pdm': 'Public Domain Mark'}


def music_link(value):
    value = value.strip() if isinstance(value, str) else ''
    return project_url(value) if value.startswith('https://') and len(value) <= 8192 else ''


def music_license(value, version=''):
    if not isinstance(value, str):
        return None
    value = value.strip().lower()
    match = re.fullmatch(r'https?://(?:www\.)?creativecommons\.org/(licenses|publicdomain)/([a-z0-9-]+)(?:/([1-4]\.0|2\.5))?/?', value)
    if match:
        section, code, version = match.groups()
        if section == 'publicdomain':
            code = {'zero': 'cc0', 'mark': 'pdm'}.get(code, '')
        elif code in ('cc0', 'pdm'):
            return None
    else:
        # Require explicit versioned metadata, not a title or an inferred license.
        code = value
    if code not in OPEN_LICENSES or version not in ('1.0', '2.0', '2.5', '3.0', '4.0'):
        return None
    if code in ('cc0', 'pdm') and version != '1.0':
        return None
    path = {'cc0': 'publicdomain/zero', 'pdm': 'publicdomain/mark'}.get(code, 'licenses/' + code)
    return OPEN_LICENSES[code] + ' ' + version, 'https://creativecommons.org/' + path + '/' + version + '/'


def music_get(base, params, deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError
    url = base + '?' + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={'Accept': 'application/json', 'User-Agent': 'AJ-Library/1.0'})
    with urllib.request.urlopen(req, timeout=min(2.6, remaining)) as response:
        raw = response.read(1500001)
    if len(raw) > 1500000:
        raise ValueError('Music catalog response too large')
    return json.loads(raw)


def music_track(title, artist, art, audio, download, license_, source, original='', attribution=''):
    if not isinstance(title, str) or not title.strip() or not isinstance(artist, str) or not artist.strip() or not audio or not license_:
        return None
    return {'title': title.strip()[:240], 'artist': artist.strip()[:160], 'art': art, 'audio': audio, 'download': download,
            'license': license_, 'source': source, 'original': original, 'attribution': attribution[:1500] if isinstance(attribution, str) else ''}


def jamendo_tracks(settings, deadline, page):
    params = {'limit': 24, 'offset': 24 * (page - 1), 'order': 'id_asc', 'format': 'json', 'include': 'licenses', 'ccnc': 'false', 'audioformat': 'mp32'}
    client = (settings.get('jamendo_client_id') or os.environ.get('JAMENDO_CLIENT_ID', '')).strip()
    if client:
        params['client_id'] = client
    result = music_get('https://api.jamendo.com/v3.0/tracks/', params, deadline)
    if result.get('headers', {}).get('status') != 'success':
        return [], ('Jamendo needs a valid client ID.' if not client else 'Jamendo is unavailable right now.'), False
    rows = []
    for item in result.get('results', []):
        license_ = music_license(item.get('license_ccurl'))
        allowed = item.get('audiodownload_allowed') is True
        row = music_track(item.get('name'), item.get('artist_name'), music_link(item.get('image')), music_link(item.get('audio')),
                          music_link(item.get('audiodownload')) if allowed else '', license_, 'Jamendo', music_link(item.get('shareurl')))
        if row:
            rows.append(row)
    return rows, '', len(result.get('results', [])) == 24


def openverse_tracks(settings, deadline, page):
    result = music_get('https://api.openverse.org/v1/audio/', {'license_type': 'commercial', 'q': 'piano music', 'source': 'freesound', 'page_size': 16, 'page': page}, deadline)
    rows = []
    for item in result.get('results', []):
        license_ = music_license(item.get('license_url'))
        audio = music_link(item.get('url'))
        # Freesound's indexed URL is its MP3 listening copy, not the original upload.
        # Offer that copy only under the recorded license and retain attribution.
        if (item.get('mature') or item.get('source') != 'freesound' or (item.get('duration') or 0) < 30000
                or urllib.parse.urlsplit(audio).hostname != 'cdn.freesound.org' or not urllib.parse.urlsplit(audio).path.endswith('.mp3')):
            continue
        row = music_track(item.get('title'), item.get('creator'), music_link(item.get('thumbnail')), audio, audio, license_, 'Openverse',
                          music_link(item.get('foreign_landing_url')), item.get('attribution'))
        if row:
            rows.append(row)
    return rows, '', page < int(result.get('page_count') or 0)


def load_music(settings, page=1, sources=('Openverse', 'Jamendo')):
    providers = [('Openverse', openverse_tracks)] if 'Openverse' in sources else []
    if 'Jamendo' in sources and (settings.get('jamendo_client_id') or os.environ.get('JAMENDO_CLIENT_ID', '')).strip():
        providers.insert(0, ('Jamendo', jamendo_tracks))
    results = queue.Queue(maxsize=len(providers))
    deadline = time.monotonic() + MUSIC_TIMEOUT

    def load(name, reader):
        try:
            rows, note, more = reader(settings, deadline, page)
        except Exception:
            rows, note, more = [], name + ' is unavailable right now.', False
        finally:
            _MUSIC_SLOTS.release()
        results.put_nowait((name, rows, note, more))

    for name, reader in providers:
        if _MUSIC_SLOTS.acquire(blocking=False):
            try:
                threading.Thread(target=load, args=(name, reader), daemon=True).start()
            except RuntimeError:
                _MUSIC_SLOTS.release()
                results.put_nowait((name, [], name + " is unavailable right now.", False))
        else:
            results.put_nowait((name, [], name + ' is unavailable right now.', False))
    completed = {}
    for _ in providers:
        try:
            name, rows, note, more = results.get(timeout=max(0, deadline - time.monotonic()))
        except queue.Empty:
            break
        completed[name] = rows, note, more
    music, notes, next_sources, seen = [], [], [], set()
    for name, _ in providers:
        rows, note, more = completed.get(name, ([], name + ' is unavailable right now.', False))
        if note:
            notes.append(note)
        if more and page < MUSIC_MAX_PAGES:
            next_sources.append(name)
        for row in rows:
            key = row['title'].casefold(), row['artist'].casefold()
            if key not in seen:
                music.append(row)
                seen.add(key)
    return music, notes, next_sources


MUSIC_JS = """
(function(){
  const audio=document.getElementById('music-player'), status=document.getElementById('music-status');
  if(!audio) return;
  let current=null, sequence=0;
  function label(btn,playing){
    btn.textContent=playing?'Pause':'Play';
    btn.setAttribute('aria-label',btn.textContent+' '+btn.dataset.title);
  }
  const list=document.getElementById('music-list');
  list.addEventListener('click',async event=>{
    const btn=event.target.closest('[data-music-play]');
    if(!btn) return;
    if(current===btn && !audio.paused){audio.pause();label(btn,false);status.textContent='Paused '+btn.dataset.title+'.';return;}
    if(current) label(current,false);
    const changed=current!==btn;
    current=btn;
    const issued=++sequence;
    if(changed || audio.error || audio.ended) audio.src=btn.dataset.musicPlay;
    status.textContent='Loading '+btn.dataset.title+'.';
    try{await audio.play();if(issued===sequence){label(btn,true);status.textContent='Playing '+btn.dataset.title+'.';}}
    catch(e){if(issued===sequence){label(btn,false);status.textContent='This track could not play. Try another track.';}}
  });
  audio.addEventListener('ended',()=>{if(current){label(current,false);status.textContent='Finished '+current.dataset.title+'.';}});
  list.addEventListener('click',async event=>{
    const btn=event.target.closest('[data-music-file]');
    if(!btn) return;
    if(btn.getAttribute('aria-disabled')==='true') return;
    btn.setAttribute('aria-disabled','true');
    status.textContent='Downloading the MP3 for '+btn.dataset.title+'.';
    const cancel=new AbortController(); const timer=setTimeout(()=>cancel.abort(),90000);
    try {
      const response=await fetch(btn.dataset.musicFile,{signal:cancel.signal,credentials:'omit'});
      if(!response.ok || !/^audio\\//i.test(response.headers.get('Content-Type')||'')) throw Error();
      const file=await response.blob(); if(!file.size || file.size>25000000) throw Error();
      const url=URL.createObjectURL(file), link=document.createElement('a');
      link.href=url;link.download=(btn.dataset.title.replace(/[^a-z0-9 ._-]/gi,'').trim().replace(/\\.(aiff?|wav|mp3|ogg|flac)$/i,'').slice(0,75)||'track')+'.mp3';
      document.body.append(link);link.click();link.remove();setTimeout(()=>URL.revokeObjectURL(url),60000);
      status.textContent='Download started for '+btn.dataset.title+'.';
    }catch(e){status.textContent='This MP3 could not download. Try the source link or another track.';}
    finally{clearTimeout(timer);btn.removeAttribute('aria-disabled');}
  });
  const sentinel=document.getElementById('music-next'), progress=document.getElementById('music-progress');
  const notes=document.getElementById('music-source-notes'), end=document.getElementById('music-end');
  const seen=new Set(Array.from(list.children,li=>li.dataset.track));
  let page=2, sources=sentinel.dataset.sources, busy=false;
  function revealEnd(text){end.hidden=false;end.textContent=text;}
  const observer=new IntersectionObserver(entries=>{if(entries.some(entry=>entry.isIntersecting)) next();});
  async function next(){
    if(busy || !sources) return;
    busy=true;observer.unobserve(sentinel);
    const cancel=new AbortController(), timer=setTimeout(()=>cancel.abort(),8000);
    try {
      const response=await fetch('/api/music/batch?'+new URLSearchParams({page:String(page),sources:sources}),{signal:cancel.signal});
      if(!response.ok) throw Error();
      const data=await response.json();
      const batch=document.createElement('template');batch.innerHTML=data.rows;
      let count=0;
      for(const row of Array.from(batch.content.children)){
        if(!seen.has(row.dataset.track)){seen.add(row.dataset.track);list.append(row);count++;}
      }
      if(data.notes.length){
        for(const note of data.notes){if(!notes.textContent.includes(note)) notes.append(document.createTextNode((notes.textContent?' ':'')+note));}
      }
      sources=data.next.join(',');page++;
      if(count || !sources || data.notes.length){
        let message=count===1?'1 more track loaded.':count?count+' more tracks loaded.':'';
        if(data.notes.length) message+=(message?' ':'')+data.notes.join(' ');
        if(!sources){const last=data.notes.length?'No more tracks are available right now.':'End of the music list.';revealEnd(last);message+=(message?' ':'')+last;}
        progress.textContent=message;
      }
    } catch(e) {
      sources='';revealEnd('More tracks could not load. Refresh the page to try again.');progress.textContent=end.textContent;
    } finally {clearTimeout(timer);busy=false;if(sources) observer.observe(sentinel);}
  }
  if(sources) observer.observe(sentinel);
  list.addEventListener('focusin',event=>{
    const row=event.target.closest('.aj-music-row');
    if(row && row===list.lastElementChild) next();
  });
})();
"""


def music_rows(tracks):
    output = []
    for track in tracks:
        title = esc(track['title'])
        license_name, license_url = track['license']
        art = ('<div class="aj-music-art" aria-hidden="true"><span>&#9835;</span>'
               + ('<img src="' + esc(track['art']) + '" alt="Cover of ' + esc(track['title']) + '" width="44" height="44" loading="lazy" referrerpolicy="no-referrer">' if track['art'] else '') + '</div>')
        credit = ('<div class="aj-music-credit"><span>' + esc(license_name) + '</span>'
                  + (' <a href="' + esc(track['original']) + '" aria-label="Open the source page for ' + title
                     + '">Source</a>' if track['original'] else '') + '</div>')
        if track['attribution']:
            credit += '<span class="aj-visually-hidden">' + esc(track['attribution']) + '</span>'
        key = hashlib.sha256(json.dumps([track['title'].casefold(), track['artist'].casefold()]).encode()).hexdigest()[:24]
        output.append('<li class="aj-music-row" data-track="' + key + '">' + art + '<div class="aj-music-meta"><h3>' + title + '</h3><p>' + esc(track['artist']) + '</p>' + credit + '</div>')
        output.append('<div class="aj-music-actions"><button class="aj-btn aj-play" type="button" aria-label="Play ' + title + '" data-title="' + title
                      + '" data-music-play="' + esc(track['audio']) + '">Play</button>')
        if track['download']:
            if track['source'] == 'Openverse':
                output.append('<button class="aj-btn aj-download" type="button" aria-label="Download ' + title + ' as MP3" data-title="' + title
                              + '" data-music-file="' + esc(track['download']) + '">Download</button>')
            else:
                output.append('<button class="aj-btn aj-download" type="button" aria-label="Download ' + title
                              + '" data-file-download="' + esc(track['download']) + '">Download</button>')
        output.append('</div></li>')
    return ''.join(output)


def music_page(settings):
    tracks, notes, next_sources = load_music(settings)
    output = [start_page(settings, 'music', 'Tracks'), '<h2>Tracks</h2>', track_tabs('music'), '<p class="aj-lead">Play free, openly licensed music and download it where available.</p>']
    output.append('<p id="music-source-notes" class="aj-note aj-music-empty">' + ' '.join(esc(note) for note in notes) + '</p>')
    output.append('<p class="aj-note aj-music-status" id="music-status" role="status" aria-live="polite" aria-atomic="true"></p>')
    if not tracks and not next_sources:
        return ''.join(output) + '<p>No tracks are available right now. Try again later.</p>' + finish_page()
    output.append('<ul class="aj-music-list" id="music-list" role="list">' + music_rows(tracks) + '</ul>')
    output.append('<p id="music-progress" class="aj-visually-hidden" role="status" aria-live="polite" aria-atomic="true"></p>')
    output.append('<div id="music-next" aria-hidden="true" data-sources="' + esc(','.join(next_sources)) + '"></div>')
    output.append('<p id="music-end" class="aj-note"' + (' hidden' if next_sources else '') + '>End of the music list.</p>')
    output.append('<audio id="music-player" hidden preload="none"></audio>')
    return ''.join(output) + finish_page(MUSIC_JS)


# Live radio comes from the open Radio Browser directory (radio-browser.info), which
# needs no key and is run by volunteers. The catalogue below was built from that
# directory for each language and for country India, and kept only where the stream
# answered with real audio (a station that will not play is worse than a missing one).
# Each line is: language|votes|bitrate kbps|codec|country|name|stream url
# The server only ever checks the pinned addresses below, so nobody can make it fetch
# an address of their choosing.
RADIO_CATALOG_TEXT = """malayalam|708|128|MP3|India|London Malayalam Radio|https://ais-edge105-live365-dal02.cdnstream.com/a50671
malayalam|460|128|MP3|India|chitrahitsmalayalam|https://stream.zeno.fm/dubvcz3rkrhvv
malayalam|378|128|MP3|India|malayalambhakthiradio|https://stream.zeno.fm/08e1vkshcc9uv
malayalam|378|112|MP3|India|FM City 100.1|https://stream-151.zeno.fm/4yfsm0d8n98uv?zs=vPZ4f9KeRxm234lLg5HvXw
malayalam|374|128|MP3|India|986malayalamradio|https://stream.zeno.fm/512rbf1e3qzuv
malayalam|319|320|AAC|Bahrain|Live FM|https://stream.aiir.com/dbv0rxpwp6ytv
malayalam|232|128|MP3|India|kjyesudas|https://stream.zeno.fm/9x1sw687nf9uv
malayalam|217|128|MP3|India|Radio Digital Malayali|https://radio.digitalmalayali.in/listen/stream/radio.mp3
malayalam|216|128|MP3|India|mala90|https://stream.zeno.fm/gm3g9amzm0hvv
malayalam|214|128|MP3|India|Anbu FM Malayalam|https://stream.zeno.fm/8ca40byv4x8uv
malayalam|152|128|MP3|India|AURAL OLDIES|https://stream.zeno.fm/anrf216cu68uv
malayalam|144|128|MP3|India|Swaranjali|https://stream.zeno.fm/x7mve2vt01zuv
malayalam|116|128|MP3|India|retro ma|https://stream-154.zeno.fm/b6augfmdanzuv
malayalam|115|128|AAC+|American Samoa|Planet black|https://mp3.planetradio.de/plrchannels/hqblackbeats.aac
malayalam|114|64|MP3|India|Radio Tirur|https://sonic01.instainternet.com/8002/stream
malayalam|107|192|MP3|India|aaha-radio|https://s2.radio.co/s3801784f1/listen
malayalam|106|128|MP3|India|Kalabhavan Mani Radio|https://stream.zeno.fm/s6hhy943w0hvv
malayalam|105|128|MP3|India|Kancheeravam Radio|https://radiosavre.com:8020/radio.mp3
malayalam|104|192|AAC|India|Radio Keral|https://ice31.securenetsystems.net/RADIOKERAL
malayalam|98|128|MP3|India|Kaathoram Live|https://c30.radioboss.fm/stream/560
malayalam|97|128|MP3|India|radiopalakkad|https://stream.zeno.fm/qgqrxfte41zuv
malayalam|93|128|MP3|India|malysadan|https://stream-153.zeno.fm/8g9nvr1rkrhvv?zs=96ocfKngQau54X0QIaJgkA
malayalam|92|128|MP3|India|reviveradiomalayalam|https://gains.reviveradio.net/proxy/revivemalayalam?mp=/stream
malayalam|90|128|MP3|India|mohanlalhits|https://stream.zeno.fm/5vva7u4ts0quv
malayalam|85|96|MP3|India|pranayamradio|https://stream.zeno.fm/g2zves9gdwzuv
malayalam|83|128|MP3|India|auralmelodics|https://stream-159.zeno.fm/7fmywrmrga0uv
malayalam|80|128|MP3|India|Radio Onattukara|https://stream.zeno.fm/fu94u25kqd0uv/;stream.mp3
malayalam|79|320|MP3|India|radiomattoli|https://cast1.my-control-panel.com/proxy/radiomattoli/stream
malayalam|75|128|MP3|India|Chmala|https://stream-159.zeno.fm/dubvcz3rkrhvv?zs=aVDxKzveQw22WcHIuNRafQ
malayalam|74|112|MP3|India|N Radio Live|https://stream.zeno.fm/4yfsm0d8n98uv
malayalam|69|128|MP3|India|radiovoxa|https://stream.zeno.fm/zrfx7zy2wwzuv.aac
malayalam|68|128|MP3|India|malever|https://stream-158.zeno.fm/5u6gkp9sp0hvv
malayalam|61|56|AAC|India|radiomythri|https://stream.zeno.fm/ekthuu9bfwzuv
malayalam|60|320|OGG|India|radiomediavillage|https://443-1.autopo.st/183/stream
malayalam|55|128|MP3|India|auralmelodies|https://stream.zeno.fm/7fmywrmrga0uv
malayalam|53|64|AAC+|India|Hallos Radio|https://usa8.fastcast4u.com/proxy/auralradio?mp=/1
malayalam|53|128|MP3|India|Southern Spice FM|https://stream.zeno.fm/g8cx7tggb3quv.aac
malayalam|53|96|MP3|India|Peace Radio|https://peaceradio.out.airtime.pro/peaceradio_a
malayalam|47|112|MP3|India|enteradio|https://cast1.my-control-panel.com/proxy/enteradio/stream
malayalam|46|32|MP3|India|AR RADIO|https://free.rcast.net/200660
malayalam|45|256|AAC|India|psalmsradio|https://s2.citrus3.com:8046/stream
malayalam|44|128|MP3|India|auralradio|https://stream.zeno.fm/8ux50camqwzuv
malayalam|43|128|MP3|India|lmrradio|https://ais-edge51-live365-dal02.cdnstream.com/a50671
malayalam|36|128|AAC|India|worldtoworldradio|https://streaming.radio.co/s4f2cc35de/listen
malayalam|34|128|MP3|India|Jesus Reigns Radio|https://gains.reviveradio.net/proxy/jesusreigns?mp=/stream
malayalam|27|128|MP3|India|marymatharadio|https://stream.zeno.fm/g5ay9q4dgrruv
malayalam|25|192|AAC+|India|amenradio|https://ice7.securenetsystems.net/AMENFM
malayalam|20|128|MP3|India|dvnradio|https://ice31.securenetsystems.net/DVN
malayalam|19|192|MP3|India|Shahimsha Online radio|https://radio.shahimsha.com/listen/shahimsha/radio.mp3
malayalam|15|128|MP3|India|Ahalia FM|https://cast1.my-control-panel.com/proxy/ahaliafm/stream
malayalam|4|128|MP3|India|Shaiva Lahari|https://radio.shaivam.org/listen/shaiva-lahari/radio.mp3
malayalam|3|192|MP3|Australia|Oye Radio|https://stream.oye.radio/listen/oye_radio/radio.mp3
malayalam|1|192|MP3|India|News Radio Malayalam (ന്യൂസ് റേഡിയോ മലയാളം)|https://a1.asurahosting.com/listen/news_radio_malayalam/radio.mp3
malayalam|1|128|MP3|Kuwait|Translation of the Quran in Malayalam|https://serverkw.quran-uni.com:8060/;
hindi|33513|128|MP3|India|MY RADIO DJ|https://stream.zeno.fm/84h97t3ewg0uv
hindi|16382|128|MP3|India|Hits Of Lata Mangeshkar|https://stream.zeno.fm/g95zm67prfhvv
hindi|15404|128|MP3|India|MY CLUB REMIX|https://stream.zeno.fm/u7eee0hyzp8uv
hindi|13906|48|MP3|India|2B! Radio Sangam Shri Ram|https://dard.out.airtime.pro:8000/dard_a
hindi|13326|128|MP3|India|Hits Of Mohammed Rafi|https://stream.zeno.fm/0zkr7x8ztm0uv
hindi|8748|64|MP3|India|2B! Radio Sangam Devi Maa|https://ibadat.out.airtime.pro:8000/ibadat_a
hindi|8504|128|MP3|India|Hindi Gold Radio|https://azuracast.vibesounds.in:8010/radio.mp3
hindi|7489|128|MP3|India|Bollywood 2010's|https://drive.uber.radio/uber/bollywood2010s/icecast.audio
hindi|5675|64|AAC+|India|Diverse FM|https://carol.epichosts.co.uk:8570/;
hindi|5358|128|MP3|India|Radio Retro Bollywood 90s|https://stream-143.zeno.fm/fdgs82xkzhhvv
hindi|5305|48|MP3|India|2B! Radio Sangam Ganesha|https://radio2bindia.out.airtime.pro:8000/radio2bindia_a
hindi|4218|128|MP3|India|Bollywood_Dance|https://drive.uber.radio/uber/bollywooddance/icecast.audio
hindi|4068|128|MP3|India|Radio Hungama Bollywood Dil Se|https://stream.zeno.fm/143d7gty24zuv
hindi|3560|128|MP3|India|kishorekumarradio|https://stream.zeno.fm/0ghtfp8ztm0uv
hindi|3367|128|MP3|Bangladesh|Radio Vivid Voice|https://stream.zeno.fm/xuin6ocdc2juv
hindi|3136|48|MP3|Nepal|Hits FM 91.2|https://usa15.fastcast4u.com/proxy/hitsfm912?mp=/1
hindi|2878|64|MP3|India|2B! Radio Sangam Guruvar|https://iskon2b.out.airtime.pro:8000/iskon2b_a
hindi|2748|128|MP3|India|Mohammed Rafi|https://stream.zeno.fm/6yqvumgfxtzuv
hindi|2290|128|MP3|India|bollywood 90s radio|https://stream-159.zeno.fm/rm4i9pdex3cuv?zt=eyJhbGciOiJIUzI1NiJ9.eyJzdHJlYW0iOiJybTRpOXBkZXgzY3V2IiwiaG9zdCI6InN0cmVhbS0xNTkuemVuby5mbSIsInJ0dGwiOjUsImp0aSI6IlMzMHdNYU40UUZtNml2WnR3UFRhSmciLCJpYXQiOjE
hindi|2235|128|MP3|India|60sforever|https://stream.zeno.fm/btrks671ynhvv
hindi|2084|128|MP3|India|Radio Retro Bollywood|https://stream.zeno.fm/v2zfmxef798uv
hindi|1641|128|MP3|India|BIG 92.7 FM|https://stream.zeno.fm/dbstwo3dvhhtv
hindi|1631|128|MP3|Nepal|Radio Audio|https://stream.zeno.fm/fvrx47wpg0quv
hindi|1610|96|AAC|India|Tune India Radio|https://s2.radio.co/se5e166e2f/listen#.mp3
hindi|1485|128|MP3|India|Classic Radio Bhakti Sangeet|https://stream.zeno.fm/epylmeu4zf7vv
hindi|1475|128|MP3|India|Filmy Mirchi|https://stream-142.zeno.fm/6n6ewddtad0uv?zs=cKmM_ShzRUaR2AGnxhugOg
hindi|1255|112|AAC|India|Mukesh Radio|https://stream-014.zeno.fm/mrcz5sus1p8uv
hindi|1237|128|MP3|India|hitsofbollywood|https://node-08.zeno.fm/a2gyqzwpwfeuv.aac?rj-ttl=5&rj-tok=AAABc6yhYroA-BQkZAca7Yj0jA
hindi|1224|128|MP3|India|Bollywood classic songs|https://node-12.zeno.fm/60ef4p33vxquv?rj-ttl=5&rj-tok=AAABc-OCFngAs_AvDsY_StEpMg
hindi|1170|128|AAC|India|Bhajans Radio Guyana|https://s5.citrus3.com:8148/stream
hindi|1070|128|AAC|India|Free FM Top 100 India|https://stream.zeno.fm/a5h7vfret68uv
hindi|1021|32|AAC+|India|Radio 90.5 FM|https://ice42.securenetsystems.net/CR90
hindi|930|0|MP3|India|Bhaktisudha|https://n0a.radiojar.com/cfqyfcspcv8uv
hindi|918|64|AAC+|India|Gazal Radio London|https://streaming.webhostnepal.com/8018/stream
hindi|896|48|MP3|India|Radio Krishna|https://millenniumhits.out.airtime.pro:8000/millenniumhits_a?fbclid=IwAR0qP_F8RgDCq3gX8g7U8Dmm_uZedtPrqxCf8iIDAW5Jcd5ktA0XMs6BJu4
hindi|855|256|MP3|India|Radio Manpasand|https://c5.radioboss.fm:18125/stream
hindi|782|128|MP3|India|goldenvoiceradio|https://stream.zeno.fm/s3sqemewrg0uv
hindi|779|128|MP3|India|bhakti Sagar durga maa|https://stream.zeno.fm/syu0rdutvxhvv
hindi|683|64|MP3|Pakistan|All4Masti|https://stream.zeno.fm/bahhkuge5zhvv
hindi|676|128|MP3|India|Anbu FM Hindi|https://stream.zeno.fm/u7yaqq493v8uv
hindi|662|64|AAC+|India|MixiFy Evergreen Hits|https://server.mixify.in:8010/
hindi|655|128|MP3|India|Radio Active 90.4 FM|https://stream.zeno.fm/xwhhyc5nyk8uv
hindi|646|128|MP3|India|Mohabbat Radio|https://stream.zeno.fm/t2ekq8zsgtzuv
hindi|620|64|MP3|India|Jesus Alive Radio|https://stream.zenolive.com/qyb8s75nsceuv
hindi|599|128|MP3|India|Agra Radio|https://stream.zeno.fm/m1krtxpk11zuv
hindi|509|128|MP3|India|BMZ Radio|https://stream.zeno.fm/uy91e749fv8uv
hindi|507|128|MP3|India|bollywoodandbeyond|https://s6.yesstreaming.net/proxy/john1237?mp=/live
hindi|507|0|AAC|India|Hindvani FM|https://edge.iono.fm/xice/129_medium.aac
hindi|500|128|MP3|India|Bollywood Workout|https://drive.uber.radio/uber/bollywoodworkout/icecast.audio
hindi|473|128|MP3|India|Sandesh Radio|https://radio.garden/api/ara/content/listen/Myo7zNpV/channel.mp3?1667634784436
hindi|461|128|MP3|India|Radio Rang|https://stream.zeno.fm/44r9x09cqchvv
hindi|459|64|AAC|India|Easy 96 Radio|https://ice8.securenetsystems.net/EASY96
hindi|456|64|AAC+|India|mixify|https://server.mixify.in/listen/listen/radio.mp3
hindi|455|64|MP3|India|Bhakti World - Hanuman|https://2bhanuman.out.airtime.pro:8000/2bhanuman_a
hindi|455|128|MP3|The United Arab Emirates|Radio Mirchi Dubai|https://eu8.fastcast4u.com/proxy/clyedupq/?mp=/1
hindi|454|192|MP3|The Netherlands|Ujala Radio|https://stream2.ujala.nl/stream/2/listen.mp3
hindi|447|128|MP3|India|Bollywood Alka yagnik|https://drive.uber.radio/uber/bollywoodalkayagnik/icecast.audio
hindi|414|192|MP3|India|Lyca Radio 1458 AM|https://ads-direct.sharp-stream.com/1458.mp3
hindi|412|128|MP3|India|Radio wow bollywood|https://stream.zeno.fm/d22wrdbst5quv.mp3
hindi|398|256|MP3|India|Radio Udaan|https://stream.radioudaan.com/listen/radio_udaan/radio.mp3
tamil|6529|128|MP3|India|Kalai Fm-TAMIL|https://stream.zenolive.com/2vghnwshsqzuv.aac
tamil|2041|80|AAC|India|KS CHITRA|https://stream-46.zeno.fm/aad4e51qz7zuv?zs=KFvl1-YuQkuqY2m7VeO4hQ
tamil|1562|128|MP3|India|JN FM TAMIL CLASSIC|https://stream.zeno.fm/qkdmq6d7kfhvv
tamil|1313|128|MP3|India|90s-tamil-melodies|https://stream.zeno.fm/tqnws2eafwzuv.aac
tamil|1084|128|MP3|India|sun-tamil-radio|https://stream.zeno.fm/yavek61461zuv.aac
tamil|1066|128|MP3|India|evergreen-tamil-radio|https://stream.zeno.fm/2fhh49f3zf8uv
tamil|1049|128|AAC|India|big-fm-tamil|https://stream.zeno.fm/r2gn1pgm4qruv
tamil|930|128|MP3|India|M S Viswanathan FM|https://stream.zeno.fm/x7wc1xgllvsvv
tamil|916|128|AAC|India|britishindiantamilradio|https://hello.citrus3.com:2020/stream/britishindiantamilradio
tamil|900|128|MP3|India|friendstamilfm|https://usa15.fastcast4u.com/proxy/tammus00?mp=/;
tamil|840|48|AAC+|Singapore|Oli 968 Radio|https://playerservices.streamtheworld.com/api/livestream-redirect/OLI968FMAAC.aac
tamil|719|128|MP3|India|tamil-latest-hits-radio|https://stream.zeno.fm/dkxftg6k7tzuv
tamil|644|128|MP3|India|Chillax FM|https://stream.zeno.fm/ohhsihm2byluv
tamil|640|128|MP3|India|VSVP Tech FM|https://stream.zeno.fm/egprld1sdsvvv
tamil|632|80|AAC|India|ks-chitra-radio|https://stream.zeno.fm/aad4e51qz7zuv
tamil|626|128|AAC|India|cityfmtamil|https://stream.zeno.fm/r4znzpvskchvv
tamil|531|128|MP3|India|instrumental-music-radio|https://azuracast.vibesounds.in:8030/radio.mp3
tamil|528|192|MP3|Mauritius|Tamizen|https://c34.radioboss.fm:18023/stream
tamil|518|64|MP3|India|tamil-panpalai|https://tamilpanpalai.radioca.st/ind
tamil|513|96|MP3|India|vagai-tamil-fm|https://vtfm2020-vtfm.radioca.st/stream
tamil|477|64|MP3|India|80s-tamil-hits|https://stream.zeno.fm/48w230kx8vzuv.aac
tamil|383|128|MP3|India|89-4-tamil-fm|https://centova.aarenworld.com/proxy/894tamilfm/stream
tamil|372|128|MP3|India|tamil-amuthu-trichy-radio|https://stream.zeno.fm/feyrkb9htp8uv
tamil|327|128|MP3|India|friendstamilchatfm|https://usa3.fastcast4u.com/proxy/dhayanib?mp=/;
tamil|319|320|AAC|Bahrain|Live FM|https://stream.aiir.com/dbv0rxpwp6ytv
tamil|313|128|MP3|India|tamil-amuthu-mellisai-radio|https://stream.zeno.fm/bfh4ywts2f8uv
tamil|296|192|AAC+|India|Vanavilfm - Radio Maestro|https://s7.yesstreaming.net:8092/stream
tamil|286|128|MP3|India|tamil-2021-latest-hits|https://stream.zeno.fm/dkxftg6k7tzuv.aac
tamil|275|128|MP3|Canada|CIRV-HD3 88.9 "Thaalam FM"(Tamil Stream) Toronto, ON|https://ec4.yesstreaming.net:1990/stream
tamil|273|128|MP3|India|germantamilfm|https://gtr-unicast2u.radioca.st/stream
tamil|272|128|MP3|India|sooriyanfm|https://radio.lotustechnologieslk.net:8006/;stream.mp3
tamil|271|128|MP3|India|Covai FM|https://stream.zeno.fm/kzd2e3tx24zuv
tamil|265|128|MP3|India|JN FM TAMIL|https://stream.zeno.fm/0wck59rarchvv
tamil|262|128|AAC|India|vasantha-ragam-fm|https://stream.zeno.fm/xpbsngksa2zuv
tamil|248|128|MP3|India|kummalamradio|https://kummalam.stream.laut.fm/kummalam
tamil|247|128|MP3|India|ibctamil|https://rbx2.hnux.com/http://10454.cloudrad.io:6176/;stream.mp3
tamil|244|128|MP3|India|tamilrockyfm|https://centova71.instainternet.com/proxy/tamilrockyfm?mp=/stream
tamil|239|128|AAC|India|pollachifm|https://stream.zeno.fm/f29eh57d3qzuv
tamil|239|128|MP3|India|tamilkaterumbufm|https://tamilkaterumbufm-prabak78.radioca.st/stream
tamil|239|128|MP3|India|tamil-amuthu-madurai-radio|https://stream-156.zeno.fm/utmhndkgtp8uv?zs=J185Dl-ASQW-m1uTNJ2mUg
tamil|236|32|MP3|India|tamil-amuthu-bakthi-radio|https://stream.zeno.fm/bpc3ucypmm0uv
tamil|230|128|MP3|India|swiss-tamil-radio|https://usa19.fastcast4u.com/swiss
tamil|227|128|MP3|India|tamilaruvifm|https://servidor18-4.brlogic.com:7740/live
tamil|225|96|MP3|India|eye-tamil-radio|https://streams.radio.co/s937ac5492/listen
tamil|220|128|MP3|India|isai-fm|https://stream.zeno.fm/7b78sdv2x1zuv
tamil|219|128|MP3|India|slbc-tamil-national-service|https://stream.zeno.fm/xekhrn4zetzuv
tamil|219|64|MP3|India|tubetamilfm|https://stream.zeno.fm/p5k41f436qzuv
tamil|213|128|MP3|India|tamilcomedyradio|https://stream.zeno.fm/tmgktm50dzzuv
tamil|210|112|AAC|India|mellisai-fm|https://stream.zeno.fm/e9hsbbbey4zuv
tamil|199|128|MP3|India|americantamilradio|https://cp11.serverse.com/proxy/hgsmgluv?mp=/stream
tamil|195|128|MP3|India|tamil-amuthu-nellai-radio|https://stream.zeno.fm/gdkvpstgtp8uv
tamil|194|128|MP3|India|magizhchifm|https://usa15.fastcast4u.com/proxy/magizhchifm?mp=/1
tamil|180|128|MP3|India|tamil-amuthu-kovilpatti-radio|https://stream.zeno.fm/4cmhxc3ktp8uv
tamil|167|64|AAC+|India|Om Radio Singapore|https://playerservices.streamtheworld.com/api/livestream-redirect/OMRADIO_S01AAC_SC
tamil|164|128|MP3|India|chellam-fm|https://sugu.radioca.st/stream/;stream/1
tamil|160|320|MP3|India|imaifm|https://centova71.instainternet.com/proxy/imaifmradio?mp=/stream
tamil|159|128|MP3|India|asal-fm|https://stream.zeno.fm/pzgws1kc41zuv
tamil|155|128|MP3|India|subikshafm|https://usa8.fastcast4u.com/proxy/subikshafm?mp=/1
tamil|144|32|MP3|India|tamil-amuthu-chennai-radio|https://stream.zeno.fm/k9e5pmbktp8uv
tamil|144|128|MP3|India|cheemaifm|https://stream.zeno.fm/oogj1rc9cdctv
telugu|920|128|MP3|India|ap 9 FM|https://stream.ap9fm.in/radio/8000/radio.mp3
telugu|319|320|AAC|Bahrain|Live FM|https://stream.aiir.com/dbv0rxpwp6ytv
telugu|123|64|MP3|India|Air telugu|https://stream-151.zeno.fm/7kbt507d3qzuv
telugu|4|128|MP3|India|Shaiva Lahari|https://radio.shaivam.org/listen/shaiva-lahari/radio.mp3
telugu|3|192|MP3|Australia|Oye Radio|https://stream.oye.radio/listen/oye_radio/radio.mp3
telugu|2|128|MP3|The United States Of America|Voice of Truth Radio - Telugu|https://radio.truth.fm:8000/telugu
telugu|2|128|MP3|Kuwait|Translation of the Quran in Telugu|https://serverkw.quran-uni.com:8130/;
kannada|998|128|MP3|India|kannadahits|https://stream.zeno.fm/68snnbug8rhvv
kannada|808|128|MP3|India|Radio AMR Kannada|https://stream.zenolive.com/7g8axtgtsg0uv
kannada|613|128|MP3|India|Anbu FM Kannada|https://stream.zeno.fm/45f9c2byfy8uv
kannada|338|128|MP3|India|Namm radio Kannada|https://stream.zenolive.com/bbs8prb015quv
kannada|319|320|AAC|Bahrain|Live FM|https://stream.aiir.com/dbv0rxpwp6ytv
kannada|313|128|MP3|India|amrradiokannada|https://stream.zeno.fm/7g8axtgtsg0uv
kannada|95|128|MP3|India|sakkathradio|https://node-31.zeno.fm/fcsk9ryerd0uv?rj-ttl=5&rj-tok=AAABdXnVZ3sA-61zQpwDIgRWvw
kannada|92|0|MP3|India|Radio Panchajanya|https://d3ctxlq1ktw2nl.cloudfront.net/staging/2023-8-27/24e94d7f-07dc-9d45-95d0-ddfbbda2b7ae.mp3
kannada|88|128|MP3|India|nammradio|https://stream.zeno.fm/6quh1pfnt1duv
kannada|68|128|MP3|India|nammradiogulf|https://stream.zeno.fm/kgw2tp5p1y5tv
kannada|65|128|MP3|India|nammradious|https://stream.zeno.fm/kc4wg3ent1duv
kannada|63|0|MP3|India|radiogirmit|https://stream.radiojar.com/g6dgm6m6p3hvv
kannada|4|128|MP3|India|Shaiva Lahari|https://radio.shaivam.org/listen/shaiva-lahari/radio.mp3
kannada|4|128|MP3|Kuwait|Translation of the Quran in Kannada|https://serverkw.quran-uni.com:8132/;
kannada|3|192|MP3|Australia|Oye Radio|https://stream.oye.radio/listen/oye_radio/radio.mp3
kannada|0|64|AAC+|India|RADIO daijiworld Konkani (कोन्कनि ಕೊ೦ಕಣಿ )|https://radio.garden/api/ara/content/listen/wnpDPXNr/channel.mp3
english|16382|128|MP3|India|Hits Of Lata Mangeshkar|https://stream.zeno.fm/g95zm67prfhvv
english|13326|128|MP3|India|Hits Of Mohammed Rafi|https://stream.zeno.fm/0zkr7x8ztm0uv
english|1070|128|AAC|India|Free FM Top 100 India|https://stream.zeno.fm/a5h7vfret68uv
english|620|64|MP3|India|Jesus Alive Radio|https://stream.zenolive.com/qyb8s75nsceuv
english|135|192|MP3|India|RadioNev (24x Hits Music Station)|https://a7.asurahosting.com:8140/radio.mp3
english|27|128|MP3|India|Pew Hits Desi|https://pewhits.duckdns.org/stream/pewhitsdesi
english|25|128|MP3|India|Hindi Retro Hits Radio|https://stream-006.zeno.fm/v2zfmxef798uv
english|14|192|MP3|India|News Radio (India)|https://a2.asurahosting.com:8160/radio.mp3
english|14|320|MP3|India|Chillwave Radio|https://radio.rklab.co.in/stream.mp3
english|13|128|MP3|India|93.5 jamshedpur|https://stream-281.surfernetwork.com/9phrkb1e3v8uv?zt=eyJhbGciOiJIUzI1NiJ9.eyJzdHJlYW0iOiI5cGhya2IxZTN2OHV2IiwiaG9zdCI6InN0cmVhbS0yODEuc3VyZmVybmV0d29yay5jb20iLCJydHRsIjo1LCJqdGkiOiJIc2hqLVN5dVJoMm5ZZ0Fvbi1Fbm13IiwiaWF0IjoxNzkzMTE2MDcxLCJleHAiOjE3OTMxMTYxMzF9.NyLqCeI1zRJzbG5WcSSBHDNUC07p0mSR-O9hsmopGUk
english|12|128|MP3|India|Radio Mast Marathi|https://stream.zeno.fm/8fqvoovoiwtuv
english|12|32|MP3|India|Bollywood Gold Revivals|https://stream.zenolive.com/0xsvm1nr7a5tv
english|6|128|MP3|India|Madhur Sangeet|https://stream.zeno.fm/8kqd6dp18vzuv
english|5|128|MP3|India|Radio Masti|https://stream.zeno.fm/88thk459f0hvv
english|4|64|MP3|India|Hindi Bible Vani|https://stream.zeno.fm/w69cqx5n2zhvv
english|4|128|MP3|India|Pew_Hits|https://pewhits.duckdns.org/stream/pewhits
english|4|128|MP3|India|Shaiva Lahari|https://radio.shaivam.org/listen/shaiva-lahari/radio.mp3
english|4|64|MP3|India|Kashmir Online Radio|https://stream.zeno.fm/hdsynxpdam8uv
english|3|128|MP3|India|Bhakti Sangeet|https://stream.zeno.fm/ut3kgm1vsa0uv
english|3|128|MP3|India|Swachh Radio Navi Mumbai|https://stream.zeno.fm/4dycn4hmffhvv
english|2|320|MP3|India|Mahakatha Radio|https://mahakatharadio.com/api/station/live.mp3
english|2|48|AAC+|India|Tamil Comedy|https://apipermission.southradios.net/play/tamilcomedyradio
english|2|48|MP3|India|Bhakti World - Ganesh|https://radio2bindia.out.airtime.pro/radio2bindia_a
english|1|64|MP3|India|Hindi Bible|https://stream.zenolive.com/92dg9vsfnueuv
english|1|128|MP3|India|Karan Aujla|https://stream.zeno.fm/vrqrkmrfkzzuv
english|1|48|AAC+|India|Goundamani Senthil|https://apipermission.southradios.net/play/goundamanisenthilradio
english|1|96|MP3|India|Radio Islam|https://radioislamin.out.airtime.pro/radioislamin_a
english|1|128|MP3|India|Amrinder Gill|https://stream.zeno.fm/ntswtgpemzzuv
english|0|128|MP3|India|Calm|https://drive.uber.radio/uber/calm/icecast.audio
english|0|128|MP3|India|Adirai FM 90.4|https://listen.radioking.com/radio/188161/stream/230320
english|0|128|AAC|India|Theophony English Christian Radio|https://stream.theophony.com/listen/theophony_gospel_radio/radio.aac
english|0|32|MP3|India|Sidhu Moose Wala|https://stream.zeno.fm/e5hahqs7twzuv
english|0|128|MP3|India|FEBA Online|https://listen.radioking.com/radio/557210/stream/616676
english|0|128|MP3|India|Shaivam|https://playerservices.streamtheworld.com/api/livestream-redirect/SP_R2925215_SC
english|0|48|AAC+|India|Vadivelu Comedy|https://apipermission.southradios.net/play/vadivelucomedyradio"""

RADIO_LANGUAGES = {
    'malayalam': 'Malayalam', 'hindi': 'Hindi', 'tamil': 'Tamil',
    'telugu': 'Telugu', 'kannada': 'Kannada', 'english': 'English',
}
RADIO_SHOW_MAX = 60              # most stations listed for one language
RADIO_CACHE_TTL = 3600           # seconds a built list is served before it is checked again
RADIO_CHECK_WAIT = 25.0          # how long one language's stream check may take
RADIO_CHECK_WORKERS = 24
_RADIO_CATALOG = None
_RADIO_CACHE = {}                # language -> {'at': monotonic time, 'rows': [station]}
_RADIO_LOCK = threading.Lock()
_RADIO_CHECKING = set()
_RADIO_TIMER = False


def radio_catalog():
    """The checked station list for every language, read once from RADIO_CATALOG_TEXT."""
    global _RADIO_CATALOG
    if _RADIO_CATALOG is None:
        catalog = {code: [] for code in RADIO_LANGUAGES}
        for line in RADIO_CATALOG_TEXT.splitlines():
            parts = line.split('|')
            if len(parts) != 7 or parts[0] not in catalog:
                continue
            language, votes, bitrate, codec, country, name, url = parts
            catalog[language].append({
                'name': name, 'url': url, 'votes': int(votes), 'bitrate': int(bitrate),
                'codec': codec, 'country': country,
            })
        for language in catalog:
            catalog[language].sort(key=lambda station: -station['votes'])
        _RADIO_CATALOG = catalog
    return _RADIO_CATALOG


def radio_plays(url, deadline):
    """True when the stream answers with audio rather than a page or nothing."""
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return False
    request_ = urllib.request.Request(url, headers={
        'User-Agent': 'AJ-Library/1.0', 'Accept': '*/*', 'Icy-MetaData': '1'})
    try:
        with urllib.request.urlopen(request_, timeout=min(6.0, remaining)) as response:
            if response.status != 200:
                return False
            kind = (response.headers.get('Content-Type') or '').split(';')[0].strip().lower()
            if kind in ('text/html', 'text/plain', 'application/x-mpegurl', 'application/vnd.apple.mpegurl'):
                return False
            sample = response.read(2048)
    except Exception:
        return False
    if not sample or len(sample) < 16:
        return False
    if sample.startswith(b'ID3') or sample[:4] in (b'OggS', b'fLaC', b'RIFF'):
        return True
    return sample[0] == 255 and (sample[1] & 0xE0) == 0xE0


def radio_check(language):
    """Test every pinned stream for one language and keep the ones that still play."""
    stations = radio_catalog()[language]
    if not stations:
        return []
    deadline = time.monotonic() + RADIO_CHECK_WAIT
    playing = {}
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=min(RADIO_CHECK_WORKERS, len(stations)))
    try:
        futures = {pool.submit(radio_plays, station['url'], deadline): index
                   for index, station in enumerate(stations)}
        for future in concurrent.futures.as_completed(futures):
            index = futures[future]
            try:
                if future.result():
                    playing[index] = stations[index]
            except Exception:
                pass
    finally:
        pool.shutdown(wait=False)
    return [playing[index] for index in sorted(playing)]


def radio_refresh(language):
    try:
        playing = radio_check(language)
        # Keep the previous list when almost everything failed: that is a network problem
        # on the server, not sixty stations going off air at the same moment.
        if len(playing) >= max(3, len(radio_catalog()[language]) // 3):
            with _RADIO_LOCK:
                _RADIO_CACHE[language] = {'at': time.monotonic(), 'rows': playing}
        else:
            with _RADIO_LOCK:
                entry = _RADIO_CACHE.get(language)
                if entry:
                    entry['at'] = time.monotonic()
    except Exception:
        pass
    finally:
        with _RADIO_LOCK:
            _RADIO_CHECKING.discard(language)


def radio_check_in_background(language):
    with _RADIO_LOCK:
        if language in _RADIO_CHECKING:
            return
        _RADIO_CHECKING.add(language)
    try:
        threading.Thread(target=radio_refresh, args=(language,), daemon=True).start()
    except RuntimeError:
        with _RADIO_LOCK:
            _RADIO_CHECKING.discard(language)


def radio_timer():
    """Re-check every language once per RADIO_CACHE_TTL so dead stations drop out."""
    global _RADIO_TIMER
    with _RADIO_LOCK:
        if _RADIO_TIMER:
            return
        _RADIO_TIMER = True

    def loop():
        while True:
            time.sleep(RADIO_CACHE_TTL)
            for language in RADIO_LANGUAGES:
                radio_check_in_background(language)

    try:
        threading.Thread(target=loop, daemon=True).start()
    except RuntimeError:
        with _RADIO_LOCK:
            _RADIO_TIMER = False


def radio_stations(language):
    """The station list for one language, served from the server-side cache."""
    radio_timer()
    with _RADIO_LOCK:
        entry = _RADIO_CACHE.get(language)
    if entry is None:
        # First visitor: answer at once from the list checked when this page was built,
        # then check the streams again in the background.
        rows = list(radio_catalog()[language])
        with _RADIO_LOCK:
            _RADIO_CACHE[language] = {'at': 0.0, 'rows': rows}
        radio_check_in_background(language)
        return rows, ''
    if time.monotonic() - entry['at'] >= RADIO_CACHE_TTL:
        radio_check_in_background(language)
    return entry['rows'], ''


RADIO_JS = """
(function(){
  const list=document.getElementById('radio-list');
  if(!list)return;
  const audio=document.getElementById('radio-player'), status=document.getElementById('radio-status');
  const language=document.getElementById('radio-language'), empty=document.getElementById('radio-empty');
  let listRequest=null, active=null, turn=0, wait;

  function say(message){status.textContent=message;}
  function showEmpty(message){empty.textContent=message;empty.hidden=false;say(message);}

  async function load(){
    stop();
    if(listRequest)listRequest.abort();
    const request=new AbortController();listRequest=request;
    const selected=language.options[language.selectedIndex].text;
    const timer=setTimeout(()=>request.abort(),10000);
    list.replaceChildren();list.setAttribute('aria-busy','true');empty.hidden=true;
    say('Loading '+selected+' stations.');
    try{
      const response=await fetch('/api/radio?'+new URLSearchParams({language:language.value}),{signal:request.signal});
      if(!response.ok)throw Error();
      const data=await response.json();if(listRequest!==request)return;
      const template=document.createElement('template');template.innerHTML=data.rows;list.append(template.content);
      if(data.count){say(data.count+(data.count===1?' station in ':' stations in ')+selected+'.');}
      else{showEmpty('No '+selected+' stations are working right now. Choose another language, or try again later.');}
    }catch(e){
      if(listRequest===request)showEmpty('Could not load '+selected+' stations. Check your connection, then choose the language again to retry.');
    }finally{
      clearTimeout(timer);
      if(listRequest===request){list.removeAttribute('aria-busy');listRequest=null;}
    }
  }
  language.addEventListener('change',load);

  function update(button,playing){
    button.textContent=playing?'Stop':'Play';
    button.setAttribute('aria-label',button.textContent+' '+button.dataset.station);
  }
  function stop(){
    clearTimeout(wait);turn++;
    if(active)update(active,false);
    active=null;
    audio.pause();audio.removeAttribute('src');audio.load();
  }
  function failed(button,message){
    const name=button.dataset.station;
    stop();
    say(name+(message||' is not responding right now. Try another station.'));
  }
  list.addEventListener('click',async event=>{
    const button=event.target.closest('[data-radio-stream]');
    if(!button)return;
    if(active===button){stop();say('Stopped '+button.dataset.station+'.');return;}
    stop();active=button;
    const id=++turn;
    update(button,true);
    audio.src=button.dataset.radioStream;
    say('Connecting to '+button.dataset.station+'.');
    wait=setTimeout(()=>{if(id===turn)failed(button);},12000);
    try{
      await audio.play();
      if(id!==turn)return;
      clearTimeout(wait);
      say('Playing '+button.dataset.station+'.');
    }catch(e){if(id===turn)failed(button);}
  });
  audio.addEventListener('error',()=>{if(active&&audio.error)failed(active,' stopped responding. Try another station.');});
  audio.addEventListener('stalled',()=>{if(active&&!audio.paused)say('Waiting for '+active.dataset.station+' to send more audio.');});
  audio.addEventListener('playing',()=>{if(active&&!audio.paused)say('Playing '+active.dataset.station+'.');});
  audio.addEventListener('ended',()=>{
    if(!active)return;
    const name=active.dataset.station;
    stop();
    say(name+' has stopped broadcasting. Try another station.');
  });
  load();
})();
"""


def radio_detail(station):
    parts = []
    if station['bitrate']:
        parts.append(str(station['bitrate']) + ' kbps')
    if station['codec']:
        parts.append(station['codec'])
    if station['country']:
        parts.append(station['country'])
    return ' &middot; '.join(esc(part) for part in parts)


def radio_rows(stations):
    output = []
    for station in stations:
        name = esc(station['name'])
        output.append('<li class="aj-music-row aj-radio-row">'
                      '<div class="aj-music-art" aria-hidden="true"><span>&#9835;</span></div>'
                      '<div class="aj-music-meta"><h3>' + name + '</h3>'
                      '<p class="aj-radio-line">' + radio_detail(station) + '</p></div>'
                      '<button class="aj-btn aj-play" type="button" aria-label="Play ' + name + '"'
                      ' data-station="' + name + '" data-radio-stream="' + esc(station['url']) + '">Play</button></li>')
    return ''.join(output)


def radio_page(settings):
    # The page shell answers immediately. The browser asks /api/radio for the chosen
    # language, so the page never waits on the station list.
    wanted = (request.args.get('language') or '').strip().lower()
    selected = wanted if wanted in RADIO_LANGUAGES else 'malayalam'
    output = [start_page(settings, 'radio', 'Radio'), '<h2>Radio</h2>',
              '<p class="aj-lead">Live radio stations in six languages, played in your browser. Pick a language, then press Play on a station.</p>']
    output.append(select_box('radio-language', 'Language', RADIO_LANGUAGES.items(), selected))
    output.append('<p class="aj-note aj-music-status" id="radio-status" role="status" aria-live="polite" aria-atomic="true"></p>')
    output.append('<p class="aj-note" id="radio-empty" hidden></p>')
    output.append('<ul class="aj-music-list" id="radio-list" role="list" aria-label="Live radio stations"></ul>')
    output.append('<noscript><p class="aj-note">The station list needs JavaScript to load. Turn JavaScript on to listen.</p></noscript>')
    output.append('<audio id="radio-player" hidden preload="none"></audio>')
    return ''.join(output) + finish_page(RADIO_JS)

# ---------------------------------------------------------------- News
# Headlines from newspapers that publish a free RSS feed. The feeds are read on the server
# and cached, because a feed read from the browser is blocked by CORS and because a
# publisher should not be asked for the same list on every visit. Only the headline and
# the publisher's own short summary are shown; the full story always opens on their site.
NEWS_LANGUAGES = [
    ('ml', 'Malayalam', 'ml-IN'),
    ('en', 'English', 'en-IN'),
    ('ta', 'Tamil', 'ta-IN'),
    ('kn', 'Kannada', 'kn-IN'),
    ('te', 'Telugu', 'te-IN'),
    ('hi', 'Hindi', 'hi-IN'),
]
# Two feeds per language, so one publisher being slow or down does not empty the page.
# Every address here was checked and returned items on 15 December 2026.
NEWS_FEEDS = {
    'ml': [('Mathrubhumi', 'https://www.mathrubhumi.com/rss/news'),
           ('Malayalam Oneindia', 'https://malayalam.oneindia.com/rss/malayalam-news-fb.xml')],
    'en': [('The Hindu', 'https://www.thehindu.com/news/national/feeder/default.rss'),
           ('NDTV', 'https://feeds.feedburner.com/ndtvnews-top-stories')],
    'ta': [('Daily Thanthi', 'https://www.dailythanthi.com/feed'),
           ('Oneindia Tamil', 'https://tamil.oneindia.com/rss/tamil-news-fb.xml')],
    'kn': [('Prajavani', 'https://www.prajavani.net/feed'),
           ('Oneindia Kannada', 'https://kannada.oneindia.com/rss/kannada-news-fb.xml')],
    'te': [('Oneindia Telugu', 'https://telugu.oneindia.com/rss/telugu-news-fb.xml'),
           ('Sakshi', 'https://www.sakshi.com/rss.xml')],
    'hi': [('Aaj Tak', 'https://www.aajtak.in/rss'),
           ('Amar Ujala', 'https://www.amarujala.com/rss/india-news.xml')],
}
NEWS_UA = 'AJ-Library/1.0 (+' + SITE_URL + ')'
NEWS_TIMEOUT = 6.0          # one feed read, at most
NEWS_BUDGET = 9.0           # both feeds together, at most
NEWS_BYTES = 2000000        # a feed longer than this is not a news feed
NEWS_CACHE_TTL = 600        # a fresh read is reused for ten minutes
NEWS_STALE_TTL = 6 * 3600   # an old read is still better than an empty page, for six hours
NEWS_ITEMS = 24             # headlines shown for one language
NEWS_SUMMARY = 170          # characters of the publisher's summary
NEWS_MONTHS = ('Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec')
_NEWS_CACHE = {}
_NEWS_LOCK = threading.Lock()
_NEWS_SLOTS = threading.BoundedSemaphore(8)


def news_clean(value):
    """Plain text from a feed field: no tags, no entities, no runs of space."""
    text = str(value or '')
    text = re.sub(r'<[^>]*>', ' ', text)
    text = html_unescape(text)
    text = text.replace('\u00a0', ' ')
    return re.sub(r'\s+', ' ', text).strip()


def news_summary(value):
    """The publisher's own summary, short, and never a half word."""
    text = news_clean(value)
    if len(text) <= NEWS_SUMMARY:
        return text
    cut = text[:NEWS_SUMMARY]
    space = cut.rfind(' ')
    if space > NEWS_SUMMARY // 2:
        cut = cut[:space]
    return cut.rstrip(' ,;:') + '\u2026'


def news_time(value):
    """The published time as a Unix time, or 0 when the feed does not say."""
    text = str(value or '').strip()
    if not text:
        return 0.0
    try:
        stamp = email.utils.parsedate_to_datetime(text)
        if stamp is not None:
            return stamp.timestamp()
    except (TypeError, ValueError, OverflowError):
        pass
    match = re.match(r'(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2})(?::(\d{2}))?\s*(Z|[+-]\d{2}:?\d{2})?$', text)
    if not match:
        return 0.0
    year, month, day, hour, minute, second, zone = match.groups()
    offset = 0
    if zone and zone != 'Z':
        digits = zone[1:].replace(':', '')
        offset = (1 if zone[0] == '+' else -1) * (int(digits[:2]) * 3600 + int(digits[2:4]) * 60)
    try:
        return float(calendar.timegm((int(year), int(month), int(day), int(hour), int(minute),
                                      int(second or 0), 0, 0, 0)) - offset)
    except (ValueError, OverflowError):
        return 0.0


def news_stamp(when):
    """When it was published, in Indian time, in words a listener can follow."""
    if not when:
        return ''
    now = time.time()
    published = time.gmtime(when + DAY_OFFSET)
    today = time.gmtime(now + DAY_OFFSET)
    clock = '%d:%02d %s' % (published.tm_hour % 12 or 12, published.tm_min,
                            'am' if published.tm_hour < 12 else 'pm')
    days = int((when + DAY_OFFSET) // 86400) - int((now + DAY_OFFSET) // 86400)
    if days == 0:
        return 'Today, ' + clock
    if days == 1:
        return 'Yesterday, ' + clock
    return '%d %s, %s' % (published.tm_mday, NEWS_MONTHS[published.tm_mon - 1], clock)


def news_field(node, names):
    """The first child of an item whose tag matches, whatever namespace it carries."""
    for child in node:
        if child.tag.split('}')[-1] in names:
            return child
    return None


def news_read_feed(source, url, deadline):
    """One feed, as a list of items. An empty list means it did not answer usefully."""
    remaining = deadline - time.monotonic()
    if remaining <= 0 or not _NEWS_SLOTS.acquire(blocking=False):
        return []
    try:
        request_ = urllib.request.Request(url, headers={
            'User-Agent': NEWS_UA,
            'Accept': 'application/rss+xml, application/atom+xml, application/xml, text/xml, */*'})
        with urllib.request.urlopen(request_, timeout=min(NEWS_TIMEOUT, remaining)) as response:
            if response.status != 200:
                return []
            raw = response.read(NEWS_BYTES)
        if not raw:
            return []
        root = ET.fromstring(raw)
    except Exception:
        return []
    finally:
        _NEWS_SLOTS.release()
    items = []
    for node in root.iter():
        if node.tag.split('}')[-1] not in ('item', 'entry'):
            continue
        title = news_clean(''.join(news_field(node, ('title',)).itertext())) if news_field(node, ('title',)) is not None else ''
        if not title:
            continue
        link = ''
        for child in node:
            name = child.tag.split('}')[-1]
            if name != 'link':
                continue
            link = (child.get('href') or '').strip() or ''.join(child.itertext()).strip()
            if link:
                break
        if not link:
            guid = news_field(node, ('guid', 'id'))
            link = ''.join(guid.itertext()).strip() if guid is not None else ''
        if not re.match(r'https?://', link):
            continue
        summary_node = news_field(node, ('description', 'summary', 'encoded', 'content'))
        stamp_node = news_field(node, ('pubDate', 'published', 'updated', 'date'))
        items.append({
            'title': title,
            'link': link,
            'summary': news_summary(''.join(summary_node.itertext()) if summary_node is not None else ''),
            'at': news_time(''.join(stamp_node.itertext()) if stamp_node is not None else ''),
            'source': source,
        })
    return items


def news_fetch(language):
    """Every feed for one language, read side by side, newest first."""
    feeds = NEWS_FEEDS.get(language) or []
    deadline = time.monotonic() + NEWS_BUDGET
    found = []
    if feeds:
        pool = concurrent.futures.ThreadPoolExecutor(max_workers=len(feeds))
        try:
            futures = [pool.submit(news_read_feed, source, url, deadline) for source, url in feeds]
            for future in futures:
                try:
                    found.extend(future.result())
                except Exception:
                    pass
        finally:
            pool.shutdown(wait=False)
    # Keep room for the second paper: a single busy feed can otherwise fill the whole list.
    room = NEWS_ITEMS // max(1, len(feeds)) + 6
    kept, counts, seen, items = [], {}, set(), []
    for item in sorted(found, key=lambda row: -row['at']):
        key = item['link'].split('?')[0].rstrip('/')
        if key in seen or counts.get(item['source'], 0) >= room:
            continue
        seen.add(key)
        counts[item['source']] = counts.get(item['source'], 0) + 1
        kept.append(item)
    for item in sorted(kept, key=lambda row: -row['at'])[:NEWS_ITEMS]:
        items.append(item)
    return items


def news_items(language):
    """The cached headline list for one language, and a note about its age."""
    now = time.monotonic()
    with _NEWS_LOCK:
        entry = _NEWS_CACHE.get(language)
    if entry and now - entry['at'] < NEWS_CACHE_TTL:
        return entry['items'], ''
    items = news_fetch(language)
    with _NEWS_LOCK:
        if items:
            _NEWS_CACHE[language] = {'at': now, 'items': items}
        else:
            entry = _NEWS_CACHE.get(language)
    if items:
        return items, ''
    # Nothing came back: keep the page useful with the last good list, if it is recent
    # enough, and say plainly that it is older than it should be.
    if entry and now - entry['at'] < NEWS_STALE_TTL:
        return entry['items'], 'The newspapers are not answering just now, so these are the headlines from earlier.'
    return [], ''


def news_rows(items):
    """One list item per headline: the headline, who published it and when, and a Play button.

    The publisher is named in words, not linked: this page keeps the visitor here.
    """
    rows = []
    for item in items:
        title = html_escape(item['title'])
        when = news_stamp(item['at'])
        meta = html_escape(item['source']) + (' &middot; ' + html_escape(when) if when else '')
        summary = item['summary']
        spoken = item['title'] + ('. ' + summary if summary else '')
        rows.append('<li class="aj-news-row">'
                    '<div class="aj-news-top"><h3>' + title + '</h3>'
                    '<button class="aj-btn aj-news-play" type="button"'
                    ' data-speak="' + html_escape(spoken) + '"'
                    ' data-title="' + title + '"'
                    ' aria-label="Read this headline aloud: ' + title + '">Play</button></div>'
                    '<p class="aj-news-meta">' + meta + '</p>'
                    + ('<p class="aj-news-sum">' + html_escape(summary) + '</p>' if summary else '')
                    + '</li>')
    return ''.join(rows)


def news_page(settings):
    # The shell answers at once; the browser asks /api/news for the chosen language, so a
    # cold feed read never holds up the page itself.
    codes = [code for code, _name, _voice in NEWS_LANGUAGES]
    wanted = (request.args.get('language') or '').strip().lower()
    selected = wanted if wanted in codes else codes[0]
    engines = available_engines(settings)
    default_engine = settings['default_engine'] if settings['default_engine'] in engines else (
        'device' if 'device' in engines else (engines[0] if engines else ''))
    parts = [start_page(settings, 'news', 'News'), '<h2>News</h2>',
             '<p class="aj-lead">Today\'s headlines from newspapers that publish a free news feed. '
             'Pick a language, then listen to one headline or to all of them. Each headline names the '
             'newspaper that published it.</p>']
    parts.append(select_box('news-language', 'Language',
                            [(code, name) for code, name, _voice in NEWS_LANGUAGES], selected))
    groups = []
    if 'device' in engines:
        groups.append('<optgroup label="On this phone: free and unlimited">'
                      '<option value="device"' + (' selected' if default_engine == 'device' else '') + '>'
                      + html_escape(ENGINE_LABELS['device']) + '</option></optgroup>')
    others = [name for name in engines if name != 'device']
    if others:
        groups.append('<optgroup label="Cloud voices: higher quality, daily limit">'
                      + ''.join('<option value="' + html_escape(name) + '"'
                                + (' selected' if name == default_engine else '') + '>'
                                + html_escape(ENGINE_LABELS[name]) + '</option>' for name in others)
                      + '</optgroup>')
    parts.append('<div class="aj-field"><label for="news-engine">Voice</label>'
                 '<select id="news-engine">'
                 + (''.join(groups) or '<option value="">No voices are switched on</option>')
                 + '</select></div>')
    parts.append('<p class="aj-hint" id="news-device-hint"' + ('' if default_engine == 'device' else ' hidden') + '>'
                 'The phone\'s own voice is free and unlimited. It reads each headline with the voice this '
                 'phone has for the chosen language, and nothing is sent over the internet.</p>')
    parts.append('<p class="aj-hint" id="news-cloud-hint"' + (' hidden' if default_engine == 'device' else '') + '>'
                 'Cloud voices sound better and are limited by a daily count. The headline is sent to the '
                 'voice service to be spoken. On Google free tier the text may be used to improve their '
                 'products; the paid tier does not do that.</p>')
    parts.append('<div class="aj-news-tools">'
                 '<button class="aj-btn" type="button" id="news-play-all"' + ('' if engines else ' disabled') + '>'
                 'Play all the headlines</button>'
                 '<button class="aj-btn aj-news-stop" type="button" id="news-stop" hidden>Stop reading</button>'
                 '<button class="aj-btn aj-news-stop" type="button" id="news-retry" hidden>Try again</button>'
                 '</div>')
    parts.append('<p class="aj-status" id="news-status" role="status" aria-live="polite" aria-atomic="true">'
                 'Loading the news.</p>')
    parts.append('<p class="aj-note" id="news-note" hidden></p>')
    parts.append('<ul class="aj-news-list" id="news-list" role="list" aria-label="News headlines"></ul>')
    parts.append('<noscript><p class="aj-note">The headlines need JavaScript to load. Turn JavaScript on, '
                 'then open this page again.</p></noscript>')
    parts.append('<audio id="news-audio" hidden preload="none" aria-label="News reading audio"></audio>')
    return ''.join(parts) + finish_page(NEWS_JS)


NEWS_JS = r"""
(function(){
  var list=document.getElementById('news-list');
  if(!list){return;}
  var langEl=document.getElementById('news-language'), engineEl=document.getElementById('news-engine');
  var playAll=document.getElementById('news-play-all'), stopBtn=document.getElementById('news-stop');
  var retry=document.getElementById('news-retry');
  var statusEl=document.getElementById('news-status'), noteEl=document.getElementById('news-note');
  var audio=document.getElementById('news-audio');
  var deviceHint=document.getElementById('news-device-hint'), cloudHint=document.getElementById('news-cloud-hint');
  var VOICE_CODE={ml:'ml-IN',en:'en-IN',ta:'ta-IN',kn:'kn-IN',te:'te-IN',hi:'hi-IN'};
  var synth=window.speechSynthesis||null, deviceVoices=[];
  var turn=0, request=null, busy=false;

  function say(message,kind){
    if(!statusEl){return;}
    statusEl.textContent=message;
    if(kind){statusEl.setAttribute('data-kind',kind);}else{statusEl.removeAttribute('data-kind');}
  }
  function note(message){if(!noteEl){return;}noteEl.textContent=message||'';noteEl.hidden=!message;}
  function code(){return langEl?langEl.value:'ml';}
  function voiceCode(){return VOICE_CODE[code()]||'ml-IN';}
  function languageName(){return langEl&&langEl.options.length?langEl.options[langEl.selectedIndex].text:code();}
  function isDevice(){return !engineEl||engineEl.value==='device'||!engineEl.value;}

  function loadVoices(){
    if(!synth){return;}
    try{var found=synth.getVoices();if(found&&found.length){deviceVoices=found;}}catch(e){}
  }
  function voicesFor(want){
    var exact=[],loose=[],base=(want||'').split('-')[0];
    for(var i=0;i<deviceVoices.length;i++){
      var voice=deviceVoices[i], tag=(voice.lang||'').toLowerCase();
      if(tag===want.toLowerCase()){exact.push(voice);}
      else if(base&&tag.split('-')[0]===base){loose.push(voice);}
    }
    return exact.concat(loose);
  }

  function speakDevice(text){
    return new Promise(function(resolve){
      if(!synth||!window.SpeechSynthesisUtterance){resolve('This browser cannot use the phone own voice.');return;}
      loadVoices();
      var found=voicesFor(voiceCode()), chosen=found.length?found[0]:null;
      if(!chosen&&deviceVoices.length){resolve('This phone has no '+languageName()+' voice, so it cannot read this aloud. Choose a cloud voice, or another language.');return;}
      var utterance;
      try{
        utterance=new SpeechSynthesisUtterance(text);
        utterance.lang=chosen?chosen.lang:voiceCode();
        if(chosen){try{utterance.voice=chosen;}catch(e){}}
        utterance.onend=function(){resolve('');};
        utterance.onerror=function(event){
          var why=event&&event.error?event.error:'';
          if(why==='interrupted'||why==='canceled'){resolve('');return;}
          if(why==='not-allowed'){
            resolve('The phone stopped its own voice from starting. Press Play again, and allow speech if the phone asks.');
            return;
          }
          resolve('This phone could not speak '+languageName()+' with its own voice. Choose a cloud voice to hear it.');
        };
        synth.speak(utterance);
      }catch(e){resolve('This phone could not start its own voice. Choose a cloud voice.');}
    });
  }

  function speakCloud(text){
    return fetch('/api/speak',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({text:text,language:voiceCode(),engine:engineEl?engineEl.value:'',
        voice:'',read_as_written:true,mode:'play'})})
      .then(function(response){return response.json().catch(function(){return {ok:false,message:'Something went wrong. Please try again.'};});})
      .then(function(data){
        if(!data||!data.ok||!data.audio){return (data&&data.message)||'The cloud voice could not be made just now. Choose the phone voice instead.';}
        return new Promise(function(resolve){
          var settled=false, timer=null;
          function finish(problem){
            if(settled){return;}
            settled=true;
            if(timer){clearTimeout(timer);}
            resolve(problem||'');
          }
          audio.onended=function(){finish('');};
          audio.onerror=function(){finish('The audio could not be played on this phone.');};
          audio.src='data:'+(data.mime||'audio/mpeg')+';base64,'+data.audio;
          // A safety net: if the phone never reports the end, move on rather than hang here.
          var limit=Math.max(30,Math.round(text.length/5),Math.round(Number(data.seconds)||0)+15);
          timer=setTimeout(function(){finish('');},Math.min(limit,180)*1000);
          var playing=audio.play();
          if(playing&&playing.catch){playing.catch(function(){finish('This phone blocked the sound. Press Play again.');});}
        });
      })
      .catch(function(){return 'Could not reach the server. Check your internet connection, then try again.';});
  }

  var SILENT='data:audio/wav;base64,UklGRiQAAABXQVZFZm10IBAAAAABAAEAgD4AAAB9AAACABAAZGF0YQAAAAA=';
  var unlocked=false;
  function unlock(){
    if(unlocked||!audio){return;}
    unlocked=true;
    try{audio.src=SILENT;var playing=audio.play();if(playing&&playing.catch){playing.catch(function(){});}}catch(e){}
  }

  function stopReading(){
    turn++;
    if(synth){try{synth.cancel();}catch(e){}}
    if(audio){audio.pause();audio.removeAttribute('src');try{audio.load();}catch(e){}}
    if(stopBtn){stopBtn.hidden=true;}
    if(playAll){playAll.disabled=false;}
  }

  function rows(){
    var found=list.querySelectorAll('[data-speak]'), out=[];
    for(var i=0;i<found.length;i++){out.push({text:found[i].getAttribute('data-speak'),title:found[i].getAttribute('data-title')||''});}
    return out;
  }

  function read(items,index,mine){
    if(mine!==turn){return;}
    if(index>=items.length){
      if(stopBtn){stopBtn.hidden=true;}
      if(playAll){playAll.disabled=false;}
      say('Finished reading '+(items.length===1?'the headline':'the headlines')+'.');
      return;
    }
    say('Reading '+(items.length===1?'the headline':'headline '+(index+1)+' of '+items.length)+': '+items[index].title);
    var started=isDevice()?speakDevice(items[index].text):speakCloud(items[index].text);
    started.then(function(problem){
      if(mine!==turn){return;}
      if(problem){
        stopReading();
        say(problem,'error');
        return;
      }
      read(items,index+1,mine);
    });
  }

  function begin(items){
    if(!isDevice()){unlock();}
    stopReading();
    var mine=++turn;
    if(playAll){playAll.disabled=true;}
    if(stopBtn){stopBtn.hidden=false;}
    read(items,0,mine);
  }

  function load(){
    stopReading();
    if(request){request.abort();}
    var control=new AbortController();request=control;
    var timer=setTimeout(function(){control.abort();},15000);
    list.replaceChildren();list.setAttribute('aria-busy','true');note('');
    if(retry){retry.hidden=true;}
    say('Loading the news.');
    fetch('/api/news?'+new URLSearchParams({language:code()}),{signal:control.signal})
      .then(function(response){if(!response.ok){throw new Error('http');}return response.json();})
      .then(function(data){
        if(request!==control){return;}
        var template=document.createElement('template');template.innerHTML=data.rows||'';list.append(template.content);
        if(data.count){say(data.count+(data.count===1?' headline':' headlines')+' in '+languageName()+'.');}
        else{say('The news could not be loaded just now.','error');if(retry){retry.hidden=false;}}
        if(data.note){note(data.note);}
      })
      .catch(function(){
        if(request!==control){return;}
        say('The news could not be loaded just now.','error');
        if(retry){retry.hidden=false;}
      })
      .finally(function(){
        clearTimeout(timer);
        if(request===control){list.removeAttribute('aria-busy');request=null;}
      });
  }

  function syncHints(){
    var device=isDevice();
    if(deviceHint){deviceHint.hidden=!device;}
    if(cloudHint){cloudHint.hidden=device;}
  }

  if(langEl){langEl.addEventListener('change',load);}
  if(engineEl){engineEl.addEventListener('change',function(){stopReading();syncHints();say('Voice changed. Press Play to hear a headline.');});}
  if(retry){retry.addEventListener('click',load);}
  if(playAll){
    playAll.addEventListener('click',function(){
      var items=rows();
      if(!items.length){say('The headlines are still loading. Try again in a moment.');return;}
      begin(items);
    });
  }
  if(stopBtn){stopBtn.addEventListener('click',function(){stopReading();say('Stopped reading.');});}
  list.addEventListener('click',function(event){
    var button=event.target.closest?event.target.closest('[data-speak]'):null;
    if(!button){return;}
    begin([{text:button.getAttribute('data-speak'),title:button.getAttribute('data-title')||''}]);
  });
  if(synth&&synth.addEventListener){synth.addEventListener('voiceschanged',loadVoices);}
  syncHints();
  loadVoices();
  load();
})();
"""


# Live LibriVox catalogue. The list is queried from the Internet Archive search API on
# every page and every scroll batch, so recordings added to the collection later appear
# on the site without any file edit. Audio streams from the Internet Archive.
BOOKS_QUERY = 'collection:librivoxaudio AND mediatype:audio AND licenseurl:*publicdomain*'
BOOKS_ROWS = 14            # candidates checked per batch
BOOKS_WAIT = 8.0           # how long a batch waits for another worker already checking it
BOOKS_DEEP_LIMIT = 10000   # the search API stops paging past 10,000 results
BOOKS_MAX_PAGE = BOOKS_DEEP_LIMIT // BOOKS_ROWS
# The page render gets a short budget; the browser then loads batches itself with more time.
BOOKS_SSR_BUDGET = {'search': 4.0, 'item': 4.0, 'total': 7.0}
BOOKS_API_BUDGET = {'search': 10.0, 'item': 6.0, 'total': 16.0}
BOOKS_CACHE_TTL = 6 * 3600
BOOKS_CACHE_MISS_TTL = 1800
BOOKS_CACHE_MAX = 6000
BOOKS_SEARCH_TTL = 1800
BOOKS_SEARCH_MAX = 200
BOOKS_LEAD = 'Listen to free public-domain audiobooks read by LibriVox volunteers. The list updates itself as new recordings are published.'
_BOOK_SLOTS = threading.BoundedSemaphore(24)
_BOOK_CACHE = {}
_BOOK_CACHE_LOCK = threading.Lock()
_BOOK_INFLIGHT = {}
_BOOK_INFLIGHT_LOCK = threading.Lock()
_BOOK_SEARCH_CACHE = {}
_BOOK_SEARCH_LOCK = threading.Lock()


class BookArchiveRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        u = urllib.parse.urlsplit(newurl)
        if u.scheme != 'https' or not u.hostname or not (u.hostname == 'archive.org' or u.hostname.endswith('.archive.org')) or u.username or u.password:
            return None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _book_get(url, accept, maximum, deadline, extra=None):
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError
    opener = urllib.request.build_opener(BookArchiveRedirect())
    req = urllib.request.Request(url, headers={'Accept': accept, 'User-Agent': 'AJ-Library/1.0', **(extra or {})})
    with opener.open(req, timeout=left) as response:
        return response.headers.get_content_type(), response.read(maximum)


def _book_cache_read(book_id):
    with _BOOK_CACHE_LOCK:
        entry = _BOOK_CACHE.get(book_id)
        if not entry:
            return False, None
        expires, book = entry
        if expires < time.time():
            _BOOK_CACHE.pop(book_id, None)
            return False, None
        return True, book


def _book_cache_write(book_id, book):
    now = time.time()
    with _BOOK_CACHE_LOCK:
        if len(_BOOK_CACHE) >= BOOKS_CACHE_MAX:
            for key in sorted(_BOOK_CACHE, key=lambda k: _BOOK_CACHE[k][0])[:BOOKS_CACHE_MAX // 4]:
                _BOOK_CACHE.pop(key, None)
        _BOOK_CACHE[book_id] = (now + (BOOKS_CACHE_TTL if book else BOOKS_CACHE_MISS_TTL), book)


def _book_text(value):
    if isinstance(value, list):
        value = ', '.join(str(item) for item in value if isinstance(item, (str, int, float)) and str(item).strip())
    return value.strip() if isinstance(value, str) else ''


def _book_title(value):
    title = _book_text(value)[:240]
    # LibriVox titles often repeat the author: "Alice's Adventures in Wonderland, by Lewis Carroll".
    cleaned = re.sub(r',?\s+by\s+[^,]{1,80}$', '', title).strip()
    return cleaned or title


def book_search(page, deadline):
    now = time.time()
    with _BOOK_SEARCH_LOCK:
        entry = _BOOK_SEARCH_CACHE.get(page)
        if entry and entry[0] > now:
            return entry[1]
    params = urllib.parse.urlencode([
        ('q', BOOKS_QUERY), ('fl[]', 'identifier'), ('fl[]', 'title'), ('fl[]', 'creator'),
        ('rows', str(BOOKS_ROWS)), ('page', str(page)), ('output', 'json'), ('sort[]', 'downloads desc')])
    _, raw = _book_get('https://archive.org/advancedsearch.php?' + params, 'application/json', 600001, deadline)
    if len(raw) > 600000:
        raise ValueError('Book search response too large')
    docs = json.loads(raw)['response']['docs']
    docs = [doc for doc in docs if isinstance(doc.get('identifier'), str) and re.fullmatch(r'[\w.-]{1,120}', doc['identifier'])]
    with _BOOK_SEARCH_LOCK:
        if len(_BOOK_SEARCH_CACHE) >= BOOKS_SEARCH_MAX:
            for key in sorted(_BOOK_SEARCH_CACHE, key=lambda k: _BOOK_SEARCH_CACHE[k][0])[:BOOKS_SEARCH_MAX // 4]:
                _BOOK_SEARCH_CACHE.pop(key, None)
        _BOOK_SEARCH_CACHE[page] = (now + BOOKS_SEARCH_TTL, docs)
    return docs


def checked_book(book_id, deadline):
    _, raw = _book_get('https://archive.org/metadata/' + book_id, 'application/json', 1500001, deadline)
    if len(raw) > 1500000:
        return None
    catalog = json.loads(raw)
    meta = catalog.get('metadata', {})
    collection = meta.get('collection', [])
    collection = [collection] if isinstance(collection, str) else collection
    if 'librivoxaudio' not in [str(name) for name in collection if isinstance(name, str)]:
        return None
    if not re.fullmatch(r'https?://creativecommons\.org/(?:licenses/publicdomain|publicdomain/(?:mark|zero)/1\.0)/?', str(meta.get('licenseurl', '')).strip()):
        return None
    title, author = _book_title(meta.get('title')), _book_text(meta.get('creator'))
    if not title or not author:
        return None
    files = catalog.get('files', [])
    tracks = {}
    for row in files:
        filename, track = row.get('name', ''), str(row.get('track', '')).strip()
        if row.get('format') not in ('VBR MP3', '128Kbps MP3', '64Kbps MP3') or not re.fullmatch(r'[\w .()-]{1,160}\.mp3', filename):
            continue
        numbered = re.fullmatch(r'(\d{1,3})(?:/\d{1,3})?', track)
        if not numbered:
            continue
        index = int(numbered.group(1))
        tracks.setdefault(index, 'https://archive.org/download/' + book_id + '/' + urllib.parse.quote(filename))
    if not tracks:
        return None
    sections = [url for _, url in sorted(tracks.items())][:120]
    kind, sample = _book_get(sections[0], 'audio/mpeg', 1024, deadline, {'Range': 'bytes=0-1023'})
    if kind not in ('audio/mpeg', 'audio/mp3') or not sample:
        return None
    cover = 'https://archive.org/download/' + book_id + '/__ia_thumb.jpg' if any(row.get('name') == '__ia_thumb.jpg' for row in files) else ''
    return {'id': book_id, 'title': title, 'author': author[:160], 'sections': sections, 'cover': cover}


def book_prefetch(page):
    def run():
        try:
            book_window(page, prefetch=False)
        except Exception:
            pass
    try:
        threading.Thread(target=run, daemon=True).start()
    except RuntimeError:
        pass


def book_window(page=1, prefetch=True, ssr=False):
    """Return (books, next_page, note) for one batch of the live catalogue."""
    with _BOOK_INFLIGHT_LOCK:
        running = _BOOK_INFLIGHT.get(page)
        mine = running is None
        if mine:
            running = threading.Event()
            _BOOK_INFLIGHT[page] = running
    try:
        if not mine:
            # A prefetch or another request is already checking this batch; wait for it,
            # then the loop below is served from the cache.
            running.wait(timeout=BOOKS_WAIT)
        return _book_window(page, prefetch, BOOKS_SSR_BUDGET if ssr else BOOKS_API_BUDGET)
    finally:
        if mine:
            with _BOOK_INFLIGHT_LOCK:
                _BOOK_INFLIGHT.pop(page, None)
            running.set()


def _book_window(page, prefetch, budget):
    if page * BOOKS_ROWS >= BOOKS_DEEP_LIMIT:
        return [], 0, ''
    started = time.monotonic()
    try:
        candidates = book_search(page, started + budget['search'])
    except Exception:
        return [], 0, 'The book catalogue is loading slowly right now.'
    if not candidates:
        return [], 0, ''
    deadline = started + budget['total']
    item_deadline = min(deadline, time.monotonic() + budget['item'])
    books, results, active = {}, queue.Queue(), 0

    def check(index, book_id):
        book = None
        try:
            book = checked_book(book_id, item_deadline)
        except Exception:
            book = None
        finally:
            _BOOK_SLOTS.release()
        results.put((index, book))

    for index, doc in enumerate(candidates):
        book_id = doc['identifier']
        cached, book = _book_cache_read(book_id)
        if cached:
            if book:
                books[index] = book
            continue
        if not _BOOK_SLOTS.acquire(blocking=False):
            continue
        try:
            threading.Thread(target=check, args=(index, book_id), daemon=True).start()
            active += 1
        except RuntimeError:
            _BOOK_SLOTS.release()
    for _ in range(active):
        try:
            index, book = results.get(timeout=max(0, deadline - time.monotonic()))
        except queue.Empty:
            break
        _book_cache_write(candidates[index]['identifier'], book)
        if book:
            books[index] = book
    rows = [books[index] for index in sorted(books)]
    following = page + 1 if rows and page * BOOKS_ROWS < BOOKS_DEEP_LIMIT else 0
    if following and prefetch:
        book_prefetch(following)
    return rows, following, ''


def book_rows(books):
    output = []
    for book in books:
        title = esc(book['title'])
        image = ('<img src="' + esc(book['cover']) + '" alt="Cover of ' + esc(book['title']) + '" width="44" height="44" loading="lazy" referrerpolicy="no-referrer">'
                 if book['cover'] else '')
        output.append('<li class="aj-music-row aj-radio-row aj-book-row" data-book-id="' + esc(book['id']) + '">'
                      + '<div class="aj-music-art" aria-hidden="true"><span>&#9835;</span>' + image + '</div>'
                      + '<div class="aj-music-meta"><h3>' + title + '</h3><p>' + esc(book['author']) + '</p></div>'
                      + '<button class="aj-btn aj-play" type="button" aria-label="Play ' + title + '" data-book="' + title
                      + '" data-sections="' + esc(json.dumps(book['sections'])) + '">Play</button></li>')
    return ''.join(output)


BOOKS_JS = """
(function(){
  const list=document.getElementById('book-list'), audio=document.getElementById('book-player');
  const status=document.getElementById('book-status'), sentinel=document.getElementById('book-next');
  const progress=document.getElementById('book-progress'), end=document.getElementById('book-end');
  const notes=document.getElementById('book-source-notes');
  if(!list||!audio) return;
  let active=null, sections=[], section=0, generation=0, timer;
  function stop(){
    generation++;clearTimeout(timer);
    if(active){active.textContent='Play';active.setAttribute('aria-label','Play '+active.dataset.book);active.closest('li').classList.remove('aj-book-active');}
    active=null;audio.pause();audio.removeAttribute('src');audio.load();
  }
  function fail(button){stop();status.textContent='This section of '+button.dataset.book+' could not play. Try another book.';}
  async function playSection(){
    const button=active, id=++generation;
    clearTimeout(timer);audio.src=sections[section];
    status.textContent='Loading '+button.dataset.book+', section '+(section+1)+'.';
    timer=setTimeout(()=>{if(id===generation)fail(button);},15000);
    try{await audio.play();if(id===generation){clearTimeout(timer);status.textContent='Playing '+button.dataset.book+', section '+(section+1)+' of '+sections.length+'.';}}
    catch(e){if(id===generation)fail(button);}
  }
  list.addEventListener('click',event=>{
    const button=event.target.closest('[data-book]');if(!button)return;
    if(active===button){stop();status.textContent='Stopped '+button.dataset.book+'.';return;}
    let parts=null;
    try{parts=JSON.parse(button.dataset.sections||'[]');}catch(e){parts=null;}
    if(!Array.isArray(parts)||!parts.length){status.textContent='This book has no playable sections right now. Try another book.';return;}
    stop();active=button;sections=parts;section=0;
    button.textContent='Stop';button.setAttribute('aria-label','Stop '+button.dataset.book);button.closest('li').classList.add('aj-book-active');
    playSection();
  });
  audio.addEventListener('ended',()=>{if(!active)return;if(++section<sections.length)playSection();else{const title=active.dataset.book;stop();status.textContent='Finished '+title+'.';}});
  audio.addEventListener('error',()=>{if(active&&audio.error)fail(active);});
  list.addEventListener('error',event=>{if(event.target.tagName==='IMG')event.target.hidden=true;},true);
  const seen=new Set(Array.from(list.children,li=>li.dataset.bookId));
  let page=Number(sentinel&&sentinel.dataset.page)||0, busy=false;
  function showEnd(text){if(end){end.hidden=false;end.textContent=text;}progress.textContent=text;}
  const observer=new IntersectionObserver(entries=>{if(entries.some(entry=>entry.isIntersecting)) next();});
  async function load(batchPage){
    const cancel=new AbortController(), limit=setTimeout(()=>cancel.abort(),25000);
    try{
      const response=await fetch('/api/books/batch?page='+batchPage,{signal:cancel.signal});
      if(!response.ok) throw Error('bad status');
      return await response.json();
    }finally{clearTimeout(limit);}
  }
  async function next(){
    if(busy||!page) return;
    busy=true;observer.unobserve(sentinel);
    const wasEmpty=!list.children.length;
    let added=0, attempts=0, note='';
    while(page&&attempts<3&&!added){
      attempts++;
      let data=null;
      try{data=await load(page);}catch(e){data=null;}
      if(!data){await new Promise(resolve=>setTimeout(resolve,1200));continue;}
      note=data.note||note;
      const batch=document.createElement('template');batch.innerHTML=data.rows||'';
      for(const row of Array.from(batch.content.children)){
        if(!seen.has(row.dataset.bookId)){seen.add(row.dataset.bookId);list.append(row);added++;}
      }
      if(added&&notes) notes.textContent='';
      page=Number(data.next)||0;
    }
    busy=false;
    if(added) progress.textContent=wasEmpty?(added===1?'1 book loaded.':added+' books loaded.'):(added===1?'1 more book loaded.':added+' more books loaded.');
    if(!page) showEnd(added?'End of the book list.':(note||'No more books could be loaded right now. Scroll again to retry.'));
    else if(added) observer.observe(sentinel);
    else setTimeout(()=>{if(page) observer.observe(sentinel);},5000);
  }
  if(page){progress.textContent='Loading books.';observer.observe(sentinel);}
  list.addEventListener('focusin',event=>{
    const row=event.target.closest('.aj-music-row');
    if(row&&row===list.lastElementChild) next();
  });
})();
"""


def books_page(settings):
    # The page shell answers immediately; the browser asks /api/books/batch for the first
    # batch, so no page request waits on the Internet Archive.
    page = [start_page(settings, 'books', 'Audio Books'), '<h2>Book Library</h2>', library_tabs('books'),
            '<p class="aj-lead">' + esc(BOOKS_LEAD) + '</p>']
    page.append('<p id="book-source-notes" class="aj-note aj-music-empty"></p>')
    page.append('<p class="aj-note aj-music-status" id="book-status" role="status" aria-live="polite" aria-atomic="true"></p>')
    page.append('<ul id="book-list" class="aj-music-list" role="list" aria-label="Audiobooks"></ul>')
    page.append('<p id="book-progress" class="aj-visually-hidden" role="status" aria-live="polite" aria-atomic="true"></p>')
    page.append('<div id="book-next" aria-hidden="true" data-page="1"></div>')
    page.append('<p id="book-end" class="aj-note" hidden>End of the book list.</p>')
    page.append('<noscript><p class="aj-note">The book catalogue needs JavaScript to load. Turn JavaScript on to browse and play books.</p></noscript>')
    page.append('<audio id="book-player" hidden preload="none"></audio>')
    return ''.join(page) + finish_page(BOOKS_JS)


# ---------------------------------------------------------------- PDF book library
# Books come from the Internet Archive, the only source that has Malayalam, English,
# Hindi and Tamil with direct PDF downloads and no account. Nothing is stored here:
# the page links straight at archive.org's own download URLs.
PDF_LANGUAGES = (('ml', 'Malayalam'), ('en', 'English'), ('hi', 'Hindi'), ('ta', 'Tamil'))
PDF_LANG_NAMES = dict(PDF_LANGUAGES)
PDF_ROWS = 25
PDF_CACHE_TTL = 6 * 3600
PDF_CACHE_MAX = 400
_PDF_CACHE = {}
_PDF_LOCK = threading.Lock()


def _pdf_cache_get(key):
    with _PDF_LOCK:
        entry = _PDF_CACHE.get(key)
        if not entry:
            return None
        if entry['at'] + PDF_CACHE_TTL < time.time():
            _PDF_CACHE.pop(key, None)
            return None
        return entry['value']


def _pdf_cache_put(key, value):
    with _PDF_LOCK:
        if len(_PDF_CACHE) >= PDF_CACHE_MAX:
            _PDF_CACHE.clear()
        _PDF_CACHE[key] = {'at': time.time(), 'value': value}


def _pdf_json(url, timeout):
    request_obj = urllib.request.Request(url, headers={'Accept': 'application/json',
                                                      'User-Agent': 'AJ-Library/1.0'})
    with urllib.request.urlopen(request_obj, timeout=timeout) as response:
        return json.loads(response.read().decode('utf-8', 'replace'))


def _pdf_files(identifier):
    """The real PDF file name and the OCR text file for one item, or None."""
    try:
        data = _pdf_json('https://archive.org/metadata/' + urllib.parse.quote(identifier), 5.0)
    except Exception:
        return None
    files = data.get('files') or []
    pdfs, texts = [], []
    for entry in files:
        name = str(entry.get('name') or '')
        low = name.lower()
        if low.endswith('.pdf'):
            pdfs.append(name)
        elif low.endswith('_djvu.txt'):
            texts.append(name)
    if not pdfs:
        return None
    return {'pdf': pdfs[0], 'text': texts[0] if texts else ''}


def pdf_book_page(lang_code, page):
    """One page of archive.org PDF books for a language, with real file names.

    Returns {'name', 'rows', 'more', 'total'} or None when archive.org cannot be read.
    """
    name = PDF_LANG_NAMES.get(lang_code)
    if not name:
        return None
    key = (lang_code, page)
    cached = _pdf_cache_get(key)
    if cached is not None:
        return cached
    query = ('mediatype:texts AND format:"Text PDF" AND language:(' + name + ') '
             'AND NOT collection:inlibrary AND NOT collection:gazette* '
             'AND NOT collection:parliament*')
    if lang_code == 'en':
        # Everything tagged English is mostly scraped documents and leaflets. Restrict
        # English to the real book collections so the first page reads like a shelf.
        query += (' AND collection:(booksbylanguage_english OR americana OR digitallibraryindia '
                  'OR toronto OR universallibrary OR cdlearlylearning)')
    params = urllib.parse.urlencode([
        ('q', query), ('fl[]', 'identifier'), ('fl[]', 'title'), ('fl[]', 'creator'),
        ('fl[]', 'year'), ('rows', str(PDF_ROWS + 10)), ('page', str(page)),
        ('output', 'json'), ('sort[]', 'downloads desc')])
    try:
        data = _pdf_json('https://archive.org/advancedsearch.php?' + params, 8.0)
        response = data.get('response') or {}
        docs = response.get('docs') or []
        total = int(response.get('numFound') or 0)
    except Exception:
        return None
    if not docs:
        result = {'name': name, 'rows': [], 'more': False, 'total': total}
        _pdf_cache_put(key, result)
        return result
    ids = [str(doc.get('identifier') or '') for doc in docs]
    # archive.org answers one metadata request per item, so ask for them together and
    # keep whatever arrives inside the budget rather than letting one slow item stall
    # the whole page.
    extras = [None] * len(ids)
    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=24) as pool:
            jobs = {pool.submit(_pdf_files, identifier): index for index, identifier in enumerate(ids)}
            done, pending = concurrent.futures.wait(jobs, timeout=8.0)
            for job in done:
                if job.exception() is None:
                    extras[jobs[job]] = job.result()
            for job in pending:
                job.cancel()
    except Exception:
        pass
    if not any(extras):
        # Nothing arrived in time. Rather than answer with an empty shelf, try the first
        # few items one at a time so the page always gets something to show.
        for index in range(min(6, len(ids))):
            extras[index] = _pdf_files(ids[index])
            if extras[index]:
                break
    rows = []
    for doc, extra in zip(docs, extras):
        if not extra or not doc.get('identifier'):
            continue
        if len(rows) >= PDF_ROWS:
            break
        identifier = str(doc.get('identifier'))
        creator = doc.get('creator')
        if isinstance(creator, list):
            creator = creator[0] if creator else ''
        creator = str(creator or '')
        if '://' in creator or creator.lower().startswith('www.'):
            creator = ''
        title = str(doc.get('title') or identifier)
        if ' ' not in title and '_' in title:
            # archive.org sometimes files a book under its identifier; underscores read badly.
            title = title.replace('_', ' ')
        rows.append({
            'id': identifier,
            'title': title[:200],
            'creator': creator[:120],
            'year': str(doc.get('year') or '')[:10],
            'cover': 'https://archive.org/services/img/' + urllib.parse.quote(identifier),
            'pdf': 'https://archive.org/download/' + urllib.parse.quote(identifier) + '/'
                   + urllib.parse.quote(extra['pdf']),
            'text': extra['text'],
        })
    result = {'name': name, 'rows': rows, 'more': total > page * PDF_ROWS, 'total': total}
    _pdf_cache_put(key, result)
    return result


PDF_JS = """
(function(){
  var langEl=document.getElementById('pdf-lang');
  var list=document.getElementById('pdf-list');
  var statusEl=document.getElementById('pdf-status');
  var moreBtn=document.getElementById('pdf-more');
  if(!langEl||!list||!statusEl||!moreBtn){return;}
  var page=1, busy=false, seen={};
  function setStatus(text){ statusEl.textContent=text; }
  function make(tag,cls,text){ var e=document.createElement(tag); if(cls){e.className=cls;} if(text!=null){e.textContent=text;} return e; }
  function buildRow(book){
    var li=make('li','aj-music-row aj-pdf-row');
    var cover=make('div','aj-pdf-cover');
    var img=make('img');
    img.src=book.cover; img.alt=''; img.width=52; img.height=68; img.loading='lazy';
    img.setAttribute('referrerpolicy','no-referrer');
    cover.appendChild(img);
    var meta=make('div','aj-music-meta');
    meta.appendChild(make('h3',null,book.title));
    var sub=[book.creator,book.year].filter(function(v){return !!v;}).join(' - ');
    meta.appendChild(make('p',null,sub||'Internet Archive'));
    var actions=make('div','aj-pdf-actions');
    var play=make('button','aj-btn aj-play','Play');
    play.type='button';
    play.setAttribute('aria-label','Read '+book.title+' aloud in '+langEl.options[langEl.selectedIndex].text);
    play.addEventListener('click',function(){ toggleRead(li,book,play,stop); });
    var stop=make('button','aj-btn aj-stop','Stop');
    stop.type='button'; stop.hidden=true;
    stop.setAttribute('aria-label','Stop reading '+book.title);
    stop.addEventListener('click',function(){ stopRead(true); });
    actions.appendChild(play); actions.appendChild(stop);
    var open=make('a','aj-btn aj-play','Open');
    open.href=book.pdf; open.target='_blank'; open.rel='noopener';
    open.setAttribute('aria-label','Open '+book.title+' as a PDF in a new tab');
    var dl=make('a','aj-btn aj-dl','Download');
    dl.href=book.pdf; dl.setAttribute('download','');
    dl.setAttribute('aria-label','Download '+book.title+' as a PDF');
    actions.appendChild(open); actions.appendChild(dl);
    li.appendChild(cover); li.appendChild(meta); li.appendChild(actions);
    return li;
  }
  var slowTimer=null, retried=false;
  function load(reset){
    if(busy){return;}
    busy=true; moreBtn.disabled=true;
    var name=langEl.options[langEl.selectedIndex]?langEl.options[langEl.selectedIndex].text:langEl.value;
    if(reset){ page=1; seen={}; list.replaceChildren(); retried=false; }
    setStatus('Loading '+name+' books. This can take a few seconds the first time.');
    clearTimeout(slowTimer);
    slowTimer=setTimeout(function(){
      if(busy){ setStatus('Still loading '+name+' books. Please wait a little longer.'); }
    }, 7000);
    fetch('/api/pdfbooks?lang='+encodeURIComponent(langEl.value)+'&page='+page)
      .then(function(r){return r.json();})
      .then(function(data){
        if(!data||!data.ok){ setStatus('The book list could not load. Check the connection and try again.'); moreBtn.hidden=true; return; }
        var added=0;
        (data.books||[]).forEach(function(book){
          if(seen[book.id]){return;}
          seen[book.id]=1; list.appendChild(buildRow(book)); added++;
        });
        var count=list.querySelectorAll('li').length;
        if(!count){
          if(data.more && !retried){
            retried=true;
            setStatus('Loading '+data.name+' books again.');
            setTimeout(function(){ busy=false; moreBtn.disabled=false; load(false); }, 300);
            return;
          }
          setStatus('No PDF books were found in '+data.name+'. Try another language.');
          moreBtn.hidden=true;
          return;
        }
        setStatus(count+(count===1?' book':' books')+' in '+data.name+'.');
        moreBtn.hidden=!data.more;
      })
      .catch(function(){ setStatus('The book list could not load. Choose the language again to retry.'); moreBtn.hidden=true; })
      .then(function(){ clearTimeout(slowTimer); busy=false; moreBtn.disabled=false; });
  }
  var LANG_CODE={ml:'ml-IN', hi:'hi-IN', ta:'ta-IN', en:'en-IN'};
  var reader={book:null, row:null, play:null, stop:null, code:'', name:'', queue:[], next:null, busy:false, active:false, voice:null};
  function voicesReady(cb){
    if(!('speechSynthesis' in window)){ cb(null); return; }
    var voices=window.speechSynthesis.getVoices();
    if(voices&&voices.length){ cb(voices); return; }
    var done=false;
    function finish(){ if(done){return;} done=true; cb(window.speechSynthesis.getVoices()); }
    window.speechSynthesis.onvoiceschanged=finish;
    setTimeout(finish, 1500);
  }
  function pickVoice(voices, code){
    if(!voices){return null;}
    var exact=voices.filter(function(v){return v.lang&&v.lang.toLowerCase()===code.toLowerCase();});
    if(exact.length){return exact[0];}
    var base=code.split('-')[0].toLowerCase();
    var near=voices.filter(function(v){return v.lang&&v.lang.toLowerCase().split('-')[0]===base;});
    return near.length?near[0]:null;
  }
  function stopRead(announce){
    var was=reader.book;
    try{ window.speechSynthesis.cancel(); }catch(e){}
    reader.queue=[]; reader.next=null; reader.active=false; reader.busy=false;
    if(reader.row){ if(reader.stop){reader.stop.hidden=true;} if(reader.play){reader.play.textContent='Play';} }
    var title=was?was.title:'';
    reader.book=null; reader.row=null; reader.play=null; reader.stop=null;
    if(announce&&title){ setStatus('Stopped reading '+title+'.'); }
  }
  function scriptRange(code){
    if(code.indexOf('ml')===0){ return [0x0D00,0x0D7F]; }
    if(code.indexOf('hi')===0){ return [0x0900,0x097F]; }
    if(code.indexOf('ta')===0){ return [0x0B80,0x0BFF]; }
    return null;
  }
  // A scan whose OCR came out as Latin gibberish is not worth reading aloud in Malayalam,
  // Hindi or Tamil, so a chunk has to actually contain that script to be spoken.
  function looksReadable(text, code){
    if(!text){ return false; }
    var range=scriptRange(code||'');
    var total=0, inScript=0, latin=0;
    for(var i=0;i<text.length;i++){
      var c=text.charCodeAt(i);
      if(c<=32){ continue; }
      total++;
      if(range&&c>=range[0]&&c<=range[1]){ inScript++; }
      if((c>=65&&c<=90)||(c>=97&&c<=122)){ latin++; }
    }
    if(!total){ return false; }
    if(range){ return inScript/total>0.2; }
    return latin/total>0.5;
  }
  function splitText(text){
    var parts=text.replace(/\\r/g,'').split(/(?<=[.!?])\s+/);
    var out=[], buf='';
    parts.forEach(function(part){
      if((buf+' '+part).length>700){ if(buf){out.push(buf);} buf=part; }
      else { buf=buf?buf+' '+part:part; }
    });
    if(buf){out.push(buf);}
    return out;
  }
  function speakNext(){
    if(!reader.active){return;}
    if(!reader.queue.length){
      if(reader.next==null){ setStatus('Finished reading '+reader.book.title+'.'); stopRead(false); return; }
      fetchChunk(); return;
    }
    var piece=reader.queue.shift();
    var utter=new SpeechSynthesisUtterance(piece);
    utter.lang=reader.code;
    if(reader.voice){ utter.voice=reader.voice; }
    utter.rate=0.95;
    utter.onend=function(){ if(reader.active){ speakNext(); } };
    utter.onerror=function(){
      if(reader.active){
        setStatus('Reading stopped. The phone voice failed part way through '+reader.book.title+'.');
        stopRead(false);
      }
    };
    try{ window.speechSynthesis.speak(utter); }
    catch(e){ setStatus('This phone would not read the book aloud.'); stopRead(false); }
  }
  function fetchChunk(){
    if(!reader.active||reader.busy){return;}
    reader.busy=true;
    fetch('/api/booktext?id='+encodeURIComponent(reader.book.id)+'&file='+encodeURIComponent(reader.book.text)+'&start='+(reader.next||0))
      .then(function(r){return r.json();})
      .then(function(data){
        reader.busy=false;
        if(!reader.active){return;}
        if(!data||!data.ok){
          setStatus('The book text could not be read, so '+reader.book.title+' cannot be read aloud here.');
          stopRead(false);
          return;
        }
        var pieces=splitText(data.text||'').filter(function(piece){ return looksReadable(piece, reader.code); });
        if(!pieces.length){
          reader.next=data.next;
          if(reader.next==null){
            setStatus('The text in this scan is too poor to read aloud. Open the PDF to read it.');
            stopRead(false);
            return;
          }
          reader.emptyFetches=(reader.emptyFetches||0)+1;
          if(reader.emptyFetches>4){
            setStatus('The text in this scan is too poor to read aloud. Open the PDF to read it.');
            stopRead(false);
            return;
          }
          fetchChunk();
          return;
        }
        reader.emptyFetches=0;
        reader.next=data.next;
        reader.queue=reader.queue.concat(pieces);
        speakNext();
      })
      .catch(function(){
        reader.busy=false;
        if(reader.active){
          setStatus('The book text could not be read, so it cannot be read aloud here.');
          stopRead(false);
        }
      });
  }
  function toggleRead(row, book, play, stop){
    if(reader.active && reader.book && reader.book.id===book.id){
      if(window.speechSynthesis.paused){
        window.speechSynthesis.resume(); play.textContent='Pause';
        setStatus('Reading '+book.title+' aloud in '+reader.name+'.');
      } else {
        window.speechSynthesis.pause(); play.textContent='Resume';
        setStatus('Paused '+book.title+'.');
      }
      return;
    }
    stopRead(false);
    var code=LANG_CODE[langEl.value]||'';
    var name=langEl.options[langEl.selectedIndex].text;
    if(!('speechSynthesis' in window)){ setStatus('This browser cannot read text aloud.'); return; }
    if(!code){ setStatus('There is no reading voice set for this language.'); return; }
    if(!book.text){
      setStatus('This book has no text file on archive.org, so it cannot be read aloud. Open the PDF to read it.');
      return;
    }
    voicesReady(function(voices){
      var voice=pickVoice(voices, code);
      if(!voice){
        setStatus('This phone has no '+name+' voice, so '+book.title+' cannot be read aloud here. Open the PDF to read it.');
        return;
      }
      reader={book:book, row:row, play:play, stop:stop, code:code, name:name, queue:[], next:0, busy:false, active:true, voice:voice};
      if(stop){ stop.hidden=false; }
      play.textContent='Pause';
      setStatus('Reading '+book.title+' aloud in '+name+'. The text is machine-read from the scan, so some words will sound wrong.');
      fetchChunk();
    });
  }
  langEl.addEventListener('change', function(){ stopRead(false); load(true); });
  moreBtn.addEventListener('click', function(){ page=page+1; load(false); });
  load(true);
})();
"""


def pdf_books_page(settings):
    # The list is fetched by the browser after the shell renders, so a slow archive.org
    # never holds up the page itself.
    parts = [start_page(settings, 'pdfbooks', 'PDF Books'), '<h2>Book Library</h2>', library_tabs('pdfbooks'),
             '<section class="aj-card">',
             '<div class="aj-field aj-pdf-lang"><label for="pdf-lang">Select Language</label>'
             '<select id="pdf-lang">'
             + ''.join('<option value="' + code + '">' + name + '</option>' for code, name in PDF_LANGUAGES)
             + '</select></div>',
             '<p class="aj-note aj-music-status" id="pdf-status" role="status" aria-live="polite" '
             'aria-atomic="true"></p>',
             '<ul id="pdf-list" class="aj-music-list" role="list" aria-label="PDF books"></ul>',
             '<p><button class="aj-btn" type="button" id="pdf-more" hidden>Load more</button></p>',
             '<p class="aj-note">Books come from the Internet Archive. Open shows the PDF in a new tab, '
             'and Download saves it.</p>',
             '<p class="aj-note">Play reads the text that archive.org stores with each scan, in the book own '
             'language. It is machine-read, so Malayalam, Hindi and Tamil will mispronounce in places.</p>',
             '<noscript><p class="aj-note">The PDF book list needs JavaScript. Turn JavaScript on to browse '
             'the books.</p></noscript>',
             '</section>']
    return ''.join(parts) + finish_page(PDF_JS)
# Children's listening for the Kids page. Two sources only: LibriVox's public-domain
# children's recordings, and the two Malayalam children's collections on the Internet
# Archive. Audio streams from the Internet Archive; nothing is copied here.
KIDS_QUERY = ('mediatype:audio AND collection:librivoxaudio AND (subject:children* OR subject:juvenile*) '
              'AND licenseurl:*publicdomain*')
KIDS_PINNED = ('Childrens_Stories_in_Malayalam', 'MalayalamKidsSongs1-40')
# The two Malayalam items carry long archive.org titles; these say the same thing plainly.
KIDS_PINNED_NAMES = {
    'Childrens_Stories_in_Malayalam': ("Malayalam Children's Stories", 'Told by Tom Litto'),
    'MalayalamKidsSongs1-40': ('Malayalam Kids Songs', '40 Malayalam children\'s songs'),
}
KIDS_ROWS = 12
KIDS_WAIT = 8.0
KIDS_DEEP_LIMIT = 10000
KIDS_SSR_BUDGET = {'search': 4.0, 'item': 4.0, 'total': 7.0}
KIDS_API_BUDGET = {'search': 10.0, 'item': 6.0, 'total': 16.0}
KIDS_CACHE_TTL = 6 * 3600
KIDS_CACHE_MISS_TTL = 1800
KIDS_CACHE_MAX = 6000
KIDS_SEARCH_TTL = 1800
KIDS_SEARCH_MAX = 200
_KID_SLOTS = threading.BoundedSemaphore(24)
_KID_CACHE = {}
_KID_CACHE_LOCK = threading.Lock()
_KID_INFLIGHT = {}
_KID_INFLIGHT_LOCK = threading.Lock()
_KID_SEARCH_CACHE = {}
_KID_SEARCH_LOCK = threading.Lock()


def _kid_cache_read(item_id):
    with _KID_CACHE_LOCK:
        entry = _KID_CACHE.get(item_id)
        if not entry:
            return False, None
        expires, item = entry
        if expires < time.time():
            _KID_CACHE.pop(item_id, None)
            return False, None
        return True, item


def _kid_cache_write(item_id, item):
    now = time.time()
    with _KID_CACHE_LOCK:
        if len(_KID_CACHE) >= KIDS_CACHE_MAX:
            for key in sorted(_KID_CACHE, key=lambda k: _KID_CACHE[k][0])[:KIDS_CACHE_MAX // 4]:
                _KID_CACHE.pop(key, None)
        _KID_CACHE[item_id] = (now + (KIDS_CACHE_TTL if item else KIDS_CACHE_MISS_TTL), item)


def kids_search(page, deadline):
    now = time.time()
    with _KID_SEARCH_LOCK:
        entry = _KID_SEARCH_CACHE.get(page)
        if entry and entry[0] > now:
            return entry[1]
    params = urllib.parse.urlencode([
        ('q', KIDS_QUERY), ('fl[]', 'identifier'), ('fl[]', 'title'), ('fl[]', 'creator'),
        ('rows', str(KIDS_ROWS)), ('page', str(page)), ('output', 'json'), ('sort[]', 'downloads desc')])
    _, raw = _book_get('https://archive.org/advancedsearch.php?' + params, 'application/json', 600001, deadline)
    if len(raw) > 600000:
        raise ValueError('Kids search response too large')
    docs = json.loads(raw)['response']['docs']
    docs = [doc for doc in docs if isinstance(doc.get('identifier'), str) and re.fullmatch(r'[\w.-]{1,120}', doc['identifier'])]
    with _KID_SEARCH_LOCK:
        if len(_KID_SEARCH_CACHE) >= KIDS_SEARCH_MAX:
            for key in sorted(_KID_SEARCH_CACHE, key=lambda k: _KID_SEARCH_CACHE[k][0])[:KIDS_SEARCH_MAX // 4]:
                _KID_SEARCH_CACHE.pop(key, None)
        _KID_SEARCH_CACHE[page] = (now + KIDS_SEARCH_TTL, docs)
    return docs


def checked_kid(item_id, deadline):
    """One row: title, subtitle, cover and the mp3 sections, or None if it cannot play."""
    _, raw = _book_get('https://archive.org/metadata/' + item_id, 'application/json', 1500001, deadline)
    if len(raw) > 1500000:
        return None
    catalog = json.loads(raw)
    meta = catalog.get('metadata', {})
    files = catalog.get('files', [])
    pinned = item_id in KIDS_PINNED
    if not pinned:
        collection = meta.get('collection', [])
        collection = [collection] if isinstance(collection, str) else collection
        if 'librivoxaudio' not in [str(name) for name in collection if isinstance(name, str)]:
            return None
        if not re.fullmatch(r'https?://creativecommons\.org/(?:licenses/publicdomain|publicdomain/(?:mark|zero)/1\.0)/?',
                             str(meta.get('licenseurl', '')).strip()):
            return None
    title = _book_title(meta.get('title'))
    if not title:
        return None
    subtitle = _book_text(meta.get('creator'))[:160]
    if pinned:
        title, subtitle = KIDS_PINNED_NAMES.get(item_id, (title, subtitle or 'Malayalam children\'s recordings'))
    if not subtitle:
        return None
    tracks = {}
    for row in files:
        filename, track = row.get('name', ''), str(row.get('track', '')).strip()
        if row.get('format') not in ('VBR MP3', '128Kbps MP3', '64Kbps MP3') or not re.fullmatch(r'[\w .()\'-]{1,160}\.mp3', filename):
            continue
        numbered = re.fullmatch(r'(\d{1,3})(?:/\d{1,3})?', track)
        index = int(numbered.group(1)) if numbered else len(tracks) + 1
        tracks.setdefault(index, 'https://archive.org/download/' + item_id + '/' + urllib.parse.quote(filename))
    if not tracks:
        return None
    sections = [url for _, url in sorted(tracks.items())][:120]
    kind, sample = _book_get(sections[0], 'audio/mpeg', 1024, deadline, {'Range': 'bytes=0-1023'})
    if kind not in ('audio/mpeg', 'audio/mp3') or not sample:
        return None
    cover = 'https://archive.org/download/' + item_id + '/__ia_thumb.jpg' if any(row.get('name') == '__ia_thumb.jpg' for row in files) else ''
    return {'id': item_id, 'title': title, 'subtitle': subtitle, 'sections': sections, 'cover': cover}


def kid_prefetch(page):
    def run():
        try:
            kids_window(page, prefetch=False)
        except Exception:
            pass
    try:
        threading.Thread(target=run, daemon=True).start()
    except RuntimeError:
        pass


def kids_window(page=1, prefetch=True, ssr=False):
    """Return (rows, next_page, note) for one batch: the Malayalam items first, then LibriVox."""
    with _KID_INFLIGHT_LOCK:
        running = _KID_INFLIGHT.get(page)
        mine = running is None
        if mine:
            running = threading.Event()
            _KID_INFLIGHT[page] = running
    try:
        if not mine:
            running.wait(timeout=KIDS_WAIT)
        return _kid_window(page, prefetch, KIDS_SSR_BUDGET if ssr else KIDS_API_BUDGET)
    finally:
        if mine:
            with _KID_INFLIGHT_LOCK:
                _KID_INFLIGHT.pop(page, None)
            running.set()


def _kid_window(page, prefetch, budget):
    if page * KIDS_ROWS >= KIDS_DEEP_LIMIT:
        return [], 0, ''
    started = time.monotonic()
    candidates = []
    if page == 1:
        candidates.extend(KIDS_PINNED)
    try:
        for doc in kids_search(page, started + budget['search']):
            if doc['identifier'] not in KIDS_PINNED:
                candidates.append(doc['identifier'])
    except Exception:
        if not candidates:
            return [], 0, 'The children\'s catalogue is loading slowly right now.'
    if not candidates:
        return [], 0, ''
    deadline = started + budget['total']
    item_deadline = min(deadline, time.monotonic() + budget['item'])
    found, results, active = {}, queue.Queue(), 0

    def check(index, item_id):
        item = None
        try:
            item = checked_kid(item_id, item_deadline)
        except Exception:
            item = None
        finally:
            _KID_SLOTS.release()
        results.put((index, item))

    for index, item_id in enumerate(candidates):
        cached, item = _kid_cache_read(item_id)
        if cached:
            if item:
                found[index] = item
            continue
        if not _KID_SLOTS.acquire(blocking=False):
            continue
        try:
            threading.Thread(target=check, args=(index, item_id), daemon=True).start()
            active += 1
        except RuntimeError:
            _KID_SLOTS.release()
    for _ in range(active):
        try:
            index, item = results.get(timeout=max(0, deadline - time.monotonic()))
        except queue.Empty:
            break
        _kid_cache_write(candidates[index], item)
        if item:
            found[index] = item
    rows = [found[index] for index in sorted(found)]
    following = page + 1 if rows and page * KIDS_ROWS < KIDS_DEEP_LIMIT else 0
    if following and prefetch:
        kid_prefetch(following)
    return rows, following, ''


def kid_rows(items):
    output = []
    for item in items:
        title = esc(item['title'])
        image = ('<img src="' + esc(item['cover']) + '" alt="Cover of ' + esc(item['title']) + '" width="44" height="44" loading="lazy" referrerpolicy="no-referrer">'
                 if item['cover'] else '')
        output.append('<li class="aj-music-row aj-radio-row aj-book-row" data-kid-id="' + esc(item['id']) + '">'
                      + '<div class="aj-music-art" aria-hidden="true"><span>&#9835;</span>' + image + '</div>'
                      + '<div class="aj-music-meta"><h3>' + title + '</h3><p>' + esc(item['subtitle']) + '</p></div>'
                      + '<button class="aj-btn aj-play" type="button" aria-label="Play ' + title + '" data-kid="' + title
                      + '" data-sections="' + esc(json.dumps(item['sections'])) + '">Play</button></li>')
    return ''.join(output)


KIDS_JS = """
(function(){
  const list=document.getElementById('kid-list'), audio=document.getElementById('kid-player');
  const status=document.getElementById('kid-status'), sentinel=document.getElementById('kid-next');
  const progress=document.getElementById('kid-progress'), end=document.getElementById('kid-end');
  if(!list||!audio) return;
  let active=null, sections=[], section=0, generation=0, timer;
  function stop(){
    generation++;clearTimeout(timer);
    if(active){active.textContent='Play';active.setAttribute('aria-label','Play '+active.dataset.kid);active.closest('li').classList.remove('aj-book-active');}
    active=null;audio.pause();audio.removeAttribute('src');audio.load();
  }
  function fail(button){stop();status.textContent='This part of '+button.dataset.kid+' could not play. Try another one.';}
  async function playSection(){
    const button=active, id=++generation;
    clearTimeout(timer);audio.src=sections[section];
    status.textContent='Loading '+button.dataset.kid+', part '+(section+1)+'.';
    timer=setTimeout(()=>{if(id===generation)fail(button);},15000);
    try{await audio.play();if(id===generation){clearTimeout(timer);status.textContent='Playing '+button.dataset.kid+', part '+(section+1)+' of '+sections.length+'.';}}
    catch(e){if(id===generation)fail(button);}
  }
  list.addEventListener('click',event=>{
    const button=event.target.closest('[data-kid]');if(!button)return;
    if(active===button){stop();status.textContent='Stopped '+button.dataset.kid+'.';return;}
    let parts=null;
    try{parts=JSON.parse(button.dataset.sections||'[]');}catch(e){parts=null;}
    if(!Array.isArray(parts)||!parts.length){status.textContent='This one has nothing playable right now. Try another.';return;}
    stop();active=button;sections=parts;section=0;
    button.textContent='Stop';button.setAttribute('aria-label','Stop '+button.dataset.kid);button.closest('li').classList.add('aj-book-active');
    playSection();
  });
  audio.addEventListener('ended',()=>{if(!active)return;if(++section<sections.length)playSection();else{const title=active.dataset.kid;stop();status.textContent='Finished '+title+'.';}});
  audio.addEventListener('error',()=>{if(active&&audio.error)fail(active);});
  list.addEventListener('error',event=>{if(event.target.tagName==='IMG')event.target.hidden=true;},true);
  const seen=new Set(Array.from(list.children,li=>li.dataset.kidId));
  let page=Number(sentinel&&sentinel.dataset.page)||0, busy=false;
  function showEnd(text){if(end){end.hidden=false;end.textContent=text;}progress.textContent=text;}
  const observer=new IntersectionObserver(entries=>{if(entries.some(entry=>entry.isIntersecting)) next();});
  async function load(batchPage){
    const cancel=new AbortController(), limit=setTimeout(()=>cancel.abort(),25000);
    try{
      const response=await fetch('/api/kids/batch?page='+batchPage,{signal:cancel.signal});
      if(!response.ok) throw Error('bad status');
      return await response.json();
    }finally{clearTimeout(limit);}
  }
  async function next(){
    if(busy||!page) return;
    busy=true;observer.unobserve(sentinel);
    const wasEmpty=!list.children.length;
    let added=0, attempts=0, note='';
    while(page&&attempts<3&&!added){
      attempts++;
      let data=null;
      try{data=await load(page);}catch(e){data=null;}
      if(!data){await new Promise(resolve=>setTimeout(resolve,1200));continue;}
      note=data.note||note;
      const batch=document.createElement('template');batch.innerHTML=data.rows||'';
      for(const row of Array.from(batch.content.children)){
        if(!seen.has(row.dataset.kidId)){seen.add(row.dataset.kidId);list.append(row);added++;}
      }
      page=Number(data.next)||0;
    }
    busy=false;
    if(added) progress.textContent=wasEmpty?(added===1?'1 story loaded.':added+' stories loaded.'):(added===1?'1 more story loaded.':added+' more stories loaded.');
    if(!page) showEnd(added?'End of the children\\'s list.':(note||'No more stories could be loaded right now. Scroll again to retry.'));
    else if(added) observer.observe(sentinel);
    else setTimeout(()=>{if(page) observer.observe(sentinel);},5000);
  }
  if(page){progress.textContent='Loading stories.';observer.observe(sentinel);}
  list.addEventListener('focusin',event=>{
    const row=event.target.closest('.aj-music-row');
    if(row&&row===list.lastElementChild) next();
  });
})();
"""


def kids_page(settings):
    # Shell first: the browser asks /api/kids/batch for rows, so the page never waits.
    page = [start_page(settings, 'kids', 'Kids'), '<h2>Kids</h2>']
    page.append('<p class="aj-note aj-music-status" id="kid-status" role="status" aria-live="polite" aria-atomic="true"></p>')
    page.append('<ul id="kid-list" class="aj-music-list" role="list" aria-label="Children&#39;s stories and songs"></ul>')
    page.append('<p id="kid-progress" class="aj-visually-hidden" role="status" aria-live="polite" aria-atomic="true"></p>')
    page.append('<div id="kid-next" aria-hidden="true" data-page="1"></div>')
    page.append('<p id="kid-end" class="aj-note" hidden>End of the children&#39;s list.</p>')
    page.append('<noscript><p class="aj-note">The children&#39;s list needs JavaScript to load. Turn JavaScript on to browse and play.</p></noscript>')
    page.append('<audio id="kid-player" hidden preload="none"></audio>')
    return ''.join(page) + finish_page(KIDS_JS)

# Malayalam Christian songs. The catalogue is queried from the Internet Archive search
# API on every page load and every scroll batch, so new uploads appear with no file edit.
# Tracks stream straight from archive.org; nothing is copied or re-hosted here.
SONGS_QUERY = 'title:({language}) AND mediatype:audio AND (christian OR gospel OR hymn OR keerthana OR devotional)'
SONGS_LANGUAGES = (('malayalam', 'Malayalam'), ('tamil', 'Tamil'), ('hindi', 'Hindi'),
                   ('telugu', 'Telugu'), ('kannada', 'Kannada'), ('english', 'English'),
                   ('arabic', 'Arabic'), ('russian', 'Russian'), ('chinese', 'Chinese'),
                   ('french', 'French'), ('german', 'German'), ('spanish', 'Spanish'),
                   ('tagalog', 'Tagalog'), ('japanese', 'Japanese'), ('urdu', 'Urdu'),
                   ('korean', 'Korean'), ('portuguese', 'Portuguese'), ('swahili', 'Swahili'),
                   ('odia', 'Odia'), ('sinhala', 'Sinhala'), ('konkani', 'Konkani'),
                   ('nepali', 'Nepali'), ('indonesian', 'Indonesian'))
SONGS_LANGUAGE_NAMES = dict(SONGS_LANGUAGES)
# The word "devotional" also matches Hindu, Islamic and other uploads, so an item is only
# shown when its own metadata carries a Christian marker and none of the other ones.
SONGS_SKIP_WORDS = ('narayaneeyam', 'kirtan', 'bhajan', 'bhajans', 'hindu', 'temple',
                    'ayyappa', 'guruvayoor', 'navakabhishekam', 'ganesha', 'krishna',
                    'ramayana', 'bhagavad', 'quran', 'islam', 'buddha',
                    'iptv', 'seminary', 'audiobook', 'discourse', 'lecture')
SONGS_CHRISTIAN_WORDS = ('christian', 'christ', 'gospel', 'hymn', 'jesus', 'yesu', 'kristhu',
                         'kristh', 'church', 'bible', 'psalm', 'saviour', 'savior', 'messiah',
                         'catechism', 'worship', 'praise', 'lord jesus', 'daiva',
                         'sunday school')
SONGS_BAD_WORDS = ('shiva', 'siva', 'vishnu', 'krishna', 'ganesh', 'ayyappa', 'guruvayoor',
                   'narayana', 'lakshmi', 'saraswati', 'durga', 'muruga', 'hanuman',
                   'mahabharata', 'ramayana', 'bhagavad', 'gita', 'upanishad', 'veda',
                   'quran', 'islam', 'buddha', 'jain', 'sikh', 'kirtan', 'bhajan', 'temple',
                   'mantra', 'stotram', 'ashtakam', 'chalisa', 'aarti', 'arati', 'puja',
                   'pooja', 'shloka', 'purana', 'vedic', 'narsimha', 'bhakti', 'dadabhagwan',
                   'dada bhagwan', 'iskcon', 'govinda', 'radha')
# Three shelves, each with its own search and its own accept and reject words. A song
# is only shown when its own item metadata carries a marker for that religion and none
# of the markers for the other ones.
SONGS_RELIGIONS = (('christian', 'Christian Songs'), ('hindu', 'Hindu Songs'), ('muslim', 'Muslim Songs'))
SONGS_RELIGION_NAMES = dict(SONGS_RELIGIONS)
SONGS_RELIGION_QUERIES = {
    'christian': SONGS_QUERY,
    'hindu': ('mediatype:audio AND (title:({language}) OR subject:({language})) AND '
              '(bhajan OR bhajans OR kirtan OR keerthana OR keerthanai OR devotional OR stotram OR '
              'sahasranama OR ashtakam OR suprabhatam OR aarti OR arati OR chalisa OR bhakti OR '
              'bhajanam OR namavali OR abhang)'),
    'muslim': ('mediatype:audio AND (title:({language}) OR subject:({language})) AND '
               '(naat OR naats OR naatia OR nasheed OR nashid OR qawwali OR qawwal OR mappila OR '
               'mappilapattu OR hamd OR mawlid OR milad OR sufi OR manqabat OR salaam OR '
               'islamic OR muslim OR devotional)'),
}
# Some shelves need their own words for a language. Mappila songs never say "Malayalam"
# anywhere in their metadata, for example, so the Malayalam Muslim shelf searches for
# Mappila instead. Anything not listed here uses the general query above.
# A song is only shown in the language that was asked for. The item's own metadata has to
# carry that language's name or script, or a word that only that language uses (Mappila
# songs are Malayalam songs and never say so).
SONGS_LANGUAGE_MARKERS = {
    'malayalam': ('malayalam', 'മലയാള', 'mappila', 'മാപ്പിള', 'kerala'),
    'tamil': ('tamil', 'தமிழ்'),
    'hindi': ('hindi', 'हिन्दी', 'हिंदी'),
    'english': ('english',),
    'telugu': ('telugu', 'తెలుగు'),
    'kannada': ('kannada', 'ಕನ್ನಡ'),
    'urdu': ('urdu', 'اردو'),
    'arabic': ('arabic', 'العربية', 'عربي'),
    'russian': ('russian',),
    'chinese': ('chinese', 'mandarin'),
    'french': ('french', 'français'),
    'german': ('german', 'deutsch'),
    'spanish': ('spanish', 'español'),
    'tagalog': ('tagalog', 'filipino'),
    'japanese': ('japanese',),
    'korean': ('korean',),
    'portuguese': ('portuguese', 'português'),
    'swahili': ('swahili', 'kiswahili'),
    'odia': ('odia', 'oriya', 'ଓଡ଼ିଆ'),
    'sinhala': ('sinhala', 'sinhalese', 'සිංහල'),
    'konkani': ('konkani',),
    'nepali': ('nepali', 'नेपाली'),
    'indonesian': ('indonesian', 'bahasa'),
}
# Track titles often say which language they are in, e.g. "Vaishnava Janatho (Gujarati)"
# on an item tagged Malayalam. A track that names any other language is dropped, whatever
# that language is, not just the six the site offers.
SONGS_OTHER_LANGUAGE_NAMES = (
    'gujarati', 'marathi', 'bengali', 'bangla', 'punjabi', 'sanskrit', 'urdu', 'konkani',
    'oriya', 'odia', 'assamese', 'nepali', 'sinhala', 'sinhalese', 'bhojpuri', 'rajasthani',
    'kashmiri', 'sindhi', 'manipuri', 'tulu', 'telugu', 'kannada', 'tamil', 'malayalam',
    'hindi', 'english', 'arabic', 'persian', 'farsi', 'pashto', 'balochi', 'braj', 'awadhi',
    'maithili', 'dogri', 'santali', 'gondi', 'khandeshi', 'chhattisgarhi', 'haryanvi',
    'garhwali', 'kumaoni', 'mizo', 'khasi', 'bodo', 'tibetan', 'burmese', 'thai', 'chinese',
    'japanese', 'korean', 'russian', 'french', 'german', 'spanish', 'portuguese', 'italian',
    'dutch', 'turkish', 'swahili', 'indonesian', 'tagalog', 'hebrew', 'greek', 'latin',
    # Common misspellings on uploads: Gujerati with an e, Gujrati, Kanarese and so on.
    'gujerati', 'gujrati', 'gujarathi', 'gujarati', 'maratti', 'maratha', 'bangla', 'bengli',
    'panjabi', 'samskrit', 'sanskritam', 'sanskrit', 'oordoo', 'kanarese', 'oriya', 'odia',
    'telgu', 'tamilian', 'malayali', 'malyalam', 'kanadda',
)
# Words that name the shelf's own language. A title that says "Malayali" is a Malayalam
# title, so it must never be treated as naming a different language.
SONGS_LANGUAGE_ALIASES = {
    'malayalam': ('malayalam', 'malayala', 'malayali', 'malayalee'),
    'tamil': ('tamil', 'tamizh', 'thamizh', 'tamilian'),
    'telugu': ('telugu', 'telgu', 'telungu', 'andhra'),
    'kannada': ('kannada', 'kanadda', 'kanarese', 'kannadam'),
    'hindi': ('hindi', 'hindustani'),
    'english': ('english', 'eng'),
    'urdu': ('urdu', 'oordoo'),
    'konkani': ('konkani', 'konkan'),
    'nepali': ('nepali', 'nepalese'),
    'arabic': ('arabic', 'arabi'),
    'bengali': ('bengali', 'bangla', 'bengli'),
    'gujarati': ('gujarati', 'gujerati', 'gujrati', 'gujarathi'),
    'marathi': ('marathi', 'maratti', 'maratha'),
    'punjabi': ('punjabi', 'panjabi'),
    'sanskrit': ('sanskrit', 'samskrit', 'sanskritam'),
    'oriya': ('oriya', 'odia'),
}


def _song_language_words(language):
    """(words that name this language, words that name any other language)."""
    own = list(SONGS_LANGUAGE_MARKERS.get(language, ()))
    own += list(SONGS_LANGUAGE_ALIASES.get(language, ()))
    own_name = language[:-1] if language.endswith('i') else language
    own_words = sorted(set(own) | {language, own_name})
    other_words = [name for name in SONGS_OTHER_LANGUAGE_NAMES if name not in own_words]
    return own_words, other_words


SONGS_RELIGION_LANGUAGE_QUERIES = {
    ('muslim', 'malayalam'): ('mediatype:audio AND (mappila OR mappilapattu OR "mappila pattu" OR '
                              'മാപ്പിള OR മാപ്പിളപ്പാട്ട്)'),
    ('muslim', 'tamil'): ('mediatype:audio AND (naat OR naatia OR nasheed OR nashid OR "islamic song" '
                          'OR "muslim song" OR "islamic devotional") AND (title:(tamil) OR subject:(tamil) '
                          'OR description:(tamil))'),
    ('muslim', 'hindi'): ('mediatype:audio AND (qawwali OR qawwal OR naat OR naats OR hamd OR manqabat) '
                          'AND (title:(hindi) OR subject:(hindi) OR description:(hindi))'),
    ('muslim', 'urdu'): ('mediatype:audio AND (naat OR naats OR qawwali OR hamd OR manqabat OR nasheed) '
                         'AND (title:(urdu) OR subject:(urdu) OR description:(urdu))'),
    ('muslim', 'english'): ('mediatype:audio AND (nasheed OR nashid OR naat OR "islamic songs") '
                            'AND (title:(english) OR subject:(english) OR description:(english))'),
    ('hindu', 'malayalam'): ('mediatype:audio AND (bhajan OR bhajans OR devotional OR bhakti OR keerthana '
                             'OR kirtan) AND (title:(malayalam) OR subject:(malayalam) OR description:(malayalam))'),
    ('hindu', 'tamil'): ('mediatype:audio AND (devotional OR bhajan OR keerthanai OR kirtan OR bhakti) '
                         'AND (title:(tamil) OR subject:(tamil) OR description:(tamil))'),
    ('hindu', 'hindi'): ('mediatype:audio AND (bhajan OR bhajans OR kirtan OR devotional OR aarti OR chalisa) '
                         'AND (title:(hindi) OR subject:(hindi) OR description:(hindi))'),
    ('hindu', 'telugu'): ('mediatype:audio AND (devotional OR bhajan OR kirtan OR bhakti OR stotram) '
                          'AND (title:(telugu) OR subject:(telugu) OR description:(telugu))'),
    ('hindu', 'kannada'): ('mediatype:audio AND (devotional OR bhajan OR kirtan OR bhakti) '
                           'AND (title:(kannada) OR subject:(kannada) OR description:(kannada))'),
}
# The Malayalam Muslim shelf is Mappila songs by definition, so that query proves the
# language on its own; every other shelf has to show the language in its own metadata.
SONGS_QUERY_PROVES_LANGUAGE = {('muslim', 'malayalam')}
SONGS_RELIGION_ACCEPT = {
    'christian': SONGS_CHRISTIAN_WORDS,
    'hindu': ('bhajan', 'bhajans', 'kirtan', 'keerthana', 'keerthanai', 'devotional', 'stotram',
              'sahasranama', 'ashtakam', 'suprabhatam', 'aarti', 'arati', 'chalisa', 'bhakti',
              'namavali', 'namam', 'abhang', 'mantra', 'temple song', 'shiva', 'siva', 'vishnu',
              'krishna', 'rama', 'ganesh', 'muruga', 'ayyappa', 'lakshmi', 'saraswati', 'durga',
              'hanuman', 'devi', 'govinda', 'radha', 'kali', 'sai', 'puja', 'pooja', 'bhajanam'),
    'muslim': ('naat', 'naats', 'naatia', 'nasheed', 'nashid', 'anasheed', 'qawwali', 'qawwal',
               'mappila', 'mappilapattu', 'mappila pattu', 'hamd', 'mawlid', 'milad', 'manqabat',
               'salaam', 'islamic song', 'islamic devotional', 'muslim devotional',
               'muslim song', 'madahi'),
}
SONGS_RELIGION_REJECT = {
    'christian': SONGS_BAD_WORDS,
    'hindu': ('christian', 'christ', 'gospel', 'jesus', 'yesu', 'bible', 'psalm', 'church', 'sermon',
              'quran', 'islam', 'islamic', 'muslim', 'naat', 'nasheed', 'nashid', 'qawwali', 'mappila',
              'hamd', 'mawlid', 'lecture', 'lectures', 'discourse', 'pravachan', 'pravachans',
              'audiobook', 'audio book', 'osho', 'rajneesh', 'commentary', 'speech', 'talk', 'class',
              'lesson', 'lessons', 'seminary', 'buddha', 'jain', 'sikh', 'iptv', 'interview',
              'gita', 'geeta', 'bhagavad', 'upanishad', 'veda', 'vedic', 'purana', 'audio book'),
    'muslim': ('quran', 'qur an', 'tilawat', 'tajweed', 'tafsir', 'tarjuma', 'translation',
               'bhajan', 'bhajans', 'kirtan', 'devotional song', 'devotional songs', 'aarti',
               'chalisa', 'shiva', 'vishnu', 'krishna', 'rama', 'ganesh', 'ayyappa', 'lakshmi',
               'saraswati', 'durga', 'hanuman', 'temple', 'stotram', 'sahasranama',
               'lecture', 'lectures', 'bayan', 'bayaan', 'khutbah', 'khutba', 'ruqya', 'ruqyah',
               'adhkar', 'azkar', 'thikr', 'sahih', 'bukhari', 'hadith', 'commentary', 'class',
               'lesson', 'lessons', 'osho', 'rajneesh', 'christian', 'gospel', 'jesus', 'bible',
               'hindu', 'bhajan', 'kirtan', 'puja', 'pooja', 'aarti', 'sermon', 'church', 'speech',
               'talk', 'book', 'kitab', 'stories'),
}

SONGS_PER_BATCH = 12
SONGS_MAX_BATCHES = 200
SONGS_WAIT = 8.0
SONGS_BUDGET = {'search': 10.0, 'item': 6.0, 'total': 16.0}
SONGS_SEARCH_TTL = 1800
SONGS_ITEM_TTL = 6 * 3600
SONGS_MISS_TTL = 1800
SONGS_ITEM_MAX = 200
SONGS_PLAY_MAX = 4000
_SONG_SLOTS = threading.BoundedSemaphore(24)
_SONG_ITEMS = {}
_SONG_ITEMS_LOCK = threading.Lock()
_SONG_TRACKS = {}
_SONG_TRACKS_LOCK = threading.Lock()
_SONG_PLAY = {}
_SONG_PLAY_LOCK = threading.Lock()
_SONG_INFLIGHT = {}
_SONG_INFLIGHT_LOCK = threading.Lock()


class SongArchiveRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        u = urllib.parse.urlsplit(newurl)
        if u.scheme != 'https' or not u.hostname or not (u.hostname == 'archive.org' or u.hostname.endswith('.archive.org')) or u.username or u.password:
            return None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _song_get(url, accept, maximum, deadline, extra=None):
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError
    opener = urllib.request.build_opener(SongArchiveRedirect())
    req = urllib.request.Request(url, headers={'Accept': accept, 'User-Agent': 'AJ-Library/1.0', **(extra or {})})
    with opener.open(req, timeout=left) as response:
        return response.headers.get_content_type(), response.read(maximum)


def _song_text(value):
    if isinstance(value, list):
        value = ', '.join(str(item) for item in value if isinstance(item, (str, int, float)) and str(item).strip())
    return value.strip() if isinstance(value, str) else ''


def _song_title(value):
    title = re.sub(r'\.(mp3|m4a|ogg)$', '', _song_text(value), flags=re.I)
    title = re.sub(r'^track[\s_-]*\d{1,3}[\s_-]*', '', title, flags=re.I)
    title = title.replace('_', ' ')
    title = re.sub(r'\s+', ' ', title).strip(' -_.')
    return title[:200]


def _image_size(raw):
    if raw[:8] == b'\x89PNG\r\n\x1a\n' and len(raw) > 24:
        return int.from_bytes(raw[16:20], 'big'), int.from_bytes(raw[20:24], 'big')
    if raw[:2] != b'\xff\xd8':
        return None
    index = 2
    while index + 9 < len(raw):
        if raw[index] != 0xFF:
            index += 1
            continue
        marker = raw[index + 1]
        if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
            height = int.from_bytes(raw[index + 5:index + 7], 'big')
            width = int.from_bytes(raw[index + 7:index + 9], 'big')
            return width, height
        if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7:
            index += 2
            continue
        length = int.from_bytes(raw[index + 2:index + 4], 'big')
        if length < 2:
            return None
        index += 2 + length
    return None


def _song_thumb(url, deadline):
    """Only use the item thumbnail when it is a real square-ish picture, not a wide banner."""
    try:
        _, raw = _song_get(url, 'image/jpeg', 60001, deadline)
    except Exception:
        return ''
    if len(raw) > 60000:
        return ''
    size = _image_size(raw)
    if not size:
        return ''
    width, height = size
    if width < 80 or height < 80 or not 0.7 <= width / height <= 1.45:
        return ''
    return url


def songs_items(religion, language, deadline):
    now = time.time()
    cache_key = religion + ':' + language
    with _SONG_ITEMS_LOCK:
        entry = _SONG_ITEMS.get(cache_key)
        if entry and entry[0] > now:
            return entry[1]
    query = SONGS_RELIGION_LANGUAGE_QUERIES.get((religion, language),
                                                SONGS_RELIGION_QUERIES.get(religion, SONGS_QUERY))
    params = urllib.parse.urlencode([
        ('q', query.format(language=language)), ('fl[]', 'identifier'), ('fl[]', 'title'), ('fl[]', 'creator'),
        ('rows', '60'), ('page', '1'), ('output', 'json'), ('sort[]', 'downloads desc')])
    _, raw = _song_get('https://archive.org/advancedsearch.php?' + params, 'application/json', 600001, deadline)
    if len(raw) > 600000:
        raise ValueError('Song search response too large')
    docs = json.loads(raw)['response']['docs']
    items = []
    for doc in docs:
        ident = doc.get('identifier')
        if not isinstance(ident, str) or not re.fullmatch(r'[\w.-]{1,120}', ident):
            continue
        title = _song_text(doc.get('title'))
        haystack = (title + ' ' + ident).casefold()
        if any(word in haystack for word in SONGS_SKIP_WORDS):
            continue
        if religion != 'christian' and any(word in haystack for word in SONGS_RELIGION_REJECT[religion]):
            continue
        items.append({'id': ident, 'album': title[:200] or ident})
    with _SONG_ITEMS_LOCK:
        _SONG_ITEMS[cache_key] = (now + SONGS_SEARCH_TTL, items)
    return items


def song_tracks(religion, item, deadline, language=None):
    """Flatten one archive.org item to its playable MP3 tracks, in track order."""
    now = time.time()
    cache_key = religion + ':' + item['id'] + (':' + language if language else '')
    with _SONG_TRACKS_LOCK:
        entry = _SONG_TRACKS.get(cache_key)
        if entry and entry[0] > now:
            return entry[1]
    _, raw = _song_get('https://archive.org/metadata/' + item['id'], 'application/json', 2000001, deadline)
    if len(raw) > 2000000:
        return []
    catalog = json.loads(raw)
    files = catalog.get('files', [])
    meta = catalog.get('metadata', {})
    haystack = ' '.join([_song_text(meta.get('title')), _song_text(meta.get('subject')),
                         _song_text(meta.get('description'))[:400], _song_text(meta.get('creator')),
                         item['id']]).casefold()
    proves_language = (religion, language) in SONGS_QUERY_PROVES_LANGUAGE
    if language and not proves_language and not any(
            word in haystack for word in SONGS_LANGUAGE_MARKERS.get(language, ())):
        with _SONG_TRACKS_LOCK:
            _SONG_TRACKS[cache_key] = (now + SONGS_MISS_TTL, [])
        return []
    accept = SONGS_RELIGION_ACCEPT.get(religion, SONGS_CHRISTIAN_WORDS)
    reject = SONGS_RELIGION_REJECT.get(religion, SONGS_BAD_WORDS)
    if any(word in haystack for word in reject) or not any(word in haystack for word in accept):
        with _SONG_TRACKS_LOCK:
            _SONG_TRACKS[cache_key] = (now + SONGS_MISS_TTL, [])
        return []
    album = _song_text(meta.get('title')) or item['album']
    art = ''
    if any(row.get('name') == '__ia_thumb.jpg' for row in files):
        art = _song_thumb('https://archive.org/download/' + item['id'] + '/__ia_thumb.jpg', deadline)
    found = []
    for row in files:
        name = row.get('name', '')
        if not isinstance(name, str) or not re.search(r'\.mp3$', name, re.I):
            continue
        if not re.fullmatch(r'[\w .,()\[\]\'&!#+-]{1,180}\.mp3', name, re.I):
            continue
        track = str(row.get('track') or '').strip()
        numbered = re.fullmatch(r'(\d{1,3})(?:/\d{1,3})?', track)
        title = _song_title(row.get('title') or name)
        if not title:
            continue
        found.append(((0, int(numbered.group(1)), name.casefold()) if numbered else (1, 0, name.casefold()),
                      {'id': item['id'] + '/' + name, 'title': title, 'album': album[:160], 'art': art,
                       'url': 'https://archive.org/download/' + item['id'] + '/' + urllib.parse.quote(name)}))
    found.sort(key=lambda pair: pair[0])
    tracks = [track for _, track in found]
    # Some uploads put the album name in every file's title, so every track would read the
    # same. Where a title repeats, the file name is the real track name.
    seen_titles = {}
    for track in tracks:
        key = track['title'].casefold()
        seen_titles[key] = seen_titles.get(key, 0) + 1
    for track in tracks:
        if seen_titles.get(track['title'].casefold(), 0) > 1:
            stem = track['id'].split('/', 1)[-1]
            stem = re.sub(r'\.mp3$', '', stem, flags=re.I)
            stem = re.sub(r'^[\s\d._-]+', '', stem).replace('_', ' ').strip()
            if len(stem) > 2:
                track['title'] = stem[:120]
    # An item can be tagged Malayalam and still hold Hindi or Gujarati tracks, so the language
    # test runs on what the row actually shows: the track's own title and its file name. A
    # track that names another language is dropped unless it also names the one asked for.
    if language:
        own_words, other_words = _song_language_words(language)
        keep = []
        for track in tracks:
            stem = re.sub(r'\.mp3$', '', track['id'].split('/', 1)[-1], flags=re.I)
            low = (track['title'] + ' ' + stem).casefold()
            if any(word in low for word in own_words):
                keep.append(track)
            elif any(word in low for word in other_words):
                continue
            else:
                keep.append(track)
        tracks = keep
    with _SONG_TRACKS_LOCK:
        if len(_SONG_TRACKS) >= SONGS_ITEM_MAX:
            for key in list(_SONG_TRACKS)[:SONGS_ITEM_MAX // 4]:
                _SONG_TRACKS.pop(key, None)
        _SONG_TRACKS[cache_key] = (now + (SONGS_ITEM_TTL if tracks else SONGS_MISS_TTL), tracks)
    return tracks


def _song_play_cache(url):
    with _SONG_PLAY_LOCK:
        entry = _SONG_PLAY.get(url)
        if entry and entry[0] > time.time():
            return True, entry[1]
    return False, None


def _song_play_store(url, ok):
    with _SONG_PLAY_LOCK:
        if len(_SONG_PLAY) >= SONGS_PLAY_MAX:
            for key in list(_SONG_PLAY)[:SONGS_PLAY_MAX // 4]:
                _SONG_PLAY.pop(key, None)
        _SONG_PLAY[url] = (time.time() + (SONGS_ITEM_TTL if ok else SONGS_MISS_TTL), ok)


def song_answers(url, deadline):
    cached, value = _song_play_cache(url)
    if cached:
        return value
    kind, sample = _song_get(url, 'audio/mpeg', 1024, deadline, {'Range': 'bytes=0-1023'})
    ok = kind in ('audio/mpeg', 'audio/mp3') and bool(sample)
    _song_play_store(url, ok)
    return ok


def _song_cursor(value):
    match = re.fullmatch(r'(\d{1,4}):(\d{1,4})', value or '')
    if not match:
        return None
    return int(match.group(1)), int(match.group(2))


def song_batch(religion, language, cursor, want=SONGS_PER_BATCH):
    """Return (tracks, next_cursor, note) starting at a position in the flattened list."""
    position = _song_cursor(cursor)
    if position is None or language not in SONGS_LANGUAGE_NAMES or religion not in SONGS_RELIGION_NAMES:
        return [], '', ''
    started = time.monotonic()
    deadline = started + SONGS_BUDGET['total']
    try:
        items = songs_items(religion, language, min(deadline, started + SONGS_BUDGET['search']))
    except Exception:
        return [], '', 'The song catalogue is loading slowly right now.'
    if not items:
        return [], '', ('No ' + SONGS_RELIGION_NAMES[religion] + ' were found in '
                        + SONGS_LANGUAGE_NAMES[language] + ' on the Internet Archive.')
    index, offset = position
    chosen = []
    while len(chosen) < want and index < len(items):
        try:
            tracks = song_tracks(religion, items[index], min(deadline, time.monotonic() + SONGS_BUDGET['item']),
                                 language)
        except Exception:
            tracks = []
        take = tracks[offset:offset + (want - len(chosen))]
        chosen.extend(take)
        if offset + len(take) >= len(tracks):
            index += 1
            offset = 0
        else:
            offset += len(take)
    following = '%d:%d' % (index, offset) if index < len(items) else ''
    # Only rows whose file actually answers may appear.
    playable, results, active = {}, queue.Queue(), 0

    def check(track):
        ok = False
        try:
            ok = song_answers(track['url'], min(deadline, time.monotonic() + 5.0))
        except Exception:
            ok = False
        finally:
            _SONG_SLOTS.release()
        results.put((track['id'], ok))

    for track in chosen:
        cached, ok = _song_play_cache(track['url'])
        if cached:
            if ok:
                playable[track['id']] = track
            continue
        if not _SONG_SLOTS.acquire(blocking=False):
            continue
        try:
            threading.Thread(target=check, args=(track,), daemon=True).start()
            active += 1
        except RuntimeError:
            _SONG_SLOTS.release()
    by_id = {track['id']: track for track in chosen}
    for _ in range(active):
        try:
            key, ok = results.get(timeout=max(0, deadline - time.monotonic()))
        except queue.Empty:
            break
        if ok:
            playable[key] = by_id[key]
    rows = [track for track in chosen if track['id'] in playable]
    if not rows and not following:
        # Say plainly that this shelf is empty rather than hinting at a network problem.
        return [], '', ('No ' + SONGS_RELIGION_NAMES[religion] + ' in ' + SONGS_LANGUAGE_NAMES[language]
                        + ' could be played from the Internet Archive.')
    return rows, following, ''


def song_rows(tracks):
    output = []
    for track in tracks:
        title = esc(track['title'])
        art = ('<div class="aj-music-art" aria-hidden="true"><span>&#9835;</span>'
               + ('<img src="' + esc(track['art']) + '" alt="Cover of ' + esc(track['title']) + '" width="44" height="44" loading="lazy" referrerpolicy="no-referrer">'
                  if track['art'] else '') + '</div>')
        output.append('<li class="aj-music-row aj-radio-row aj-song-row" data-song-id="' + esc(track['id']) + '">' + art
                      + '<div class="aj-music-meta"><h3>' + title + '</h3><p>' + esc(track['album']) + '</p></div>'
                      + '<button class="aj-btn aj-play" type="button" aria-label="Play ' + title + '" data-song="' + title
                      + '" data-song-url="' + esc(track['url']) + '">Play</button></li>')
    return ''.join(output)


SONGS_JS = """
(function(){
  const list=document.getElementById('song-list'), audio=document.getElementById('song-player');
  const status=document.getElementById('song-status'), sentinel=document.getElementById('song-next');
  const progress=document.getElementById('song-progress'), end=document.getElementById('song-end');
  const notes=document.getElementById('song-source-notes');
  if(!list||!audio) return;
  let active=null, turn=0, timer=null;
  function label(button,playing){
    button.textContent=playing?'Stop':'Play';
    button.setAttribute('aria-label',(playing?'Stop ':'Play ')+button.dataset.song);
  }
  function clearActive(){
    if(active){label(active,false);active.closest('li').classList.remove('aj-book-active');}
    active=null;
  }
  function stop(){
    turn++;clearTimeout(timer);
    clearActive();
    audio.pause();audio.removeAttribute('src');
  }
  function failed(button){stop();status.textContent=button.dataset.song+' could not play. Try another song.';}
  async function play(button){
    if(!button) return;
    const id=++turn;
    clearActive();active=button;label(button,true);button.closest('li').classList.add('aj-book-active');
    audio.src=button.dataset.songUrl;
    status.textContent='Loading '+button.dataset.song+'.';
    clearTimeout(timer);
    timer=setTimeout(function(){if(id===turn)failed(button);},15000);
    try{
      await audio.play();
      if(id!==turn) return;
      clearTimeout(timer);
      status.textContent='Playing '+button.dataset.song+'.';
    }catch(e){
      if(id!==turn) return;
      // A pending stop can abort the first attempt; try once more before giving up.
      try{
        await audio.play();
        if(id!==turn) return;
        clearTimeout(timer);
        status.textContent='Playing '+button.dataset.song+'.';
      }catch(again){if(id===turn)failed(button);}
    }
  }
  function nextRow(row){
    let node=row.nextElementSibling;
    while(node&&!node.querySelector('[data-song-url]')) node=node.nextElementSibling;
    return node?node.querySelector('[data-song-url]'):null;
  }
  list.addEventListener('click',function(event){
    const button=event.target.closest('[data-song-url]');
    if(!button) return;
    if(active===button){stop();status.textContent='Stopped '+button.dataset.song+'.';return;}
    play(button);
  });
  audio.addEventListener('ended',function(){
    if(!active) return;
    const following=nextRow(active.closest('li'));
    if(following){play(following);return;}
    const finished=active.dataset.song;
    stop();status.textContent='Finished '+finished+'.';
  });
  audio.addEventListener('error',function(){if(active&&audio.error)failed(active);});
  list.addEventListener('error',function(event){if(event.target.tagName==='IMG')event.target.hidden=true;},true);
  const seen=new Set(Array.from(list.children,function(li){return li.dataset.songId;}));
  let cursor=sentinel?sentinel.dataset.cursor:'', busy=false, generation=0;
  const language=document.getElementById('songs-language');
  const religion=document.getElementById('songs-religion');
  let lang=language?language.value:'malayalam';
  let faith=religion?religion.value:'christian';
  function faithName(){ return religion&&religion.options[religion.selectedIndex]?religion.options[religion.selectedIndex].text:'Christian Songs'; }
  function langName(){ return language&&language.options[language.selectedIndex]?language.options[language.selectedIndex].text:'Malayalam'; }
  function showEnd(text){if(end){end.hidden=false;end.textContent=text;}progress.textContent=text;}
  const observer=new IntersectionObserver(function(entries){if(entries.some(function(e){return e.isIntersecting;})) next();});
  async function load(value){
    const cancel=new AbortController(), limit=setTimeout(function(){cancel.abort();},25000);
    try{
      const response=await fetch('/api/songs/batch?religion='+encodeURIComponent(faith)+'&lang='+encodeURIComponent(lang)+'&cursor='+encodeURIComponent(value),{signal:cancel.signal});
      if(!response.ok) throw Error('bad status');
      return await response.json();
    }finally{clearTimeout(limit);}
  }
  async function next(){
    if(busy||!cursor) return;
    busy=true;observer.unobserve(sentinel);
    const gen=generation;
    const wasEmpty=!list.children.length;
    let added=0, attempts=0, note='';
    while(cursor&&attempts<3&&!added){
      attempts++;
      let data=null;
      try{data=await load(cursor);}catch(e){data=null;}
      if(gen!==generation) return;
      if(!data){await new Promise(function(resolve){setTimeout(resolve,1200);});continue;}
      note=data.note||note;
      const batch=document.createElement('template');batch.innerHTML=data.rows||'';
      for(const row of Array.from(batch.content.children)){
        if(!seen.has(row.dataset.songId)){seen.add(row.dataset.songId);list.append(row);added++;}
      }
      if(added&&notes) notes.textContent='';
      cursor=data.next||'';
    }
    if(gen!==generation) return;
    busy=false;
    if(added){
      progress.textContent=wasEmpty?(added===1?'1 song loaded.':added+' songs loaded.'):(added===1?'1 more song loaded.':added+' more songs loaded.');
      if(/^Loading /.test(status.textContent)) status.textContent='';
    }
    if(!cursor) showEnd(added?'End of the song list.':(note||'No more songs could be loaded right now. Scroll again to retry.'));
    else if(added) observer.observe(sentinel);
    else setTimeout(function(){if(cursor) observer.observe(sentinel);},5000);
  }
  function reload(){
    generation++;
    busy=false;
    stop();
    lang=language?language.value:'malayalam';
    faith=religion?religion.value:'christian';
    seen.clear();list.replaceChildren();
    cursor='0:0';
    if(end){end.hidden=true;end.textContent='';}
    if(notes) notes.textContent='';
    list.setAttribute('aria-label',faithName()+' in '+langName());
    const line='Loading '+faithName()+' in '+langName()+'.';
    progress.textContent=line;
    status.textContent=line;
    next();
  }
  if(language){ language.addEventListener('change', reload); }
  if(religion){ religion.addEventListener('change', reload); }
  if(cursor){progress.textContent='Loading songs.';observer.observe(sentinel);}
  list.addEventListener('focusin',function(event){
    const row=event.target.closest('.aj-music-row');
    if(row&&row===list.lastElementChild) next();
  });
})();
"""


def songs_page(settings):
    # The shell answers immediately; the browser asks /api/songs/batch for the first batch.
    languages = ''.join('<option value="%s"%s>%s</option>' % (value, ' selected' if value == 'malayalam' else '', esc(name))
                        for value, name in SONGS_LANGUAGES)
    page = [start_page(settings, 'songs', 'Songs'), '<h2>Songs</h2>', track_tabs('songs')]
    page.append('<div class="aj-songs-choices">'
                '<div><label for="songs-religion">Select Religion</label>'
                '<select id="songs-religion">'
                + ''.join('<option value="%s"%s>%s</option>' % (value, ' selected' if value == 'christian' else '', esc(name))
                          for value, name in SONGS_RELIGIONS)
                + '</select></div>'
                '<div><label for="songs-language">Language</label>'
                '<select id="songs-language">' + languages + '</select></div>'
                '</div>')
    page.append('<p id="song-source-notes" class="aj-note aj-music-empty"></p>')
    page.append('<p class="aj-note aj-music-status" id="song-status" role="status" aria-live="polite" aria-atomic="true"></p>')
    page.append('<ul id="song-list" class="aj-music-list" role="list" aria-label="Christian songs"></ul>')
    page.append('<p id="song-progress" class="aj-visually-hidden" role="status" aria-live="polite" aria-atomic="true"></p>')
    page.append('<div id="song-next" aria-hidden="true" data-cursor="0:0"></div>')
    page.append('<p id="song-end" class="aj-note" hidden>End of the song list.</p>')
    page.append('<noscript><p class="aj-note">The song list needs JavaScript to load. Turn JavaScript on to listen.</p></noscript>')
    page.append('<audio id="song-player" hidden preload="none"></audio>')
    return ''.join(page) + finish_page(SONGS_JS)

# ---------------------------------------------------------------- artist library
# Songs by artist, played with the YouTube IFrame player inside this page. Nothing is
# downloaded or re-hosted: the video stays on YouTube and the browser plays it here.
# Every video below was checked today against YouTube's own oEmbed response, so the title
# and the channel are the ones YouTube reports, not a guess. The credit is the channel.
ARTIST_LANGUAGE_ORDER = ('Hindi', 'Malayalam', 'Tamil')
ARTIST_LIBRARY = {
    'Hindi': (
        {'artist': 'Arijit Singh', 'songs': (
            {'title': 'Humdard (Ek Villain)', 'video': 'FJ55SHCzt88', 'credit': 'T-Series'},
            {'title': 'Sooraj Dooba Hain', 'video': 'nJZcbidTutE', 'credit': 'T-Series'},
        )},
        {'artist': 'Shreya Ghoshal', 'songs': (
            {'title': 'Bairi Piya', 'video': 'qJa_WD5mNho', 'credit': 'Shreya Ghoshal Official'},
            {'title': 'O Kanha Re', 'video': '6VD0NDgN-RM', 'credit': 'Shreya Ghoshal Official'},
        )},
        {'artist': 'Neha Kakkar', 'songs': (
            {'title': 'Taaron Ke Shehar', 'video': 'VAZxSoKb65o', 'credit': 'T-Series'},
            {'title': 'Gali Gali (KGF)', 'video': '1BVgpX4w0Wk', 'credit': 'T-Series'},
        )},
    ),
    'Malayalam': (
        {'artist': 'K. S. Chithra', 'songs': (
            {'title': 'Theerame (Malik)', 'video': '18cpx0zI6SY', 'credit': 'Anto Joseph Film Company'},
            {'title': 'Dhum Dhum Dhum Dooreyetho', 'video': 'oUoYOBOSE_Q', 'credit': 'Malayalam Cassettes'},
        )},
        {'artist': 'M. G. Sreekumar', 'songs': (
            {'title': 'Kanmanipoove (Thudarum)', 'video': 'f3D7QVjso7M', 'credit': 'Sony Music South'},
            {'title': 'Manipanthalil', 'video': 'I5-zHHvkV9M', 'credit': 'Evergreen Film Songs'},
        )},
        {'artist': 'Vijay Yesudas', 'songs': (
            {'title': 'Nizhale (Drishyam)', 'video': 'qkDDkYrSXh8', 'credit': 'Aashirvad Cinemas'},
            {'title': 'Oorum Perum Parayathe (Thappana)', 'video': 'GSQKqy10f5A', 'credit': 'Entertainments and Events'},
        )},
    ),
    'Tamil': (
        {'artist': 'A. R. Rahman', 'songs': (
            {'title': 'Moongil Thottam (Kadal)', 'video': 'EQ783EHQkng', 'credit': 'Sony Music South'},
            {'title': 'Anbil Avan (Vinnaithaandi Varuvaayaa)', 'video': 'bXa-wbiXiOw', 'credit': 'Sony Music South'},
        )},
        {'artist': 'Sid Sriram', 'songs': (
            {'title': 'Sivanar', 'video': 'NWmo0u9BhIA', 'credit': 'Sid Sriram'},
            {'title': 'Theethiriyaai (Brahmastra Tamil)', 'video': '-QnEDRpTMm0', 'credit': 'Sony Music South'},
        )},
    ),
}


def youtube_search(query, limit=6):
    """Server-side YouTube search for later use. The key comes from YOUTUBE_API_KEY only.

    Returns [] when no key is set or the call fails for any reason, so a page that uses it
    keeps working from the seed list. The key is never written to a page, a log or a reply.
    """
    key = clean_secret(os.environ.get('YOUTUBE_API_KEY'))
    if not key:
        return []
    params = urllib.parse.urlencode({
        'part': 'snippet', 'type': 'video', 'videoEmbeddable': 'true',
        'maxResults': max(1, min(int(limit or 6), 20)), 'q': query, 'key': key,
    })
    try:
        request_obj = urllib.request.Request('https://www.googleapis.com/youtube/v3/search?' + params,
                                             headers={'Accept': 'application/json'})
        with urllib.request.urlopen(request_obj, timeout=4.0) as response:
            payload = json.loads(response.read(400000))
    except Exception:
        return []
    rows = []
    for item in payload.get('items') or []:
        video = (item.get('id') or {}).get('videoId')
        snippet = item.get('snippet') or {}
        if not video or not snippet.get('title'):
            continue
        rows.append({'title': str(snippet['title'])[:120], 'video': str(video)[:20],
                     'credit': str(snippet.get('channelTitle') or '')[:60]})
    return rows


def artist_song_row(artist, song):
    title = esc(song['title'])
    thumb = 'https://i.ytimg.com/vi/' + song['video'] + '/mqdefault.jpg'
    return ('<li class="aj-music-row aj-artist-row">'
            '<div class="aj-row-media"><div class="aj-music-art" aria-hidden="true"><span>&#9835;</span>'
            '<img src="' + esc(thumb) + '" alt="" width="44" height="44" loading="lazy" '
            'referrerpolicy="no-referrer"></div><div class="aj-row-video" hidden></div></div>'
            '<div class="aj-music-meta"><h3>' + title + '</h3><p>' + esc(artist) + ' - '
            + esc(song['credit']) + '</p></div>'
            '<button class="aj-btn aj-play" type="button" aria-label="Play ' + title + ' by ' + esc(artist)
            + '" data-video="' + esc(song['video']) + '" data-title="' + title + '" data-artist="'
            + esc(artist) + '">Play</button></li>')


def artist_page(settings):
    languages = list(ARTIST_LANGUAGE_ORDER)
    default_lang = languages[0]
    artists = ARTIST_LIBRARY[default_lang]
    first_artist = artists[0]['artist']
    parts = [start_page(settings, 'artist', 'Artist'), '<h2>Artist</h2>', track_tabs('artist'),
             '<p class="aj-lead">Pick a language, then an artist, then a song. It plays here, on this page.</p>',
             '<section class="aj-card">',
             '<div class="aj-two aj-artist-controls">',
             '<div class="aj-field"><label for="artist-lang">Select Language</label>'
             '<select id="artist-lang">'
             + ''.join('<option value="' + esc(name) + '"' + (' selected' if name == default_lang else '')
                       + '>' + esc(name) + '</option>' for name in languages)
             + '</select></div>',
             '<div class="aj-field"><label for="artist-name">Select Artist</label>'
             '<select id="artist-name">'
             + ''.join('<option value="' + esc(entry['artist']) + '">' + esc(entry['artist']) + '</option>'
                       for entry in artists)
             + '</select></div>',
             '</div>',
             '<p class="aj-note aj-music-status" id="artist-status" role="status" aria-live="polite" '
             'aria-atomic="true"></p>',
             '<div class="aj-artist-player" id="artist-player" hidden></div>',
             ]
    for language in languages:
        for entry in ARTIST_LIBRARY[language]:
            shown = language == default_lang and entry['artist'] == first_artist
            parts.append('<section class="aj-artist-block" data-lang="' + esc(language) + '" data-artist="'
                         + esc(entry['artist']) + '"' + ('' if shown else ' hidden') + '>'
                         '<h3 class="aj-artist-heading">' + esc(entry['artist']) + '</h3>'
                         '<ul class="aj-music-list" role="list" aria-label="Songs by '
                         + esc(entry['artist']) + '">'
                         + ''.join(artist_song_row(entry['artist'], song) for song in entry['songs'])
                         + '</ul></section>')
    artists_map = {language: [entry['artist'] for entry in ARTIST_LIBRARY[language]] for language in languages}
    parts.append('<script type="application/json" id="artist-data">'
                 + json.dumps(artists_map).replace('<', '\\u003c') + '</script>')
    parts.append('</section>')
    api_on = '1' if os.environ.get('YOUTUBE_API_KEY') else '0'
    return (''.join(parts).replace('<section class="aj-card">', '<section class="aj-card" data-artist-api="' + api_on + '">', 1)
            + finish_page(ARTIST_JS))


ARTIST_JS = """
(function(){
  var langEl=document.getElementById('artist-lang');
  var artistEl=document.getElementById('artist-name');
  var statusEl=document.getElementById('artist-status');
  var dataEl=document.getElementById('artist-data');
  var blocks=[].slice.call(document.querySelectorAll('.aj-artist-block'));
  if(!langEl||!artistEl||!dataEl||!blocks.length){return;}
  var map={};
  try{map=JSON.parse(dataEl.textContent)||{};}catch(e){map={};}
  var card=document.querySelector('[data-artist-api]');
  var apiOn=!!(card&&card.getAttribute('data-artist-api')==='1');

  function setStatus(text){ if(statusEl){statusEl.textContent=text;} }
  function fillArtists(language){
    var names=map[language]||[];
    artistEl.replaceChildren();
    for(var i=0;i<names.length;i++){ artistEl.add(new Option(names[i], names[i])); }
    if(names.length){ artistEl.value=names[0]; }
    return names;
  }
  function showBlock(language, artist){
    var found=null;
    for(var i=0;i<blocks.length;i++){
      var block=blocks[i];
      var match=block.getAttribute('data-lang')===language && block.getAttribute('data-artist')===artist;
      block.hidden=!match;
      if(match){found=block;}
    }
    return found;
  }
  function countSongs(block){ return block?block.querySelectorAll('.aj-music-row').length:0; }
  function refresh(announce){
    var block=showBlock(langEl.value, artistEl.value);
    if(!block){ setStatus('There are no songs for that choice yet.'); return; }
    if(announce){
      var n=countSongs(block);
      setStatus(n+(n===1?' song':' songs')+' by '+artistEl.value+'.');
    }
  }
  function addExtraSongs(block, artist){
    if(!apiOn||!block){return;}
    fetch('/api/artists?language='+encodeURIComponent(langEl.value)+'&artist='+encodeURIComponent(artist))
      .then(function(r){return r.json();})
      .then(function(data){
        if(!data||!data.ok||!data.songs){return;}
        var have={};
        block.querySelectorAll('button[data-video]').forEach(function(b){have[b.getAttribute('data-video')]=1;});
        var added=0, list=block.querySelector('ul');
        data.songs.forEach(function(song){
          if(have[song.video]){return;}
          have[song.video]=1;
          var li=document.createElement('li');
          li.className='aj-music-row aj-artist-row';
          li.innerHTML='<div class="aj-row-media"><div class="aj-music-art" aria-hidden="true"><span>&#9835;</span></div><div class="aj-row-video" hidden></div></div>'
            +'<div class="aj-music-meta"><h3></h3><p></p></div>'
            +'<button class="aj-btn aj-play" type="button">Play</button>';
          li.querySelector('h3').textContent=song.title;
          li.querySelector('p').textContent=artist+' - '+(song.credit||'YouTube');
          var button=li.querySelector('button');
          button.setAttribute('aria-label','Play '+song.title+' by '+artist);
          button.setAttribute('data-video',song.video);
          button.setAttribute('data-title',song.title);
          button.setAttribute('data-artist',artist);
          list.appendChild(li);
          added++;
        });
        if(added){ setStatus(countSongs(block)+' songs by '+artist+', '+added+' more from YouTube.'); }
      })
      .catch(function(){});
  }
  langEl.addEventListener('change', function(){
    stopAll();
    var names=fillArtists(langEl.value);
    refresh(false);
    setStatus(names.length+(names.length===1?' artist':' artists')+' in '+langEl.value+'.');
    var block=showBlock(langEl.value, artistEl.value);
    addExtraSongs(block, artistEl.value);
  });
  artistEl.addEventListener('change', function(){
    stopAll();
    refresh(true);
    addExtraSongs(showBlock(langEl.value, artistEl.value), artistEl.value);
  });
  var currentRow=null, ytPlayer=null, ytPlaying=false, ytTimer=null, ytData=null, ytWait=null;
  var playerEl=document.getElementById('artist-player');
  // The player is a block above the song list, the full width of the content area, and
  // only exists while a song is playing. It is not squeezed into the row: YouTube asks
  // for an embedded player of at least 200x200 px and a row thumbnail is far smaller.
  function rowButton(row){ return row?row.querySelector('button[data-video]'):null; }
  function labelButton(row, text, name){
    var b=rowButton(row);
    if(!b){return;}
    b.textContent=text;
    b.setAttribute('aria-label',name);
  }
  function restoreRow(row){
    if(!row){return;}
    row.classList.remove('aj-playing');
    var b=rowButton(row);
    if(b){ labelButton(row,'Play','Play '+b.getAttribute('data-title')+' by '+b.getAttribute('data-artist')); }
  }
  function clearFallback(row){
    var fb=row?row.querySelector('.aj-row-fallback'):null;
    if(fb&&fb.parentNode){ fb.parentNode.removeChild(fb); }
  }
  function showFallback(row){
    clearFallback(row);
    var meta=row?row.querySelector('.aj-music-meta'):null;
    if(!meta||!ytData){return;}
    var a=document.createElement('a');
    a.className='aj-btn aj-row-fallback';
    a.target='_blank';
    a.rel='noopener noreferrer';
    a.href='https://www.youtube.com/watch?v='+encodeURIComponent(ytData.video);
    a.textContent='Open on YouTube';
    a.setAttribute('aria-label','Open '+ytData.title+' by '+ytData.artist+' on YouTube');
    meta.appendChild(a);
  }
  function hidePlayer(){
    if(!playerEl){return;}
    playerEl.hidden=true;
    playerEl.replaceChildren();
  }
  function destroyPlayer(){
    clearTimeout(ytTimer);
    ytPlaying=false;
    if(ytPlayer){ try{ ytPlayer.destroy(); }catch(e){} ytPlayer=null; }
    hidePlayer();
  }
  function stopAll(){
    destroyPlayer();
    if(currentRow){ restoreRow(currentRow); }
    currentRow=null;
    ytData=null;
  }
  function fail(){
    if(!ytData||!currentRow){return;}
    var row=currentRow, song=ytData;
    destroyPlayer();
    restoreRow(row);
    ytData=song;
    showFallback(row);
    setStatus('This song could not play here. Open '+song.title+' by '+song.artist+' on YouTube instead.');
  }
  function arm(){
    clearTimeout(ytTimer);
    ytTimer=setTimeout(function(){ if(!ytPlaying){ fail(); } }, 12000);
  }
  function mount(){
    if(!currentRow||!ytData||!playerEl){return;}
    var wrap=document.createElement('div');
    wrap.className='aj-yt-wrap';
    var holder=document.createElement('div');
    wrap.appendChild(holder);
    playerEl.replaceChildren(wrap);
    playerEl.hidden=false;
    ytPlayer=new window.YT.Player(holder,{
      videoId:ytData.video,
      host:'https://www.youtube-nocookie.com',
      width:'100%',
      height:'100%',
      playerVars:{autoplay:1,playsinline:1,rel:0},
      events:{
        onReady:function(e){
          try{
            var frame=wrap.querySelector('iframe');
            if(frame){ frame.setAttribute('title','YouTube video: '+ytData.title+' by '+ytData.artist); }
            e.target.playVideo();
          }catch(err){}
        },
        onStateChange:function(e){
          if(e.data===1){
            ytPlaying=true;
            clearTimeout(ytTimer);
            clearFallback(currentRow);
            labelButton(currentRow,'Pause','Pause '+ytData.title+' by '+ytData.artist);
            setStatus('Playing '+ytData.title+' by '+ytData.artist+'.');
          } else if(e.data===2){
            ytPlaying=false;
            labelButton(currentRow,'Resume','Resume '+ytData.title+' by '+ytData.artist);
            setStatus('Paused '+ytData.title+' by '+ytData.artist+'.');
          } else if(e.data===0){
            var song=ytData;
            setStatus('Finished '+song.title+' by '+song.artist+'.');
            stopAll();
          }
        },
        onError:function(){ fail(); }
      }
    });
    arm();
  }
  function loadApi(cb){
    if(window.YT&&window.YT.Player){ cb(false); return; }
    if(!ytWait){
      ytWait=[];
      var s=document.createElement('script');
      s.src='https://www.youtube.com/iframe_api';
      s.async=true;
      s.onerror=function(){ var q=ytWait||[]; ytWait=[]; for(var i=0;i<q.length;i++){ try{ q[i](true); }catch(e){} } };
      document.head.appendChild(s);
      window.onYouTubeIframeAPIReady=function(){ var q=ytWait||[]; ytWait=[]; for(var i=0;i<q.length;i++){ try{ q[i](false); }catch(e){} } };
    }
    ytWait.push(cb);
  }
  function playRow(row, button){
    ytData={ video:button.getAttribute('data-video'),
             title:button.getAttribute('data-title'),
             artist:button.getAttribute('data-artist') };
    currentRow=row;
    ytPlaying=false;
    row.classList.add('aj-playing');
    clearFallback(row);
    setStatus('Loading '+ytData.title+' by '+ytData.artist+'\u2026');
    arm();
    loadApi(function(failed){ if(failed){ fail(); } else { mount(); } });
  }
  blocks.forEach(function(block){
    block.addEventListener('click', function(event){
      var button=event.target.closest?event.target.closest('button[data-video]'):null;
      if(!button){return;}
      var row=button.closest('li');
      if(!row){return;}
      if(row===currentRow&&ytPlayer){
        if(ytPlaying){ try{ ytPlayer.pauseVideo(); }catch(e){} }
        else { try{ ytPlayer.playVideo(); }catch(e){} }
        return;
      }
      stopAll();
      playRow(row, button);
    });
  });
  refresh(false);
})();
"""


# Placeholder download page. It does not download anything yet: the Download button
# only shows an inline notice, and the maintenance line says so on the page.
DOWNLOAD_PLATFORMS = (
    ('Social media', ('YouTube', 'Facebook', 'Instagram', 'X (Twitter)', 'TikTok', 'Reddit', 'Telegram', 'Vimeo', 'Dailymotion')),
    ('Music', ('Spotify', 'JioSaavn', 'Gaana', 'Wynk Music', 'Amazon Prime Music', 'Apple Music', 'SoundCloud')),
)

DOWNLOAD_JS = """
(function(){
  const link=document.getElementById('download-link');
  const paste=document.getElementById('download-paste'), pasteStatus=document.getElementById('download-paste-status');
  if(paste&&pasteStatus&&link){
    paste.addEventListener('click',async()=>{
      try{
        const text=((await navigator.clipboard.readText())||'').trim();
        if(!text) throw new Error('empty clipboard');
        link.value=text;
        pasteStatus.textContent='Link pasted.';
      }catch(e){
        link.focus();
        pasteStatus.textContent='This browser would not let the page read the clipboard. Focus the link box and press Control and V, or Command and V on a Mac, to paste.';
      }
    });
  }
  const group=document.getElementById('download-format');
  if(group){
    group.addEventListener('click',event=>{
      const button=event.target.closest('[data-format]');
      if(!button) return;
      for(const other of group.querySelectorAll('[data-format]')) other.setAttribute('aria-pressed',String(other===button));
    });
  }
  const start=document.getElementById('download-start'), message=document.getElementById('download-message');
  if(start&&message) start.addEventListener('click',()=>{
    message.textContent='Downloads are not available yet. This feature is under maintenance.';
  });
})();
"""


def download_page(settings):
    options = []
    for label, names in DOWNLOAD_PLATFORMS:
        options.append('<optgroup label="' + esc(label) + '">'
                       + ''.join('<option>' + esc(name) + '</option>' for name in names) + '</optgroup>')
    page = [start_page(settings, 'download', 'Download'),
            '<h2>Download</h2>',
            '<label for="download-link">Paste a link</label>',
            '<div class="aj-download-linkrow"><input id="download-link" type="url" inputmode="url" autocomplete="off" spellcheck="false" placeholder="https://">'
            '<button class="aj-btn aj-download-paste" id="download-paste" type="button" aria-label="Paste link from clipboard">Paste</button></div>',
            '<p class="aj-note aj-download-paste-status" id="download-paste-status" role="status" aria-live="polite" aria-atomic="true"></p>',
            '<label for="download-platform">Select Platform</label>',
            '<select id="download-platform"><option value="">Select Platform</option>' + ''.join(options) + '</select>',
            '<div class="aj-two aj-download-format" id="download-format" role="group" aria-label="Format">'
            '<button class="aj-btn" type="button" data-format="video" aria-pressed="true">Video</button>'
            '<button class="aj-btn" type="button" data-format="audio" aria-pressed="false">Audio</button></div>',
            '<button class="aj-btn aj-play aj-download-start" id="download-start" type="button">Download</button>',
            '<p class="aj-note aj-download-message" id="download-message" role="status" aria-live="polite" aria-atomic="true"></p>',
            '<p class="aj-download-maintenance">This feature is under maintenance.</p>']
    return ''.join(page) + finish_page(DOWNLOAD_JS)

# Metronome. Everything runs in the browser with the Web Audio API: a lookahead
# scheduler puts every click on the audio clock, so the tempo does not drift the way
# a bare setInterval would. No network calls after the page loads.
METRONOME_MIN_BPM = 20
METRONOME_MAX_BPM = 300
METRONOME_PRESETS = (60, 80, 100, 120)
METRONOME_SUBDIVISIONS = ((1, 'Quarter'), (2, 'Eighth'), (3, 'Triplet'), (4, 'Sixteenth'))
METRONOME_BEATS = (2, 3, 4, 5, 6, 7)

METRONOME_JS = """
(function(){
  const toggle=document.getElementById('metro-toggle');
  if(!toggle) return;
  const bpmInput=document.getElementById('metro-bpm');
  const minus=document.getElementById('metro-minus'), plus=document.getElementById('metro-plus');
  const tap=document.getElementById('metro-tap');
  const beatsSel=document.getElementById('metro-beats');
  const subSel=document.getElementById('metro-sub');
  const accentBox=document.getElementById('metro-accent');
  const countBox=document.getElementById('metro-count');
  const volume=document.getElementById('metro-volume');
  const status=document.getElementById('metro-status');
  const beatLabel=document.getElementById('metro-beat');
  const dot=document.getElementById('metro-dot');
  const presets=document.getElementById('metro-presets');
  const MIN=20, MAX=300, LOOKAHEAD=0.12, TICK=25;
  const reduceMotion=window.matchMedia&&window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  const state={bpm:100, beats:4, sub:1, accent:true, count:false, volume:0.8, running:false};
  const log=[], pending=[];
  let ctx=null, master=null, nextTime=0, beat=0, subIndex=0, timer=null, raf=null, taps=[];

  function clamp(value){return Math.min(MAX,Math.max(MIN,Math.round(value)));}
  function setStatus(text){status.textContent=text;}
  function speak(text){
    if(!('speechSynthesis' in window)) return;
    try{const u=new SpeechSynthesisUtterance(text);u.rate=1.35;u.volume=Math.max(0.15,state.volume);speechSynthesis.cancel();speechSynthesis.speak(u);}catch(e){}
  }

  function click(time, accent, sub){
    const osc=ctx.createOscillator(), gain=ctx.createGain();
    const freq=sub?430:(accent?1650:1050);
    const peak=(sub?0.28:(accent?1:0.55));
    osc.type=sub?'sine':'square';
    osc.frequency.value=freq;
    gain.gain.setValueAtTime(0.0001,time);
    gain.gain.exponentialRampToValueAtTime(peak,time+0.001);
    gain.gain.exponentialRampToValueAtTime(0.0001,time+0.05);
    osc.connect(gain);gain.connect(master);
    osc.start(time);osc.stop(time+0.07);
    log.push({time:time,beat:beat+1,sub:subIndex,freq:freq,peak:peak});
    if(log.length>6000) log.splice(0,3000);
  }

  function advance(){
    const step=(60/state.bpm)/state.sub;
    nextTime+=step;
    subIndex++;
    if(subIndex>=state.sub){subIndex=0;beat=(beat+1)%state.beats;}
  }

  function scheduler(){
    if(!ctx||!state.running) return;
    while(nextTime<ctx.currentTime+LOOKAHEAD){
      const beatStart=subIndex===0;
      const accent=beatStart&&beat===0&&state.accent;
      click(nextTime,accent,!beatStart);
      if(beatStart) pending.push({time:nextTime,beat:beat+1});
      advance();
    }
  }

  function showBeat(number){
    beatLabel.textContent='Beat '+number+' of '+state.beats;
    if(!reduceMotion&&dot){dot.classList.remove('flash');void dot.offsetWidth;dot.classList.add('flash');}
    if(state.count&&state.bpm<100) speak(String(number));
  }

  function paint(){
    if(!state.running){raf=null;return;}
    const now=ctx.currentTime;
    while(pending.length&&pending[0].time<=now) showBeat(pending.shift().beat);
    raf=requestAnimationFrame(paint);
  }

  async function start(){
    if(state.running) return;
    try{
      if(!ctx){
        const Ctor=window.AudioContext||window.webkitAudioContext;
        if(!Ctor){setStatus('This browser cannot play the metronome.');return;}
        ctx=new Ctor();master=ctx.createGain();master.gain.value=state.volume;master.connect(ctx.destination);
      }
      if(ctx.state==='suspended') await ctx.resume();
    }catch(e){setStatus('The audio engine could not start in this browser.');return;}
    state.running=true;beat=0;subIndex=0;pending.length=0;nextTime=ctx.currentTime+0.1;
    toggle.textContent='Stop';toggle.setAttribute('aria-pressed','true');toggle.setAttribute('aria-label','Stop the metronome');
    setStatus('Started. Tempo '+state.bpm+', '+state.beats+' beats per bar.');
    timer=setInterval(scheduler,TICK);
    scheduler();
    if(!raf) raf=requestAnimationFrame(paint);
  }

  function stop(){
    if(!state.running) return;
    state.running=false;
    if(timer){clearInterval(timer);timer=null;}
    if(raf){cancelAnimationFrame(raf);raf=null;}
    pending.length=0;
    toggle.textContent='Start';toggle.setAttribute('aria-pressed','false');toggle.setAttribute('aria-label','Start the metronome');
    setStatus('Stopped.');
  }

  function toggleRun(){state.running?stop():start();}

  function setBpm(value, announce){
    const next=clamp(value);
    state.bpm=next;
    if(bpmInput.value!==String(next)) bpmInput.value=String(next);
    if(announce) setStatus('Tempo '+next);
  }

  function tapTempo(){
    const now=performance.now();
    taps=taps.filter(function(t){return now-t<3000;});
    taps.push(now);
    if(taps.length>8) taps=taps.slice(-8);
    if(taps.length<2){setStatus('Tap again to set the tempo.');return;}
    const span=(taps[taps.length-1]-taps[0])/(taps.length-1);
    if(span<150){setStatus('Too fast to read. Tap slower.');return;}
    setBpm(60000/span,true);
  }

  function hold(button,delta){
    let delay=null, repeat=null, repeated=false;
    button.addEventListener('pointerdown',function(){
      repeated=false;
      delay=setTimeout(function(){repeated=true;repeat=setInterval(function(){setBpm(state.bpm+delta,true);},90);},450);
    });
    function end(){clearTimeout(delay);clearInterval(repeat);delay=null;repeat=null;}
    ['pointerup','pointerleave','pointercancel'].forEach(function(name){button.addEventListener(name,end);});
    button.addEventListener('click',function(event){
      if(repeated){repeated=false;return;}
      setBpm(state.bpm+delta*(event.shiftKey?10:1),true);
    });
  }

  toggle.addEventListener('click',toggleRun);
  hold(minus,-1);hold(plus,1);
  tap.addEventListener('click',tapTempo);
  bpmInput.addEventListener('change',function(){setBpm(Number(bpmInput.value)||state.bpm,true);});
  beatsSel.addEventListener('change',function(){
    state.beats=Number(beatsSel.value)||4;
    beatLabel.textContent='Beat 1 of '+state.beats;
    setStatus(state.beats+' beats per bar.');
  });
  subSel.addEventListener('change',function(){
    state.sub=Number(subSel.value)||1;
    const name=subSel.options[subSel.selectedIndex].text.toLowerCase();
    setStatus(name+' subdivisions.');
  });
  accentBox.addEventListener('change',function(){
    state.accent=accentBox.checked;
    setStatus(state.accent?'Accent on beat one.':'Accent off.');
  });
  countBox.addEventListener('change',function(){
    state.count=countBox.checked;
    setStatus(state.count?'Counting beats aloud below 100 BPM.':'Counting beats aloud off.');
  });
  volume.addEventListener('input',function(){
    state.volume=Number(volume.value)/100;
    if(master) master.gain.value=state.volume;
  });
  presets.addEventListener('click',function(event){
    const button=event.target.closest('[data-bpm]');
    if(button) setBpm(Number(button.dataset.bpm),true);
  });

  document.addEventListener('keydown',function(event){
    const target=event.target;
    const tag=(target&&target.tagName||'').toUpperCase();
    const field=tag==='INPUT'||tag==='TEXTAREA'||tag==='SELECT'||(target&&target.isContentEditable);
    if(field) return;
    if(event.key===' '||event.key==='Spacebar'){
      if(tag==='BUTTON'||tag==='A') return;
      event.preventDefault();toggleRun();
    } else if(event.key==='ArrowUp'){
      event.preventDefault();setBpm(state.bpm+(event.shiftKey?10:1),true);
    } else if(event.key==='ArrowDown'){
      event.preventDefault();setBpm(state.bpm-(event.shiftKey?10:1),true);
    } else if(event.key==='t'||event.key==='T'){
      event.preventDefault();tapTempo();
    }
  });

  state.volume=Number(volume.value)/100;
  setBpm(Number(bpmInput.value)||100,false);
  beatLabel.textContent='Beat 1 of '+state.beats;
  window.ajMetronome={state:state,log:log,setBpm:setBpm,tap:tapTempo,start:start,stop:stop,toggle:toggleRun};
})();
"""


def metronome_page(settings):
    beats = ''.join('<option value="%d"%s>%d</option>' % (n, ' selected' if n == 4 else '', n) for n in METRONOME_BEATS)
    subs = ''.join('<option value="%d">%s</option>' % (value, esc(name)) for value, name in METRONOME_SUBDIVISIONS)
    presets = ''.join('<button class="aj-btn" type="button" data-bpm="%d" aria-label="Set tempo to %d BPM">%d</button>' % (n, n, n)
                      for n in METRONOME_PRESETS)
    page = [start_page(settings, 'metronome', 'Metronome'),
            '<h2>Metronome</h2>',
            tool_tabs(settings, 'metronome'),
            '<p class="aj-lead">A steady click for practice and for playing live.</p>',
            '<div class="aj-metro">',
            '<p class="aj-note aj-music-status" id="metro-status" role="status" aria-live="polite" aria-atomic="true"></p>',
            '<p class="aj-metro-beat"><span class="aj-metro-dot" id="metro-dot" aria-hidden="true"></span>'
            '<span id="metro-beat">Beat 1 of 4</span></p>',
            '<button class="aj-btn aj-play aj-metro-toggle" id="metro-toggle" type="button" aria-pressed="false" aria-label="Start the metronome">Start</button>',
            '<label for="metro-bpm">Tempo (BPM)</label>',
            '<div class="aj-metro-bpm-row">',
            '<button class="aj-btn" id="metro-minus" type="button" aria-label="Decrease tempo by 1">-</button>',
            '<input id="metro-bpm" type="number" inputmode="numeric" min="20" max="300" step="1" value="100">',
            '<button class="aj-btn" id="metro-plus" type="button" aria-label="Increase tempo by 1">+</button>',
            '</div>',
            '<button class="aj-btn aj-metro-tap" id="metro-tap" type="button">Tap tempo</button>',
            '<label for="metro-beats">Beats per bar</label>',
            '<select id="metro-beats">' + beats + '</select>',
            '<label for="metro-sub">Subdivision</label>',
            '<select id="metro-sub">' + subs + '</select>',
            '<div class="aj-metro-switch"><input id="metro-accent" type="checkbox" checked><label for="metro-accent">Accent beat one</label></div>',
            '<label for="metro-volume">Volume</label>',
            '<input id="metro-volume" type="range" min="0" max="100" step="1" value="80">',
            '<div class="aj-metro-switch"><input id="metro-count" type="checkbox"><label for="metro-count">Count beats aloud</label></div>',
            '<p class="aj-metro-caption" id="metro-presets-label">Presets</p>',
            '<div class="aj-metro-presets" id="metro-presets" role="group" aria-labelledby="metro-presets-label">' + presets + '</div>',
            '<noscript><p class="aj-note">The metronome needs JavaScript. Turn JavaScript on to hear the click.</p></noscript>',
            '</div>']
    return ''.join(page) + finish_page(METRONOME_JS)

# Tone generator, scale player and hearing sweep. Everything runs in the browser with
# the Web Audio API: no network, nothing starts without a button press, and the volume
# starts low on purpose.
TONE_NOTES = ('C', 'C#', 'D', 'D#', 'E', 'F', 'F#', 'G', 'G#', 'A', 'A#', 'B')
TONE_OCTAVES = (1, 2, 3, 4, 5, 6, 7, 8)
TONE_WAVES = (('sine', 'Sine'), ('square', 'Square'), ('triangle', 'Triangle'), ('sawtooth', 'Sawtooth'))
TONE_SCALES = (
    ('major', 'Major', (0, 2, 4, 5, 7, 9, 11, 12)),
    ('minor', 'Minor', (0, 2, 3, 5, 7, 8, 10, 12)),
    ('chromatic', 'Chromatic', (0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12)),
    ('pentatonic', 'Pentatonic', (0, 2, 4, 7, 9, 12)),
)
TONE_SAFETY = 'Start quiet. Loud tones can damage your hearing, so begin with the volume low and raise it slowly.'

TONE_JS = """
(function(){
  const noteSel=document.getElementById('tone-note');
  if(!noteSel) return;
  const octaveSel=document.getElementById('tone-octave');
  const readout=document.getElementById('tone-readout');
  const toggle=document.getElementById('tone-toggle');
  const freqInput=document.getElementById('tone-freq');
  const freqSlider=document.getElementById('tone-freq-slider');
  const nearest=document.getElementById('tone-nearest');
  const waveSel=document.getElementById('tone-wave');
  const volume=document.getElementById('tone-volume');
  const status=document.getElementById('tone-status');
  const scaleRoot=document.getElementById('tone-scale-root');
  const scaleName=document.getElementById('tone-scale-name');
  const scaleTempo=document.getElementById('tone-scale-tempo');
  const scaleToggle=document.getElementById('tone-scale-toggle');
  const sweepStart=document.getElementById('tone-sweep-start');
  const sweepStop=document.getElementById('tone-sweep-stop');
  const safetyText=%s;
  const SCALES=%s;
  const MIN_HZ=20, MAX_HZ=20000, SWEEP_SECONDS=10;
  const state={playing:false,scale:false,sweep:false,freq:440,wave:'sine',volume:0.2};
  let ctx=null, master=null, analyser=null, osc=null, scaleNodes=[], scaleTimer=null, sweepOsc=null, sweepStarted=0;

  function clamp(value,low,high){return Math.min(high,Math.max(low,value));}
  function announce(text){status.textContent=text;}
  function midiFor(noteIndex,octave){return (octave+1)*12+noteIndex;}
  function freqFor(midi){return 440*Math.pow(2,(midi-69)/12);}
  function noteNameFor(midi){
    const index=((midi%%12)+12)%%12, octave=Math.floor(midi/12)-1;
    return {name:TONE_NOTES[index],octave:octave,label:TONE_NOTES[index]+octave};
  }
  const TONE_NOTES=%s;

  function nearestNote(hz){
    if(!hz||hz<MIN_HZ||hz>MAX_HZ) return '';
    const midi=Math.round(69+12*Math.log2(hz/440));
    return noteNameFor(midi).label;
  }
  function fmt(hz){
    if(hz>=1000) return hz.toFixed(0);
    if(hz>=100) return hz.toFixed(1);
    return hz.toFixed(2);
  }

  function ensureAudio(){
    if(ctx) return true;
    const Ctor=window.AudioContext||window.webkitAudioContext;
    if(!Ctor){announce('This browser cannot make tones.');return false;}
    ctx=new Ctor();
    master=ctx.createGain();
    master.gain.value=state.volume*0.5;
    analyser=ctx.createAnalyser();
    analyser.fftSize=32768;
    analyser.smoothingTimeConstant=0;
    master.connect(analyser);
    analyser.connect(ctx.destination);
    return true;
  }
  async function resume(){
    if(!ensureAudio()) return false;
    if(ctx.state==='suspended'){try{await ctx.resume();}catch(e){return false;}}
    return true;
  }

  function stopTone(){
    if(osc){try{osc.stop();}catch(e){}try{osc.disconnect();}catch(e){}osc=null;}
    state.playing=false;
    toggle.textContent='Play';toggle.setAttribute('aria-pressed','false');toggle.setAttribute('aria-label','Play the tone');
  }
  function stopScale(){
    scaleNodes.forEach(function(node){try{node.stop();}catch(e){}try{node.disconnect();}catch(e){}});
    scaleNodes=[];
    if(scaleTimer){clearTimeout(scaleTimer);scaleTimer=null;}
    state.scale=false;
    scaleToggle.textContent='Play scale';scaleToggle.setAttribute('aria-pressed','false');scaleToggle.setAttribute('aria-label','Play the scale');
  }
  function stopSweep(){
    if(sweepOsc){try{sweepOsc.stop();}catch(e){}try{sweepOsc.disconnect();}catch(e){}sweepOsc=null;}
    state.sweep=false;
    sweepStop.disabled=true;
  }
  function stopAll(){stopTone();stopScale();stopSweep();}

  function setFreq(hz,fromSlider){
    const value=clamp(hz,MIN_HZ,MAX_HZ);
    state.freq=value;
    if(document.activeElement!==freqInput) freqInput.value=String(Math.round(value*100)/100);
    if(document.activeElement!==freqSlider) freqSlider.value=String(sliderFor(value));
    const near=nearestNote(value);
    nearest.textContent=near?('Nearest note: '+near):'Nearest note: none';
    if(osc&&ctx) osc.frequency.setTargetAtTime(value,ctx.currentTime,0.01);
    readout.textContent=(near||'Tone')+' - '+fmt(value)+' Hz';
    if(fromSlider) freqSlider.setAttribute('aria-valuetext',fmt(value)+' hertz, nearest note '+(near||'none'));
  }
  function sliderFor(hz){
    return clamp(Math.log(hz/MIN_HZ)/Math.log(MAX_HZ/MIN_HZ)*100,0,100);
  }
  function hzForSlider(value){
    return MIN_HZ*Math.pow(MAX_HZ/MIN_HZ,clamp(value,0,100)/100);
  }

  function announceNote(){
    const name=noteSel.value+octaveSel.value;
    const hz=freqFor(midiFor(TONE_NOTES.indexOf(noteSel.value),Number(octaveSel.value)));
    setFreq(hz,false);
    announce(name+', '+fmt(hz)+' hertz');
  }

  async function toggleTone(){
    if(state.playing){stopTone();announce('Stopped.');return;}
    if(!(await resume())) return;
    stopScale();stopSweep();
    const name=nearestNote(state.freq)||(noteSel.value+octaveSel.value);
    const hz=state.freq;
    osc=ctx.createOscillator();
    osc.type=state.wave;
    osc.frequency.setValueAtTime(hz,ctx.currentTime);
    osc.connect(master);
    osc.start();
    state.playing=true;
    toggle.textContent='Stop';toggle.setAttribute('aria-pressed','true');toggle.setAttribute('aria-label','Stop the tone');
    announce('Playing '+name+' at '+fmt(hz)+' hertz.');
  }

  async function toggleScale(){
    if(state.scale){stopScale();announce('Scale stopped.');return;}
    if(!(await resume())) return;
    stopTone();stopSweep();
    const root=scaleRoot.value;
    const scale=SCALES.filter(function(s){return s[0]===scaleName.value;})[0]||SCALES[0];
    const rootIndex=TONE_NOTES.indexOf(root);
    const midi=midiFor(rootIndex,4);
    const tempo=clamp(Number(scaleTempo.value)||120,30,300);
    const step=60/tempo;
    const up=scale[2].map(function(semi){return midi+semi;});
    const down=up.slice(0,-1).reverse();
    const sequence=up.concat(down);
    const start=ctx.currentTime+0.12;
    scaleNodes=[];
    sequence.forEach(function(note,i){
      const node=ctx.createOscillator(), gain=ctx.createGain();
      node.type=state.wave;
      node.frequency.value=freqFor(note);
      const at=start+i*step;
      gain.gain.setValueAtTime(0.0001,at);
      gain.gain.exponentialRampToValueAtTime(1,at+0.012);
      gain.gain.setValueAtTime(1,at+step*0.72);
      gain.gain.exponentialRampToValueAtTime(0.0001,at+step*0.95);
      node.connect(gain);gain.connect(master);
      node.start(at);node.stop(at+step);
      scaleNodes.push(node);
    });
    state.scale=true;
    scaleToggle.textContent='Stop scale';scaleToggle.setAttribute('aria-pressed','true');scaleToggle.setAttribute('aria-label','Stop the scale');
    announce('Playing '+root+' '+scale[1].toLowerCase()+', ascending then descending, at '+tempo+' notes per minute.');
    const total=sequence.length*step;
    scaleTimer=setTimeout(function(){
      if(!state.scale) return;
      stopScale();
      announce('Scale finished.');
    },Math.ceil((total+0.4)*1000));
  }

  async function startSweep(){
    if(state.sweep) return;
    if(!(await resume())) return;
    stopTone();stopScale();
    sweepOsc=ctx.createOscillator();
    sweepOsc.type='sine';
    const now=ctx.currentTime+0.05;
    sweepOsc.frequency.setValueAtTime(MIN_HZ,now);
    sweepOsc.frequency.exponentialRampToValueAtTime(MAX_HZ,now+SWEEP_SECONDS);
    sweepOsc.connect(master);
    sweepOsc.start(now);
    sweepOsc.stop(now+SWEEP_SECONDS+0.05);
    sweepStarted=now;
    state.sweep=true;
    sweepStop.disabled=false;
    announce('Sweep running from 20 hertz up to 20,000 hertz over ten seconds. Keep the volume low.');
    setTimeout(function(){
      if(!state.sweep) return;
      stopSweep();
      announce('Sweep finished.');
    },Math.ceil((SWEEP_SECONDS+0.3)*1000));
  }

  noteSel.addEventListener('change',announceNote);
  octaveSel.addEventListener('change',announceNote);
  toggle.addEventListener('click',toggleTone);
  freqInput.addEventListener('change',function(){
    setFreq(Number(freqInput.value)||state.freq,false);
    announce(fmt(state.freq)+' hertz, nearest note '+nearestNote(state.freq));
  });
  freqSlider.addEventListener('input',function(){setFreq(hzForSlider(Number(freqSlider.value)),true);});
  freqSlider.addEventListener('change',function(){
    announce(fmt(state.freq)+' hertz, nearest note '+nearestNote(state.freq));
  });
  waveSel.addEventListener('change',function(){
    state.wave=waveSel.value;
    if(osc) osc.type=state.wave;
    const label=waveSel.options[waveSel.selectedIndex].text.toLowerCase();
    announce(label+' wave.');
  });
  volume.addEventListener('input',function(){
    state.volume=Number(volume.value)/100;
    if(master) master.gain.value=state.volume*0.5;
  });
  volume.addEventListener('change',function(){announce('Volume '+volume.value+' percent.');});
  scaleToggle.addEventListener('click',toggleScale);
  scaleName.addEventListener('change',function(){
    announce(scaleName.options[scaleName.selectedIndex].text+' scale selected.');
  });
  scaleRoot.addEventListener('change',function(){announce('Scale root '+scaleRoot.value+'.');});
  sweepStart.addEventListener('click',startSweep);
  sweepStop.addEventListener('click',function(){stopSweep();announce('Sweep stopped.');});

  document.addEventListener('keydown',function(event){
    const target=event.target;
    const tag=(target&&target.tagName||'').toUpperCase();
    const field=tag==='INPUT'||tag==='TEXTAREA'||tag==='SELECT'||(target&&target.isContentEditable);
    if(field) return;
    if(event.key===' '||event.key==='Spacebar'){
      if(tag==='BUTTON'||tag==='A') return;
      event.preventDefault();
      if(state.scale){stopScale();announce('Scale stopped.');}
      else toggleTone();
    } else if(event.key==='ArrowUp'||event.key==='ArrowDown'){
      event.preventDefault();
      const step=event.key==='ArrowUp'?1:-1;
      const midi=midiFor(TONE_NOTES.indexOf(noteSel.value),Number(octaveSel.value))+step;
      if(midi<12||midi>119) return;
      const info=noteNameFor(midi);
      noteSel.value=info.name;octaveSel.value=String(info.octave);
      announceNote();
    }
  });

  window.ajTone={
    state:state,
    get ctx(){return ctx;},
    measure:function(){
      if(!analyser) return null;
      const data=new Float32Array(analyser.frequencyBinCount);
      analyser.getFloatFrequencyData(data);
      let best=1,bestValue=-Infinity;
      for(let i=1;i<data.length;i++){if(data[i]>bestValue){bestValue=data[i];best=i;}}
      return {hz:best*ctx.sampleRate/analyser.fftSize,db:bestValue,sweepStarted:sweepStarted,now:ctx.currentTime,state:state.sweep?'sweep':(state.scale?'scale':(state.playing?'tone':'idle'))};
    },
    measureZero:function(samples){
      if(!analyser) return null;
      const buffer=new Float32Array(analyser.fftSize);
      analyser.getFloatTimeDomainData(buffer);
      const count=Math.min(samples||8192,buffer.length);
      const start=buffer.length-count;
      let crossings=0;
      for(let i=start+1;i<buffer.length;i++){
        if(buffer[i-1]<=0&&buffer[i]>0) crossings++;
      }
      const seconds=count/ctx.sampleRate;
      return {hz:crossings/seconds,now:ctx.currentTime,mid:ctx.currentTime-seconds/2,window:seconds};
    },
    stopAll:stopAll,
    freqFor:freqFor,
    nearest:nearestNote
  };

  setFreq(Number(freqInput.value)||440,false);
  announceNote();
  setTimeout(function(){announce(safetyText);},600);
})();
"""


def tone_page(settings):
    notes = ''.join('<option value="%s"%s>%s</option>' % (n, ' selected' if n == 'A' else '', n) for n in TONE_NOTES)
    octaves = ''.join('<option value="%d"%s>%d</option>' % (n, ' selected' if n == 4 else '', n) for n in TONE_OCTAVES)
    waves = ''.join('<option value="%s">%s</option>' % (value, esc(name)) for value, name in TONE_WAVES)
    scales = ''.join('<option value="%s">%s</option>' % (value, esc(name)) for value, name, _ in TONE_SCALES)
    scale_data = '[' + ','.join('["%s","%s",[%s]]' % (value, name, ','.join(str(s) for s in semis))
                                for value, name, semis in TONE_SCALES) + ']'
    page = [start_page(settings, 'tone', 'Tone'),
            '<h2>Tone</h2>',
            tool_tabs(settings, 'tone'),
            '<p class="aj-lead">A tone generator, a scale player and a hearing sweep.</p>',
            '<div class="aj-tone">',
            '<p class="aj-note aj-tone-safety">' + esc(TONE_SAFETY) + '</p>',
            '<p id="tone-status" class="aj-visually-hidden" role="status" aria-live="polite" aria-atomic="true"></p>',
            '<label for="tone-note">Note</label>',
            '<div class="aj-tone-pair">',
            '<select id="tone-note">' + notes + '</select>',
            '<select id="tone-octave" aria-label="Octave">' + octaves + '</select>',
            '</div>',
            '<p class="aj-tone-readout" id="tone-readout">A4 - 440.0 Hz</p>',
            '<button class="aj-btn aj-play aj-tone-toggle" id="tone-toggle" type="button" aria-pressed="false" aria-label="Play the tone">Play</button>',
            '<label for="tone-freq">Frequency (Hz)</label>',
            '<input id="tone-freq" type="number" inputmode="numeric" min="20" max="20000" step="1" value="440">',
            '<input id="tone-freq-slider" type="range" min="0" max="100" step="0.1" value="44.8" aria-label="Frequency slider, 20 to 20,000 hertz">',
            '<p class="aj-note" id="tone-nearest">Nearest note: A4</p>',
            '<label for="tone-wave">Waveform</label>',
            '<select id="tone-wave">' + waves + '</select>',
            '<label for="tone-volume">Volume</label>',
            '<input id="tone-volume" type="range" min="0" max="100" step="1" value="20">',
            '<h3>Scale player</h3>',
            '<label for="tone-scale-root">Scale root</label>',
            '<select id="tone-scale-root">' + notes + '</select>',
            '<label for="tone-scale-name">Scale</label>',
            '<select id="tone-scale-name">' + scales + '</select>',
            '<label for="tone-scale-tempo">Notes per minute</label>',
            '<input id="tone-scale-tempo" type="number" inputmode="numeric" min="30" max="300" step="1" value="120">',
            '<button class="aj-btn aj-tone-scale" id="tone-scale-toggle" type="button" aria-pressed="false" aria-label="Play the scale">Play scale</button>',
            '<h3>Hearing sweep</h3>',
            '<p class="aj-note">A slow sweep from 20 hertz up to 20,000 hertz over ten seconds.</p>',
            '<button class="aj-btn aj-tone-sweep" id="tone-sweep-start" type="button">Play hearing sweep</button>',
            '<button class="aj-btn aj-tone-sweep" id="tone-sweep-stop" type="button" disabled>Stop the sweep</button>',
            '<noscript><p class="aj-note">The tone generator needs JavaScript. Turn JavaScript on to hear it.</p></noscript>',
            '</div>']
    return ''.join(page) + finish_page(TONE_JS % (json.dumps(TONE_SAFETY), scale_data, json.dumps(list(TONE_NOTES))))
# PDF merge and split is built and working, but Ajeesh has not asked for it yet, so it is off:
# no entry on the Tools page, no /tools/pdf route, and the engine below sits dormant in the
# file. Nothing is deleted. Change this one line to True to turn it on.
PDF_TOOLS_ON = True

# Tools that run entirely in the visitor's browser. No key, no account, no server call,
# nothing that can run out. Microphone tools ask for the microphone only when the visitor
# presses Start, and nothing they record leaves the phone.
TOOLS_INDEX = [
    ('metronome', '/metronome', 'Metronome'),
    ('tone', '/tone', 'Tone'),
    ('tuner', '/tools/tuner', 'Tuner'),
    ('tap', '/tools/tap', 'Tap tempo'),
    ('decibel', '/tools/decibel', 'Decibel meter'),
    ('recorder', '/tools/recorder', 'Recorder'),
    ('timer', '/tools/timer', 'Stopwatch and timer'),
    ('words', '/tools/words', 'Word counter'),
    ('password', '/tools/password', 'Password generator'),
    ('qr', '/tools/qr', 'QR code generator'),
    ('images', '/tools/images', 'Image tools'),
    ('audiocut', '/tools/audio-cut', 'Audio cutter'),
    ('denoise', '/tools/noise', 'Noise removal'),
    ('convert', '/tools/converter', 'Unit converter'),
    ('contrast', '/tools/contrast', 'Colour contrast checker'),
    ('dictate', '/tools/speech', 'Speech to text'),
]

if PDF_TOOLS_ON:
    TOOLS_INDEX.insert([key for key, _href, _name in TOOLS_INDEX].index('images') + 1,
                       ('pdf', '/tools/pdf', 'PDF merge and split'))

TOOL_PATHS = {key: href for key, href, _name in TOOLS_INDEX}


# The metronome, the tuner and the tone generator are music tools. They keep their own
# addresses and their place in the Music World card, but the Tools page lists the other
# tools only, so nothing musical appears there.
MUSIC_TOOL_KEYS = ('metronome', 'tone', 'tuner')


# One plain line per tool, shown on its card on the Tools page. The words say what the tool
# does for a person, not how it works.
TOOL_BLURBS = {
    'tap': 'Tap along with a song and this works out the beats per minute.',
    'decibel': 'Shows how loud a room is, using the phone microphone.',
    'recorder': 'Records your voice on the phone and plays it back.',
    'timer': 'A stopwatch and a countdown timer.',
    'words': 'Counts the words, characters and sentences in text you paste in.',
    'password': 'Makes a strong random password you can copy.',
    'qr': 'Turns a link or a line of text into a QR code you can save or show.',
    'images': 'Turns pictures into a PDF, and resizes or converts one picture at a time.',
    'audiocut': 'Cuts a piece out of a sound file and saves it on its own.',
    'denoise': 'Takes the hiss, hum and fan noise out of a voice recording.',
    'convert': 'Converts between units of length, weight, temperature and more.',
    'contrast': 'Checks whether text and its background are easy enough to read.',
    'dictate': 'Types what you say, using the phone speech recognition.',
    'metronome': 'A steady click to play along with, at any speed.',
    'tone': 'Plays a steady tone you can tune an instrument to.',
    'tuner': 'Listens to your instrument and shows the note and how far off it is.',
}


def _tool_items(settings):
    """The tools listed on the Tools page."""
    return [(key, href, name) for key, href, name in TOOLS_INDEX if key not in MUSIC_TOOL_KEYS]


def tool_tabs(settings, here):
    """The inner tabs on a tool page: the tool you are on, then the way back to all of them."""
    items = [(key, href, name) for key, href, name in TOOLS_INDEX
             if key != 'tone' or settings.get('show_tone', True)]
    current = next(((key, href, name) for key, href, name in items if key == here), None)
    out = ['<nav class="aj-subtabs" aria-label="Tools">']
    if current:
        # The tool you are already on is not a link: a link to the page you are reading is
        # one more "link" to swipe past for nothing.
        out.append('<span class="aj-subtabs-here" aria-current="page">' + esc(current[2]) + '</span>')
    out.append('<a href="/tools">Open all tools</a>')
    out.append('</nav>')
    return ''.join(out)


def _status(node_id):
    return ('<p class="aj-note aj-music-status" id="' + node_id
            + '" role="status" aria-live="polite" aria-atomic="true"></p>')


AUDIOCUT_JS = r"""
(function(){
  var file=document.getElementById('cut-file');
  var startEl=document.getElementById('cut-start');
  var endEl=document.getElementById('cut-end');
  var go=document.getElementById('cut-go');
  var status=document.getElementById('cut-status');
  var results=document.getElementById('cut-results');
  if(!go){ return; }
  var buffer=null, ctxAudio=null, name='sound';
  function say(t){ if(status){ status.textContent=t; } }
  function human(bytes){
    if(bytes<1024){ return bytes+' bytes'; }
    if(bytes<1048576){ return (bytes/1024).toFixed(0)+' KB'; }
    return (bytes/1048576).toFixed(1)+' MB';
  }
  function wavBlob(channels, sampleRate){
    var n=channels[0].length, count=channels.length;
    var bytes=44+n*count*2;
    var buf=new ArrayBuffer(bytes), view=new DataView(buf);
    function str(offset, text){ for(var i=0;i<text.length;i++){ view.setUint8(offset+i, text.charCodeAt(i)); } }
    str(0,'RIFF'); view.setUint32(4, bytes-8, true); str(8,'WAVE'); str(12,'fmt ');
    view.setUint32(16,16,true); view.setUint16(20,1,true); view.setUint16(22,count,true);
    view.setUint32(24,sampleRate,true); view.setUint32(28,sampleRate*count*2,true);
    view.setUint16(32,count*2,true); view.setUint16(34,16,true);
    str(36,'data'); view.setUint32(40, n*count*2, true);
    var offset=44;
    for(var i=0;i<n;i++){
      for(var c=0;c<count;c++){
        var v=Math.max(-1, Math.min(1, channels[c][i]));
        view.setInt16(offset, v<0 ? v*0x8000 : v*0x7FFF, true);
        offset+=2;
      }
    }
    return new Blob([buf], {type:'audio/wav'});
  }
  if(file){
    file.addEventListener('change', function(){
      var chosen=file.files&&file.files[0];
      results.textContent='';
      buffer=null;
      if(!chosen){ return; }
      if(!/^audio\//.test(chosen.type||'') && !/\.(mp3|wav|m4a|aac|ogg|opus|webm)$/i.test(chosen.name)){
        say('That file is not a sound file.'); return;
      }
      name=chosen.name.replace(/\.[^.]+$/,'') || 'sound';
      say('Opening ' + chosen.name + '.');
      chosen.arrayBuffer().then(function(raw){
        var ac=ctxAudio||(ctxAudio=new (window.AudioContext||window.webkitAudioContext)());
        return ac.decodeAudioData(raw);
      }).then(function(decoded){
        buffer=decoded;
        startEl.value='0';
        endEl.value=decoded.duration.toFixed(1);
        say('This sound is ' + decoded.duration.toFixed(1) + ' seconds long. Type where to start and where to stop.');
      }).catch(function(){
        say('This sound file could not be opened here. Some formats, such as some voice recordings, cannot be read by a browser.');
      });
    });
  }
  go.addEventListener('click', function(){
    if(!buffer){ say('Choose a sound file first.'); return; }
    var total=buffer.duration;
    var from=parseFloat(startEl.value||'0');
    var to=parseFloat(endEl.value||'0');
    if(isNaN(from)||from<0||from>=total){ say('The start must be between 0 and ' + total.toFixed(1) + ' seconds.'); return; }
    if(isNaN(to)||to<=from||to>total){ say('The end must be after the start and no longer than ' + total.toFixed(1) + ' seconds.'); return; }
    var rate=buffer.sampleRate;
    var first=Math.floor(from*rate), last=Math.min(buffer.length, Math.floor(to*rate));
    var channels=[];
    for(var c=0;c<buffer.numberOfChannels;c++){
      channels.push(buffer.getChannelData(c).slice(first, last));
    }
    var blob=wavBlob(channels, rate);
    var url=URL.createObjectURL(blob);
    var p=document.createElement('p');
    var a=document.createElement('a');
    a.className='aj-btn aj-play'; a.href=url; a.download=name+'-cut.wav';
    a.textContent='Save ' + name + '-cut.wav (' + human(blob.size) + ')';
    p.appendChild(a); results.appendChild(p);
    var player=document.getElementById('cut-player');
    player.hidden=false; player.src=url;
    say('Cut ' + (to-from).toFixed(1) + ' seconds out of ' + name + '. Press the link to save it. The file is WAV, which is uncompressed, so it is bigger than the original.');
  });
})();
"""

def tools_page(settings):
    """Every tool as its own card: heading, one line saying what it does, and a button."""
    cards = []
    for key, href, name in _tool_items(settings):
        blurb = TOOL_BLURBS.get(key, '')
        cards.append('<section class="aj-card"><h3>' + esc(name) + '</h3>'
                     + ('<p class="aj-note">' + esc(blurb) + '</p>' if blurb else '')
                     + '<p><a class="aj-btn aj-play" href="' + href + '">Open ' + esc(name) + '</a></p>'
                     '</section>')
    return (start_page(settings, 'tools', 'Tools') + '<h2>Tools</h2>' + ''.join(cards)
            + finish_page())


# ---------------------------------------------------------------- tuner
TUNER_JS = """
(function(){
  var start=document.getElementById('tuner-start'), stop=document.getElementById('tuner-stop');
  var status=document.getElementById('tuner-status'), noteEl=document.getElementById('tuner-note');
  var centsEl=document.getElementById('tuner-cents'), hint=document.getElementById('tuner-hint');
  if(!start||!stop) return;
  var NAMES=['C','C#','D','D#','E','F','F#','G','G#','A','A#','B'];
  var ctx=null, stream=null, analyser=null, buffer=null, running=false, timer=0, lastNote='', lastSaid=0;
  function show(text){ if(status) status.textContent=text; }
  function name(midi){ return NAMES[((midi%12)+12)%12]+(Math.floor(midi/12)-1); }
  function readPitch(){
    if(!running||!analyser) return;
    analyser.getFloatTimeDomainData(buffer);
    var n=buffer.length, sum=0, i;
    for(i=0;i<n;i++){ sum+=buffer[i]*buffer[i]; }
    var rms=Math.sqrt(sum/n);
    if(rms<0.01){
      if(noteEl) noteEl.textContent='-';
      if(centsEl) centsEl.textContent='Waiting for a steady note.';
      timer=setTimeout(readPitch,150); return;
    }
    var best=-1, bestScore=0, rate=ctx.sampleRate;
    var minLag=Math.floor(rate/1200), maxLag=Math.floor(rate/50);
    for(var lag=minLag;lag<maxLag;lag++){
      var score=0;
      for(i=0;i<n-lag;i+=2){ score+=buffer[i]*buffer[i+lag]; }
      if(score>bestScore){ bestScore=score; best=lag; }
    }
    if(best<=0){ timer=setTimeout(readPitch,150); return; }
    var freq=rate/best;
    if(freq<45||freq>1300){ timer=setTimeout(readPitch,150); return; }
    var midi=Math.round(69+12*Math.log(freq/440));
    var cents=Math.round(1200*Math.log(freq/440)-100*(midi-69));
    var label=name(midi);
    if(noteEl) noteEl.textContent=label;
    var word=Math.abs(cents)<=3?'in tune':(cents<0?Math.abs(cents)+' cents flat':cents+' cents sharp');
    if(centsEl) centsEl.textContent=word;
    var now=Date.now();
    if(label!==lastNote||now-lastSaid>2000){
      lastNote=label; lastSaid=now;
      show(label+', '+word+'.');
    }
    timer=setTimeout(readPitch,120);
  }
  start.addEventListener('click',function(){
    if(running) return;
    if(!navigator.mediaDevices||!navigator.mediaDevices.getUserMedia){ show('This browser cannot use the microphone.'); return; }
    show('Asking for the microphone.');
    navigator.mediaDevices.getUserMedia({audio:{echoCancellation:false,autoGainControl:false,noiseSuppression:false}})
      .then(function(s){
        stream=s;
        ctx=new (window.AudioContext||window.webkitAudioContext)();
        analyser=ctx.createAnalyser(); analyser.fftSize=2048;
        buffer=new Float32Array(analyser.fftSize);
        ctx.createMediaStreamSource(s).connect(analyser);
        if(ctx.state==='suspended'){ ctx.resume(); }
        running=true; start.disabled=true; stop.disabled=false;
        show('Listening. Play one steady note. Nothing is recorded or sent anywhere.');
        readPitch();
      })
      .catch(function(){ show('The microphone was not allowed. Allow it in the browser and try again.'); });
  });
  stop.addEventListener('click',function(){
    running=false; clearTimeout(timer);
    if(stream){ stream.getTracks().forEach(function(t){ t.stop(); }); stream=null; }
    if(ctx){ ctx.close(); ctx=null; }
    analyser=null; start.disabled=false; stop.disabled=true;
    if(noteEl) noteEl.textContent='-';
    if(centsEl) centsEl.textContent='Stopped.';
    show('Stopped. The microphone is off.');
  });
  stop.disabled=true;
})();
"""


def tuner_page(settings):
    body = ['<h2>Tuner</h2>', tool_tabs(settings, 'tuner'),
            '<section class="aj-card">',
            '<p class="aj-note">Uses the microphone. Nothing is recorded, saved or sent anywhere.</p>',
            _status('tuner-status'),
            '<p class="aj-tool-readout" id="tuner-note">-</p>',
            '<p class="aj-tool-sub" id="tuner-cents">Stopped.</p>',
            '<button class="aj-btn aj-play" id="tuner-start" type="button">Start listening</button>',
            '<button class="aj-btn aj-contact" id="tuner-stop" type="button">Stop listening</button>',
            '</section>']
    return start_page(settings, 'tuner', 'Tuner') + ''.join(body) + finish_page(TUNER_JS)


# ---------------------------------------------------------------- tap tempo
TAP_JS = """
(function(){
  var tap=document.getElementById('tap-button'), reset=document.getElementById('tap-reset');
  var bpm=document.getElementById('tap-bpm'), status=document.getElementById('tap-status');
  if(!tap) return;
  var times=[];
  function show(t){ if(status) status.textContent=t; }
  tap.addEventListener('click',function(){
    var now=performance.now();
    if(times.length && now-times[times.length-1]>3000){ times=[]; }
    times.push(now);
    if(times.length<2){ if(bpm) bpm.textContent='-'; show('Tap again to set the tempo.'); return; }
    var gaps=[], i;
    for(i=1;i<times.length;i++){ gaps.push(times[i]-times[i-1]); }
    if(gaps.length>8) gaps=gaps.slice(gaps.length-8);
    var total=0; for(i=0;i<gaps.length;i++){ total+=gaps[i]; }
    var value=Math.round(60000/(total/gaps.length));
    if(bpm) bpm.textContent=value;
    show(value+' beats per minute.');
  });
  reset.addEventListener('click',function(){ times=[]; if(bpm) bpm.textContent='-'; show('Cleared. Tap to start again.'); });
})();
"""


def tap_page(settings):
    body = ['<h2>Tap tempo</h2>', tool_tabs(settings, 'tap'),
            '<section class="aj-card">', _status('tap-status'),
            '<p class="aj-tool-readout" id="tap-bpm">-</p>',
            '<p class="aj-tool-sub">Beats per minute</p>',
            '<button class="aj-btn aj-play" id="tap-button" type="button">Tap</button>',
            '<button class="aj-btn aj-contact" id="tap-reset" type="button">Clear</button>',
            '</section>']
    return start_page(settings, 'tap', 'Tap tempo') + ''.join(body) + finish_page(TAP_JS)


# ---------------------------------------------------------------- decibel meter
DECIBEL_JS = """
(function(){
  var start=document.getElementById('db-start'), stop=document.getElementById('db-stop');
  var status=document.getElementById('db-status'), value=document.getElementById('db-value');
  var bar=document.getElementById('db-bar');
  if(!start) return;
  var ctx=null, stream=null, analyser=null, buffer=null, timer=0, running=false, peak=-100;
  function show(t){ if(status) status.textContent=t; }
  function read(){
    if(!running||!analyser) return;
    analyser.getFloatTimeDomainData(buffer);
    var sum=0, i;
    for(i=0;i<buffer.length;i++){ sum+=buffer[i]*buffer[i]; }
    var rms=Math.sqrt(sum/buffer.length);
    var db=rms>0?20*Math.log10(rms):-100;
    if(db>peak) peak=db;
    if(value) value.textContent=db.toFixed(0);
    if(bar){ var pct=Math.max(0,Math.min(100,Math.round((db+60)/60*100))); bar.style.width=pct+'%'; }
    timer=setTimeout(read,120);
  }
  start.addEventListener('click',function(){
    if(running) return;
    if(!navigator.mediaDevices||!navigator.mediaDevices.getUserMedia){ show('This browser cannot use the microphone.'); return; }
    show('Asking for the microphone.');
    navigator.mediaDevices.getUserMedia({audio:{echoCancellation:false,autoGainControl:false,noiseSuppression:false}})
      .then(function(s){
        stream=s;
        ctx=new (window.AudioContext||window.webkitAudioContext)();
        analyser=ctx.createAnalyser(); analyser.fftSize=2048;
        buffer=new Float32Array(analyser.fftSize);
        ctx.createMediaStreamSource(s).connect(analyser);
        if(ctx.state==='suspended'){ ctx.resume(); }
        running=true; peak=-100; start.disabled=true; stop.disabled=false;
        show('Listening. This is a rough level, not a calibrated meter.');
        read();
      })
      .catch(function(){ show('The microphone was not allowed. Allow it in the browser and try again.'); });
  });
  stop.addEventListener('click',function(){
    running=false; clearTimeout(timer);
    if(stream){ stream.getTracks().forEach(function(t){ t.stop(); }); stream=null; }
    if(ctx){ ctx.close(); ctx=null; }
    analyser=null; start.disabled=false; stop.disabled=true;
    if(value) value.textContent='-';
    if(bar) bar.style.width='0%';
    show('Stopped. The microphone is off. Loudest this time: '+peak.toFixed(0)+'.');
  });
  stop.disabled=true;
})();
"""


def decibel_page(settings):
    body = ['<h2>Decibel meter</h2>', tool_tabs(settings, 'decibel'),
            '<section class="aj-card">',
            '<p class="aj-note">A rough loudness reading from the microphone. It is not calibrated and not a '
            'measuring instrument. Nothing is recorded, saved or sent anywhere.</p>',
            _status('db-status'),
            '<p class="aj-tool-readout" id="db-value">-</p>',
            '<p class="aj-tool-sub">Decibels below full scale</p>',
            '<div class="aj-meter" aria-hidden="true"><span id="db-bar"></span></div>',
            '<button class="aj-btn aj-play" id="db-start" type="button">Start listening</button>',
            '<button class="aj-btn aj-contact" id="db-stop" type="button">Stop listening</button>',
            '</section>']
    return start_page(settings, 'decibel', 'Decibel meter') + ''.join(body) + finish_page(DECIBEL_JS)


# ---------------------------------------------------------------- recorder
RECORDER_JS = """
(function(){
  var start=document.getElementById('rec-start'), stop=document.getElementById('rec-stop');
  var status=document.getElementById('rec-status'), audio=document.getElementById('rec-audio');
  var link=document.getElementById('rec-download'), timerEl=document.getElementById('rec-time');
  if(!start) return;
  var stream=null, recorder=null, chunks=[], startedAt=0, ticker=0, url='';
  function show(t){ if(status) status.textContent=t; }
  function clock(ms){ var s=Math.floor(ms/1000); return Math.floor(s/60)+':'+('0'+(s%60)).slice(-2); }
  start.addEventListener('click',function(){
    if(recorder) return;
    if(!navigator.mediaDevices||!navigator.mediaDevices.getUserMedia||!window.MediaRecorder){
      show('This browser cannot record audio.'); return; }
    show('Asking for the microphone.');
    navigator.mediaDevices.getUserMedia({audio:true}).then(function(s){
      stream=s; chunks=[]; startedAt=Date.now();
      try{ recorder=new MediaRecorder(s); }
      catch(e){ show('This browser cannot record audio.'); stream.getTracks().forEach(function(t){t.stop();}); return; }
      recorder.addEventListener('dataavailable',function(event){ if(event.data&&event.data.size) chunks.push(event.data); });
      recorder.addEventListener('stop',function(){
        var blob=new Blob(chunks,{type:chunks.length?chunks[0].type:'audio/webm'});
        if(url) URL.revokeObjectURL(url);
        url=URL.createObjectURL(blob);
        if(audio){ audio.hidden=false; audio.src=url; }
        if(link){ link.hidden=false; link.href=url; link.download='aj-recording.'+(blob.type.indexOf('ogg')>-1?'ogg':'webm'); }
        show('Recording finished. '+clock(Date.now()-startedAt)+' long. Play it back or download it. Nothing was uploaded.');
      });
      recorder.start(); start.disabled=true; stop.disabled=false;
      ticker=setInterval(function(){ if(timerEl) timerEl.textContent=clock(Date.now()-startedAt); },250);
      show('Recording. Nothing is uploaded; it stays on this device.');
    }).catch(function(){ show('The microphone was not allowed. Allow it in the browser and try again.'); });
  });
  stop.addEventListener('click',function(){
    if(!recorder) return;
    recorder.stop(); recorder=null;
    clearInterval(ticker);
    if(stream){ stream.getTracks().forEach(function(t){ t.stop(); }); stream=null; }
    start.disabled=false; stop.disabled=true;
  });
  stop.disabled=true;
})();
"""


def recorder_page(settings):
    body = ['<h2>Recorder</h2>', tool_tabs(settings, 'recorder'),
            '<section class="aj-card">',
            '<p class="aj-note">Records from the microphone and keeps the file on this device. Nothing is '
            'uploaded, saved on a server or sent anywhere.</p>',
            _status('rec-status'),
            '<p class="aj-tool-readout" id="rec-time">0:00</p>',
            '<button class="aj-btn aj-play" id="rec-start" type="button">Start recording</button>',
            '<button class="aj-btn aj-contact" id="rec-stop" type="button">Stop recording</button>',
            '<audio id="rec-audio" controls hidden></audio>',
            '<a class="aj-btn aj-project-open" id="rec-download" download hidden>Download the recording</a>',
            '</section>']
    return start_page(settings, 'recorder', 'Recorder') + ''.join(body) + finish_page(RECORDER_JS)


# ---------------------------------------------------------------- stopwatch and timer
TIMER_JS = """
(function(){
  var sw=document.getElementById('sw-time'), swStart=document.getElementById('sw-start');
  var swStop=document.getElementById('sw-stop'), swReset=document.getElementById('sw-reset');
  var swStatus=document.getElementById('sw-status');
  var cd=document.getElementById('cd-time'), cdStart=document.getElementById('cd-start');
  var cdStop=document.getElementById('cd-stop'), cdReset=document.getElementById('cd-reset');
  var cdStatus=document.getElementById('cd-status'), cdMin=document.getElementById('cd-minutes');
  var cdSec=document.getElementById('cd-seconds');
  if(!sw||!cd) return;
  function fmt(ms){ var s=Math.floor(ms/1000), cs=Math.floor((ms%1000)/10);
    return Math.floor(s/60)+':'+('0'+(s%60)).slice(-2)+'.'+('0'+cs).slice(-2); }
  var swBase=0, swAt=0, swTick=0, swRunning=false;
  function swShow(){ if(sw) sw.textContent=fmt(swBase+(swRunning?Date.now()-swAt:0)); }
  swStart.addEventListener('click',function(){
    if(swRunning) return;
    swRunning=true; swAt=Date.now(); swStart.disabled=true; swStop.disabled=false;
    swTick=setInterval(swShow,50); swShow();
    if(swStatus) swStatus.textContent='Stopwatch running.';
  });
  swStop.addEventListener('click',function(){
    if(!swRunning) return;
    swBase+=Date.now()-swAt; swRunning=false; clearInterval(swTick);
    swStart.disabled=false; swStop.disabled=true; swShow();
    if(swStatus) swStatus.textContent='Stopped at '+fmt(swBase)+'.';
  });
  swReset.addEventListener('click',function(){
    swBase=0; swRunning=false; clearInterval(swTick); swStart.disabled=false; swStop.disabled=true;
    swShow(); if(swStatus) swStatus.textContent='Stopwatch reset to zero.';
  });
  swStop.disabled=true;
  var cdLeft=0, cdAt=0, cdTick=0, cdRunning=false, beeped=false, audioCtx=null;
  function beep(){
    try{
      audioCtx=audioCtx||new (window.AudioContext||window.webkitAudioContext)();
      var osc=audioCtx.createOscillator(), gain=audioCtx.createGain();
      osc.type='sine'; osc.frequency.value=880; gain.gain.value=0.18;
      osc.connect(gain); gain.connect(audioCtx.destination);
      osc.start(); osc.stop(audioCtx.currentTime+1.2);
      var second=audioCtx.createOscillator(), gain2=audioCtx.createGain();
      second.type='sine'; second.frequency.value=660; gain2.gain.value=0.18;
      second.connect(gain2); gain2.connect(audioCtx.destination);
      second.start(audioCtx.currentTime+1.3); second.stop(audioCtx.currentTime+2.5);
    }catch(e){}
  }
  function cdShow(){ if(cd) cd.textContent=fmt(cdLeft+(cdRunning?-(Date.now()-cdAt):0)); }
  function cdFinish(){
    cdRunning=false; clearInterval(cdTick); cdLeft=0; cdShow();
    cdStart.disabled=false; cdStop.disabled=true;
    beep();
    if(cdStatus) cdStatus.textContent='Time is up.';
  }
  cdStart.addEventListener('click',function(){
    if(cdRunning) return;
    var total=((Number(cdMin&&cdMin.value)||0)*60+(Number(cdSec&&cdSec.value)||0))*1000;
    if(total<=0){ if(cdStatus) cdStatus.textContent='Choose a time first.'; return; }
    cdLeft=total; cdAt=Date.now(); cdRunning=true; beeped=false;
    cdStart.disabled=true; cdStop.disabled=false;
    if(cdStatus) cdStatus.textContent='Counting down from '+fmt(total)+'.';
    cdShow();
    cdTick=setInterval(function(){
      var left=cdLeft-(Date.now()-cdAt);
      if(left<=0){ cdFinish(); return; }
      cdShow();
      var secs=Math.ceil(left/1000);
      if(secs<=5&&secs>0&&cdStatus) cdStatus.textContent=secs+' seconds left.';
    },100);
  });
  cdStop.addEventListener('click',function(){
    if(!cdRunning) return;
    cdLeft=cdLeft-(Date.now()-cdAt); cdRunning=false; clearInterval(cdTick);
    cdStart.disabled=false; cdStop.disabled=true; cdShow();
    if(cdStatus) cdStatus.textContent='Stopped with '+fmt(cdLeft)+' left.';
  });
  cdReset.addEventListener('click',function(){
    cdRunning=false; clearInterval(cdTick); cdLeft=0;
    cdStart.disabled=false; cdStop.disabled=true; cdShow();
    if(cdStatus) cdStatus.textContent='Timer reset.';
  });
  cdStop.disabled=true;
  cdShow(); swShow();
})();
"""


def timer_page(settings):
    body = ['<h2>Stopwatch and timer</h2>', tool_tabs(settings, 'timer'),
            '<section class="aj-card"><h3>Stopwatch</h3>', _status('sw-status'),
            '<p class="aj-tool-readout" id="sw-time">0:00.00</p>',
            '<button class="aj-btn aj-play" id="sw-start" type="button">Start the stopwatch</button>',
            '<button class="aj-btn aj-contact" id="sw-stop" type="button">Stop</button>',
            '<button class="aj-btn" id="sw-reset" type="button">Reset</button>',
            '</section>',
            '<section class="aj-card"><h3>Countdown</h3>', _status('cd-status'),
            '<p class="aj-tool-readout" id="cd-time">0:00.00</p>',
            '<div class="aj-two"><div class="aj-field"><label for="cd-minutes">Minutes</label>'
            '<input id="cd-minutes" type="number" inputmode="numeric" min="0" max="180" value="1"></div>'
            '<div class="aj-field"><label for="cd-seconds">Seconds</label>'
            '<input id="cd-seconds" type="number" inputmode="numeric" min="0" max="59" value="0"></div></div>',
            '<button class="aj-btn aj-play" id="cd-start" type="button">Start the countdown</button>',
            '<button class="aj-btn aj-contact" id="cd-stop" type="button">Stop</button>',
            '<button class="aj-btn" id="cd-reset" type="button">Reset</button>',
            '</section>']
    return start_page(settings, 'timer', 'Stopwatch and timer') + ''.join(body) + finish_page(TIMER_JS)


# ---------------------------------------------------------------- word counter
WORDS_JS = """
(function(){
  var box=document.getElementById('words-text'), words=document.getElementById('words-count');
  var chars=document.getElementById('words-chars'), charsNs=document.getElementById('words-chars-ns');
  var read=document.getElementById('words-read'), status=document.getElementById('words-status');
  if(!box) return;
  function update(){
    var text=box.value||'';
    var list=text.trim()?text.trim().split(/\\s+/):[];
    var w=list.length, c=text.length, ns=text.replace(/\\s/g,'').length;
    var mins=w/200;
    var time = w===0 ? '0 seconds' : (mins<1 ? Math.max(1,Math.round(mins*60))+' seconds' : (Math.round(mins*10)/10)+' minutes');
    if(words) words.textContent=w;
    if(chars) chars.textContent=c;
    if(charsNs) charsNs.textContent=ns;
    if(read) read.textContent=time;
    if(status) status.textContent=w+(w===1?' word, ':' words, ')+c+(c===1?' character':' characters')+', about '+time+' of reading.';
  }
  box.addEventListener('input',update);
  update();
})();
"""


def words_page(settings):
    body = ['<h2>Word counter</h2>', tool_tabs(settings, 'words'),
            '<section class="aj-card">',
            '<div class="aj-field"><label for="words-text">Your text</label>'
            '<textarea id="words-text" rows="8" placeholder="Paste or type text here."></textarea></div>',
            _status('words-status'),
            '<dl class="aj-stats"><div><dt>Words</dt><dd id="words-count">0</dd></div>'
            '<div><dt>Characters</dt><dd id="words-chars">0</dd></div>'
            '<div><dt>Characters without spaces</dt><dd id="words-chars-ns">0</dd></div>'
            '<div><dt>Reading time</dt><dd id="words-read">0 seconds</dd></div></dl>',
            '</section>']
    return start_page(settings, 'words', 'Word counter') + ''.join(body) + finish_page(WORDS_JS)


# ---------------------------------------------------------------- password generator
PASSWORD_JS = """
(function(){
  var length=document.getElementById('pw-length'), upper=document.getElementById('pw-upper');
  var lower=document.getElementById('pw-lower'), digits=document.getElementById('pw-digits');
  var symbols=document.getElementById('pw-symbols'), out=document.getElementById('pw-value');
  var make=document.getElementById('pw-make'), copy=document.getElementById('pw-copy');
  var status=document.getElementById('pw-status');
  if(!make) return;
  function show(t){ if(status) status.textContent=t; }
  function pick(set){ var a=new Uint32Array(1); crypto.getRandomValues(a); return set[a[0]%set.length]; }
  make.addEventListener('click',function(){
    var sets='';
    if(upper.checked) sets+='ABCDEFGHJKLMNPQRSTUVWXYZ';
    if(lower.checked) sets+='abcdefghijkmnopqrstuvwxyz';
    if(digits.checked) sets+='23456789';
    if(symbols.checked) sets+='!@#$%^&*-_=+?';
    if(!sets){ show('Choose at least one kind of character.'); return; }
    var n=Math.max(8, Math.min(64, Number(length.value)||16));
    var chars=[];
    if(upper.checked) chars.push(pick('ABCDEFGHJKLMNPQRSTUVWXYZ'));
    if(lower.checked) chars.push(pick('abcdefghijkmnopqrstuvwxyz'));
    if(digits.checked) chars.push(pick('23456789'));
    if(symbols.checked) chars.push(pick('!@#$%^&*-_=+?'));
    while(chars.length<n){ chars.push(pick(sets)); }
    for(var i=chars.length-1;i>0;i--){ var j=Math.floor(Math.random()*(i+1)); var t=chars[i]; chars[i]=chars[j]; chars[j]=t; }
    out.value=chars.join('');
    show('New password with '+n+' characters. It is not saved anywhere.');
  });
  copy.addEventListener('click',function(){
    if(!out.value){ show('Make a password first.'); return; }
    function fallback(){
      out.select(); out.setSelectionRange(0,999);
      try{ document.execCommand('copy'); show('Password copied.'); }
      catch(e){ show('Could not copy. Select the password and copy it yourself.'); }
    }
    if(navigator.clipboard&&navigator.clipboard.writeText){
      navigator.clipboard.writeText(out.value).then(function(){ show('Password copied.'); }, fallback);
    } else { fallback(); }
  });
})();
"""


def password_page(settings):
    body = ['<h2>Password generator</h2>', tool_tabs(settings, 'password'),
            '<section class="aj-card">',
            '<p class="aj-note">Made in the browser. Nothing is sent anywhere and nothing is saved.</p>',
            _status('pw-status'),
            '<div class="aj-field"><label for="pw-length">Length</label>'
            '<input id="pw-length" type="number" inputmode="numeric" min="8" max="64" value="16"></div>',
            '<div class="aj-field"><label><input id="pw-upper" type="checkbox" checked> Capital letters</label>'
            '<label><input id="pw-lower" type="checkbox" checked> Small letters</label>'
            '<label><input id="pw-digits" type="checkbox" checked> Numbers</label>'
            '<label><input id="pw-symbols" type="checkbox" checked> Symbols</label></div>',
            '<div class="aj-field"><label for="pw-value">Password</label>'
            '<input id="pw-value" type="text" readonly></div>',
            '<button class="aj-btn aj-play" id="pw-make" type="button">Make a password</button>',
            '<button class="aj-btn aj-contact" id="pw-copy" type="button">Copy the password</button>',
            '</section>']
    return start_page(settings, 'password', 'Password generator') + ''.join(body) + finish_page(PASSWORD_JS)
# QR code generator, written from scratch so the page needs no library and no network.
# Byte mode, error correction level M, versions 1 to 10 (about 200 characters).
QR_JS = """
(function(){
  var EXP=[], LOG=[];
  (function(){var x=1,i;for(i=0;i<255;i++){EXP[i]=x;LOG[x]=i;x<<=1;if(x&0x100)x^=0x11D;}for(i=255;i<512;i++)EXP[i]=EXP[i-255];})();
  function mul(a,b){return (a===0||b===0)?0:EXP[LOG[a]+LOG[b]];}
  function genPoly(n){var p=[1],i,j;for(i=0;i<n;i++){var a=EXP[i],q=p.concat([0]);
    for(j=0;j<p.length;j++){q[j+1]^=mul(p[j],a);}p=q;}return p;}
  function rsEc(data,n){var gen=genPoly(n),res=data.concat(new Array(n).fill(0)),i,j;
    for(i=0;i<data.length;i++){var f=res[i];if(f!==0){for(j=0;j<gen.length;j++){res[i+j]^=mul(gen[j],f);}}}
    return res.slice(data.length);}
  var CAP=[0,16,28,44,64,86,108,124,154,182,216];
  var ECS=[null,[10,[[1,16]]],[16,[[1,28]]],[26,[[1,44]]],[18,[[2,32]]],[24,[[2,43]]],[16,[[4,27]]],
           [18,[[4,31]]],[22,[[2,38],[2,39]]],[22,[[3,36],[2,37]]],[26,[[4,43],[1,44]]]];
  var ALIGN=[null,[],[6,18],[6,22],[6,26],[6,30],[6,34],[6,22,38],[6,24,42],[6,26,46],[6,28,50]];
  function maskFn(m,r,c){
    switch(m){
      case 0:return (r+c)%2===0; case 1:return r%2===0; case 2:return c%3===0;
      case 3:return (r+c)%3===0; case 4:return (Math.floor(r/2)+Math.floor(c/3))%2===0;
      case 5:return ((r*c)%2)+((r*c)%3)===0; case 6:return (((r*c)%2)+((r*c)%3))%2===0;
      default:return (((r+c)%2)+((r*c)%3))%2===0;
    }
  }
  function formatBits(mask){
    var data=(0<<3)|mask, rem=data<<10, i;
    for(i=14;i>=10;i--){ if((rem>>i)&1){ rem^=0x537<<(i-10); } }
    return ((data<<10)|rem)^0x5412;
  }
  function versionBits(version){
    var rem=version<<12, i;
    for(i=17;i>=12;i--){ if((rem>>i)&1){ rem^=0x1F25<<(i-12); } }
    return (version<<12)|rem;
  }
  function encode(text){
    var bytes=new TextEncoder().encode(text), v=0, i;
    for(i=1;i<=10;i++){ var header=(i<10?12:20); if(header+bytes.length*8<=CAP[i]*8){ v=i; break; } }
    if(!v) return null;
    var bits=[];
    function push(val,len){ for(var k=len-1;k>=0;k--){ bits.push((val>>k)&1); } }
    push(4,4); push(bytes.length, v<10?8:16);
    for(i=0;i<bytes.length;i++){ push(bytes[i],8); }
    var capBits=CAP[v]*8;
    for(i=0;i<4&&bits.length<capBits;i++){ bits.push(0); }
    while(bits.length%8){ bits.push(0); }
    var data=[];
    for(i=0;i<bits.length;i+=8){ var b=0; for(var k=0;k<8;k++){ b=(b<<1)|bits[i+k]; } data.push(b); }
    var pad=[0xEC,0x11], p=0;
    while(data.length<CAP[v]){ data.push(pad[p%2]); p++; }
    var spec=ECS[v][0], groups=ECS[v][1], blocks=[], idx=0;
    for(i=0;i<groups.length;i++){ for(var c=0;c<groups[i][0];c++){ var d=data.slice(idx, idx+groups[i][1]); idx+=groups[i][1]; blocks.push({d:d, e:rsEc(d,spec)}); } }
    var maxD=0; for(i=0;i<blocks.length;i++){ if(blocks[i].d.length>maxD) maxD=blocks[i].d.length; }
    var out=[];
    for(i=0;i<maxD;i++){ for(var k2=0;k2<blocks.length;k2++){ if(i<blocks[k2].d.length) out.push(blocks[k2].d[i]); } }
    for(i=0;i<spec;i++){ for(k2=0;k2<blocks.length;k2++){ out.push(blocks[k2].e[i]); } }
    return {version:v, codewords:out};
  }
  function build(version, codewords, mask){
    var size=version*4+17, m=[], res=[], r, c, i, j;
    for(r=0;r<size;r++){ m.push(new Array(size).fill(0)); res.push(new Array(size).fill(false)); }
    function set(rr,cc,v){ if(rr>=0&&rr<size&&cc>=0&&cc<size){ m[rr][cc]=v?1:0; res[rr][cc]=true; } }
    var corners=[[0,0],[0,size-7],[size-7,0]];
    for(var p=0;p<3;p++){
      var pr=corners[p][0], pc=corners[p][1];
      for(r=-1;r<=7;r++){ for(c=-1;c<=7;c++){
        var on=(r>=0&&r<=6&&(c===0||c===6))||(c>=0&&c<=6&&(r===0||r===6))||(r>=2&&r<=4&&c>=2&&c<=4);
        set(pr+r, pc+c, on);
      } }
    }
    for(i=8;i<size-8;i++){ set(6,i,i%2===0); set(i,6,i%2===0); }
    var al=ALIGN[version];
    for(i=0;i<al.length;i++){ for(j=0;j<al.length;j++){
      var ar=al[i], ac=al[j];
      if((ar===6&&ac===6)||(ar===6&&ac===size-7)||(ar===size-7&&ac===6)) continue;
      for(r=-2;r<=2;r++){ for(c=-2;c<=2;c++){ set(ar+r, ac+c, Math.max(Math.abs(r),Math.abs(c))!==1); } }
    } }
    set(size-8, 8, 1);
    for(i=0;i<9;i++){ res[8][i]=true; res[i][8]=true; }
    for(i=0;i<8;i++){ res[8][size-1-i]=true; res[size-1-i][8]=true; }
    if(version>=7){ for(i=0;i<6;i++){ for(j=0;j<3;j++){ res[i][size-11+j]=true; res[size-11+j][i]=true; } } }
    var bitIndex=0, total=codewords.length*8, upward=true;
    function nextBit(){ var v=0; if(bitIndex<total){ v=(codewords[bitIndex>>3]>>(7-(bitIndex&7)))&1; } bitIndex++; return v; }
    for(var col=size-1; col>0; col-=2){
      if(col===6) col--;
      for(var row=0; row<size; row++){
        var rr = upward ? size-1-row : row;
        for(var k=0;k<2;k++){
          var cc=col-k;
          if(res[rr][cc]) continue;
          var v2=nextBit();
          if(maskFn(mask, rr, cc)) v2^=1;
          m[rr][cc]=v2;
        }
      }
      upward=!upward;
    }
    var fb=formatBits(mask);
    function bit(n){ return (fb>>n)&1; }
    // Copy 1, around the top-left finder: bits 14..9 then 8, 7, 6, then 5..0.
    for(i=0;i<6;i++){ m[8][i]=bit(14-i); }
    m[8][7]=bit(8); m[8][8]=bit(7); m[7][8]=bit(6);
    for(i=0;i<6;i++){ m[5-i][8]=bit(5-i); }
    // Copy 2: bits 0..7 along row 8 from the right edge, bits 8..14 down column 8.
    for(i=0;i<8;i++){ m[8][size-1-i]=bit(i); }
    for(i=8;i<15;i++){ m[size-15+i][8]=bit(i); }
    if(version>=7){
      var vb=versionBits(version);
      for(i=0;i<18;i++){
        var b3=(vb>>i)&1, r3=Math.floor(i/3), c3=i%3;
        m[size-11+c3][r3]=b3;
        m[r3][size-11+c3]=b3;
      }
    }
    return m;
  }
  function penalty(m){
    var size=m.length, score=0, r, c, i;
    for(r=0;r<size;r++){
      var run=1;
      for(c=1;c<size;c++){ if(m[r][c]===m[r][c-1]) run++; else { if(run>=5) score+=3+(run-5); run=1; } }
      if(run>=5) score+=3+(run-5);
    }
    for(c=0;c<size;c++){
      var run2=1;
      for(r=1;r<size;r++){ if(m[r][c]===m[r-1][c]) run2++; else { if(run2>=5) score+=3+(run2-5); run2=1; } }
      if(run2>=5) score+=3+(run2-5);
    }
    for(r=0;r<size-1;r++){ for(c=0;c<size-1;c++){
      var v=m[r][c];
      if(v===m[r][c+1]&&v===m[r+1][c]&&v===m[r+1][c+1]) score+=3;
    } }
    var pat=[1,0,1,1,1,0,1,0,0,0,0], pat2=[0,0,0,0,1,0,1,1,1,0,1];
    function match(get,len,pos,pattern){
      for(var k=0;k<11;k++){ if(get(pos+k)!==pattern[k]) return false; } return true;
    }
    for(r=0;r<size;r++){
      for(c=0;c<=size-11;c++){
        var rowGet=function(x){ return m[r][x]; };
        if(match(rowGet,size,c,pat)||match(rowGet,size,c,pat2)) score+=40;
      }
    }
    for(c=0;c<size;c++){
      for(r=0;r<=size-11;r++){
        var colGet=function(x){ return m[x][c]; };
        if(match(colGet,size,r,pat)||match(colGet,size,r,pat2)) score+=40;
      }
    }
    var dark=0;
    for(r=0;r<size;r++){ for(c=0;c<size;c++){ if(m[r][c]) dark++; } }
    var pct=dark*100/(size*size);
    score+=10*Math.floor(Math.abs(pct-50)/5);
    return score;
  }
  function matrix(text){
    var enc=encode(text);
    if(!enc) return null;
    var best=null, bestScore=Infinity;
    for(var mask=0;mask<8;mask++){
      var m=build(enc.version, enc.codewords, mask), s=penalty(m);
      if(s<bestScore){ bestScore=s; best=m; }
    }
    return best;
  }
  function draw(m, canvas){
    var size=m.length, quiet=4, scale=Math.max(2, Math.floor(360/(size+quiet*2)));
    var px=(size+quiet*2)*scale;
    canvas.width=px; canvas.height=px;
    var ctx=canvas.getContext('2d');
    ctx.fillStyle='#FFFFFF'; ctx.fillRect(0,0,px,px);
    ctx.fillStyle='#000000';
    for(var r=0;r<size;r++){ for(var c=0;c<size;c++){ if(m[r][c]) ctx.fillRect((c+quiet)*scale,(r+quiet)*scale,scale,scale); } }
  }
  window.AJQR={matrix:matrix, draw:draw};
})();
(function(){
  var text=document.getElementById('qr-text'), make=document.getElementById('qr-make');
  var canvas=document.getElementById('qr-canvas'), status=document.getElementById('qr-status');
  var link=document.getElementById('qr-download'), wrap=document.getElementById('qr-wrap');
  if(!make) return;
  function show(t){ if(status) status.textContent=t; }
  function makeCode(){
    var value=(text.value||'').trim();
    if(!value){ show('Type some text or a link first.'); return; }
    var m=window.AJQR.matrix(value);
    if(!m){ show('That text is too long for this generator. Try a shorter link.'); return; }
    window.AJQR.draw(m, canvas);
    wrap.hidden=false;
    if(link){ link.href=canvas.toDataURL('image/png'); link.download='aj-qr-code.png'; }
    show('QR code ready for '+value.length+' characters. Point a camera at it to check it.');
  }
  make.addEventListener('click',makeCode);
  text.addEventListener('keydown',function(event){ if(event.key==='Enter'&&!event.shiftKey){ event.preventDefault(); makeCode(); } });
})();
"""


def qr_page(settings):
    body = ['<h2>QR code generator</h2>', tool_tabs(settings, 'qr'),
            '<section class="aj-card">',
            '<p class="aj-note">Made in the browser. The text you type is not sent anywhere.</p>',
            _status('qr-status'),
            '<div class="aj-field"><label for="qr-text">Text or link</label>'
            '<textarea id="qr-text" rows="3" placeholder="Type a link or any text."></textarea></div>',
            '<button class="aj-btn aj-play" id="qr-make" type="button">Make the QR code</button>',
            '<div id="qr-wrap" hidden><canvas id="qr-canvas" class="aj-qr" role="img" '
            'aria-label="QR code for the text you typed"></canvas>'
            '<a class="aj-btn aj-project-open" id="qr-download" download hidden>Download the QR code</a></div>',
            '</section>']
    return start_page(settings, 'qr', 'QR code generator') + ''.join(body) + finish_page(QR_JS)
# Wave 2 tools. Two of them are pure arithmetic in the browser. Speech to text uses the
# browser's own engine, which in Chrome means the audio goes to the browser's speech
# service, so the page says that plainly.

# ---------------------------------------------------------------- unit converter
CONVERT_JS = """
(function(){
  var cat=document.getElementById('cv-category'), from=document.getElementById('cv-from');
  var to=document.getElementById('cv-to'), input=document.getElementById('cv-value');
  var out=document.getElementById('cv-result'), status=document.getElementById('cv-status');
  if(!cat) return;
  var UNITS={
    length:{name:'Length', units:{mm:['Millimetres',0.001],cm:['Centimetres',0.01],m:['Metres',1],
      km:['Kilometres',1000],inch:['Inches',0.0254],ft:['Feet',0.3048],yard:['Yards',0.9144],
      mile:['Miles',1609.344],nautical:['Nautical miles',1852]}},
    weight:{name:'Weight', units:{mg:['Milligrams',0.000001],g:['Grams',0.001],kg:['Kilograms',1],
      tonne:['Tonnes',1000],ounce:['Ounces',0.028349523125],pound:['Pounds',0.45359237],
      stone:['Stone',6.35029318]}},
    volume:{name:'Volume', units:{ml:['Millilitres',0.001],litre:['Litres',1],
      cup:['Cups (240 ml)',0.24],pint:['Pints (UK)',0.56826125],gallon:['Gallons (US)',3.785411784],
      tbsp:['Tablespoons',0.015],tsp:['Teaspoons',0.005]}},
    area:{name:'Area', units:{sqm:['Square metres',1],sqft:['Square feet',0.09290304],
      sqkm:['Square kilometres',1000000],acre:['Acres',4046.8564224],hectare:['Hectares',10000],
      sqmile:['Square miles',2589988.110336]}},
    speed:{name:'Speed', units:{ms:['Metres per second',1],kmh:['Kilometres per hour',0.277777778],
      mph:['Miles per hour',0.44704],knot:['Knots',0.514444444]}},
    time:{name:'Time', units:{sec:['Seconds',1],min:['Minutes',60],hour:['Hours',3600],
      day:['Days',86400],week:['Weeks',604800]}},
    data:{name:'Data', units:{byte:['Bytes',1],kb:['Kilobytes',1000],mb:['Megabytes',1000000],
      gb:['Gigabytes',1000000000],kib:['Kibibytes',1024],mib:['Mebibytes',1048576],gib:['Gibibytes',1073741824]}},
    temperature:{name:'Temperature', units:{c:['Celsius',1],f:['Fahrenheit',1],k:['Kelvin',1]}}
  };
  function unitsFor(key){ var u=UNITS[key].units, list=[]; for(var k in u){ list.push([k,u[k][0]]); } return list; }
  function fill(select, key, chosen){
    select.innerHTML='';
    unitsFor(key).forEach(function(pair){
      var o=document.createElement('option'); o.value=pair[0]; o.textContent=pair[1];
      if(pair[0]===chosen) o.selected=true;
      select.appendChild(o);
    });
  }
  function temp(v, fromU, toU){
    var c = fromU==='c'?v:(fromU==='f'?(v-32)*5/9:v-273.15);
    if(toU==='c') return c;
    if(toU==='f') return c*9/5+32;
    return c+273.15;
  }
  function update(){
    var key=cat.value, units=UNITS[key].units;
    var raw=(input.value||'').replace(',','.').trim();
    var value=Number(raw);
    if(raw===''||isNaN(value)){ out.textContent='-'; if(status) status.textContent='Type a number to convert.'; return; }
    var result;
    if(key==='temperature'){ result=temp(value, from.value, to.value); }
    else { result=value*units[from.value][1]/units[to.value][1]; }
    var rounded=Math.abs(result)>=1000?result.toFixed(2):(Math.abs(result)>=1?result.toFixed(4):result.toPrecision(6));
    rounded=String(Number(rounded));
    out.textContent=rounded;
    if(status) status.textContent=value+' '+units[from.value][0].toLowerCase()+' is '+rounded+' '+units[to.value][0].toLowerCase()+'.';
  }
  cat.addEventListener('change',function(){
    fill(from, cat.value); fill(to, cat.value);
    if(UNITS[cat.value].units.m) { from.value='m'; to.value='ft'; }
    update();
  });
  from.addEventListener('change',update); to.addEventListener('change',update); input.addEventListener('input',update);
  fill(from,'length','m'); fill(to,'length','ft');
  update();
})();
"""


def converter_page(settings):
    body = ['<h2>Unit converter</h2>', tool_tabs(settings, 'convert'),
            '<section class="aj-card">',
            _status('cv-status'),
            '<div class="aj-field"><label for="cv-category">What to convert</label>'
            '<select id="cv-category"><option value="length">Length</option><option value="weight">Weight</option>'
            '<option value="volume">Volume</option><option value="area">Area</option><option value="speed">Speed</option>'
            '<option value="time">Time</option><option value="data">Data</option>'
            '<option value="temperature">Temperature</option></select></div>',
            '<div class="aj-field"><label for="cv-value">Amount</label>'
            '<input id="cv-value" type="text" inputmode="decimal" value="1"></div>',
            '<div class="aj-two"><div class="aj-field"><label for="cv-from">From</label><select id="cv-from"></select></div>'
            '<div class="aj-field"><label for="cv-to">To</label><select id="cv-to"></select></div></div>',
            '<p class="aj-tool-readout" id="cv-result">-</p>',
            '<p class="aj-tool-sub">The answer</p>',
            '</section>']
    return start_page(settings, 'convert', 'Unit converter') + ''.join(body) + finish_page(CONVERT_JS)


# ---------------------------------------------------------------- colour contrast
CONTRAST_JS = """
(function(){
  var fg=document.getElementById('cc-fg'), bg=document.getElementById('cc-bg');
  var fgText=document.getElementById('cc-fg-text'), bgText=document.getElementById('cc-bg-text');
  var ratioEl=document.getElementById('cc-ratio'), status=document.getElementById('cc-status');
  var sample=document.getElementById('cc-sample'), normal=document.getElementById('cc-normal');
  var large=document.getElementById('cc-large'), boxes=document.getElementById('cc-boxes');
  if(!fg) return;
  function clean(value){ var v=(value||'').trim().replace('#',''); if(/^[0-9a-fA-F]{3}$/.test(v)){ v=v[0]+v[0]+v[1]+v[1]+v[2]+v[2]; } return /^[0-9a-fA-F]{6}$/.test(v)?('#'+v.toLowerCase()):null; }
  function channel(c){ c=c/255; return c<=0.03928?c/12.92:Math.pow((c+0.055)/1.055,2.4); }
  function luminance(hex){
    var r=parseInt(hex.substr(1,2),16), g=parseInt(hex.substr(3,2),16), b=parseInt(hex.substr(5,2),16);
    return 0.2126*channel(r)+0.7152*channel(g)+0.0722*channel(b);
  }
  function ratio(a,b){ var l1=luminance(a), l2=luminance(b); var hi=Math.max(l1,l2), lo=Math.min(l1,l2); return (hi+0.05)/(lo+0.05); }
  function update(){
    var a=clean(fgText.value)||clean(fg.value), b=clean(bgText.value)||clean(bg.value);
    if(!a||!b){ if(status) status.textContent='Enter two colours as six digit hex, like 1A1A1A.'; return; }
    fg.value=a; bg.value=b; fgText.value=a; bgText.value=b;
    var r=Math.round(ratio(a,b)*100)/100;
    if(ratioEl) ratioEl.textContent=r.toFixed(2);
    if(sample){ sample.style.color=a; sample.style.background=b; }
    if(normal) normal.textContent = r>=7 ? 'Normal text: passes AAA' : (r>=4.5 ? 'Normal text: passes AA, fails AAA' : 'Normal text: fails AA');
    if(large) large.textContent = r>=4.5 ? 'Large text: passes AAA' : (r>=3 ? 'Large text: passes AA, fails AAA' : 'Large text: fails AA');
    if(boxes){ boxes.style.color=a; boxes.style.background=b; }
    if(status) status.textContent='Contrast ratio '+r.toFixed(2)+' to 1. '+normal.textContent.replace('Normal text: ','')+'.';
  }
  fg.addEventListener('input',function(){ fgText.value=fg.value; update(); });
  bg.addEventListener('input',function(){ bgText.value=bg.value; update(); });
  fgText.addEventListener('input',function(){ var v=clean(fgText.value); if(v){ fg.value=v; } update(); });
  bgText.addEventListener('input',function(){ var v=clean(bgText.value); if(v){ bg.value=v; } update(); });
  update();
})();
"""


def contrast_page(settings):
    body = ['<h2>Colour contrast checker</h2>', tool_tabs(settings, 'contrast'),
            '<section class="aj-card">',
            _status('cc-status'),
            '<div class="aj-two"><div class="aj-field"><label for="cc-fg">Text colour</label>'
            '<input id="cc-fg" type="color" value="#ffffff">'
            '<input id="cc-fg-text" type="text" value="#ffffff" aria-label="Text colour as hex"></div>'
            '<div class="aj-field"><label for="cc-bg">Background colour</label>'
            '<input id="cc-bg" type="color" value="#000000">'
            '<input id="cc-bg-text" type="text" value="#000000" aria-label="Background colour as hex"></div></div>',
            '<p class="aj-tool-readout" id="cc-ratio">21.00</p>',
            '<p class="aj-tool-sub">Contrast ratio to 1</p>',
            '<p class="aj-note" id="cc-normal"></p>',
            '<p class="aj-note" id="cc-large"></p>',
            '<div class="aj-cc-boxes" id="cc-boxes"><p id="cc-sample">Small text looks like this.</p>'
            '<p class="aj-cc-large">Large text looks like this.</p></div>',
            '<p class="aj-note">WCAG asks for 4.5 to 1 for normal text and 3 to 1 for large text. '
            'AAA asks for 7 to 1 and 4.5 to 1.</p>',
            '</section>']
    return start_page(settings, 'contrast', 'Colour contrast checker') + ''.join(body) + finish_page(CONTRAST_JS)


# ---------------------------------------------------------------- speech to text
SPEECH_JS = """
(function(){
  var start=document.getElementById('stt-start'), stop=document.getElementById('stt-stop');
  var status=document.getElementById('stt-status'), text=document.getElementById('stt-text');
  var lang=document.getElementById('stt-lang'), copy=document.getElementById('stt-copy');
  var clear=document.getElementById('stt-clear');
  if(!start) return;
  var Engine=window.SpeechRecognition||window.webkitSpeechRecognition, rec=null, listening=false;
  function show(t){ if(status) status.textContent=t; }
  if(!Engine){
    start.disabled=true;
    show('This browser cannot turn speech into text. Chrome and Edge can; Firefox and Safari usually cannot.');
    return;
  }
  start.addEventListener('click',function(){
    if(listening) return;
    try{ rec=new Engine(); }catch(e){ show('This browser could not start speech to text.'); return; }
    rec.lang=lang.value; rec.continuous=true; rec.interimResults=true;
    var finalText=(text.value?text.value+' ':'');
    var watchdog=setTimeout(function(){
      if(!listening){ start.disabled=false; stop.disabled=true;
        show('Speech to text did not start. Check the internet connection and try again.'); }
    },6000);
    rec.onstart=function(){ clearTimeout(watchdog); listening=true; start.disabled=true; stop.disabled=false; show('Listening. Speak normally.'); };
    rec.onresult=function(event){
      var interim='';
      for(var i=event.resultIndex;i<event.results.length;i++){
        var piece=event.results[i][0].transcript;
        if(event.results[i].isFinal){ finalText+=piece+' '; } else { interim+=piece; }
      }
      text.value=(finalText+interim).replace(/\\s+/g,' ').trim();
      if(interim) show('Hearing: '+interim);
    };
    rec.onerror=function(event){
      clearTimeout(watchdog);
      var reason=event.error==='not-allowed'?'The microphone was not allowed. Allow it in the browser and try again.'
        :(event.error==='no-speech'?'Nothing was heard. Try again and speak a little louder.'
        :(event.error==='network'?'The browser could not reach its speech service. Check the internet connection.'
        :(event.error==='audio-capture'?'No microphone was found.'
        :'Speech to text stopped: '+event.error+'.')));
      show(reason);
    };
    rec.onend=function(){ clearTimeout(watchdog); listening=false; start.disabled=false; stop.disabled=true;
      show('Stopped. Your words are in the box below; nothing was sent to this site.'); };
    try{ rec.start(); }catch(e){ show('Speech to text is already starting.'); }
  });
  stop.addEventListener('click',function(){ if(rec&&listening){ rec.stop(); } });
  copy.addEventListener('click',function(){
    if(!text.value){ show('There is no text to copy yet.'); return; }
    function fallback(){ text.select(); try{ document.execCommand('copy'); show('Text copied.'); }catch(e){ show('Select the text and copy it yourself.'); } }
    if(navigator.clipboard&&navigator.clipboard.writeText){ navigator.clipboard.writeText(text.value).then(function(){ show('Text copied.'); }, fallback); } else { fallback(); }
  });
  clear.addEventListener('click',function(){ text.value=''; show('Cleared.'); });
  stop.disabled=true;
})();
"""


def speech_to_text_page(settings):
    body = ['<h2>Speech to text</h2>', tool_tabs(settings, 'dictate'),
            '<section class="aj-card">',
            '<p class="aj-note">Uses the speech engine built into your browser. In Chrome that means the audio '
            'goes to the browser\'s own speech service, not to this site; this site keeps none of it.</p>',
            _status('stt-status'),
            '<div class="aj-field"><label for="stt-lang">Language you will speak</label>'
            '<select id="stt-lang"><option value="en-IN">English (India)</option><option value="ml-IN">Malayalam</option>'
            '<option value="hi-IN">Hindi</option><option value="ta-IN">Tamil</option><option value="te-IN">Telugu</option>'
            '<option value="kn-IN">Kannada</option><option value="en-US">English (United States)</option></select></div>',
            '<button class="aj-btn aj-play" id="stt-start" type="button">Start listening</button>',
            '<button class="aj-btn aj-contact" id="stt-stop" type="button">Stop listening</button>',
            '<div class="aj-field"><label for="stt-text">Your words</label>'
            '<textarea id="stt-text" rows="6" placeholder="Your speech appears here. You can also type in this box."></textarea></div>',
            '<button class="aj-btn aj-project-open" id="stt-copy" type="button">Copy the text</button>',
            '<button class="aj-btn" id="stt-clear" type="button">Clear the text</button>',
            '</section>']
    return start_page(settings, 'dictate', 'Speech to text') + ''.join(body) + finish_page(SPEECH_JS)


ADMIN_JS = """
(function(){
  var btn=document.getElementById('aj-copy');
  if(!btn){return;}
  btn.addEventListener('click',function(){
    var src=document.getElementById('aj-settings-line');
    var out=document.getElementById('aj-copy-status');
    if(!src){return;}
    var value=src.textContent;
    function done(){if(out){out.textContent='Copied. Paste it into Vercel as APP_SETTINGS.';}}
    if(navigator.clipboard&&navigator.clipboard.writeText){
      navigator.clipboard.writeText(value).then(done,function(){if(out){out.textContent='Select the text below and copy it.';}});
    }else if(out){out.textContent='Select the text below and copy it.';}
  });
})();
"""

SITE_FIELDS = ["closed_message", "banner_text"]
COLOUR_FIELDS = ["play_color", "download_color"]
LIMIT_FIELDS = ["daily_cap"]
CONTACT_FIELDS = ["feedback_number"]
DONATE_FIELDS = ["donate_label", "donate_note", "donate_url"]
SELECT_FIELDS = ["default_language", "default_voice"]


ADMIN_LOGIN_INTRO = (
    'This page controls the AJ Library website. It is for the owner alone.',
    'Enter the admin password to change what visitors see, the text on the pages, the colours and the '
    'daily limit.',
)


def admin_login_page(error=""):
    """The admin login screen: the name, what the page is for, one password field, one Login button."""
    parts = [_head("Admin - " + APP_TITLE, "admin", "", noindex=True),
             '<body>\n<div class="aj-wrap">\n<main>\n']
    parts.append('<h1 class="aj-admin-title">Developer Ajeesh</h1>')
    parts.append('<div class="aj-home-copy">'
                 + ''.join('<p>' + esc(line) + '</p>' for line in ADMIN_LOGIN_INTRO) + '</div>')
    if error:
        parts.append('<div class="aj-status" data-kind="error" role="alert">' + esc(error) + '</div>\n')
    parts.append(
        '<form method="post" action="/admin/login">\n'
        '<div class="aj-field">\n'
        '<label for="pw">Password</label>\n'
        '<input id="pw" name="password" type="password" autocomplete="current-password" required>\n'
        '</div>\n'
        '<button class="aj-btn aj-request" type="submit">Login</button>\n'
        '</form>\n'
        '</main>\n</div>\n</body>\n</html>\n'
    )
    return ''.join(parts)


def _text_field(key, settings, input_type="text"):
    label = dict(TEXT_KEYS).get(key, key)
    hint = TEXT_HINTS.get(key, "")
    value = "" if input_type == "password" else esc(settings.get(key, ""))
    parts = ['<div class="aj-field">\n<label for="f-' + key + '">' + esc(label) + "</label>\n"]
    if key in ("closed_message", "banner_text"):
        parts.append(
            '<textarea id="f-' + key + '" name="' + key + '" rows="2" class="aj-short">' + value + "</textarea>\n"
        )
    else:
        parts.append(
            '<input type="' + input_type + '" id="f-' + key + '" name="' + key + '" value="' + value
            + '" autocomplete="off" inputmode="' + ("numeric" if key == "daily_cap" else "text") + '">\n'
        )
    if hint:
        parts.append('<p class="aj-hint">' + esc(hint) + "</p>\n")
    parts.append("</div>\n")
    return "".join(parts)


def _switch_row(key, label, settings):
    checked = " checked" if settings.get(key) else ""
    return (
        '<div class="aj-switch"><input type="checkbox" id="sw-' + key + '" name="' + key + '" value="1"' + checked + ">\n"
        '<label for="sw-' + key + '">' + esc(label) + "</label></div>\n"
    )


def admin_settings_page(settings, saved=False, write_ok=True):
    usage = read_usage()
    parts = [_head("Admin - " + APP_TITLE, "admin", "", noindex=True), '<body>\n<div class="aj-top"></div>\n'
             '<a class="aj-skip" href="#aj-settings-start">Skip to the settings</a>\n<div class="aj-wrap">\n']
    parts.append(AVATAR_MINI_HTML + _nav(load_settings(), "admin"))
    parts.append('<h1>AJ Library</h1>' + USERS_LINE + '<p class="aj-byline">Developed by Ajeesh</p>'
             '<script>' + USERS_JS + '</script><main><h2>Admin</h2>')
    parts.append('<p class="aj-lead">Change what visitors see, the text on the page, the colours, and the daily limit.</p>\n')

    if saved:
        if write_ok:
            parts.append(
                '<div class="aj-saved" role="status" aria-live="polite">Saved. These settings apply to this instance.</div>\n'
            )
        else:
            parts.append(
                '<div class="aj-warn" role="alert">Could not save your changes. Please try again.</div>\n'
            )

    parts.append('<form method="post" action="/admin/save">\n')
    parts.append('<span id="aj-settings-start" tabindex="-1"></span>\n')

    # Site
    parts.append('<div class="aj-card">\n<h2>Site</h2>\n')
    parts.append(_switch_row("site_open", "Site is open", settings))
    parts.append(_switch_row("show_banner", "Announcement banner", settings))
    for key in SITE_FIELDS:
        parts.append(_text_field(key, settings))
    parts.append("</div>\n")

    # What visitors see
    parts.append('<div class="aj-card">\n<h2>What visitors see</h2>\n')
    for key, label in SWITCH_GROUPS[1][1]:
        parts.append(_switch_row(key, label, settings))
    parts.append("</div>\n")

    # Engines
    parts.append('<div class="aj-card">\n<h2>Speech engines</h2>\n')
    for key, label in SWITCH_GROUPS[2][1]:
        parts.append(_switch_row(key, label, settings))
    parts.append('<div class="aj-field">\n<label for="f-default_engine">Default engine</label>\n')
    options = []
    for value in ENGINE_NAMES:
        selected = ' selected' if settings.get("default_engine") == value else ""
        options.append('<option value="' + value + '"' + selected + ">" + esc(ENGINE_NAMES[value]) + "</option>")
    parts.append('<select id="f-default_engine" name="default_engine">' + "".join(options) + "</select>\n")
    parts.append('<p class="aj-hint">ElevenLabs is offered to visitors only when its key and voice ID are filled in below.</p>\n</div>\n')
    for key in ("eleven_key", "eleven_model", "eleven_voice", "azure_key", "azure_region"):
        parts.append(_text_field(key, settings, "password" if key.endswith("_key") else "text"))
    parts.append('<p class="aj-hint">Microsoft Edge voices need no key at all. Keys entered here can reset on Vercel; for lasting setup use ELEVEN_KEY in Vercel environment variables.</p>')
    parts.append("</div>\n")

    # Languages
    parts.append('<div class="aj-card">\n<h2>Languages</h2>\n')
    for key, label in SWITCH_GROUPS[3][1]:
        parts.append(_switch_row(key, label, settings))
    parts.append('<div class="aj-field">\n<label for="f-default_language">Default language</label>\n')
    options = []
    for code, name, _key in LANGUAGES:
        selected = ' selected' if settings.get("default_language") == code else ""
        options.append('<option value="' + esc(code) + '"' + selected + ">" + esc(name) + "</option>")
    parts.append('<select id="f-default_language" name="default_language">' + "".join(options) + "</select>\n")
    parts.append('<p class="aj-hint">The language already chosen when someone opens the page.</p>\n</div>\n')
    parts.append("</div>\n")

    # Voice
    parts.append('<div class="aj-card">\n<h2>Default voice</h2>\n')
    parts.append('<div class="aj-field">\n<label for="f-default_voice">Default voice</label>\n')
    options = []
    for name, profile in VOICES:
        selected = ' selected' if settings.get("default_voice") == name else ""
        options.append(
            '<option value="' + esc(name) + '"' + selected + ">" + esc(name + " (" + profile + ")") + "</option>"
        )
    parts.append('<select id="f-default_voice" name="default_voice">' + "".join(options) + "</select>\n")
    parts.append('<p class="aj-hint">The voice already chosen when someone opens the page.</p>\n</div>\n')
    parts.append("</div>\n")

    # Colours
    parts.append('<div class="aj-card">\n<h2>Button colours</h2>\n')
    for key in COLOUR_FIELDS:
        parts.append(_text_field(key, settings))
    parts.append(
        '<p class="aj-hint">Play is yellow and Download is red by default. The text on each button switches '
        "between black and white by itself so it stays readable.</p>\n"
    )
    parts.append("</div>\n")

    # Daily limit
    stats = summary(usage)
    parts.append('<div class="aj-card">\n<h2>Daily limit and usage</h2>\n')
    parts.append('<h3>How many people</h3>\n<ul class="aj-log">\n')
    parts.append("<li>Visitors, approximate, by IP address: " + str(stats["visitors_all"]) + " all time, "
                 + str(stats["visitors_today"]) + " today</li>\n")
    parts.append("<li>Page views: " + str(stats["visits_total"]) + "</li>\n")
    parts.append("<li>Visitors who made a speech: " + str(stats["makers"]) + "</li>\n")
    parts.append("<li>Visitors who downloaded audio: " + str(stats["downloaders"]) + "</li>\n")
    parts.append("</ul>\n")
    parts.append('<h3>How many speeches</h3>\n<ul class="aj-log">\n')
    parts.append("<li>Speeches made today: " + str(stats["speeches_today"]) + "</li>\n")
    parts.append("<li>Speeches made all time: " + str(stats["speeches_total"]) + "</li>\n")
    parts.append("<li>Downloads: " + str(stats["downloads"]) + "</li>\n")
    parts.append("</ul>\n")
    parts.append(
        '<p class="aj-hint">Nobody signs in, so visitors are counted approximately by IP address, kept only as a '
        "scrambled code. One person on two networks counts twice, and a shared network counts as one.</p>\n"
    )
    if usage["by_lang"]:
        parts.append('<h3>By language</h3>\n<ul class="aj-log">\n')
        for name, count in sorted(usage["by_lang"].items(), key=lambda item: (-item[1], item[0])):
            parts.append("<li>" + esc(name) + ": " + str(count) + "</li>\n")
        parts.append("</ul>\n")
    if usage["log"]:
        parts.append('<h3>Last 50 attempts</h3>\n<ul class="aj-log">\n')
        for row in usage["log"]:
            outcome = "made" if row.get("status") == "made" else "blocked by the daily limit"
            parts.append(
                "<li>"
                + esc(stamp(row.get("t")))
                + ", "
                + esc(row.get("lang") or "unknown language")
                + ", voice "
                + esc(row.get("voice") or "unknown")
                + ", "
                + str(row.get("chars") or 0)
                + " characters, "
                + outcome
                + "</li>\n"
            )
        parts.append("</ul>\n")
    else:
        parts.append('<p class="aj-note">No speeches yet.</p>\n')
    parts.append(
        '<p class="aj-hint">This count is kept on the server. It can reset when Vercel restarts the app, '
        "so treat it as a guard rail for your Gemini free quota, not an exact bill.</p>\n"
    )
    for key in LIMIT_FIELDS:
        parts.append(_text_field(key, settings, "number"))
    parts.append("</div>\n")

    parts.append('<div class="aj-card"><h2>Music sources</h2>' + _text_field("jamendo_client_id", settings) + '</div>')

    # Contact
    parts.append('<div class="aj-card">\n<h2>Feature suggestions</h2>\n')
    for key in CONTACT_FIELDS:
        parts.append(_text_field(key, settings))
    parts.append("</div>\n")

    # Finish settings before the separate project forms.
    parts.append('<button class="aj-btn aj-play" type="submit">Save settings</button></form>')

    # My Projects
    projects_list = settings.get("projects") or []
    parts.append('<div class="aj-card" id="projects">\n<h2>My Projects</h2>\n')
    parts.append(
        '<p class="aj-hint">These cards appear on the My Projects page. Each one needs a title and a link. '
        "The button label is the words on the button, for example Open on Telegram.</p>\n"
    )
    if projects_list:
        parts.append('<form method="post" action="/admin/projects/save">\n')
        for index, project in enumerate(projects_list, start=1):
            pid = esc(project.get("id"))
            parts.append('<fieldset class="aj-project-edit">\n<legend>Project ' + str(index) + ": "
                         + esc(project.get("title")) + "</legend>\n")
            checked = " checked" if project.get("on", True) else ""
            parts.append(
                '<div class="aj-switch"><input type="checkbox" id="on-' + pid + '" name="p_on_' + pid + '" value="1"'
                + checked + '>\n<label for="on-' + pid + '">Show this project</label></div>\n'
            )
            for field, label in (
                ("title", "Title"),
                ("description", "One-line description"),
                ("url", "Link"),
                ("label", "Button label"),
            ):
                value = esc(project.get(field, ""))
                parts.append(
                    '<div class="aj-field">\n<label for="' + field + "-" + pid + '">' + label + "</label>\n"
                    '<input type="text" id="' + field + "-" + pid + '" name="p_' + field + "_" + pid
                    + '" value="' + value + '" autocomplete="off">\n</div>\n'
                )
            parts.append("</fieldset>\n")
        parts.append(
            '<button class="aj-btn aj-contact" type="submit">Save projects</button>\n</form>\n'
        )
        parts.append("<h3>Delete a project</h3>\n")
        for project in projects_list:
            pid = esc(project.get("id"))
            parts.append(
                '<form method="post" action="/admin/projects/delete" class="aj-inline-form">\n'
                '<input type="hidden" name="id" value="' + pid + '">\n'
                '<button class="aj-btn aj-download" type="submit">Delete: ' + esc(project.get("title")) + "</button>\n"
                "</form>\n"
            )
    else:
        parts.append('<p class="aj-note">No projects yet.</p>\n')

    parts.append('<h3>Add a project</h3>\n<form method="post" action="/admin/projects/add">\n')
    for field, label in (
        ("title", "Title"),
        ("description", "One-line description"),
        ("url", "Link"),
        ("label", "Button label"),
    ):
        parts.append(
            '<div class="aj-field">\n<label for="new-' + field + '">' + label + "</label>\n"
            '<input type="text" id="new-' + field + '" name="' + field + '" autocomplete="off">\n</div>\n'
        )
    parts.append('<button class="aj-btn aj-play" type="submit">Add project</button>\n</form>\n')
    parts.append("</div>\n")

    parts.append('<div class="aj-card">\n<h2>Make settings permanent</h2>\n')
    parts.append(
        '<p class="aj-hint">Vercel can restart this app at any time, and a restart can bring back the old settings. '
        "To keep them for good, copy the line below and add it in Vercel as an environment variable named "
        "<strong>APP_SETTINGS</strong>, then redeploy.</p>\n"
    )
    parts.append(
        '<button class="aj-btn aj-contact" type="button" id="aj-copy">Copy the line</button>\n'
        '<p class="aj-hint" id="aj-copy-status" role="status" aria-live="polite"></p>\n'
    )
    parts.append('<pre id="aj-settings-line">' + esc(permanent_line(settings)) + "</pre>\n")
    parts.append("</div>\n")

    parts.append(
        '<form method="post" action="/admin/logout">\n'
        '<button class="aj-btn aj-download" type="submit">Log out</button>\n'
        "</form>\n"
    )
    parts.append('</main><footer class="aj-footer"><a class="aj-footer-link" href="/feedback">Suggest a new feature</a></footer>\n')
    parts.append("</div>\n<script>" + ADMIN_JS + "</script>\n</body>\n</html>\n")
    return "".join(parts)


def admin_disabled_page():
    parts = [_head("Admin - " + APP_TITLE, "admin", "", noindex=True), '<body>\n<div class="aj-top"></div>\n<div class="aj-wrap">\n']
    parts.append(AVATAR_MINI_HTML + _nav(load_settings(), "admin"))
    parts.append('<h1>AJ Library</h1>' + USERS_LINE + '<p class="aj-byline">Developed by Ajeesh</p>'
             '<script>' + USERS_JS + '</script><main><h2>Admin is off</h2>')
    parts.append('<div class="aj-status" role="alert">' + esc(MSG["admin_off"]) + "</div>\n")
    parts.append('</main><footer class="aj-footer"><a class="aj-footer-link" href="/feedback">Suggest a new feature</a></footer>\n</div>\n</body>\n</html>\n')
    return "".join(parts)


app = Flask(__name__)
app.json.ensure_ascii = False
app.config["MAX_CONTENT_LENGTH"] = MAX_BODY_BYTES
app.config["SESSION_COOKIE_SAMESITE"] = "Strict"
app.config["SESSION_COOKIE_SECURE"] = bool(os.environ.get("VERCEL"))


@app.before_request
def block_cross_site_admin_posts():
    if request.method == 'POST' and request.path.startswith('/admin/') and request.headers.get('Sec-Fetch-Site') == 'cross-site':
        return Response('Open the admin page to continue.', status=403)

app.secret_key = os.environ.get("SECRET_KEY") or hashlib.sha256(("aj-tts:" + ADMIN_PASSWORD).encode("utf-8")).hexdigest()

LOGIN_FAILS = {}


def _admin_ready():
    return bool(ADMIN_PASSWORD)


def _logged_in():
    return bool(session.get("aj_admin"))


@app.after_request
def _headers(response):
    response.headers["X-Content-Type-Options"] = "nosniff"
    # strict-origin-when-cross-origin sends only our origin to other sites
    # (never the path). same-origin sent nothing at all, which YouTube rejects
    # as a player configuration error.
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["X-Frame-Options"] = "SAMEORIGIN"
    if request.path.startswith("/admin"):
        response.headers["Cache-Control"] = "no-store"
    elif request.method in ("GET", "HEAD") and not request.path.startswith("/api") and response.mimetype == "text/html":
        # The page shells are the same for everyone; let the edge serve repeats while
        # revalidating in the background.
        response.headers["Cache-Control"] = "public, max-age=0, s-maxage=60, stale-while-revalidate=300"
    return response


def visitor_address():
    return (request.headers.get("x-forwarded-for") or request.remote_addr or "").split(",")[0].strip()


def view_page(render):
    settings = load_settings()
    try:
        record_visit(visitor_address())
    except Exception:
        pass
    html = render(settings) if settings['site_open'] else closed_page(settings)
    # The page's own name is the heading of the page. Only the first h2 is promoted, so
    # sub-sections keep their own level.
    html = html.replace('<h2>', '<h1 class="aj-page-title">', 1).replace('</h2>', '</h1>', 1)
    return Response(html, mimetype="text/html")


@app.route("/")
def home():
    return view_page(landing_page)



PHOTO_JS = r"""
(function(){
  var file=document.getElementById('photo-file');
  var lang=document.getElementById('photo-lang');
  var go=document.getElementById('photo-go');
  var stopBtn=document.getElementById('photo-stop');
  var out=document.getElementById('photo-out');
  var textNode=document.getElementById('photo-text');
  var status=document.getElementById('photo-status');
  if(!go){ return; }
  var TESS='https://cdn.jsdelivr.net/npm/tesseract.js@5.1.1/dist/tesseract.min.js';
  var worker=null, workerLang='', busy=false;
  function say(text){ if(status){ status.textContent=text; } }
  function loadEngine(){
    if(window.Tesseract){ return Promise.resolve(window.Tesseract); }
    return new Promise(function(resolve, reject){
      var s=document.createElement('script');
      s.src=TESS; s.async=true;
      s.onload=function(){ window.Tesseract?resolve(window.Tesseract):reject(new Error('the reading engine did not start')); };
      s.onerror=function(){ reject(new Error('the reading engine could not be downloaded')); };
      document.head.appendChild(s);
    });
  }
  function voiceFor(code){
    var voices=window.speechSynthesis?window.speechSynthesis.getVoices():[];
    var want=code.toLowerCase(), base=want.split('-')[0];
    for(var i=0;i<voices.length;i++){ if((voices[i].lang||'').toLowerCase()===want){ return voices[i]; } }
    for(var j=0;j<voices.length;j++){ if((voices[j].lang||'').toLowerCase().indexOf(base)===0){ return voices[j]; } }
    return null;
  }
  function speak(text, code){
    if(!('speechSynthesis' in window)){ say('This browser cannot speak text aloud.'); return; }
    var voice=voiceFor(code);
    if(!voice){ say('This phone has no ' + lang.options[lang.selectedIndex].text + ' voice, so the text cannot be read aloud here.'); return; }
    window.speechSynthesis.cancel();
    var u=new SpeechSynthesisUtterance(text);
    u.voice=voice; u.lang=voice.lang||code; u.rate=0.95;
    u.onend=function(){ say('Finished reading the photo.'); };
    u.onerror=function(){ say('The reading stopped. Press the button to hear it again.'); };
    window.speechSynthesis.speak(u);
    say('Reading the photo aloud.');
  }
  go.addEventListener('click', function(){
    if(busy){ return; }
    var chosen=file.files&&file.files[0];
    if(!chosen){ say('Choose a photo of the page first.'); return; }
    if(!/^image\//.test(chosen.type||'')){ say('That file is not a photo.'); return; }
    busy=true; go.disabled=true; out.hidden=true;
    say('Reading the photo on your phone. Nothing is uploaded.');
    loadEngine().then(function(T){
      var code=lang.value;
      if(worker && workerLang!==code){
        try{ worker.then(function(w){ return w.terminate(); }).catch(function(){}); }catch(e){}
        worker=null;
      }
      if(!worker){
        workerLang=code;
        worker=T.createWorker(code, 1, {logger:function(m){
          if(m && m.status==='recognizing text' && typeof m.progress==='number'){
            say('Reading the photo: ' + Math.round(m.progress*100) + '%');
          }
        }});
      }
      return worker.then(function(w){ return w.recognize(chosen); });
    }).then(function(result){
      var text=((result && result.data && result.data.text) || '').replace(/\s+/g,' ').trim();
      var confidence=(result && result.data && result.data.confidence) || 0;
      if(text.replace(/[^\p{L}\p{N}]/gu,'').length < 12 || confidence < 40){
        say('The photo is too blurry or has no readable text. Try again with more light, and hold the phone steady.');
        return;
      }
      out.hidden=false;
      textNode.textContent=text;
      speak(text, lang.options[lang.selectedIndex].getAttribute('data-voice'));
    }).catch(function(error){
      say('The text could not be read from this photo. ' + ((error && error.message)?error.message : ''));
    }).then(function(){
      busy=false; go.disabled=false;
    });
  });
  if(stopBtn){
    stopBtn.addEventListener('click', function(){
      if(window.speechSynthesis){ window.speechSynthesis.cancel(); }
      say('Stopped reading.');
    });
  }
})();
"""

VIDEO_JS = r"""
(function(){
  var text=document.getElementById('video-text');
  var lang=document.getElementById('video-lang');
  var go=document.getElementById('video-go');
  var silentBtn=document.getElementById('video-silent');
  var out=document.getElementById('video-out');
  var status=document.getElementById('video-status');
  if(!go){ return; }
  var busy=false, ctxAudio=null;
  function say(t){ if(status){ status.textContent=t; } }
  function pickMime(){
    // Only types that name an audio codec are acceptable, otherwise the recorder drops the
    // voice track and writes a silent file.
    var wants=['video/webm;codecs=vp8,opus','video/webm;codecs=vp9,opus','video/mp4;codecs=avc1.42E01E,mp4a.40.2','video/mp4'];
    for(var i=0;i<wants.length;i++){
      if(window.MediaRecorder && MediaRecorder.isTypeSupported && MediaRecorder.isTypeSupported(wants[i])){ return wants[i]; }
    }
    return '';
  }
  function wrapLines(ctx, words, maxWidth){
    var lines=[], line='';
    for(var i=0;i<words.length;i++){
      var test=line?line+' '+words[i]:words[i];
      if(ctx.measureText(test).width>maxWidth && line){ lines.push(line); line=words[i]; }
      else { line=test; }
    }
    if(line){ lines.push(line); }
    return lines;
  }
  function drawFrame(canvas, words, progress){
    var ctx=canvas.getContext('2d');
    var W=canvas.width, H=canvas.height;
    ctx.fillStyle='#000000'; ctx.fillRect(0,0,W,H);
    ctx.fillStyle='#FFD400'; ctx.fillRect(0,0,W,10);
    ctx.textAlign='center'; ctx.textBaseline='middle';
    ctx.fillStyle='#FFFFFF';
    var size=54, lineH=78;
    ctx.font='bold '+size+'px sans-serif';
    var lines=wrapLines(ctx, words, W-110);
    while(lines.length*lineH > H-320 && size > 26){
      size-=4; lineH=size+24; ctx.font='bold '+size+'px sans-serif';
      lines=wrapLines(ctx, words, W-110);
    }
    var startY=H/2-((lines.length-1)*lineH)/2;
    for(var i=0;i<lines.length;i++){ ctx.fillText(lines[i], W/2, startY+i*lineH); }
    ctx.fillStyle='#FFD400';
    ctx.fillRect(70, H-140, (W-140)*progress, 12);
    ctx.fillStyle='#9BD3FF';
    ctx.font='30px sans-serif';
    ctx.fillText('AJ Library', W/2, H-70);
  }
  function record(audioBuffer){
    return new Promise(function(resolve, reject){
      var canvas=document.getElementById('video-canvas');
      var words=(text.value||'').replace(/\s+/g,' ').trim().split(' ');
      var mime=pickMime();
      if(!mime){ reject(new Error('this browser cannot record a video')); return; }
      var stream=canvas.captureStream(30);
      var ac=ctxAudio||(ctxAudio=new (window.AudioContext||window.webkitAudioContext)());
      var duration=0, source=null, meter=null, peak=0, audioTracks=0;
      if(audioBuffer){
        source=ac.createBufferSource(); source.buffer=audioBuffer;
        var dest=ac.createMediaStreamDestination();
        // Some Android builds only run an audio graph that reaches the speakers, so the
        // buffer goes to the recording and to the output through a silent gain as well.
        var mute=ac.createGain(); mute.gain.value=0;
        meter=ac.createAnalyser(); meter.fftSize=2048;
        source.connect(dest);
        source.connect(mute);
        mute.connect(ac.destination);
        source.connect(meter);
        audioTracks=dest.stream.getAudioTracks().length;
        dest.stream.getAudioTracks().forEach(function(t){ stream.addTrack(t); });
        duration=audioBuffer.duration;
      } else {
        duration=Math.max(6, Math.min(60, words.length/2.2));
      }
      var rec=new MediaRecorder(stream, mime?{mimeType:mime}:undefined);
      var chunks=[];
      rec.ondataavailable=function(e){ if(e.data && e.data.size){ chunks.push(e.data); } };
      var stopped=new Promise(function(r){ rec.onstop=r; });
      rec.start();
      var t0=performance.now();
      if(source){ source.start(); }
      var meterData=null;
      if(meter){ meterData=new Float32Array(meter.fftSize); }
      function readLevel(){
        if(!meter||!meterData){ return; }
        meter.getFloatTimeDomainData(meterData);
        for(var i=0;i<meterData.length;i++){
          var v=Math.abs(meterData[i]);
          if(v>peak){ peak=v; }
        }
      }
      function frame(){
        var t=(performance.now()-t0)/1000;
        readLevel();
        drawFrame(canvas, words, Math.min(1, t/duration));
        var left=Math.max(0, Math.ceil(duration-t));
        say('Recording on your phone. ' + left + (left===1?' second left.':' seconds left.'));
        if(t < duration+0.4){ requestAnimationFrame(frame); }
        else { try{ rec.stop(); }catch(e){} }
      }
      frame();
      stopped.then(function(){
        var wrote=(rec.mimeType||mime||'video/webm');
        var blob=new Blob(chunks, {type: wrote.split(';')[0]});
        var ext=wrote.indexOf('mp4')>=0?'mp4':'webm';
        var url=URL.createObjectURL(blob);
        var video=document.getElementById('video-preview');
        video.src=url; video.hidden=false;
        var link=document.getElementById('video-save');
        link.href=url; link.download='aj-library-video.'+ext;
        // The sound is only real if an audio track went in and the meter saw signal in it.
        var hasSound = audioTracks>0 && peak>0.002;
        link.textContent='Save the video ('+ext.toUpperCase()+', '+(blob.size/1048576).toFixed(1)+' MB)'
                         + (hasSound?'':' - no sound');
        link.hidden=false;
        out.hidden=false;
        resolve({hasSound:hasSound, peak:peak, audioTracks:audioTracks});
        resolve();
      });
      rec.onerror=function(){ reject(new Error('the recording stopped unexpectedly')); };
    });
  }
  function make(withVoice){
    if(busy){ return; }
    var words=(text.value||'').trim();
    if(words.length<2){ say('Type the words you want in the video first.'); return; }
    if(words.length>900){ say('That is too long. Keep it under 900 characters so the video stays short.'); return; }
    // A suspended AudioContext records silence, and it can only be resumed from the tap
    // itself, so wake it here before any waiting starts.
    try{
      ctxAudio=ctxAudio||new (window.AudioContext||window.webkitAudioContext)();
      if(ctxAudio.state==='suspended'){ ctxAudio.resume(); }
    }catch(e){}
    busy=true; go.disabled=true; if(silentBtn){ silentBtn.disabled=true; }
    out.hidden=true;
    document.getElementById('video-preview').hidden=true;
    document.getElementById('video-save').hidden=true;
    var done=function(){ busy=false; go.disabled=false; if(silentBtn){ silentBtn.disabled=false; } };
    var startSilent=function(reason){
      say((reason?reason+' ':'') + 'Making the video without sound instead.');
      record(null).then(function(){
        say('Video ready, without sound. ' + (reason?reason+' ':'')
            + 'Press the link under it to save it.'); done();
      })
        .catch(function(e){ say('The video could not be made. ' + (e.message||'')); done(); });
    };
    if(!withVoice){ startSilent(''); return; }
    say('Asking the voice service for the audio.');
    fetch('/api/speak', {method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({text:words, language:lang.value, mode:'play'})})
      .then(function(r){ return r.json(); })
      .then(function(data){
        if(!data || !data.ok || !data.audio){
          startSilent((data && data.message) ? data.message : 'The voice service did not answer.');
          return;
        }
        var bin=atob(data.audio);
        var bytes=new Uint8Array(bin.length);
        for(var i=0;i<bin.length;i++){ bytes[i]=bin.charCodeAt(i); }
        var ac=ctxAudio||(ctxAudio=new (window.AudioContext||window.webkitAudioContext)());
        var saidIn=(data.voice||'')?(' It was read with the voice '+data.voice+'.'):'';
        return ac.decodeAudioData(bytes.buffer).then(function(buffer){
          say('The voice is ready. Recording the video now.');
          return record(buffer).then(function(info){
            if(info && info.hasSound){
              say('Video ready with the voice on it.' + saidIn + ' Press the link under it to save it.');
            } else {
              say('The picture was made, but this phone did not record the sound, so this file has no voice. '
                  + 'Press Make it without sound to try again, or save the picture as it is.');
            }
            done();
          });
        });
      })
      .catch(function(error){
        startSilent('The voice could not be fetched.');
        console.error(error);
      });
  }
  go.addEventListener('click', function(){ make(true); });
  if(silentBtn){ silentBtn.addEventListener('click', function(){ make(false); }); }
  drawFrame(document.getElementById('video-canvas'), 'Your words will appear here'.split(' '), 0);
})();
"""

AI_GENERATOR_NOTE = 'Turn your own words into speech with a voice you choose.'


def _ai_back():
    """The way back to the AI Generator list from one of its tools."""
    return ('<nav class="aj-subtabs" aria-label="AI Generator">'
            '<a href="/ai">AI Generator</a></nav>')


def ai_page(settings):
    """The AI Generator list. Each card is only an entry: heading, one line, one button.
    The tools themselves live on their own pages, the way Text to Speech always has."""
    cards = [
        ('Text to Speech', AI_GENERATOR_NOTE, 'Create a Text to Speech', '/tts'),
        ('Photo Reader',
         "Photograph a printed page and hear it read aloud in the phone's own voice.",
         'Open Photo Reader', '/ai/photo'),
        ('Video Generator',
         'Turn written words into a vertical video with a voice reading them.',
         'Generate a Video', '/ai/video'),
    ]
    body = ['<h2>AI Generator</h2>']
    for title, line, label, href in cards:
        body.append('<section class="aj-card"><h3>' + esc(title) + '</h3>'
                    '<p class="aj-note">' + esc(line) + '</p>'
                    '<form method="get" action="' + href + '">'
                    '<button class="aj-btn aj-play" type="submit">' + esc(label) + '</button>'
                    '</form></section>')
    return start_page(settings, 'ai', 'AI Generator') + ''.join(body) + finish_page()


@app.route("/ai")
def ai_generator():
    return view_page(ai_page)


def photo_reader_page(settings):
    body = ['<h2>Photo Reader</h2>', _ai_back(),
            '<section class="aj-card">',
            '<p class="aj-note">Photograph a printed page, a book, a signboard or a form, and this page reads '
            'it aloud in the phone own voice. The photo is read on your phone and is never uploaded. The '
            'first time you use it, a reading engine of a few megabytes is downloaded.</p>',
            '<div class="aj-field"><label for="photo-file">Photo of the page</label>'
            '<input id="photo-file" type="file" accept="image/*" capture="environment"></div>',
            '<div class="aj-field"><label for="photo-lang">Language on the page</label>'
            '<select id="photo-lang">'
            '<option value="mal" data-voice="ml-IN" selected>Malayalam</option>'
            '<option value="eng" data-voice="en-IN">English</option>'
            '<option value="hin" data-voice="hi-IN">Hindi</option>'
            '<option value="tam" data-voice="ta-IN">Tamil</option>'
            '<option value="kan" data-voice="kn-IN">Kannada</option>'
            '<option value="tel" data-voice="te-IN">Telugu</option>'
            '</select></div>',
            '<p><button class="aj-btn aj-play" type="button" id="photo-go">Read the photo aloud</button></p>',
            '<div id="photo-out" hidden><h4>What the photo says</h4>'
            '<p class="aj-note" id="photo-text"></p>'
            '<p><button class="aj-btn" type="button" id="photo-stop">Stop reading</button></p></div>',
            '</section>',
            _status('photo-status')]
    return (start_page(settings, 'ai', 'Photo Reader') + ''.join(body) + finish_page(PHOTO_JS))


@app.route("/ai/photo")
def photo_reader():
    return view_page(photo_reader_page)


def video_page(settings):
    body = ['<h2>Video Generator</h2>', _ai_back(),
            '<section class="aj-card">',
            '<p class="aj-note">Type the words, choose a voice, and this makes a vertical 9:16 video with the '
            'words on screen and the voice reading them. The words go to the voice service on this site and to '
            'nobody else; the video itself is made on your phone.</p>',
            '<div class="aj-field"><label for="video-text">Words for the video</label>'
            '<textarea id="video-text" rows="4" maxlength="900"></textarea>'
            '<p><button class="aj-btn" type="button" id="video-paste" data-paste-target="video-text" '
            'data-paste-status="video-status" data-paste-label="the words box" '
            'aria-describedby="video-paste-help">Paste</button></p>'
            '<p class="aj-hint" id="video-paste-help">Puts whatever is on your clipboard into the box. If the '
            'box already has words, they are kept and the clipboard goes after them.</p></div>',
            '<div class="aj-field"><label for="video-lang">Voice</label>'
            '<select id="video-lang">'
            '<option value="ml-IN" selected>Malayalam</option>'
            '<option value="en-IN">English</option>'
            '<option value="hi-IN">Hindi</option>'
            '<option value="ta-IN">Tamil</option>'
            '<option value="kn-IN">Kannada</option>'
            '<option value="te-IN">Telugu</option>'
            '</select></div>',
            '<p class="aj-note">It records in real time, so a 30 second video takes about 30 seconds, and the '
            'frame rate and picture quality are whatever the phone can do.</p>',
            '<p><button class="aj-btn aj-play" type="button" id="video-go">Make the video</button></p>',
            '<p><button class="aj-btn" type="button" id="video-silent">Make it without sound</button></p>',
            '<div id="video-out" hidden><h4>Your video</h4>'
            '<canvas id="video-canvas" width="720" height="1280" style="display:block;width:100%;max-width:340px;height:auto" aria-label="The frames of the video"></canvas>'
            '<p><a class="aj-btn aj-play" id="video-save" download hidden>Save the video</a></p>'
            '<video id="video-preview" controls playsinline hidden style="display:block;width:100%;max-width:340px;height:auto"></video></div>',
            '</section>',
            _status('video-status')]
    return (start_page(settings, 'ai', 'Video Generator') + ''.join(body) + finish_page(VIDEO_JS + PASTE_JS))


@app.route("/ai/video")
def video_generator():
    return view_page(video_page)


@app.route("/tts")
def speech_page():
    return view_page(public_page)


@app.route("/tracks")
def tracks():
    return view_page(tracks_page)


@app.route("/music")
def music():
    return view_page(music_page)


@app.route('/api/music/batch')
def music_batch():
    settings = load_settings()
    if not settings['site_open']:
        return _json({'ok': False}, 503)
    page = request.args.get('page', type=int)
    sources = set(request.args.get('sources', '').split(','))
    if page is None or not 2 <= page <= MUSIC_MAX_PAGES or not sources or sources - {'Openverse', 'Jamendo'}:
        return _json({'ok': False}, 400)
    tracks, notes, following = load_music(settings, page, sources)
    return _json({'rows': music_rows(tracks), 'notes': notes, 'next': following})


@app.route("/tools")
def tools():
    return view_page(tools_page)


@app.route("/tools/tuner")
def tools_tuner():
    return view_page(tuner_page)


@app.route("/tools/tap")
def tools_tap():
    return view_page(tap_page)


@app.route("/tools/decibel")
def tools_decibel():
    return view_page(decibel_page)


@app.route("/tools/recorder")
def tools_recorder():
    return view_page(recorder_page)


@app.route("/tools/timer")
def tools_timer():
    return view_page(timer_page)


@app.route("/tools/words")
def tools_words():
    return view_page(words_page)


@app.route("/tools/password")
def tools_password():
    return view_page(password_page)


@app.route("/tools/qr")
def tools_qr():
    return view_page(qr_page)


@app.route("/tools/converter")
def tools_converter():
    return view_page(converter_page)


@app.route("/tools/contrast")
def tools_contrast():
    return view_page(contrast_page)


@app.route("/tools/speech")
def tools_speech():
    return view_page(speech_to_text_page)


@app.route("/tuner")
def tuner_short():
    """The tuner has always lived at /tools/tuner; this keeps the short address working."""
    return redirect("/tools/tuner", code=301)


@app.route("/metronome")
def metronome():
    return view_page(metronome_page)


@app.route("/songs")
def songs():
    return view_page(songs_page)


@app.route('/api/artists')
def artists_api():
    """The seed songs for one artist, plus extra songs from YouTube when a key is set."""
    language = (request.args.get('language') or '').strip()
    artist = (request.args.get('artist') or '').strip()[:80]
    songs = []
    for entry in ARTIST_LIBRARY.get(language, ()):
        if entry['artist'] == artist:
            songs.extend(dict(song) for song in entry['songs'])
    source = 'seed'
    if os.environ.get('YOUTUBE_API_KEY'):
        source = 'youtube'
        have = {song['video'] for song in songs}
        songs.extend(song for song in youtube_search(artist + ' official song') if song['video'] not in have)
    return _json({'ok': True, 'language': language, 'artist': artist, 'songs': songs, 'source': source})



@app.route("/artist")
def artist():
    return view_page(artist_page)


@app.route('/api/songs/batch')
def songs_batch():
    if not load_settings()['site_open']:
        return _json({'ok': False}, 503)
    rows, following, note = song_batch(request.args.get('religion', 'christian'),
                                       request.args.get('lang', 'malayalam'),
                                       request.args.get('cursor', '0:0'))
    return _json({'rows': song_rows(rows), 'next': following, 'note': note})


@app.route("/tone")
def tone():
    if not load_settings().get('show_tone', True):
        return redirect(url_for('home'))
    return view_page(tone_page)


@app.route("/download")
def download():
    return view_page(download_page)


@app.route("/radio")
def radio():
    return view_page(radio_page)


@app.route('/api/radio')
def radio_batch():
    if not load_settings()['site_open']:
        return _json({'ok': False}, 503)
    language = request.args.get('language', '')
    if language not in RADIO_LANGUAGES:
        return _json({'ok': False}, 400)
    stations, note = radio_stations(language)
    response = _json({'rows': radio_rows(stations), 'count': len(stations), 'note': note})
    response.headers['Cache-Control'] = 'no-store'
    return response


@app.route("/news")
def news():
    return view_page(news_page)


@app.route('/api/news')
def news_api():
    if not load_settings()['site_open']:
        return _json({'ok': False}, 503)
    language = (request.args.get('language') or '').strip().lower()
    if language not in [code for code, _name, _voice in NEWS_LANGUAGES]:
        return _json({'ok': False}, 400)
    items, note = news_items(language)
    response = _json({'ok': bool(items), 'rows': news_rows(items), 'count': len(items), 'note': note})
    response.headers['Cache-Control'] = 'no-store'
    return response


@app.route("/books")
def books():
    return view_page(books_page)


@app.route("/kids")
def kids():
    return view_page(kids_page)


@app.route('/api/kids/batch')
def kids_batch():
    if not load_settings()['site_open']:
        return _json({'ok': False}, 503)
    page = request.args.get('page', type=int)
    if page is None or not 1 <= page <= 400:
        return _json({'ok': False}, 400)
    items, following, note = kids_window(page)
    return _json({'rows': kid_rows(items), 'next': following, 'note': note})




# ---------------------------------------------------------------- image tools
# Everything here runs in the browser: the picture never leaves the phone. The PDF is
# written by hand, one JPEG per page, which is the simplest thing that always works.
PDFTK_JS = "/* A small, dependency-free PDF toolkit that runs in the browser.\n   It reads a PDF, keeps the objects each page needs, and writes a fresh, plain\n   PDF 1.7 file with a classic xref table. It is deliberately conservative: it\n   copies streams byte for byte and never tries to understand page content\n   beyond the few operations the tools need. */\n(function (root) {\n  'use strict';\n\n  function latin1(u8) {\n    var out = '', chunk = 8192;\n    for (var i = 0; i < u8.length; i += chunk) {\n      out += String.fromCharCode.apply(null, u8.subarray(i, i + chunk));\n    }\n    return out;\n  }\n  function toBytes(str) {\n    var u8 = new Uint8Array(str.length);\n    for (var i = 0; i < str.length; i++) u8[i] = str.charCodeAt(i) & 0xff;\n    return u8;\n  }\n  function concat(parts) {\n    var total = 0, i;\n    for (i = 0; i < parts.length; i++) total += parts[i].length;\n    var out = new Uint8Array(total), at = 0;\n    for (i = 0; i < parts.length; i++) { out.set(parts[i], at); at += parts[i].length; }\n    return out;\n  }\n\n  /* ---------------------------------------------------------------- filters */\n  function inflateOnce(u8, format) {\n    var ds = new DecompressionStream(format);\n    var stream = new Blob([u8]).stream().pipeThrough(ds);\n    return new Response(stream).arrayBuffer().then(function (buf) {\n      return new Uint8Array(buf);\n    });\n  }\n  function inflate(u8) {\n    if (typeof DecompressionStream === 'undefined') {\n      return Promise.reject(new Error('This browser cannot decompress PDF streams.'));\n    }\n    // Most PDF streams carry a zlib header; a few are raw deflate. Try both.\n    return inflateOnce(u8, 'deflate').catch(function () {\n      return inflateOnce(u8, 'deflate-raw');\n    });\n  }\n  function asciiHex(u8) {\n    var s = latin1(u8), out = '', i, hi, lo;\n    for (i = 0; i < s.length; i++) {\n      if (s[i] === '>') break;\n      if (/[0-9A-Fa-f]/.test(s[i])) out += s[i];\n    }\n    if (out.length % 2) out += '0';\n    var res = new Uint8Array(out.length / 2);\n    for (i = 0; i < res.length; i++) res[i] = parseInt(out.substr(i * 2, 2), 16);\n    return res;\n  }\n\n  /* ----------------------------------------------------------------- parser */\n  function Parser(text, pos) { this.s = text; this.i = pos || 0; }\n\n  Parser.prototype.ws = function () {\n    var s = this.s;\n    while (this.i < s.length) {\n      var c = s.charCodeAt(this.i);\n      if (c === 32 || c === 10 || c === 13 || c === 9 || c === 12 || c === 0) { this.i++; continue; }\n      if (c === 37) { // %\n        while (this.i < s.length && s.charCodeAt(this.i) !== 10 && s.charCodeAt(this.i) !== 13) this.i++;\n        continue;\n      }\n      break;\n    }\n  };\n  Parser.prototype.token = function () {\n    this.ws();\n    var s = this.s, start = this.i;\n    while (this.i < s.length) {\n      var c = s.charCodeAt(this.i);\n      if (c <= 32 || c === 47 || c === 91 || c === 93 || c === 60 || c === 62 || c === 40 || c === 41 || c === 37) break;\n      this.i++;\n    }\n    return s.slice(start, this.i);\n  };\n  Parser.prototype.num = function () {\n    var t = this.token();\n    return parseFloat(t);\n  };\n\n  Parser.prototype.value = function () {\n    this.ws();\n    var s = this.s, c = s[this.i];\n    if (c === '/') {\n      this.i++;\n      var st = this.i;\n      while (this.i < s.length) {\n        var ch = s.charCodeAt(this.i);\n        if (ch <= 32 || ch === 47 || ch === 91 || ch === 93 || ch === 60 || ch === 62 || ch === 40 || ch === 41 || ch === 37) break;\n        this.i++;\n      }\n      var name = s.slice(st, this.i).replace(/#([0-9A-Fa-f]{2})/g, function (m, h) {\n        return String.fromCharCode(parseInt(h, 16));\n      });\n      return { t: 'name', v: name };\n    }\n    if (c === '[') {\n      this.i++;\n      var items = [];\n      for (;;) {\n        this.ws();\n        if (s[this.i] === ']') { this.i++; break; }\n        if (this.i >= s.length) break;\n        items.push(this.value());\n      }\n      return { t: 'arr', items: items };\n    }\n    if (c === '<' && s[this.i + 1] === '<') {\n      this.i += 2;\n      var map = {};\n      for (;;) {\n        this.ws();\n        if (s[this.i] === '>' && s[this.i + 1] === '>') { this.i += 2; break; }\n        if (this.i >= s.length) break;\n        var key = this.value();\n        if (!key || key.t !== 'name') break;\n        map[key.v] = this.value();\n      }\n      var dict = { t: 'dict', map: map };\n      this.ws();\n      if (s.substr(this.i, 6) === 'stream') {\n        this.i += 6;\n        if (s[this.i] === '\\r') this.i++;\n        if (s[this.i] === '\\n') this.i++;\n        var start = this.i, len = map.Length && map.Length.t === 'num' ? map.Length.v : null, end = -1;\n        if (len === null && map.Length && map.Length.t === 'ref' && this.doc) {\n          var lenObj = this.doc.obj(map.Length.num);\n          if (lenObj && lenObj.t === 'num') len = lenObj.v;\n        }\n        if (len !== null) {\n          var candidate = start + len;\n          // Trust the declared length only when the stream really ends there. A trailing\n          // newline before \"endstream\" is normal, so allow whitespace after it.\n          if (candidate <= s.length && /^[\\r\\n\\t ]*endstream/.test(s.slice(candidate, candidate + 24))) {\n            end = candidate;\n          }\n        }\n        if (end < 0) {\n          var found = s.indexOf('endstream', start);\n          end = found < 0 ? s.length : found;\n          // Drop only the end of line that belongs to the file structure, never data.\n          if (s.charCodeAt(end - 2) === 13 && s.charCodeAt(end - 1) === 10) end -= 2;\n          else if (s.charCodeAt(end - 1) === 10 || s.charCodeAt(end - 1) === 13) end -= 1;\n        }\n        var bytes = new Uint8Array(end - start);\n        for (var k = 0; k < bytes.length; k++) bytes[k] = s.charCodeAt(start + k) & 0xff;\n        this.i = end;\n        this.ws();\n        if (s.substr(this.i, 9) === 'endstream') this.i += 9;\n        return { t: 'stream', dict: dict.map, bytes: bytes };\n      }\n      return dict;\n    }\n    if (c === '<') { // hex string\n      var close = s.indexOf('>', this.i);\n      var hex = s.slice(this.i + 1, close).replace(/[^0-9A-Fa-f]/g, '');\n      this.i = close + 1;\n      return { t: 'str', bytes: asciiHex(toBytes(hex)) };\n    }\n    if (c === '(') {\n      var depth = 0, i = this.i, out = [];\n      for (; i < s.length; i++) {\n        var ch2 = s[i];\n        if (ch2 === '\\\\') {\n          var nxt = s[i + 1];\n          if (nxt === 'n') out.push('\\n');\n          else if (nxt === 'r') out.push('\\r');\n          else if (nxt === 't') out.push('\\t');\n          else if (nxt === 'b') out.push('\\b');\n          else if (nxt === 'f') out.push('\\f');\n          else if (nxt === '(' || nxt === ')' || nxt === '\\\\') out.push(nxt);\n          else if (nxt >= '0' && nxt <= '7') {\n            var oct = '';\n            var j = i + 1;\n            while (j < s.length && oct.length < 3 && s[j] >= '0' && s[j] <= '7') { oct += s[j]; j++; }\n            out.push(String.fromCharCode(parseInt(oct, 8) & 0xff));\n            i = j - 1;\n            continue;\n          } else if (nxt === '\\n') { i++; continue; }\n          else if (nxt === '\\r') { i++; if (s[i + 1] === '\\n') i++; continue; }\n          i++;\n          continue;\n        }\n        if (ch2 === '(') { depth++; if (depth === 1) continue; }\n        if (ch2 === ')') { depth--; if (depth === 0) { i++; break; } }\n        out.push(ch2);\n      }\n      this.i = i;\n      return { t: 'str', bytes: toBytes(out.join('')) };\n    }\n    if (c === 't' && s.substr(this.i, 4) === 'true') { this.i += 4; return { t: 'bool', v: true }; }\n    if (c === 'f' && s.substr(this.i, 5) === 'false') { this.i += 5; return { t: 'bool', v: false }; }\n    if (c === 'n' && s.substr(this.i, 4) === 'null') { this.i += 4; return { t: 'null' }; }\n    // number or reference\n    var tok = this.token();\n    if (tok === '') { this.i++; return { t: 'null' }; }\n    var n1 = parseFloat(tok);\n    if (isNaN(n1)) return { t: 'null' };\n    var save = this.i;\n    this.ws();\n    var tok2 = this.token();\n    if (/^\\d+$/.test(tok2)) {\n      this.ws();\n      var tok3 = this.token();\n      if (tok3 === 'R') return { t: 'ref', num: n1 };\n    }\n    this.i = save;\n    return { t: 'num', v: n1 };\n  };\n\n  Parser.prototype.indirect = function () {\n    this.ws();\n    var num = this.num();\n    this.num(); // generation\n    var kw = this.token();\n    if (kw !== 'obj') return null;\n    var val = this.value();\n    return { num: num, val: val };\n  };\n\n  /* --------------------------------------------------------------- document */\n  function Doc() {\n    this.objs = {};\n    this.trailer = {};\n    this.text = '';\n    this.objstmCache = {};\n  }\n\n  Doc.prototype.obj = function (num) {\n    if (Object.prototype.hasOwnProperty.call(this.objs, num)) return this.objs[num];\n    var entry = this.xref[num];\n    if (!entry) return null;\n    var val = null;\n    if (entry.t === 1) {\n      var p = new Parser(this.text, entry.off);\n      p.doc = this;\n      var got = p.indirect();\n      val = got ? got.val : null;\n    } else if (entry.t === 2) {\n      val = this.fromObjStm(entry.stm, entry.idx);\n    }\n    if (val !== null || entry.t === 1) this.objs[num] = val;\n    return val;\n  };\n\n  Doc.prototype.fromObjStm = function (stmNum, idx) {\n    var cache = this.objstmCache[stmNum];\n    if (!cache) return null;\n    return cache[idx] ? cache[idx].val : null;\n  };\n\n  Doc.prototype.loadObjStm = function (stmNum) {\n    var entry = this.xref[stmNum];\n    if (!entry || entry.t !== 1) return Promise.resolve();\n    var stm = this.obj(stmNum);\n    if (!stm || stm.t !== 'stream') return Promise.resolve();\n    var self = this;\n    return decodeStream(stm).then(function (data) {\n      var text = latin1(data);\n      var count = stm.dict.N && stm.dict.N.t === 'num' ? stm.dict.N.v : 0;\n      var first = stm.dict.First && stm.dict.First.t === 'num' ? stm.dict.First.v : 0;\n      var p = new Parser(text, 0);\n      var pairs = [];\n      for (var i = 0; i < count; i++) {\n        var n = p.num(), off = p.num();\n        pairs.push([n, off]);\n      }\n      var list = [];\n      for (var j = 0; j < pairs.length; j++) {\n        var q = new Parser(text, first + pairs[j][1]);\n        list.push({ num: pairs[j][0], val: q.value() });\n      }\n      self.objstmCache[stmNum] = list;\n      for (var k = 0; k < list.length; k++) {\n        if (!Object.prototype.hasOwnProperty.call(self.objs, list[k].num)) self.objs[list[k].num] = list[k].val;\n      }\n    });\n  };\n\n  function paramNum(parms, key, fallback) {\n    if (!parms) return fallback;\n    var src = parms.map ? parms.map : parms;\n    var v = src[key];\n    return v && v.t === 'num' ? v.v : fallback;\n  }\n\n  /* PNG predictors (10-15) are common on cross reference streams. */\n  function applyPredictor(data, parms) {\n    if (!parms) return data;\n    var predictor = paramNum(parms, 'Predictor', 1);\n    if (predictor < 10) return data;\n    var colors = paramNum(parms, 'Colors', 1);\n    var bits = paramNum(parms, 'BitsPerComponent', 8);\n    var columns = paramNum(parms, 'Columns', 1);\n    var bpp = Math.ceil(colors * bits / 8);\n    var rowLen = Math.ceil(columns * colors * bits / 8);\n    if (rowLen <= 0) return data;\n    var rows = Math.floor(data.length / (rowLen + 1));\n    var out = new Uint8Array(rows * rowLen);\n    var prev = new Uint8Array(rowLen);\n    for (var r = 0; r < rows; r++) {\n      var type = data[r * (rowLen + 1)];\n      var base = r * (rowLen + 1) + 1;\n      var cur = new Uint8Array(rowLen);\n      for (var i = 0; i < rowLen; i++) {\n        var raw = data[base + i];\n        var left = i >= bpp ? cur[i - bpp] : 0;\n        var up = prev[i];\n        var upLeft = i >= bpp ? prev[i - bpp] : 0;\n        var val;\n        if (type === 1) val = raw + left;\n        else if (type === 2) val = raw + up;\n        else if (type === 3) val = raw + ((left + up) >> 1);\n        else if (type === 4) {\n          var p = left + up - upLeft;\n          var pa = Math.abs(p - left), pb = Math.abs(p - up), pc = Math.abs(p - upLeft);\n          val = raw + (pa <= pb && pa <= pc ? left : (pb <= pc ? up : upLeft));\n        } else val = raw;\n        cur[i] = val & 0xff;\n      }\n      out.set(cur, r * rowLen);\n      prev = cur;\n    }\n    return out;\n  }\n\n  function decodeStream(stm) {\n    var filters = stm.dict.Filter;\n    var list = [];\n    if (filters) {\n      if (filters.t === 'name') list = [filters.v];\n      else if (filters.t === 'arr') list = filters.items.map(function (f) { return f.v; });\n    }\n    var parms = stm.dict.DecodeParms;\n    if (parms && parms.t === 'arr') parms = parms.items.length ? parms.items[0] : null;\n    if (parms && parms.t !== 'dict') parms = null;\n    var data = Promise.resolve(stm.bytes);\n    list.forEach(function (name) {\n      if (name === 'FlateDecode' || name === 'Fl') data = data.then(inflate);\n      else if (name === 'ASCIIHexDecode' || name === 'AHx') data = data.then(asciiHex);\n      else data = data.then(function () { throw new Error('Unsupported filter ' + name); });\n    });\n    return data.then(function (bytes) { return applyPredictor(bytes, parms); });\n  }\n\n  /* ------------------------------------------------------------------ xref */\n  function loadXref(doc) {\n    var s = doc.text;\n    var at = s.lastIndexOf('startxref');\n    if (at < 0) throw new Error('This file does not look like a PDF.');\n    var off = parseInt(s.slice(at + 9).trim(), 10);\n    doc.xref = {};\n    var queue = [off], seen = {}, guard = 0;\n    var chain = Promise.resolve();\n    function step() {\n      if (!queue.length || guard++ > 200) return Promise.resolve();\n      var pos = queue.shift();\n      if (seen[pos]) return step();\n      seen[pos] = 1;\n      var p = new Parser(s, pos);\n      p.ws();\n      if (s.substr(p.i, 4) === 'xref') {\n        p.i += 4;\n        for (;;) {\n          p.ws();\n          if (s.substr(p.i, 7) === 'trailer') break;\n          if (p.i >= s.length) break;\n          var start = p.num(), count = p.num();\n          if (isNaN(start) || isNaN(count)) break;\n          for (var k = 0; k < count; k++) {\n            p.ws();\n            var o = p.num(), g = p.num();\n            p.ws();\n            var type = s[p.i]; p.i++;\n            if (type === 'n' && doc.xref[start + k] === undefined) doc.xref[start + k] = { t: 1, off: o };\n          }\n        }\n        p.ws();\n        p.i += 7;\n        var dict = p.value();\n        if (dict && dict.t === 'dict') {\n          Object.keys(dict.map).forEach(function (k2) {\n            if (doc.trailer[k2] === undefined) doc.trailer[k2] = dict.map[k2];\n          });\n          var prev = dict.map.Prev;\n          if (prev && prev.t === 'num') queue.push(prev.v);\n        }\n        return step();\n      }\n      var got = p.indirect();\n      if (!got || !got.val || got.val.t !== 'stream') throw new Error('The PDF cross reference could not be read.');\n      var stm = got.val;\n      doc.objs[got.num] = stm;\n      if (stm.dict.Type && stm.dict.Type.v === 'ObjStm') doc.objstmNums = (doc.objstmNums || []).concat([got.num]);\n      var w = stm.dict.W && stm.dict.W.t === 'arr' ? stm.dict.W.items.map(function (x) { return x.v; }) : [1, 2, 1];\n      var size = stm.dict.Size && stm.dict.Size.t === 'num' ? stm.dict.Size.v : 0;\n      var index = stm.dict.Index && stm.dict.Index.t === 'arr'\n        ? stm.dict.Index.items.map(function (x) { return x.v; }) : [0, size];\n      chain = chain.then(function () {\n        return decodeStream(stm).then(function (data) {\n          var w0 = w[0], w1 = w[1], w2 = w[2], rowLen = w0 + w1 + w2;\n          function field(base, len) {\n            var v = 0;\n            for (var q = 0; q < len; q++) v = v * 256 + (data[base + q] || 0);\n            return v;\n          }\n          var row = 0;\n          for (var seg = 0; seg < index.length; seg += 2) {\n            var first = index[seg], n = index[seg + 1];\n            for (var i = 0; i < n; i++) {\n              var base = row * rowLen;\n              row++;\n              if (base + rowLen > data.length) break;\n              var type = w0 === 0 ? 1 : field(base, w0);\n              var f2 = field(base + w0, w1);\n              var f3 = field(base + w0 + w1, w2);\n              if (doc.xref[first + i] !== undefined) continue;\n              if (type === 1) doc.xref[first + i] = { t: 1, off: f2 };\n              else if (type === 2) doc.xref[first + i] = { t: 2, stm: f2, idx: f3 };\n            }\n          }\n          if (stm.dict.Root && doc.trailer.Root === undefined) doc.trailer.Root = stm.dict.Root;\n          if (stm.dict.Info && doc.trailer.Info === undefined) doc.trailer.Info = stm.dict.Info;\n          if (stm.dict.Prev && stm.dict.Prev.t === 'num') queue.push(stm.dict.Prev.v);\n        });\n      });\n      return chain.then(step);\n    }\n    return step().then(function () {\n      if (!doc.trailer.Root) throw new Error('The PDF has no document catalog.');\n      return doc;\n    });\n  }\n\n  /* ------------------------------------------------------------------ pages */\n  Doc.prototype.pages = function () {\n    var self = this;\n    var root = this.obj(this.trailer.Root.num);\n    var pagesRef = root && root.map ? root.map.Pages : null;\n    if (!pagesRef || pagesRef.t !== 'ref') return [];\n    var out = [];\n    function walk(ref, inherited, depth) {\n      if (depth > 64 || !ref || ref.t !== 'ref') return;\n      var node = self.obj(ref.num);\n      if (!node || node.t !== 'dict') return;\n      var inh = Object.assign({}, inherited);\n      ['Resources', 'MediaBox', 'CropBox', 'Rotate'].forEach(function (key) {\n        if (node.map[key] !== undefined) inh[key] = node.map[key];\n      });\n      var type = node.map.Type && node.map.Type.v;\n      if (type === 'Pages' || (node.map.Kids && !node.map.Contents)) {\n        var kids = node.map.Kids;\n        if (kids && kids.t === 'arr') {\n          kids.items.forEach(function (kid) { walk(kid, inh, depth + 1); });\n        }\n        return;\n      }\n      out.push({ ref: ref, dict: node.map, inherited: inh, num: ref.num });\n    }\n    walk(pagesRef, {}, 0);\n    return out;\n  };\n\n  /* ---------------------------------------------------------------- writing */\n  function Writer() {\n    this.parts = [];\n    this.len = 0;\n    this.offsets = {};\n    this.next = 1;\n    this.alloc = {};\n  }\n  Writer.prototype.push = function (u8) {\n    this.parts.push(u8);\n    this.len += u8.length;\n  };\n  Writer.prototype.pushText = function (str) { this.push(toBytes(str)); };\n\n  function numStr(n) {\n    if (Number.isInteger(n)) return String(n);\n    return String(Math.round(n * 10000) / 10000);\n  }\n\n  function serialize(val, writer, ctx) {\n    if (val === null || val === undefined || val.t === 'null') return 'null';\n    switch (val.t) {\n      case 'name': return '/' + val.v.replace(/[^!-~]|[#()<>\\[\\]{}\\/%]/g, function (ch) {\n        return '#' + ('0' + ch.charCodeAt(0).toString(16)).slice(-2);\n      });\n      case 'num': return numStr(val.v);\n      case 'bool': return val.v ? 'true' : 'false';\n      case 'str': {\n        var s = '';\n        for (var i = 0; i < val.bytes.length; i++) {\n          var b = val.bytes[i];\n          if (b === 40 || b === 41 || b === 92) s += '\\\\' + String.fromCharCode(b);\n          else if (b < 32 || b > 126) s += '\\\\' + ('00' + b.toString(8)).slice(-3);\n          else s += String.fromCharCode(b);\n        }\n        return '(' + s + ')';\n      }\n      case 'arr': return '[' + val.items.map(function (v) { return serialize(v, writer, ctx); }).join(' ') + ']';\n      // Every ref reaching serialize has already been mapped to a number in the new file by\n      // copyValue, or was built with a new-file number (page tree, font). Mapping it again\n      // here would allocate a second object for a source number that happens to match, which\n      // is how images and object streams ended up inside a page's /Contents.\n      case 'ref': return val.num + ' 0 R';\n      case 'dict': {\n        var out = '<<';\n        Object.keys(val.map).forEach(function (key) {\n          if (val.map[key] === undefined) return;\n          out += ' /' + key + ' ' + serialize(val.map[key], writer, ctx);\n        });\n        return out + ' >>';\n      }\n      default: return 'null';\n    }\n  }\n\n  function rewritePages(sources, picks, options) {\n    // sources: [{doc, pages}] ; picks: [{src, index}] in the wanted order\n    var writer = new Writer();\n    // The header goes in first so every offset we record matches the final file.\n    writer.pushText('%PDF-1.7\\n%\\u00e2\\u00e3\\u00cf\\u00d3\\n');\n    var ctx = { map: {}, queue: [], sources: sources };\n    var allocated = {};\n\n    ctx.src = 0;\n    ctx.ref = function (num) {\n      var key = ctx.src + ':' + num;\n      if (allocated[key]) return allocated[key];\n      var newNum = writer.next++;\n      allocated[key] = newNum;\n      ctx.queue.push({ src: ctx.src, num: num, newNum: newNum });\n      return newNum;\n    };\n\n    // Page tree objects first so the numbers are stable.\n    var pageNums = [];\n    var pagesNum = writer.next++;\n    var catalogNum = writer.next++;\n    picks.forEach(function (pick) {\n      pageNums.push(writer.next++);\n    });\n\n    var pageObjects = [];\n    picks.forEach(function (pick, i) {\n      var src = sources[pick.src];\n      var page = src.pages[pick.index];\n      if (!page) throw new Error('A page in the chosen range could not be read.');\n      var map = {};\n      var key;\n      for (key in page.dict) {\n        if (!Object.prototype.hasOwnProperty.call(page.dict, key)) continue;\n        if (key === 'Parent') continue;\n        map[key] = page.dict[key];\n      }\n      ['Resources', 'MediaBox', 'CropBox', 'Rotate'].forEach(function (k2) {\n        if (map[k2] === undefined && page.inherited[k2] !== undefined) map[k2] = page.inherited[k2];\n      });\n      if (options.rotate && options.rotate[i]) {\n        var base = map.Rotate && map.Rotate.t === 'num' ? map.Rotate.v : 0;\n        map.Rotate = { t: 'num', v: (((base + options.rotate[i]) % 360) + 360) % 360 };\n      }\n      map.Parent = { t: 'ref', num: pagesNum };\n      pageObjects.push({ num: pageNums[i], map: map, src: pick.src });\n    });\n\n    var fontNum = null;\n    if (options.pageNumbers || options.watermark) {\n      fontNum = writer.next++;\n    }\n\n    // Walk every value, copying referenced objects across.\n    function copyValue(val, srcIdx) {\n      if (!val || typeof val !== 'object') return val;\n      if (val.t === 'ref') return { t: 'ref', num: ctx.ref(val.num) };\n      if (val.t === 'arr') return { t: 'arr', items: val.items.map(function (v) { return copyValue(v, srcIdx); }) };\n      if (val.t === 'dict') {\n        var m = {};\n        Object.keys(val.map).forEach(function (k) { m[k] = copyValue(val.map[k], srcIdx); });\n        return { t: 'dict', map: m };\n      }\n      return val;\n    }\n\n    var finalPages = pageObjects.map(function (po) {\n      ctx.src = po.src;\n      var map = {};\n      Object.keys(po.map).forEach(function (k) {\n        // /Parent points at a number in the NEW file, not in the source, so it must not\n        // be treated as a source reference. It is set again below.\n        if (k === 'Parent') return;\n        map[k] = copyValue(po.map[k], po.src);\n      });\n      map.Parent = { t: 'ref', num: pagesNum };\n      return { num: po.num, map: map, src: po.src };\n    });\n\n    // Optional page numbers and watermark: append our own content stream.\n    if (fontNum) {\n      finalPages.forEach(function (pg, i) {\n        ctx.src = pg.src;\n        var box = pg.map.MediaBox;\n        var width = 595, height = 842;\n        if (box && box.t === 'arr' && box.items.length === 4) {\n          width = Math.abs(box.items[2].v - box.items[0].v);\n          height = Math.abs(box.items[3].v - box.items[1].v);\n        }\n        var res = pg.map.Resources;\n        if (!res || res.t !== 'dict') {\n          res = { t: 'dict', map: {} };\n          pg.map.Resources = res;\n        }\n        if (!res.map.Font || res.map.Font.t !== 'dict') res.map.Font = { t: 'dict', map: {} };\n        if (!res.map.Font.map.F1) res.map.Font.map.F1 = { t: 'ref', num: fontNum };\n        var ops = [];\n        if (options.pageNumbers) {\n          var label = options.pageLabel ? options.pageLabel(i + 1, finalPages.length) : String(i + 1);\n          ops.push('q 1 0 0 1 0 0 cm BT /F1 ' + (options.pageSize || 11) + ' Tf 0.1 0.1 0.1 rg ' +\n            (width / 2 - 8) + ' ' + (options.pageMargin || 18) + ' Td (' + escapeText(label) + ') Tj ET Q');\n        }\n        if (options.watermark) {\n          var text = escapeText(options.watermark);\n          var angle = Math.atan2(height, width);\n          var cx = width / 2, cy = height / 2;\n          var cos = Math.cos(angle), sin = Math.sin(angle);\n          ops.push('q BT /F1 ' + (options.waterSize || 44) + ' Tf 0.55 0.55 0.55 rg ' +\n            numStr(cos) + ' ' + numStr(sin) + ' ' + numStr(-sin) + ' ' + numStr(cos) + ' ' +\n            numStr(cx) + ' ' + numStr(cy) + ' Tm (' + text + ') Tj ET Q');\n        }\n        var content = toBytes(ops.join('\\n'));\n        var streamNum = writer.next++;\n        writer.pushText(streamNum + ' 0 obj\\n<< /Length ' + content.length + ' >>\\nstream\\n');\n        writer.push(content);\n        writer.pushText('\\nendstream\\nendobj\\n');\n        var existing = pg.map.Contents;\n        var newContents;\n        if (!existing) newContents = { t: 'arr', items: [{ t: 'ref', num: streamNum }] };\n        else if (existing.t === 'arr') newContents = { t: 'arr', items: existing.items.concat([{ t: 'ref', num: streamNum }]) };\n        else newContents = { t: 'arr', items: [existing, { t: 'ref', num: streamNum }] };\n        pg.map.Contents = newContents;\n      });\n    }\n\n    // Write the page objects.\n    finalPages.forEach(function (pg) {\n      writer.offsets[pg.num] = writer.len;\n      writer.pushText(pg.num + ' 0 obj\\n' + serialize({ t: 'dict', map: pg.map }, writer, ctx) + '\\nendobj\\n');\n    });\n\n    // Write the pages tree and the catalog.\n    writer.offsets[pagesNum] = writer.len;\n    writer.pushText(pagesNum + ' 0 obj\\n<< /Type /Pages /Kids [' +\n      pageNums.map(function (n) { return n + ' 0 R'; }).join(' ') + '] /Count ' + pageNums.length + ' >>\\nendobj\\n');\n    writer.offsets[catalogNum] = writer.len;\n    writer.pushText(catalogNum + ' 0 obj\\n<< /Type /Catalog /Pages ' + pagesNum + ' 0 R >>\\nendobj\\n');\n\n    if (fontNum) {\n      writer.offsets[fontNum] = writer.len;\n      writer.pushText(fontNum + ' 0 obj\\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica ' +\n        '/Encoding /WinAnsiEncoding >>\\nendobj\\n');\n    }\n\n    // Now copy every object the pages point at.\n    var wrote = {};\n    function drain() {\n      if (!ctx.queue.length) return Promise.resolve();\n      var job = ctx.queue.shift();\n      if (wrote[job.newNum]) return drain();\n      wrote[job.newNum] = 1;\n      var doc = sources[job.src].doc;\n      ctx.src = job.src;\n      return materialize(doc, job.num).then(function (val) {\n        if (!val) {\n          writer.offsets[job.newNum] = writer.len;\n          writer.pushText(job.newNum + ' 0 obj\\nnull\\nendobj\\n');\n          return drain();\n        }\n        if (val.t === 'stream') {\n          var dict = {};\n          Object.keys(val.dict).forEach(function (k) {\n            if (k === 'Length') return;\n            dict[k] = copyValue(val.dict[k], job.src);\n          });\n          dict.Length = { t: 'num', v: val.bytes.length };\n          writer.offsets[job.newNum] = writer.len;\n          writer.pushText(job.newNum + ' 0 obj\\n' + serialize({ t: 'dict', map: dict }, writer, ctx) + '\\nstream\\n');\n          writer.push(val.bytes);\n          writer.pushText('\\nendstream\\nendobj\\n');\n        } else {\n          writer.offsets[job.newNum] = writer.len;\n          writer.pushText(job.newNum + ' 0 obj\\n' + serialize(copyValue(val, job.src), writer, ctx) + '\\nendobj\\n');\n        }\n        return drain();\n      });\n    }\n\n    // Ensure objects that live inside object streams are pulled out first.\n    function materialize(doc, num) {\n      var entry = doc.xref[num];\n      if (entry && entry.t === 2) {\n        return doc.loadObjStm(entry.stm).then(function () { return doc.obj(num); });\n      }\n      return Promise.resolve(doc.obj(num));\n    }\n\n    return drain().then(function () {\n      var xrefAt = writer.len;\n      var count = writer.next;\n      var table = 'xref\\n0 ' + count + '\\n0000000000 65535 f \\n';\n      for (var i = 1; i < count; i++) {\n        var off = writer.offsets[i] || 0;\n        table += ('0000000000' + off).slice(-10) + ' 00000 n \\n';\n      }\n      writer.pushText(table);\n      writer.pushText('trailer\\n<< /Size ' + count + ' /Root ' + catalogNum + ' 0 R >>\\nstartxref\\n' + xrefAt + '\\n%%EOF\\n');\n      return concat(writer.parts);\n    });\n  }\n\n  function escapeText(str) {\n    return String(str).replace(/[\\\\()]/g, function (ch) { return '\\\\' + ch; })\n      .replace(/[^\\x20-\\x7e]/g, '?');\n  }\n\n  /* -------------------------------------------------------------------- API */\n  function load(u8) {\n    var doc = new Doc();\n    doc.text = latin1(u8);\n    if (doc.text.indexOf('%PDF') !== 0) {\n      var at = doc.text.indexOf('%PDF');\n      if (at < 0) return Promise.reject(new Error('This file does not look like a PDF.'));\n    }\n    return loadXref(doc).then(function () {\n      var objstms = Object.keys(doc.xref).filter(function (num) {\n        return doc.xref[num] && doc.xref[num].t === 2;\n      }).map(function (num) { return doc.xref[num].stm; });\n      var unique = objstms.filter(function (v, i, a) { return a.indexOf(v) === i; });\n      var chain = Promise.resolve();\n      unique.forEach(function (stmNum) {\n        chain = chain.then(function () { return doc.loadObjStm(stmNum); });\n      });\n      return chain.then(function () {\n        doc.pageList = doc.pages();\n        if (!doc.pageList.length) throw new Error('No pages were found in this PDF.');\n        return doc;\n      });\n    });\n  }\n\n  function build(sources, picks, options) {\n    return rewritePages(sources, picks, options || {});\n  }\n\n  function merge(docs) {\n    var sources = docs.map(function (doc) { return { doc: doc, pages: doc.pageList }; });\n    var picks = [];\n    sources.forEach(function (src, si) {\n      src.pages.forEach(function (pg, pi) { picks.push({ src: si, index: pi }); });\n    });\n    return build(sources, picks, {});\n  }\n\n  function pick(doc, indices, options) {\n    var sources = [{ doc: doc, pages: doc.pageList }];\n    var picks = indices.map(function (i) { return { src: 0, index: i }; });\n    return build(sources, picks, options || {});\n  }\n\n  function pageCount(u8) {\n    return load(u8).then(function (doc) { return doc.pageList.length; });\n  }\n\n  root.PDFTK = {\n    load: load,\n    merge: merge,\n    pick: pick,\n    pageCount: pageCount,\n    latin1: latin1,\n    toBytes: toBytes\n  };\n})(typeof window !== 'undefined' ? window : globalThis);\n"

PDFTOOLS_JS = r"""
(function(){
  var status=document.getElementById('pdf-status');
  var results=document.getElementById('pdf-results');
  var chosen=[];      // files picked for merging, in the order shown
  function say(text){ if(status){ status.textContent=text; } }
  function human(bytes){
    if(bytes<1024){ return bytes+' bytes'; }
    if(bytes<1048576){ return (bytes/1024).toFixed(0)+' KB'; }
    return (bytes/1048576).toFixed(1)+' MB';
  }
  function save(blob, name){
    var url=URL.createObjectURL(blob);
    var p=document.createElement('p');
    var a=document.createElement('a');
    a.href=url; a.download=name; a.className='aj-btn aj-play';
    a.textContent='Save '+name+' ('+human(blob.size)+')';
    p.appendChild(a); results.appendChild(p);
    return a;
  }
  function readFile(file){
    return new Promise(function(resolve, reject){
      var reader=new FileReader();
      reader.onload=function(){ resolve(new Uint8Array(reader.result)); };
      reader.onerror=function(){ reject(new Error('The file could not be read from your phone.')); };
      reader.readAsArrayBuffer(file);
    });
  }
  function open(file){
    return readFile(file).then(function(bytes){
      return window.PDFTK.load(bytes);
    }).then(function(doc){
      if(!doc||!doc.pageList||!doc.pageList.length){
        throw new Error(file.name+' has no pages that this tool can read.');
      }
      return doc;
    });
  }
  function failed(name, error){
    var why=(error&&error.message)?error.message:'it could not be opened';
    if(/encrypt|password/i.test(why)){ why='it asks for a password, and this tool cannot open a locked PDF'; }
    say(name+': '+why+'.');
  }

  // ---- merging ----
  var list=document.getElementById('pdf-merge-list');
  var picker=document.getElementById('pdf-merge-files');
  function draw(){
    list.textContent='';
    chosen.forEach(function(file, i){
      var li=document.createElement('li');
      var name=document.createElement('span');
      name.className='aj-pdf-name';
      name.textContent=(i+1)+'. '+file.name;
      li.appendChild(name);
      function button(label, action, disabled){
        var b=document.createElement('button');
        b.type='button'; b.className='aj-btn'; b.textContent=label;
        b.disabled=!!disabled;
        b.addEventListener('click', action);
        li.appendChild(b);
      }
      button('Move up', function(){ var f=chosen[i]; chosen[i]=chosen[i-1]; chosen[i-1]=f; draw(); }, i===0);
      button('Move down', function(){ var f=chosen[i]; chosen[i]=chosen[i+1]; chosen[i+1]=f; draw(); }, i===chosen.length-1);
      button('Remove', function(){ chosen.splice(i,1); draw(); }, false);
      list.appendChild(li);
    });
    var go=document.getElementById('pdf-merge-go');
    if(go){ go.disabled=chosen.length<2; }
  }
  if(picker){
    picker.addEventListener('change', function(){
      Array.prototype.forEach.call(picker.files||[], function(file){
        if(!/\.pdf$/i.test(file.name)){ say(file.name+' is not a PDF, so it was left out.'); return; }
        chosen.push(file);
      });
      picker.value='';
      draw();
      say(chosen.length+(chosen.length===1?' PDF chosen.':' PDFs chosen.')+' Put them in order, then merge.');
    });
  }
  var mergeGo=document.getElementById('pdf-merge-go');
  if(mergeGo){
    mergeGo.addEventListener('click', function(){
      if(chosen.length<2){ say('Choose at least two PDFs to merge.'); return; }
      mergeGo.disabled=true;
      results.textContent='';
      say('Merging '+chosen.length+' PDFs. A big file takes a few seconds.');
      var docs=[];
      var chain=Promise.resolve();
      chosen.forEach(function(file){
        chain=chain.then(function(){
          return open(file).then(function(doc){ docs.push(doc); });
        });
      });
      chain.then(function(){
        return window.PDFTK.merge(docs);
      }).then(function(bytes){
        var pages=docs.reduce(function(sum, doc){ return sum+doc.pageList.length; }, 0);
        save(new Blob([bytes], {type:'application/pdf'}), 'merged.pdf');
        say('Merged '+docs.length+' PDFs into one file with '+pages+' pages. Press the link under the buttons to save it.');
        mergeGo.disabled=false;
      }).catch(function(error){
        failed('Merging', error);
        mergeGo.disabled=false;
      });
    });
  }

  // ---- splitting and extracting ----
  function parseRanges(text, total){
    var wanted=[], parts=[];
    text.split(',').forEach(function(piece){
      var part=piece.trim();
      if(!part){ return; }
      var one=/^(\d+)$/.exec(part);
      var span=/^(\d+)\s*-\s*(\d+)$/.exec(part);
      if(one){
        var n=parseInt(one[1],10);
        if(n<1||n>total){ throw new Error('Page '+n+' is not in this file, which has '+total+' pages.'); }
        wanted.push(n-1); parts.push([n-1]);
      }else if(span){
        var a=parseInt(span[1],10), b=parseInt(span[2],10);
        if(a<1||b<1||a>total||b>total){ throw new Error('Pages '+a+' to '+b+' are not all in this file, which has '+total+' pages.'); }
        if(b<a){ throw new Error('The range '+part+' runs backwards.'); }
        var group=[];
        for(var i=a;i<=b;i++){ wanted.push(i-1); group.push(i-1); }
        parts.push(group);
      }else{
        throw new Error('"'+part+'" is not a page number or a range like 3-7.');
      }
    });
    if(!wanted.length){ throw new Error('Type the pages you want, for example 1-3, 5.'); }
    return {all: wanted, parts: parts};
  }
  var splitFile=document.getElementById('pdf-split-file');
  var splitText=document.getElementById('pdf-split-range');
  function splitJob(separate){
    var file=splitFile && splitFile.files && splitFile.files[0];
    if(!file){ say('Choose the PDF you want to split.'); return; }
    if(!/\.pdf$/i.test(file.name)){ say('That file is not a PDF.'); return; }
    results.textContent='';
    say('Opening '+file.name+'.');
    open(file).then(function(doc){
      var total=doc.pageList.length;
      var plan=parseRanges(splitText.value, total);
      var base=file.name.replace(/\.pdf$/i, '');
      if(!separate){
        return window.PDFTK.pick(doc, plan.all, {}).then(function(bytes){
          save(new Blob([bytes], {type:'application/pdf'}), base+'-pages.pdf');
          say('Saved '+plan.all.length+' pages from '+file.name+' as one file. Press the link under the buttons to save it.');
        });
      }
      var chain=Promise.resolve();
      var made=0;
      plan.parts.forEach(function(group, index){
        chain=chain.then(function(){
          return window.PDFTK.pick(doc, group, {}).then(function(bytes){
            var label=(group.length===1)?String(group[0]+1):(group[0]+1)+'-'+(group[group.length-1]+1);
            save(new Blob([bytes], {type:'application/pdf'}), base+'-'+label+'.pdf');
            made++;
          });
        });
      });
      return chain.then(function(){
        say('Saved '+made+(made===1?' file':' files')+' from '+file.name+'. Each has its own link under the buttons.');
      });
    }).catch(function(error){
      failed(file.name, error);
    });
  }
  var extract=document.getElementById('pdf-split-one');
  if(extract){ extract.addEventListener('click', function(){ splitJob(false); }); }
  var each=document.getElementById('pdf-split-each');
  if(each){ each.addEventListener('click', function(){ splitJob(true); }); }
  draw();
})();
"""

IMAGES_JS = """
(function(){
  var status=document.getElementById('img-status');
  function say(text){ if(status){ status.textContent=text; } }
  function size(bytes){
    if(bytes<1024){ return bytes+' bytes'; }
    if(bytes<1048576){ return (bytes/1024).toFixed(0)+' KB'; }
    return (bytes/1048576).toFixed(1)+' MB';
  }
  function download(blob, name){
    var url=URL.createObjectURL(blob);
    var a=document.createElement('a');
    a.href=url; a.download=name;
    document.body.appendChild(a); a.click();
    setTimeout(function(){ URL.revokeObjectURL(url); if(a.parentNode){a.parentNode.removeChild(a);} }, 5000);
  }
  function loadImage(file){
    return new Promise(function(resolve, reject){
      if(!file || file.type.indexOf('image/')!==0){
        reject(new Error((file&&file.name?file.name:'That file')+' is not an image.'));
        return;
      }
      var url=URL.createObjectURL(file);
      var img=new Image();
      img.onload=function(){ resolve({img:img, url:url}); };
      img.onerror=function(){ URL.revokeObjectURL(url); reject(new Error((file.name||'That file')+' could not be opened as an image.')); };
      img.src=url;
    });
  }
  function canvasFor(img, maxSide){
    var w=img.naturalWidth, h=img.naturalHeight;
    if(maxSide && Math.max(w,h)>maxSide){
      var scale=maxSide/Math.max(w,h);
      w=Math.round(w*scale); h=Math.round(h*scale);
    }
    var canvas=document.createElement('canvas');
    canvas.width=Math.max(1,w); canvas.height=Math.max(1,h);
    var ctx=canvas.getContext('2d');
    ctx.fillStyle='#ffffff';
    ctx.fillRect(0,0,canvas.width,canvas.height);
    ctx.drawImage(img,0,0,canvas.width,canvas.height);
    return canvas;
  }
  function toBlob(canvas, type, quality){
    return new Promise(function(resolve, reject){
      canvas.toBlob(function(blob){
        if(!blob){ reject(new Error('The browser could not make that file.')); return; }
        resolve(blob);
      }, type, quality);
    });
  }
  function strBytes(text){
    var u8=new Uint8Array(text.length);
    for(var i=0;i<text.length;i++){ u8[i]=text.charCodeAt(i)&0xff; }
    return u8;
  }
  function buildPdf(images){
    var chunks=[], total=0;
    function push(part){
      var u8=(typeof part==='string')?strBytes(part):part;
      chunks.push(u8); total+=u8.length; return total;
    }
    var offsets={};
    push('%PDF-1.4\\n%\\u00e2\\u00e3\\u00cf\\u00d3\\n');
    var count=images.length;
    var catalog=1, pages=2;
    var pageNums=[], contentNums=[], imageNums=[];
    for(var i=0;i<count;i++){ pageNums.push(3+i*3); contentNums.push(4+i*3); imageNums.push(5+i*3); }
    var kids=pageNums.map(function(n){ return n+' 0 R'; }).join(' ');
    offsets[catalog]=total;
    push(catalog+' 0 obj\\n<< /Type /Catalog /Pages '+pages+' 0 R >>\\nendobj\\n');
    offsets[pages]=total;
    push(pages+' 0 obj\\n<< /Type /Pages /Kids ['+kids+'] /Count '+count+' >>\\nendobj\\n');
    var A4W=595.28, A4H=841.89;
    for(var j=0;j<count;j++){
      var im=images[j];
      var landscape=im.w>im.h;
      var pw=landscape?A4H:A4W, ph=landscape?A4W:A4H;
      var scale=Math.min(pw/im.w, ph/im.h);
      var dw=im.w*scale, dh=im.h*scale;
      var dx=(pw-dw)/2, dy=(ph-dh)/2;
      var content='q '+dw.toFixed(2)+' 0 0 '+dh.toFixed(2)+' '+dx.toFixed(2)+' '+dy.toFixed(2)+' cm /Im0 Do Q';
      offsets[pageNums[j]]=total;
      push(pageNums[j]+' 0 obj\\n<< /Type /Page /Parent '+pages+' 0 R /MediaBox [0 0 '+
        pw.toFixed(2)+' '+ph.toFixed(2)+'] /Resources << /XObject << /Im0 '+imageNums[j]+' 0 R >> >> '+
        '/Contents '+contentNums[j]+' 0 R >>\\nendobj\\n');
      offsets[contentNums[j]]=total;
      push(contentNums[j]+' 0 obj\\n<< /Length '+content.length+' >>\\nstream\\n'+content+'\\nendstream\\nendobj\\n');
      offsets[imageNums[j]]=total;
      push(imageNums[j]+' 0 obj\\n<< /Type /XObject /Subtype /Image /Width '+im.w+' /Height '+im.h+
        ' /ColorSpace /DeviceRGB /BitsPerComponent 8 /Filter /DCTDecode /Length '+im.data.length+' >>\\nstream\\n');
      push(im.data);
      push('\\nendstream\\nendobj\\n');
    }
    var xrefAt=total, maxObj=3*count+2;
    var table='xref\\n0 '+(maxObj+1)+'\\n0000000000 65535 f \\n';
    for(var k=1;k<=maxObj;k++){
      var off=offsets[k]||0;
      table+=('0000000000'+off).slice(-10)+' 00000 n \\n';
    }
    push(table);
    push('trailer\\n<< /Size '+(maxObj+1)+' /Root '+catalog+' 0 R >>\\nstartxref\\n'+xrefAt+'\\n%%EOF\\n');
    var out=new Uint8Array(total), at=0;
    for(var m=0;m<chunks.length;m++){ out.set(chunks[m], at); at+=chunks[m].length; }
    return out;
  }

  var pdfInput=document.getElementById('img-pdf-files');
  var pdfButton=document.getElementById('img-pdf-make');
  var pdfQuality=document.getElementById('img-pdf-quality');
  if(pdfButton&&pdfInput){
    pdfButton.addEventListener('click', function(){
      var files=pdfInput.files;
      if(!files||!files.length){ say('Choose at least one picture first.'); return; }
      pdfButton.disabled=true;
      say('Making the PDF from '+files.length+(files.length===1?' picture':' pictures')+'.');
      var quality=parseFloat(pdfQuality&&pdfQuality.value||'0.85');
      var images=[];
      var chain=Promise.resolve();
      Array.prototype.forEach.call(files, function(file){
        chain=chain.then(function(){
          return loadImage(file).then(function(loaded){
            var canvas=canvasFor(loaded.img, 2200);
            URL.revokeObjectURL(loaded.url);
            return toBlob(canvas, 'image/jpeg', quality).then(function(blob){
              return blob.arrayBuffer().then(function(buf){
                images.push({w:canvas.width, h:canvas.height, data:new Uint8Array(buf)});
              });
            });
          });
        });
      });
      chain.then(function(){
        if(!images.length){ throw new Error('No pictures could be read.'); }
        var pdf=buildPdf(images);
        var blob=new Blob([pdf], {type:'application/pdf'});
        download(blob, 'AJ-Library-images.pdf');
        say('Made a PDF with '+images.length+(images.length===1?' page':' pages')+', '+size(blob.size)+'. It is saved in your downloads.');
      }).catch(function(err){
        say(err&&err.message?err.message:'The PDF could not be made.');
      }).then(function(){ pdfButton.disabled=false; });
    });
  }

  var oneInput=document.getElementById('img-one-file');
  var oneButton=document.getElementById('img-one-make');
  var oneFormat=document.getElementById('img-one-format');
  var oneQuality=document.getElementById('img-one-quality');
  var oneSize=document.getElementById('img-one-size');
  if(oneButton&&oneInput){
    oneButton.addEventListener('click', function(){
      var file=oneInput.files&&oneInput.files[0];
      if(!file){ say('Choose a picture first.'); return; }
      var format=(oneFormat&&oneFormat.value)||'image/jpeg';
      var quality=parseFloat((oneQuality&&oneQuality.value)||'0.8');
      var maxSide=parseInt((oneSize&&oneSize.value)||'0',10);
      oneButton.disabled=true;
      say('Working on '+file.name+'.');
      loadImage(file).then(function(loaded){
        var canvas=canvasFor(loaded.img, maxSide);
        URL.revokeObjectURL(loaded.url);
        return toBlob(canvas, format, quality).then(function(blob){
          var ext=format==='image/png'?'png':(format==='image/webp'?'webp':'jpg');
          var name=(file.name.replace(/\\.[^.]+$/,'')||'picture')+'-aj.'+ext;
          download(blob, name);
          var saved=file.size-blob.size;
          var note=saved>0
            ? 'Saved '+size(saved)+' ('+Math.round(saved*100/file.size)+'% smaller).'
            : 'This one came out '+size(-saved)+' larger, because the original was already small or already compressed.';
          say('Done: '+canvas.width+' by '+canvas.height+', '+size(blob.size)+' from '+size(file.size)+'. '+note+' Saved in your downloads.');
        });
      }).catch(function(err){
        say(err&&err.message?err.message:'That picture could not be changed.');
      }).then(function(){ oneButton.disabled=false; });
    });
  }
})();
"""


def pdf_page(settings):
    body = ['<h2>PDF merge and split</h2>', tool_tabs(settings, 'pdf'),
            '<section class="aj-card">',
            '<h3>Merge PDFs</h3>',
            '<p class="aj-note">Choose two or more PDFs. They are joined in the order shown below, so use '
            'Move up and Move down until the order is right. The files are joined inside your browser and '
            'nothing is uploaded anywhere.</p>',
            '<div class="aj-field"><label for="pdf-merge-files">Choose the PDFs</label>'
            '<input id="pdf-merge-files" type="file" accept="application/pdf,.pdf" multiple></div>',
            '<h4>Files to merge, in order</h4>',
            '<ol class="aj-pdf-list" id="pdf-merge-list"></ol>',
            '<p><button class="aj-btn aj-play" type="button" id="pdf-merge-go" disabled>Merge the PDFs</button></p>',
            '</section>',
            '<section class="aj-card">',
            '<h3>Split or extract pages</h3>',
            '<p class="aj-note">Choose one PDF and type the pages you want, for example 1-3, 5, 8-10. '
            '"Save as one PDF" keeps them in a single file. "Save each range" gives every comma-separated '
            'part its own file, so 1-3, 7 gives two files. The page numbers are the numbers shown by your '
            'PDF reader.</p>',
            '<div class="aj-field"><label for="pdf-split-file">Choose a PDF</label>'
            '<input id="pdf-split-file" type="file" accept="application/pdf,.pdf"></div>',
            '<div class="aj-field"><label for="pdf-split-range">Pages</label>'
            '<input id="pdf-split-range" type="text" inputmode="numeric" value="1-3" '
            'placeholder="1-3, 5, 8-10" autocomplete="off"></div>',
            '<p><button class="aj-btn aj-play" type="button" id="pdf-split-one">Save as one PDF</button> '
            '<button class="aj-btn aj-play" type="button" id="pdf-split-each">Save each range</button></p>',
            '</section>',
            '<section class="aj-card">',
            '<h3>What this tool will not do</h3>',
            '<p class="aj-note">A PDF that asks for a password is refused with a plain message, because this '
            'tool cannot unlock one. Pages are copied as they are: nothing is re-compressed and nothing is '
            'rewritten, so a merged file is about the size of its parts added together.</p>',
            '</section>',
            '<div id="pdf-results" aria-live="polite"></div>',
            _status('pdf-status'),
            '<noscript><p class="aj-note">This tool needs JavaScript. Turn JavaScript on to use it.</p></noscript>']
    return start_page(settings, 'pdf', 'PDF merge and split') + ''.join(body) + finish_page(PDFTK_JS + PDFTOOLS_JS)


def images_page(settings):
    body = ['<h2>Image tools</h2>', tool_tabs(settings, 'images'),
            '<section class="aj-card">',
            '<h3>Pictures to PDF</h3>',
            '<p class="aj-note">Choose one or more pictures. Each becomes one page of a PDF, in the order you '
            'picked them. The pictures are turned into JPEG inside your browser.</p>',
            '<div class="aj-field"><label for="img-pdf-files">Choose pictures</label>'
            '<input id="img-pdf-files" type="file" accept="image/*" multiple></div>',
            '<div class="aj-field"><label for="img-pdf-quality">Picture quality</label>'
            '<select id="img-pdf-quality"><option value="0.95">Best (larger file)</option>'
            '<option value="0.85" selected>Good</option><option value="0.7">Smaller file</option></select></div>',
            '<p><button class="aj-btn aj-play" type="button" id="img-pdf-make">Make the PDF</button></p>',
            '</section>',
            '<section class="aj-card">',
            '<h3>Compress, resize or change the format</h3>',
            '<p class="aj-note">One picture at a time. Resizing to a smaller size and choosing a lower quality '
            'is what makes a file smaller; a picture that is already small may not shrink at all, and this page '
            'will say so plainly.</p>',
            '<div class="aj-field"><label for="img-one-file">Choose a picture</label>'
            '<input id="img-one-file" type="file" accept="image/*"></div>',
            '<div class="aj-field"><label for="img-one-format">Save it as</label>'
            '<select id="img-one-format"><option value="image/jpeg" selected>JPEG</option>'
            '<option value="image/png">PNG</option><option value="image/webp">WebP</option></select></div>',
            '<div class="aj-field"><label for="img-one-size">Longest side</label>'
            '<select id="img-one-size"><option value="0" selected>Keep the original size</option>'
            '<option value="2400">2400 pixels</option><option value="1600">1600 pixels</option>'
            '<option value="1200">1200 pixels</option><option value="800">800 pixels</option></select></div>',
            '<div class="aj-field"><label for="img-one-quality">JPEG or WebP quality</label>'
            '<select id="img-one-quality"><option value="0.9">High</option>'
            '<option value="0.8" selected>Medium</option><option value="0.6">Low, smallest file</option></select></div>',
            '<p><button class="aj-btn aj-play" type="button" id="img-one-make">Make the file</button></p>',
            '</section>',
            _status('img-status'),
            '<noscript><p class="aj-note">These tools need JavaScript. Turn JavaScript on to use them.</p></noscript>']
    return start_page(settings, 'images', 'Image tools') + ''.join(body) + finish_page(IMAGES_JS)


DENOISE_JS = r"""
(function(){
  var file=document.getElementById('dn-file');
  var strength=document.getElementById('dn-strength');
  var go=document.getElementById('dn-go');
  var status=document.getElementById('dn-status');
  var results=document.getElementById('dn-results');
  if(!go){ return; }
  var ctxAudio=null, buffer=null, name='sound';
  function say(t){ if(status){ status.textContent=t; } }
  function human(b){
    if(b<1048576){ return (b/1024).toFixed(0)+' KB'; }
    return (b/1048576).toFixed(1)+' MB';
  }
  function wavBlob(channels, rate){
    var n=channels[0].length, count=channels.length, bytes=44+n*count*2;
    var buf=new ArrayBuffer(bytes), view=new DataView(buf);
    function str(o,t){ for(var i=0;i<t.length;i++){ view.setUint8(o+i,t.charCodeAt(i)); } }
    str(0,'RIFF'); view.setUint32(4,bytes-8,true); str(8,'WAVE'); str(12,'fmt ');
    view.setUint32(16,16,true); view.setUint16(20,1,true); view.setUint16(22,count,true);
    view.setUint32(24,rate,true); view.setUint32(28,rate*count*2,true);
    view.setUint16(32,count*2,true); view.setUint16(34,16,true);
    str(36,'data'); view.setUint32(40,n*count*2,true);
    var off=44;
    for(var i=0;i<n;i++){
      for(var c=0;c<count;c++){
        var v=Math.max(-1,Math.min(1,channels[c][i]));
        view.setInt16(off, v<0? v*0x8000 : v*0x7FFF, true); off+=2;
      }
    }
    return new Blob([buf],{type:'audio/wav'});
  }
  // 1. hum and rumble go first, in the audio graph, where the filters are exact.
  function filterHum(decoded){
    var ac=ctxAudio||(ctxAudio=new (window.AudioContext||window.webkitAudioContext)());
    var off=new OfflineAudioContext(decoded.numberOfChannels, decoded.length, decoded.sampleRate);
    var src=off.createBufferSource(); src.buffer=decoded;
    var high=off.createBiquadFilter(); high.type='highpass'; high.frequency.value=85; high.Q.value=0.7;
    var hum50=off.createBiquadFilter(); hum50.type='notch'; hum50.frequency.value=50; hum50.Q.value=18;
    var hum60=off.createBiquadFilter(); hum60.type='notch'; hum60.frequency.value=60; hum60.Q.value=18;
    var air=off.createBiquadFilter(); air.type='lowpass'; air.frequency.value=9000; air.Q.value=0.6;
    src.connect(high); high.connect(hum50); hum50.connect(hum60); hum60.connect(air); air.connect(off.destination);
    src.start();
    return off.startRendering();
  }
  // 2. a soft gate: quiet stretches are pulled down, loud speech is left alone.
  function gate(channels, rate, level){
    var frames=Math.max(1, Math.round(rate*0.02));
    var peak=0;
    for(var c=0;c<channels.length;c++){ var d=channels[c]; for(var i=0;i<d.length;i++){ var v=Math.abs(d[i]); if(v>peak){ peak=v; } } }
    if(peak<=0){ return channels; }
    // The noise floor is the average level of the quietest fifth of the frames.
    var levels=[];
    for(var f=0;f+frames<=channels[0].length;f+=frames){
      var sum=0;
      for(var c2=0;c2<channels.length;c2++){
        var dd=channels[c2];
        for(var j=f;j<f+frames;j++){ sum+=dd[j]*dd[j]; }
      }
      levels.push(Math.sqrt(sum/(frames*channels.length)));
    }
    levels.sort(function(a,b){ return a-b; });
    var floor=levels[Math.floor(levels.length*0.2)] || 0;
    // The threshold follows the noise, but it is never allowed to climb close to the
    // loudest part of the recording, or the voice itself gets pulled down with the noise.
    var open=Math.min(floor*level, peak*0.3);
    var close=open*0.6;
    var rest=0.12;                       // what is left of the noise, so it does not pump
    var gain=1, attack=1/(rate*0.004), release=1/(rate*0.10);
    for(var c3=0;c3<channels.length;c3++){
      var data=channels[c3];
      gain=1;
      for(var i2=0;i2<data.length;i2++){
        var a=Math.abs(data[i2]);
        var target = a>open ? 1 : (a<close ? rest : gain);
        if(target>gain){ gain=Math.min(1, gain+attack); } else { gain=Math.max(rest, gain-release); }
        data[i2]=data[i2]*gain;
      }
    }
    return channels;
  }
  if(file){
    file.addEventListener('change', function(){
      var chosen=file.files&&file.files[0];
      buffer=null; results.textContent='';
      if(!chosen){ return; }
      name=chosen.name.replace(/\.[^.]+$/,'')||'sound';
      say('Opening '+chosen.name+'.');
      chosen.arrayBuffer().then(function(raw){
        var ac=ctxAudio||(ctxAudio=new (window.AudioContext||window.webkitAudioContext)());
        return ac.decodeAudioData(raw);
      }).then(function(decoded){
        buffer=decoded;
        say('This sound is '+decoded.duration.toFixed(1)+' seconds long. Press Clean the sound when you are ready.');
      }).catch(function(){
        say('This sound file could not be opened here. Some voice recordings use a format a browser cannot read.');
      });
    });
  }
  go.addEventListener('click', function(){
    if(!buffer){ say('Choose a sound file first.'); return; }
    go.disabled=true;
    say('Cleaning the sound on your phone. Nothing is uploaded.');
    var level=parseFloat(strength.value||'2');
    filterHum(buffer).then(function(rendered){
      var channels=[];
      for(var c=0;c<rendered.numberOfChannels;c++){ channels.push(rendered.getChannelData(c).slice(0)); }
      gate(channels, rendered.sampleRate, level);
      var blob=wavBlob(channels, rendered.sampleRate);
      var url=URL.createObjectURL(blob);
      var p=document.createElement('p');
      var a=document.createElement('a');
      a.className='aj-btn aj-play'; a.href=url; a.download=name+'-clean.wav';
      a.textContent='Save '+name+'-clean.wav ('+human(blob.size)+')';
      p.appendChild(a); results.appendChild(p);
      var player=document.getElementById('dn-player');
      player.hidden=false; player.src=url;
      say('Cleaned. Hum and rumble are filtered out and the quiet stretches are pulled down. '
          + 'Press the link to save it. The file is WAV, so it is bigger than the original.');
      go.disabled=false;
    }).catch(function(){
      say('The sound could not be cleaned on this phone.');
      go.disabled=false;
    });
  });
})();
"""

TONES_JS = r"""
(function(){
  // Every sound on this page is made by the browser with the Web Audio API. Nothing is a
  // recording, so there is no sample licence to get wrong, and the download is rendered here
  // on the phone. The page says this in words as well.
  var instruments={
    drums:{label:'Drums', cats:{
      kicks:['Deep kick','Short punchy kick','Soft round kick'],
      snares:['Tight snare','Fat snare','Rimshot snare'],
      'hi-hats':['Closed hi-hat','Open hi-hat','Pedal hi-hat'],
      toms:['Low tom','Mid tom','High tom'],
      cymbals:['Crash','Ride','China'],
      claps:['Single clap','Double clap','Hand clap with tail'],
      rim:['Rim click','Rim knock'],
      cowbell:['Cowbell','High cowbell']}},
    percussion:{label:'Percussion', cats:{
      shaker:['Egg shaker','Soft shaker','Shaker roll'],
      tambourine:['Tambourine hit','Tambourine shake'],
      conga:['Low conga','High conga','Conga slap'],
      djembe:['Djembe bass','Djembe tone','Djembe slap'],
      tabla:['Tabla na','Tabla ge','Tabla tin'],
      blocks:['Woodblock','High block','Clave']}},
    bass:{label:'Bass', cats:{
      sub:['Sub bass','Deep sub drop'],
      finger:['Finger bass','Finger bass octave'],
      pick:['Picked bass','Muted pick'],
      synthbass:['Saw bass','Square bass']}},
    keys:{label:'Keys', cats:{
      piano:['Piano note','Soft piano','Piano chord'],
      epiano:['Electric piano','Electric piano chord'],
      organ:['Organ note','Organ chord'],
      bells:['Glockenspiel','Music box','Tubular bell']}},
    synth:{label:'Synth', cats:{
      lead:['Saw lead','Square lead','Sine lead'],
      pad:['Warm pad','Airy pad'],
      pluck:['Synth pluck','Short pluck'],
      arp:['Arp up','Arp down']}},
    guitar:{label:'Guitar', cats:{
      acoustic:['Nylon guitar','Steel guitar','Acoustic chord'],
      electric:['Clean electric','Clean chord'],
      muted:['Palm mute','Muted strum']}},
    strings:{label:'Strings', cats:{
      violin:['Violin note','Violin vibrato'],
      cello:['Cello note','Cello swell'],
      ensemble:['String ensemble','String pad']}},
    brass:{label:'Brass', cats:{
      trumpet:['Trumpet note','Trumpet fanfare'],
      horn:['French horn','Brass swell'],
      trombone:['Trombone note']}},
    woodwind:{label:'Woodwind', cats:{
      flute:['Flute note','Flute breath'],
      clarinet:['Clarinet note'],
      sax:['Saxophone note']}}
  };
  var file=document.getElementById('tone-instrument');
  var cat=document.getElementById('tone-category');
  var list=document.getElementById('tone-list');
  var status=document.getElementById('tone-status');
  if(!file||!cat||!list){ return; }
  var catLines={
    kicks:'The low drum that carries the beat.', snares:'The sharp backbeat.', 'hi-hats':'The ticking timekeeper.',
    toms:'Round drums for fills.', cymbals:'Bright metal wash.', claps:'Hand claps.',
    rim:'A stick on the rim.', cowbell:'The metal bell.',
    shakers:'A steady shake.', tambourine:'Small jingles.', congas:'Hand drums.', bongos:'Small hand drums.',
    claves:'Two sticks, one click.', bells:'Small bells.',
    sub:'Low sine bass.', pluck:'Short plucked bass.', synth:'Electronic bass.',
    piano:'A piano-like note.', organ:'Drawbar organ.', mallets:'Struck wood or metal.',
    lead:'A solo synth line.', pad:'A held background chord.', pluck:'A short plucked synth note.',
    arp:'Notes stepping up or down.', fx:'A sweep or a blip.',
    acoustic:'Plucked strings, nylon or steel.', electric:'A clean electric guitar.', muted:'A short, damped strum.',
    violin:'Bowed strings, high.', cello:'Bowed strings, low.', ensemble:'A section of strings together.',
    trumpet:'Bright brass.', horn:'Round brass.', trombone:'Low brass.',
    flute:'A blown wooden flute.', clarinet:'A single reed.', sax:'A reed with a growl.',
    shaker:'A steady shake.', conga:'Hand drums.', djembe:'West African hand drum.', tabla:'Indian hand drums.',
    blocks:'Wood and sticks.', sub:'Low sine bass.', finger:'Fingers on a bass.', pick:'A pick on a bass.',
    synthbass:'Electronic bass.', piano:'A piano-like note.', epiano:'A soft electric piano.',
    organ:'Drawbar organ.', bells:'Struck metal bells.'
  };
  var ctx=null, current=null;
  function say(t){ if(status){ status.textContent=t; } }
  function ac(){ if(!ctx){ ctx=new (window.AudioContext||window.webkitAudioContext)(); } if(ctx.state==='suspended'){ ctx.resume(); } return ctx; }

  // ---- the sounds ----
  function noiseBuffer(context, seconds){
    var rate=context.sampleRate, len=Math.max(1, Math.floor(rate*seconds));
    var buffer=context.createBuffer(1, len, rate), data=buffer.getChannelData(0);
    for(var i=0;i<len;i++){ data[i]=Math.random()*2-1; }
    return buffer;
  }
  function env(context, node, when, attack, decay, peak){
    var g=context.createGain();
    g.gain.setValueAtTime(0.0001, when);
    g.gain.linearRampToValueAtTime(peak, when+attack);
    g.gain.exponentialRampToValueAtTime(0.0001, when+attack+decay);
    node.connect(g);
    return g;
  }
  function tone(context, out, when, type, from, to, dur, peak, filter){
    var osc=context.createOscillator();
    osc.type=type;
    osc.frequency.setValueAtTime(from, when);
    if(to && to!==from){ osc.frequency.exponentialRampToValueAtTime(Math.max(20,to), when+dur); }
    var g=env(context, osc, when, 0.002, dur, peak);
    if(filter){ var f=context.createBiquadFilter(); f.type='lowpass'; f.frequency.value=filter; g.connect(f); f.connect(out); }
    else { g.connect(out); }
    osc.start(when); osc.stop(when+dur+0.05);
  }
  function noise(context, out, when, dur, peak, type, freq, q){
    var src=context.createBufferSource();
    src.buffer=noiseBuffer(context, dur+0.05);
    var f=context.createBiquadFilter();
    f.type=type||'bandpass'; f.frequency.value=freq||2000; f.Q.value=q||1;
    var g=env(context, src, when, 0.001, dur, peak);
    g.connect(f); f.connect(out);
    src.start(when); src.stop(when+dur+0.05);
  }
  // A plucked string: a short noise burst fed back through a delay line, which is how a
  // real string behaves. It is still generated, not sampled.
  function pluck(context, out, when, freq, decay, brightness){
    var src=context.createBufferSource();
    src.buffer=noiseBuffer(context, 0.05);
    var delay=context.createDelay(1);
    delay.delayTime.value=1/freq;
    var fb=context.createGain();
    fb.gain.value=0.96;
    var damp=context.createBiquadFilter();
    damp.type='lowpass'; damp.frequency.value=brightness||3000;
    var body=context.createBiquadFilter();
    body.type='bandpass'; body.frequency.value=freq*2; body.Q.value=0.7;
    var g=context.createGain();
    g.gain.setValueAtTime(0.45, when);
    g.gain.exponentialRampToValueAtTime(0.0001, when+decay);
    src.connect(delay); delay.connect(damp); damp.connect(fb); fb.connect(delay);
    damp.connect(body); body.connect(g); g.connect(out);
    src.start(when); src.stop(when+0.06);
  }
  // Bowed and blown voices: a saw through a lowpass, with a soft attack.
  function bowed(context, out, when, freq, dur, peak, cut, vibrato){
    var osc=context.createOscillator();
    osc.type='sawtooth'; osc.frequency.value=freq;
    if(vibrato){ var lfo=context.createOscillator(); lfo.frequency.value=vibrato;
      var depth=context.createGain(); depth.gain.value=freq*0.006;
      lfo.connect(depth); depth.connect(osc.frequency); lfo.start(when); lfo.stop(when+dur+0.05); }
    var f=context.createBiquadFilter(); f.type='lowpass'; f.frequency.value=cut||2200; f.Q.value=0.7;
    var g=context.createGain();
    g.gain.setValueAtTime(0.0001, when);
    g.gain.linearRampToValueAtTime(peak, when+Math.min(0.12, dur/3));
    g.gain.setValueAtTime(peak, when+dur*0.7);
    g.gain.exponentialRampToValueAtTime(0.0001, when+dur);
    osc.connect(f); f.connect(g); g.connect(out);
    osc.start(when); osc.stop(when+dur+0.05);
  }
  function brass(context, out, when, freq, dur, peak, cut){
    bowed(context, out, when, freq, dur, peak, cut||1800);
  }
  var recipes={
    'Deep kick':function(c,out,w){ tone(c,out,w,'sine',120,42,0.42,0.95); },
    'Short punchy kick':function(c,out,w){ tone(c,out,w,'sine',150,55,0.18,0.9); noise(c,out,w,0.02,0.25,'lowpass',900); },
    'Soft round kick':function(c,out,w){ tone(c,out,w,'sine',90,45,0.55,0.7); },
    'Tight snare':function(c,out,w){ noise(c,out,w,0.16,0.75,'highpass',1200); tone(c,out,w,'triangle',190,150,0.1,0.35); },
    'Fat snare':function(c,out,w){ noise(c,out,w,0.26,0.8,'bandpass',1800,0.7); tone(c,out,w,'triangle',170,130,0.16,0.45); },
    'Rimshot snare':function(c,out,w){ noise(c,out,w,0.06,0.6,'bandpass',2600,2); tone(c,out,w,'square',420,300,0.04,0.25); },
    'Closed hi-hat':function(c,out,w){ noise(c,out,w,0.06,0.5,'highpass',7000); },
    'Open hi-hat':function(c,out,w){ noise(c,out,w,0.42,0.42,'highpass',6500); },
    'Pedal hi-hat':function(c,out,w){ noise(c,out,w,0.12,0.32,'highpass',5000); },
    'Low tom':function(c,out,w){ tone(c,out,w,'sine',110,70,0.34,0.8); },
    'Mid tom':function(c,out,w){ tone(c,out,w,'sine',160,105,0.3,0.75); },
    'High tom':function(c,out,w){ tone(c,out,w,'sine',220,150,0.26,0.7); },
    'Crash':function(c,out,w){ noise(c,out,w,1.4,0.55,'highpass',4200); },
    'Ride':function(c,out,w){ noise(c,out,w,0.9,0.3,'bandpass',5200,0.8); tone(c,out,w,'triangle',3200,3100,0.5,0.12); },
    'China':function(c,out,w){ noise(c,out,w,1.1,0.45,'bandpass',3000,0.6); },
    'Single clap':function(c,out,w){ noise(c,out,w,0.12,0.7,'bandpass',1500,1.2); },
    'Double clap':function(c,out,w){ noise(c,out,w,0.1,0.6,'bandpass',1500,1.2); noise(c,out,w+0.12,0.1,0.55,'bandpass',1500,1.2); },
    'Hand clap with tail':function(c,out,w){ noise(c,out,w,0.08,0.7,'bandpass',1600,1.4); noise(c,out,w+0.09,0.3,0.28,'bandpass',1400,1.1); },
    'Rim click':function(c,out,w){ noise(c,out,w,0.04,0.5,'bandpass',3000,3); },
    'Rim knock':function(c,out,w){ tone(c,out,w,'square',800,600,0.05,0.3); noise(c,out,w,0.03,0.3,'bandpass',2400,2); },
    'Cowbell':function(c,out,w){ tone(c,out,w,'square',540,520,0.28,0.35,3000); tone(c,out,w,'square',800,780,0.28,0.2,3000); },
    'High cowbell':function(c,out,w){ tone(c,out,w,'square',720,700,0.22,0.3,3600); },
    'Egg shaker':function(c,out,w){ noise(c,out,w,0.09,0.35,'highpass',5200); },
    'Soft shaker':function(c,out,w){ noise(c,out,w,0.14,0.22,'highpass',4200); },
    'Tambourine shake':function(c,out,w){ noise(c,out,w,0.3,0.3,'highpass',6000); },
    'Tambourine hit':function(c,out,w){ noise(c,out,w,0.22,0.5,'highpass',5200); },
    'Tambourine roll':function(c,out,w){ for(var i=0;i<5;i++){ noise(c,out,w+i*0.06,0.06,0.32,'highpass',5600); } },
    'Low conga':function(c,out,w){ tone(c,out,w,'sine',190,150,0.24,0.75); },
    'High conga':function(c,out,w){ tone(c,out,w,'sine',300,250,0.2,0.7); },
    'Conga slap':function(c,out,w){ noise(c,out,w,0.05,0.4,'bandpass',1800,2); tone(c,out,w,'sine',320,260,0.12,0.5); },
    'Low bongo':function(c,out,w){ tone(c,out,w,'sine',330,280,0.16,0.65); },
    'High bongo':function(c,out,w){ tone(c,out,w,'sine',450,400,0.14,0.6); },
    'Clave':function(c,out,w){ tone(c,out,w,'triangle',1200,1150,0.06,0.5); },
    'Woodblock':function(c,out,w){ tone(c,out,w,'square',900,880,0.05,0.4,4000); },
    'Triangle':function(c,out,w){ tone(c,out,w,'sine',2400,2380,0.9,0.3); },
    'Bell tree':function(c,out,w){ for(var i=0;i<4;i++){ tone(c,out,w+i*0.05,'sine',2200+i*260,2100+i*260,0.5,0.18); } },
    'Sleigh bell':function(c,out,w){ noise(c,out,w,0.18,0.3,'highpass',6800); },
    'Sub bass':function(c,out,w){ tone(c,out,w,'sine',55,55,0.8,0.8); },
    'Deep sub drop':function(c,out,w){ tone(c,out,w,'sine',80,35,0.9,0.85); },
    'Plucked bass':function(c,out,w){ tone(c,out,w,'sawtooth',110,100,0.28,0.5,900); },
    'Muted pluck':function(c,out,w){ tone(c,out,w,'triangle',98,95,0.18,0.55,600); },
    'Saw bass':function(c,out,w){ tone(c,out,w,'sawtooth',82,82,0.4,0.45,700); },
    'Square bass':function(c,out,w){ tone(c,out,w,'square',82,82,0.35,0.4,800); },
    'Piano note':function(c,out,w){ tone(c,out,w,'triangle',523,520,0.6,0.5,5000); tone(c,out,w,'sine',1046,1040,0.4,0.15); },
    'Soft piano':function(c,out,w){ tone(c,out,w,'sine',523,520,0.8,0.4,3000); },
    'Piano chord':function(c,out,w){ [523,659,784].forEach(function(f){ tone(c,out,w,'triangle',f,f,0.7,0.28,4500); }); },
    'Organ note':function(c,out,w){ tone(c,out,w,'sine',440,440,0.7,0.4); tone(c,out,w,'sine',880,880,0.7,0.2); },
    'Organ chord':function(c,out,w){ [392,494,587].forEach(function(f){ tone(c,out,w,'sine',f,f,0.8,0.25); }); },
    'Marimba':function(c,out,w){ tone(c,out,w,'sine',392,390,0.45,0.6); tone(c,out,w,'sine',1568,1560,0.18,0.12); },
    'Glockenspiel':function(c,out,w){ tone(c,out,w,'sine',1568,1560,0.5,0.35); },
    'Music box':function(c,out,w){ tone(c,out,w,'triangle',1046,1040,0.6,0.3); },
    'Saw lead':function(c,out,w){ tone(c,out,w,'sawtooth',440,440,0.4,0.4,3500); },
    'Square lead':function(c,out,w){ tone(c,out,w,'square',440,440,0.4,0.35,3000); },
    'Sine lead':function(c,out,w){ tone(c,out,w,'sine',440,440,0.5,0.5); },
    'Warm pad':function(c,out,w){ [220,277,330].forEach(function(f){ tone(c,out,w,'sawtooth',f,f,1.6,0.18,1200); }); },
    'Airy pad':function(c,out,w){ [330,415].forEach(function(f){ tone(c,out,w,'triangle',f,f,1.8,0.16,2200); }); noise(c,out,w,1.2,0.06,'bandpass',3000,0.6); },
    'Riser':function(c,out,w){ noise(c,out,w,1.4,0.35,'bandpass',600,1.4); },
    'Downlifter':function(c,out,w){ noise(c,out,w,1.2,0.3,'bandpass',2400,1.2); },
    'Blip':function(c,out,w){ tone(c,out,w,'square',1200,900,0.08,0.3); },
    'Shaker roll':function(c,out,w){ for(var i=0;i<6;i++){ noise(c,out,w+i*0.05,0.05,0.22,'highpass',5000); } },
    'Djembe bass':function(c,out,w){ tone(c,out,w,'sine',150,95,0.28,0.85); },
    'Djembe tone':function(c,out,w){ tone(c,out,w,'sine',260,240,0.2,0.7); noise(c,out,w,0.03,0.2,'bandpass',1800,2); },
    'Djembe slap':function(c,out,w){ noise(c,out,w,0.07,0.55,'bandpass',2400,1.6); tone(c,out,w,'sine',300,240,0.09,0.4); },
    'Tabla na':function(c,out,w){ tone(c,out,w,'sine',520,500,0.14,0.6); noise(c,out,w,0.03,0.25,'bandpass',2600,2.5); },
    'Tabla ge':function(c,out,w){ tone(c,out,w,'sine',150,120,0.3,0.8); },
    'Tabla tin':function(c,out,w){ tone(c,out,w,'triangle',700,690,0.12,0.5); },
    'High block':function(c,out,w){ tone(c,out,w,'square',1250,1240,0.04,0.35,5000); },
    'Finger bass':function(c,out,w){ tone(c,out,w,'sine',82,82,0.5,0.6); tone(c,out,w,'triangle',164,164,0.35,0.18,900); },
    'Finger bass octave':function(c,out,w){ tone(c,out,w,'sine',82,82,0.5,0.55); tone(c,out,w,'triangle',328,328,0.3,0.14,1200); },
    'Picked bass':function(c,out,w){ tone(c,out,w,'sawtooth',110,108,0.3,0.5,1400); noise(c,out,w,0.02,0.15,'bandpass',3000,1.5); },
    'Muted pick':function(c,out,w){ tone(c,out,w,'triangle',110,108,0.12,0.45,800); },
    'Electric piano':function(c,out,w){ tone(c,out,w,'sine',523,523,0.9,0.4); tone(c,out,w,'sine',1568,1568,0.25,0.1); },
    'Electric piano chord':function(c,out,w){ [523,659,784].forEach(function(f){ tone(c,out,w,'sine',f,f,1.1,0.22); }); },
    'Tubular bell':function(c,out,w){ tone(c,out,w,'sine',523,520,1.8,0.4); tone(c,out,w,'sine',1046,1040,1.2,0.12); },
    'Synth pluck':function(c,out,w){ tone(c,out,w,'sawtooth',660,660,0.22,0.4,2600); },
    'Short pluck':function(c,out,w){ tone(c,out,w,'triangle',880,880,0.12,0.4); },
    'Arp up':function(c,out,w){ [523,659,784,1046].forEach(function(f,i){ tone(c,out,w+i*0.09,'triangle',f,f,0.16,0.3,4000); }); },
    'Arp down':function(c,out,w){ [1046,784,659,523].forEach(function(f,i){ tone(c,out,w+i*0.09,'triangle',f,f,0.16,0.3,4000); }); },
    'Nylon guitar':function(c,out,w){ pluck(c,out,w,196,0.9,1800); },
    'Steel guitar':function(c,out,w){ pluck(c,out,w,196,1.1,4200); },
    'Acoustic chord':function(c,out,w){ [196,247,294].forEach(function(f,i){ pluck(c,out,w+i*0.012,f,1.1,3000); }); },
    'Clean electric':function(c,out,w){ pluck(c,out,w,196,1.0,3000); },
    'Clean chord':function(c,out,w){ [196,247,294,392].forEach(function(f,i){ pluck(c,out,w+i*0.01,f,1.0,2800); }); },
    'Palm mute':function(c,out,w){ pluck(c,out,w,98,0.18,1400); },
    'Muted strum':function(c,out,w){ [98,123,147].forEach(function(f,i){ pluck(c,out,w+i*0.008,f,0.16,1600); }); },
    'Violin note':function(c,out,w){ bowed(c,out,w,660,0.9,0.28,2600); },
    'Violin vibrato':function(c,out,w){ bowed(c,out,w,660,1.1,0.26,2600,6); },
    'Cello note':function(c,out,w){ bowed(c,out,w,220,1.2,0.32,1500); },
    'Cello swell':function(c,out,w){ bowed(c,out,w,220,1.8,0.3,1200,5); },
    'String ensemble':function(c,out,w){ [330,392,494].forEach(function(f){ bowed(c,out,w,f,1.6,0.12,2200); }); },
    'String pad':function(c,out,w){ [220,277,330].forEach(function(f){ bowed(c,out,w,f,2.0,0.1,1600); }); },
    'Trumpet note':function(c,out,w){ brass(c,out,w,523,0.5,0.45,2200); },
    'Trumpet fanfare':function(c,out,w){ [523,659,784].forEach(function(f,i){ brass(c,out,w+i*0.16,f,0.3,0.4,2200); }); },
    'French horn':function(c,out,w){ brass(c,out,w,330,0.9,0.35,1200); },
    'Brass swell':function(c,out,w){ brass(c,out,w,262,1.4,0.3,1000); },
    'Trombone note':function(c,out,w){ brass(c,out,w,196,0.8,0.4,900); },
    'Flute note':function(c,out,w){ tone(c,out,w,'sine',880,880,0.9,0.4,3000); noise(c,out,w,0.25,0.05,'bandpass',2200,1.2); },
    'Flute breath':function(c,out,w){ noise(c,out,w,0.6,0.18,'bandpass',2400,0.9); tone(c,out,w,'sine',784,784,0.7,0.2,3000); },
    'Clarinet note':function(c,out,w){ tone(c,out,w,'square',392,392,0.8,0.3,1800); },
    'Saxophone note':function(c,out,w){ tone(c,out,w,'sawtooth',330,330,0.8,0.35,1600); noise(c,out,w,0.15,0.06,'bandpass',1800,1.1); }
  };
  var durations={'Crash':1.6,'Open hi-hat':0.6,'Warm pad':2,'Airy pad':2.1,'Riser':1.6,'Downlifter':1.4,'Triangle':1.1,'Deep sub drop':1.1};
  function lengthOf(name){ return durations[name] || 0.9; }
  function build(context, name, out, when){
    var make=recipes[name];
    if(make){ make(context, out, when); return; }
    tone(context, out, when, 'sine', 440, 440, 0.4, 0.4);
  }

  function picture(){
    return '<svg class="aj-tone-art" viewBox="0 0 44 44" width="44" height="44" aria-hidden="true" focusable="false">'
      + '<rect x="1" y="1" width="42" height="42" rx="10" fill="#101820" stroke="#4FE0D8" stroke-width="2"/>'
      + '<circle cx="22" cy="22" r="9" fill="none" stroke="#FFD400" stroke-width="3"/>'
      + '<circle cx="22" cy="22" r="3" fill="#FFD400"/></svg>';
  }
  function rows(){
    var instrument=instruments[file.value];
    if(!instrument){ return []; }
    var names=instrument.cats[cat.value]||[];
    return names.map(function(name){ return name; });
  }
  function draw(){
    list.textContent='';
    var names=rows();
    names.forEach(function(name){
      var li=document.createElement('li');
      li.className='aj-music-row aj-tone-row';
      var art=document.createElement('div');
      art.className='aj-music-art';
      art.innerHTML=picture();
      var meta=document.createElement('div');
      meta.className='aj-music-meta';
      var h=document.createElement('h3');
      h.textContent=name;
      var p=document.createElement('p');
      p.textContent=catLines[cat.value]||'Made by this site with the Web Audio API.';
      meta.appendChild(h); meta.appendChild(p);
      var actions=document.createElement('div');
      actions.className='aj-tone-actions';
      var play=document.createElement('button');
      play.type='button'; play.className='aj-btn aj-play';
      play.textContent='Play'; play.setAttribute('aria-label','Play '+name);
      play.addEventListener('click', function(){
        var c=ac();
        build(c, name, c.destination, c.currentTime+0.02);
        say('Playing '+name+'.');
      });
      var save=document.createElement('button');
      save.type='button'; save.className='aj-btn';
      save.textContent='Download'; save.setAttribute('aria-label','Download '+name+' as a WAV file');
      save.addEventListener('click', function(){
        save.disabled=true;
        say('Making the '+name+' file on your phone.');
        var rate=44100, seconds=lengthOf(name)+0.15;
        var off=new OfflineAudioContext(1, Math.ceil(rate*seconds), rate);
        build(off, name, off.destination, 0);
        off.startRendering().then(function(rendered){
          var data=rendered.getChannelData(0);
          var bytes=44+data.length*2, buf=new ArrayBuffer(bytes), view=new DataView(buf);
          function str(o,t){ for(var i=0;i<t.length;i++){ view.setUint8(o+i,t.charCodeAt(i)); } }
          str(0,'RIFF'); view.setUint32(4,bytes-8,true); str(8,'WAVE'); str(12,'fmt ');
          view.setUint32(16,16,true); view.setUint16(20,1,true); view.setUint16(22,1,true);
          view.setUint32(24,rate,true); view.setUint32(28,rate*2,true);
          view.setUint16(32,2,true); view.setUint16(34,16,true);
          str(36,'data'); view.setUint32(40,data.length*2,true);
          // Keep the file inside the range: a plucked string can build up past full scale,
          // so the whole thing is scaled down rather than clipped.
          var peak=0;
          for(var i=0;i<data.length;i++){ var a=Math.abs(data[i]); if(a>peak){ peak=a; } }
          var scale = peak>0.95 ? (0.9/peak) : 1;
          var off2=44;
          for(var i=0;i<data.length;i++){
            var v=Math.max(-1,Math.min(1,data[i]*scale));
            view.setInt16(off2, v<0? v*0x8000 : v*0x7FFF, true); off2+=2;
          }
          var blob=new Blob([buf],{type:'audio/wav'});
          var url=URL.createObjectURL(blob);
          var a=document.createElement('a');
          a.href=url; a.download=name.toLowerCase().replace(/[^a-z0-9]+/g,'-')+'.wav';
          document.body.appendChild(a); a.click(); document.body.removeChild(a);
          setTimeout(function(){ URL.revokeObjectURL(url); }, 20000);
          say('Saved '+a.download+'.');
          save.disabled=false;
        }).catch(function(){
          say('The '+name+' file could not be made on this phone.');
          save.disabled=false;
        });
      });
      actions.appendChild(play); actions.appendChild(save);
      li.appendChild(art); li.appendChild(meta); li.appendChild(actions);
      list.appendChild(li);
    });
    say(names.length+(names.length===1?' sound':' sounds')+' in '+cat.options[cat.selectedIndex].text+'.');
  }
  function fillCategories(){
    var instrument=instruments[file.value];
    cat.textContent='';
    if(!instrument){ return; }
    Object.keys(instrument.cats).forEach(function(key){
      var opt=document.createElement('option');
      opt.value=key;
      opt.textContent=key.replace(/-/g,' ');
      cat.appendChild(opt);
    });
    draw();
  }
  file.addEventListener('change', fillCategories);
  cat.addEventListener('change', draw);
  fillCategories();
})();
"""

def audio_cut_page(settings):
    body = ['<h2>Audio cutter</h2>', tool_tabs(settings, 'audiocut'),
        '<section class="aj-card">',
        '<h3>Cut a piece out of a sound file</h3>',
        '<p class="aj-note">Choose a sound file, type where to start and where to stop in seconds, and this '
        'saves that piece as its own file. The cutting happens on your phone; the file is never uploaded.</p>',
        '<div class="aj-field"><label for="cut-file">Sound file</label>'
        '<input id="cut-file" type="file" accept="audio/*"></div>',
        '<div class="aj-field"><label for="cut-start">Start, in seconds</label>'
        '<input id="cut-start" type="number" min="0" step="0.1" inputmode="decimal" value="0"></div>',
        '<div class="aj-field"><label for="cut-end">Stop, in seconds</label>'
        '<input id="cut-end" type="number" min="0" step="0.1" inputmode="decimal" value="0"></div>',
        '<p><button class="aj-btn aj-play" type="button" id="cut-go">Cut the sound</button></p>',
        '<div id="cut-results" aria-live="polite"></div>',
        '<audio id="cut-player" controls hidden></audio>',
        '</section>',
        '<section class="aj-card">',
        '<h3>What this tool will not do</h3>',
        '<p class="aj-note">The piece is saved as a WAV file, which is uncompressed and therefore bigger than '
        'the file you started with. A phone browser cannot make an MP3 without a paid add-on, so this page '
        'does not pretend to. Nothing is re-recorded, so the sound you cut out is exactly the sound you '
        'started with.</p>',
        '</section>',
        _status('cut-status'),
        '<noscript><p class="aj-note">This tool needs JavaScript. Turn JavaScript on to use it.</p></noscript>']
    return start_page(settings, 'audiocut', 'Audio cutter') + ''.join(body) + finish_page(AUDIOCUT_JS)


def tones_page(settings):
    body = ['<h2>Instrument tones</h2>', track_tabs('tones'),
            '<section class="aj-card">',
            '<p class="aj-note">Every sound here is made by this site itself with the Web Audio API, inside your '
            'browser. They are not recordings of a real kit, so there is no sample pack behind them and nothing to '
            'credit: they are generated, and you may use them freely. Press Play to hear one, or Download to save '
            'it to your phone as a WAV file.</p>',
            '<div class="aj-field"><label for="tone-instrument">Instrument</label>'
            '<select id="tone-instrument">'
            '<option value="drums" selected>Drums</option>'
            '<option value="percussion">Percussion</option>'
            '<option value="bass">Bass</option>'
            '<option value="keys">Keys</option>'
            '<option value="synth">Synth</option>'
            '<option value="guitar">Guitar</option>'
            '<option value="strings">Strings</option>'
            '<option value="brass">Brass</option>'
            '<option value="woodwind">Woodwind</option>'
            '</select></div>',
            '<div class="aj-field"><label for="tone-category">Category</label>'
            '<select id="tone-category"></select></div>',
            '</section>',
            '<ul class="aj-music-list" id="tone-list" role="list" aria-label="Sounds"></ul>',
            _status('tone-status'),
            '<noscript><p class="aj-note">This page needs JavaScript. Turn JavaScript on to use it.</p></noscript>']
    return start_page(settings, 'tones', 'Instrument tones') + ''.join(body) + finish_page(TONES_JS)


@app.route("/instrument-tones")
def instrument_tones():
    return view_page(tones_page)


def noise_page(settings):
    body = ['<h2>Noise removal</h2>', tool_tabs(settings, 'denoise'),
            '<section class="aj-card">',
            '<h3>Take the hiss and hum out of a recording</h3>',
            '<p class="aj-note">Choose a voice recording and this pulls down the steady noise behind it: '
            'the hiss of a cheap microphone, mains hum, a fan or an air conditioner. It runs on your phone and '
            'nothing is uploaded.</p>',
            '<div class="aj-field"><label for="dn-file">Sound file</label>'
            '<input id="dn-file" type="file" accept="audio/*"></div>',
            '<div class="aj-field"><label for="dn-strength">How hard to clean</label>'
            '<select id="dn-strength"><option value="1.2">Gently</option>'
            '<option value="2" selected>Medium</option><option value="4">Strongly</option></select></div>',
            '<p><button class="aj-btn aj-play" type="button" id="dn-go">Clean the sound</button></p>',
            '<div id="dn-results" aria-live="polite"></div>',
            '<audio id="dn-player" controls hidden></audio>',
            '</section>',
            '<section class="aj-card">',
            '<h3>What this can and cannot do</h3>',
            '<p class="aj-note">It removes steady noise: hiss, hum, a fan, traffic rumble. It will not remove a '
            'baby crying, music behind a voice, a dog barking or someone else talking, because those are sounds '
            'in the same range as the voice itself. Strongly can make a voice sound thin, so try Medium first. '
            'The cleaned file is saved as WAV, which is uncompressed and bigger than the original.</p>',
            '</section>',
            _status('dn-status'),
            '<noscript><p class="aj-note">This tool needs JavaScript. Turn JavaScript on to use it.</p></noscript>']
    return start_page(settings, 'denoise', 'Noise removal') + ''.join(body) + finish_page(DENOISE_JS)


@app.route("/tools/noise")
def noise_tool():
    return view_page(noise_page)


@app.route("/tools/audio-cut")
def audio_cut_tool():
    return view_page(audio_cut_page)

if PDF_TOOLS_ON:

    @app.route("/tools/pdf")
    def pdf_tool():
        return view_page(pdf_page)


@app.route("/tools/images")
def images_tool():
    return view_page(images_page)


@app.route('/api/booktext')
def booktext_api():
    """A slice of a book's OCR text, read through this server so the browser has no CORS problem."""
    if not load_settings()['site_open']:
        return _json({'ok': False}, 503)
    identifier = (request.args.get('id') or '').strip()
    name = (request.args.get('file') or '').strip()
    start = request.args.get('start', type=int) or 0
    if not re.fullmatch(r'[A-Za-z0-9._-]{1,200}', identifier):
        return _json({'ok': False, 'error': 'bad id'}, 400)
    if not name.lower().endswith('_djvu.txt') or '/' in name or '\\' in name or len(name) > 220:
        return _json({'ok': False, 'error': 'bad file'}, 400)
    if start < 0 or start > 40000000:
        return _json({'ok': False, 'error': 'bad start'}, 400)
    chunk = 12000
    url = ('https://archive.org/download/' + urllib.parse.quote(identifier) + '/'
           + urllib.parse.quote(name))
    request_obj = urllib.request.Request(url, headers={
        'Range': 'bytes=' + str(start) + '-' + str(start + chunk - 1),
        'User-Agent': 'AJ-Library/1.0'})
    try:
        with urllib.request.urlopen(request_obj, timeout=9.0) as response:
            raw = response.read(chunk)
            total = None
            found = re.search(r'/(\d+)$', response.headers.get('Content-Range') or '')
            if found:
                total = int(found.group(1))
            elif response.headers.get('Content-Length'):
                total = start + int(response.headers['Content-Length'])
    except Exception:
        return _json({'ok': False, 'error': 'the book text could not be read'}, 502)
    nxt = start + len(raw)
    more = bool(total) and nxt < total
    return _json({'ok': True, 'text': raw.decode('utf-8', 'replace'),
                  'next': nxt if more else None, 'total': total})


@app.route('/api/pdfbooks')
def pdfbooks_api():
    if not load_settings()['site_open']:
        return _json({'ok': False}, 503)
    lang = (request.args.get('lang') or '').strip().lower()
    if lang not in PDF_LANG_NAMES:
        return _json({'ok': False, 'error': 'unknown language'}, 400)
    page = request.args.get('page', type=int) or 1
    if not 1 <= page <= 40:
        return _json({'ok': False, 'error': 'bad page'}, 400)
    result = pdf_book_page(lang, page)
    if result is None:
        return _json({'ok': False, 'error': 'archive.org could not be read'}, 502)
    return _json({'ok': True, 'lang': lang, 'name': result['name'], 'page': page,
                  'total': result['total'], 'more': result['more'], 'books': result['rows']})


@app.route("/pdf-books")
def pdf_books():
    return view_page(pdf_books_page)


@app.route('/api/books/batch')
def books_batch():
    if not load_settings()['site_open']:
        return _json({'ok': False}, 503)
    page = request.args.get('page', type=int)
    if page is None or not 1 <= page <= BOOKS_MAX_PAGE + 1:
        return _json({'ok': False}, 400)
    books, following, note = book_window(page)
    return _json({'rows': book_rows(books), 'next': following, 'note': note})


@app.route("/projects")
def projects():
    if not load_settings()['show_projects']:
        return redirect(url_for('home'))
    return view_page(projects_page)


@app.route("/about")
def about():
    return view_page(about_page)


@app.route("/developer")
def developer():
    return view_page(developer_page)


@app.route("/feedback", methods=["GET", "POST"])
def feedback():
    # The browser assembles the WhatsApp draft; never save form fields on the server.
    return Response(feedback_page(load_settings()), mimetype="text/html")


SITEMAP_PAGES = [
    '/', '/tts', '/tracks', '/music', '/songs', '/radio', '/news', '/books', '/pdf-books', '/kids', '/download', '/tools',
    '/tools/images', '/ai', '/ai/photo', '/ai/video',
    '/metronome', '/tone', '/tools/tuner', '/tools/tap', '/tools/decibel', '/tools/recorder',
    '/tools/timer', '/tools/words', '/tools/password', '/tools/qr', '/tools/converter',
    '/tools/contrast', '/tools/speech', '/tools/audio-cut', '/tools/noise', '/instrument-tones', '/about', '/developer', '/projects', '/feedback',
]
if PDF_TOOLS_ON:
    SITEMAP_PAGES.insert(SITEMAP_PAGES.index('/tools/images') + 1, '/tools/pdf')


@app.route("/sitemap.xml")
def sitemap():
    live = load_settings()
    hidden = set()
    if not live['show_projects']:
        hidden.add('/projects')
    if not live.get('show_tone', True):
        hidden.add('/tone')
    rows = ''.join('<url><loc>' + esc(SITE_URL + ('' if path == '/' else path)) + '</loc></url>'
                   for path in SITEMAP_PAGES if path not in hidden)
    body = ('<?xml version="1.0" encoding="UTF-8"?>'
            '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">' + rows + '</urlset>')
    response = Response(body, mimetype="application/xml")
    response.headers["Cache-Control"] = "public, max-age=0, s-maxage=3600"
    return response


@app.route("/robots.txt")
def robots():
    body = ('User-agent: *\n'
            'Allow: /\n'
            'Disallow: /admin\n'
            'Disallow: /api/\n'
            '\n'
            'Sitemap: ' + SITE_URL + '/sitemap.xml\n')
    response = Response(body, mimetype="text/plain")
    response.headers["Cache-Control"] = "public, max-age=0, s-maxage=3600"
    return response


@app.route("/avatar.jpg")
def avatar():
    """The same photo the pages embed, served as a real file for link previews."""
    response = Response(base64.b64decode(AVATAR_JPEG_B64), mimetype="image/jpeg")
    response.headers["Cache-Control"] = "public, max-age=86400, s-maxage=604800, immutable"
    return response


@app.route("/api/health")
def health():
    settings = load_settings()
    return Response(
        json.dumps(
            {
                "ok": True,
                "site_open": bool(settings.get("site_open", True)),
                "has_key": bool(API_KEY),
                "debug": DEBUG,
                "tts_fallback_model": TTS_FALLBACK_MODEL,
                "text_model": TEXT_MODEL,
                "tts_model": TTS_MODEL,
            }
        ),
        mimetype="application/json",
    )


def _json(payload, status=200):
    return Response(json.dumps(payload, ensure_ascii=False), status=status, mimetype="application/json")


def _fail(message, status, trace):
    """A friendly error, plus the upstream detail when GEMINI_DEBUG is on."""
    body = {"ok": False, "message": message}
    if DEBUG and _logged_in():
        body["debug"] = [{k: v for k, v in row.items() if k != "body" or (row.get("status", 0) >= 400 and str(row.get("try", "")).startswith(("text:", "interactions:", "generateContent:")))} for row in trace[-6:]]
    return _json(body, status)


def language_name_for(value):
    """The readable language name for a code, for the usage log."""
    text = str(value or "").strip()
    for code, name, _key in LANGUAGES:
        if text == code or text == name:
            return name
    return "Default"


def display_voice(engine, voice, language_code):
    """The voice name to show: the one that actually spoke, never one that did not."""
    if engine == "free":
        return "Standard voice"
    for voice_id, label in engine_voices(engine, language_code):
        if voice_id == voice:
            return label
    return voice


@app.route("/api/speak", methods=["POST"])
def api_speak():
    settings = load_settings()
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return _json({"ok": False, "message": MSG["empty"]}, 400)
    mode = "download" if str(data.get("mode") or "").strip().lower() == "download" else "play"

    if not settings.get("site_open", True):
        return _json({"ok": False, "message": MSG["closed"]}, 503)
    if mode == "play" and not settings.get("show_play", True):
        return _json({"ok": False, "message": MSG["off"]}, 403)
    if mode == "download" and not settings.get("show_download", True):
        return _json({"ok": False, "message": MSG["off"]}, 403)
    text = str(data.get("text") or "").strip()
    if not text:
        return _json({"ok": False, "message": MSG["empty"]}, 400)
    if len(text) > MAX_CHARS:
        return _json({"ok": False, "message": MSG["too_long"]}, 400)

    cap = settings.get("daily_cap") or 0
    if cap and read_usage()["count"] >= cap:
        record_usage(
            language_name_for(str(data.get("language") or "")),
            str(data.get("voice") or ""),
            len(text),
            "blocked",
            visitor_address(),
        )
        return _json({"ok": False, "message": MSG["cap"] % cap}, 429)

    languages = enabled_languages(settings) or LANGUAGES
    allowed = [item[0] for item in languages]
    lang_code = str(data.get("language") or "").strip()
    if lang_code not in allowed:
        lang_code = settings.get("default_language") if settings.get("default_language") in allowed else allowed[0]
    lang_name = "English"
    for code, name, _key in LANGUAGES:
        if code == lang_code:
            lang_name = name
            break

    engines = available_engines(settings)
    engine = str(data.get("engine") or "").strip() if settings["show_engine"] else ""
    if not engines or (engine and engine not in engines):
        return _json({"ok": False, "message": "That engine is not available. Choose an enabled engine."}, 403)
    engine = engine or pick_default(settings["default_engine"], engines)
    if engine == "device":
        # The device voice never reaches the server. A request that still names it is
        # answered with a cloud voice, because that is the only way a file can be made.
        engine = next((name for name in engines if name != "device"), "")
        if not engine:
            return _json({"ok": False, "message": "No cloud voice is switched on, so no audio file can be made."}, 403)

    voice = str(data.get("voice") or "").strip()
    if engine == "gemini":
        if voice not in VOICE_NAMES:
            voice = settings.get("default_voice") or "Achird"
    elif engine == "microsoft":
        voice = pick_default(voice, [v[0] for v in engine_voices(engine, lang_code)])
    else:
        voice = "auto"

    # No key is required any more: the Microsoft voices need none, and translation has a
    # keyless path, so a missing Gemini key only means Gemini itself is unavailable.
    direct = engine == 'free' and data.get('read_as_written') is True
    started = time.time()
    deadline = started + TOTAL_BUDGET
    trace = []
    spare = []

    def generate():
        translated, error = (text, None) if direct else translate_text(text, lang_name, lang_code, trace, deadline)
        if error:
            if engine == 'free':
                error += ' If your text is already in the selected language, try Read it without translation.'
            return None, None, None, 0, error
        # Preserve the existing translated-text budget independently of the new input cap.
        translated = translated[:4500]
        if engine == 'free':
            return free_speech(translated, lang_code, trace, deadline)
        if engine == 'eleven':
            result = eleven_speech(translated, settings, trace, deadline)
        elif engine == 'microsoft':
            result = edge_speech(translated, lang_code, voice, trace, deadline)
        else:
            result = synthesize_speech(translated, voice, trace, deadline)
        if result[0] or not settings.get('engine_free', True):
            return result
        # The chosen engine could not make audio, usually because its free quota is gone.
        # The free voices need no key, so use them rather than leaving the tab broken.
        backup = free_speech(translated, lang_code, trace, deadline)
        if backup[0]:
            spare.append(engine)
            # Keep the real reason so the page can say the key was missing rather than
            # a vague "could not be made".
            spare.append(result[4] or '')
            return backup
        return result

    audio, mime, ext, seconds, error = bounded_generate(generate, deadline)
    if error or not audio:
        return _fail(error or MSG["speech"], 502, trace)
    if len(audio) > 3200000:
        return _json({"ok": False, "message": MSG["too_long"]}, 400)

    record_usage(lang_name, voice, len(text), "made", visitor_address())
    if mode == "download":
        record_download(visitor_address())
    filename = "aj-speech-" + lang_code.split("-")[0] + "." + (ext or "mp3")
    message = "Audio ready. Press the audio player to listen."
    used_engine = engine
    used_voice = display_voice(engine, voice, lang_code)
    if spare:
        # Say plainly that a different voice read it, so the page never claims a voice
        # it did not use.
        used_engine = "free"
        used_voice = "Standard voice"
        reason = str(spare[1] or '')
        if 'key' in reason.lower():
            message = ("The Gemini key is missing or was not accepted, so this was read with the free standard "
                       "voice. Press the audio player to listen. Tell the developer to check GEMINI_API_KEY.")
        else:
            message = ("The " + ENGINE_SHORT.get(spare[0], "chosen") + " voice could not be made just now, "
                       "so this was read with the free standard voice. Press the audio player to listen.")
    return _json(
        {
            "ok": True,
            "audio": base64.b64encode(audio).decode("ascii"),
            "mime": mime,
            "filename": filename,
            "language": lang_name,
            "engine": used_engine,
            "engine_requested": engine,
            "engine_name": ENGINE_SHORT.get(used_engine, ENGINE_NAMES.get(used_engine, used_engine)),
            "voice": used_voice,
            "voice_id": voice,
            "seconds": seconds,
            "chars": len(text),
            "took": round(time.time() - started, 1),
            "message": message,
        }
    )


@app.route("/api/event", methods=["POST"])
def api_event():
    settings = load_settings()
    data = request.get_json(silent=True) or {}
    kind = str(data.get("type") or "").strip().lower()
    if kind != "download":
        return _json({"ok": False}, 400)
    if not settings.get("site_open", True) or not settings.get("show_download", True):
        return _json({"ok": False, "message": MSG["off"]}, 403)
    try:
        record_download(visitor_address())
    except Exception:
        pass
    return _json({"ok": True})


@app.route("/admin")
def admin():
    if not _admin_ready():
        return Response(admin_disabled_page(), status=503, mimetype="text/html; charset=utf-8")
    if not _logged_in():
        return Response(admin_login_page(), mimetype="text/html; charset=utf-8")
    saved = request.args.get("saved") == "1"
    write_ok = request.args.get("stored") != "0"
    return Response(
        admin_settings_page(load_settings(), saved=saved, write_ok=write_ok),
        mimetype="text/html; charset=utf-8",
    )


@app.route("/admin/login", methods=["POST"])
def admin_login():
    if not _admin_ready():
        return Response(admin_disabled_page(), status=503, mimetype="text/html; charset=utf-8")
    ip = request.headers.get("x-forwarded-for", request.remote_addr or "").split(",")[0].strip()
    now = time.time()
    tries = [t for t in LOGIN_FAILS.get(ip, []) if now - t < 600]
    if len(tries) >= 8:
        return Response(
            admin_login_page("Too many tries. Wait ten minutes and try again."),
            status=429,
            mimetype="text/html; charset=utf-8",
        )
    supplied = clean_secret(request.form.get("password") or "")
    if supplied and hmac.compare_digest(supplied, ADMIN_PASSWORD):
        LOGIN_FAILS.pop(ip, None)
        session["aj_admin"] = True
        return redirect(url_for("admin"))
    tries.append(now)
    LOGIN_FAILS[ip] = tries
    return Response(
        admin_login_page("That password is not right. Try again."),
        status=401,
        mimetype="text/html; charset=utf-8",
    )


@app.route("/admin/logout", methods=["POST"])
def admin_logout():
    session.pop("aj_admin", None)
    return redirect(url_for("admin"))


@app.route("/admin/save", methods=["POST"])
def admin_save():
    if not _admin_ready():
        return Response(admin_disabled_page(), status=503, mimetype="text/html; charset=utf-8")
    if not _logged_in():
        return redirect(url_for("admin"))
    current = load_settings()
    for key, _label in SWITCH_KEYS:
        current[key] = request.form.get(key) == "1"
    for key, _label in TEXT_KEYS:
        if key in request.form:
            value = (request.form.get(key) or "").strip()[:600]
            if value or key not in ("eleven_key", "azure_key"):
                current[key] = value
    current = _clean_settings(current)
    stored = save_settings(current)
    return redirect(url_for("admin", saved=1, stored=1 if stored else 0))


@app.route("/admin/projects/save", methods=["POST"])
def admin_projects_save():
    if not _admin_ready() or not _logged_in():
        return redirect(url_for("admin"))
    current = load_settings()
    updated = []
    for project in current.get("projects") or []:
        pid = project.get("id")
        row = dict(project)
        row["on"] = request.form.get("p_on_" + pid) == "1"
        for field in ("title", "description", "url", "label"):
            key = "p_" + field + "_" + pid
            if key in request.form:
                row[field] = (request.form.get(key) or "").strip()[:400]
        updated.append(row)
    current["projects"] = updated
    current = _clean_settings(current)
    save_settings(current)
    return redirect(url_for("admin", saved=1) + "#projects")


@app.route("/admin/projects/add", methods=["POST"])
def admin_projects_add():
    if not _admin_ready() or not _logged_in():
        return redirect(url_for("admin"))
    current = load_settings()
    title = (request.form.get("title") or "").strip()
    url = (request.form.get("url") or "").strip()
    if title and url:
        new_id = hashlib.sha1((title + url + str(time.time())).encode("utf-8")).hexdigest()[:8]
        current.setdefault("projects", []).append(
            {
                "id": new_id,
                "title": title[:120],
                "description": (request.form.get("description") or "").strip()[:300],
                "url": url[:400],
                "label": (request.form.get("label") or "").strip()[:60],
                "on": True,
            }
        )
        current = _clean_settings(current)
        save_settings(current)
    return redirect(url_for("admin", saved=1) + "#projects")


@app.route("/admin/projects/delete", methods=["POST"])
def admin_projects_delete():
    if not _admin_ready() or not _logged_in():
        return redirect(url_for("admin"))
    current = load_settings()
    target = (request.form.get("id") or "").strip()
    current["projects"] = [p for p in current.get("projects") or [] if p.get("id") != target]
    save_settings(current)
    return redirect(url_for("admin", saved=1) + "#projects")


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=int(os.environ.get("PORT") or 5000), debug=False)
