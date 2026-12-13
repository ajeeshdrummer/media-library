"""AJ Text to Speech - a single-file Flask app for Vercel.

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
import hashlib
import hmac
import io
import json
import os
import re
import time
import urllib.error
import urllib.request
import wave

from flask import Flask, Response, redirect, request, session, url_for

APP_TITLE = "AJ Text to Speech"

MAX_CHARS = 1500
MAX_BODY_BYTES = 20000

API_BASE = (os.environ.get("GEMINI_API_BASE") or "https://generativelanguage.googleapis.com/v1beta").rstrip("/")
TEXT_MODEL = (os.environ.get("TEXT_MODEL") or "gemini-3.8-flash").strip()
TTS_MODEL = (os.environ.get("TTS_MODEL") or "gemini-3.8-flash-tts").strip()

SETTINGS_PATH = os.environ.get("SETTINGS_PATH") or "/tmp/aj_tts_settings.json"
USAGE_PATH = os.environ.get("USAGE_PATH") or "/tmp/aj_tts_usage.json"
DAY_OFFSET = 5 * 3600 + 1800  # the counter rolls over at midnight in India

LANGUAGES = [
    ("en-IN", "English", "English", "lang_en"),
    ("ml-IN", "Malayalam", "മലയാളം", "lang_ml"),
    ("ta-IN", "Tamil", "தமிழ்", "lang_ta"),
    ("kn-IN", "Kannada", "ಕನ್ನಡ", "lang_kn"),
    ("te-IN", "Telugu", "తెలుగు", "lang_te"),
    ("hi-IN", "Hindi", "हिन्दी", "lang_hi"),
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
    "site_name": "AJ Text to Speech",
    "welcome": "Type or paste any text, choose a language and a voice, then press Play to hear it.",
    "welcome_ml": "ഏത് വാചകവും ടൈപ്പ് ചെയ്യുകയോ പേസ്റ്റ് ചെയ്യുകയോ ചെയ്ത്, ഭാഷയും ശബ്ദവും തിരഞ്ഞെടുത്ത് പ്ലേ അമർത്തുക.",
    "closed_message": "This site is being updated. Please come back soon.",
    "show_banner": False,
    "banner_text": "",
    "show_language": True,
    "show_voice": True,
    "show_play": True,
    "show_download": True,
    "show_contact": True,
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
    "whatsapp": "+919633997151",
    "mail": "ajeshdrummer@gmail.com",
    "donate_label": "Donate",
    "donate_note": "If this app helps you, you can support it here.",
    "donate_url": "",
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
            ("show_contact", "Contact developer button"),
            ("show_donate", "Donate option"),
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
    ("site_name", "Site name", "The big heading on the page"),
    ("welcome", "Welcome line", "One short line under the heading"),
    ("welcome_ml", "Welcome line in Malayalam", "The same line in Malayalam, or leave it blank"),
    ("closed_message", "Message when the site is off", "Shown when the Site is open switch is off"),
    ("banner_text", "Announcement text", "Shown in a bar at the top when the banner switch is on"),
    ("default_language", "Default language", "One of: " + ", ".join(LANG_CODES)),
    ("default_voice", "Default voice", "A voice name such as Achird or Kore"),
    ("play_color", "Play button colour", "A colour code such as #FFD400 for yellow"),
    ("download_color", "Download button colour", "A colour code such as #FF3B30 for red"),
    ("daily_cap", "Speeches allowed per day", "A whole number, or 0 for no limit"),
    ("instagram", "Instagram link", "Full link or just the user name, for example ajeeshdrummer"),
    ("telegram", "Telegram link", "Full link or just the user name"),
    ("whatsapp", "WhatsApp number or link", "Number with country code, for example +919633997151"),
    ("mail", "Email address", "Email address"),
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


def _clean_settings(settings):
    """Keep every setting inside the values the app can actually use."""
    settings["play_color"] = colour_or(settings.get("play_color"), DEFAULT_SETTINGS["play_color"])
    settings["download_color"] = colour_or(settings.get("download_color"), DEFAULT_SETTINGS["download_color"])
    if settings.get("default_language") not in LANG_CODES:
        settings["default_language"] = "en-IN"
    if settings.get("default_voice") not in VOICE_NAMES:
        settings["default_voice"] = "Achird"
    try:
        cap = int(str(settings.get("daily_cap") or "0").strip())
    except Exception:
        cap = 0
    settings["daily_cap"] = max(0, min(5000, cap))
    for key in ("site_name", "welcome", "welcome_ml", "closed_message", "banner_text", "donate_label", "donate_note"):
        if not isinstance(settings.get(key), str):
            settings[key] = DEFAULT_SETTINGS.get(key, "")
    if not settings.get("site_name"):
        settings["site_name"] = DEFAULT_SETTINGS["site_name"]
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
        keep[key] = values.get(key, "")
    return json.dumps(keep, ensure_ascii=False, separators=(",", ":"))


def enabled_languages(settings):
    return [item for item in LANGUAGES if settings.get(item[3], True)]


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


def say(english, malayalam):
    """Status and error text for the page: English first, Malayalam under it."""
    return english + "\n" + malayalam


MSG = {
    "no_key": say(
        "The speech service is not set up yet. Please tell the developer.",
        "ശബ്ദ സേവനം ഇപ്പോൾ ക്രമീകരിച്ചിട്ടില്ല. ഡെവലപ്പറെ അറിയിക്കുക.",
    ),
    "empty": say(
        "Type or paste some text first.",
        "ആദ്യം കുറച്ച് വാചകം എഴുതുകയോ പേസ്റ്റ് ചെയ്യുകയോ ചെയ്യുക.",
    ),
    "too_long": say(
        "That text is too long. Please use %d characters or fewer." % MAX_CHARS,
        "വാചകം വളരെ നീളമുള്ളതാണ്. %d അക്ഷരം വരെ മതി." % MAX_CHARS,
    ),
    "quota": say(
        "The free limit is used up for now. Please try again later.",
        "സൗജന്യ പരിധി തീർന്നു. കുറച്ചു കഴിഞ്ഞ് വീണ്ടും ശ്രമിക്കുക.",
    ),
    "busy": say(
        "The speech service is busy. Please try again in a moment.",
        "സേവനം തിരക്കിലാണ്. അൽപ്പസമയം കഴിഞ്ഞ് വീണ്ടും ശ്രമിക്കുക.",
    ),
    "network": say(
        "Could not reach the speech service. Check your internet connection.",
        "സേവനത്തിൽ എത്താൻ കഴിഞ്ഞില്ല. ഇന്റർനെറ്റ് കണക്ഷൻ പരിശോധിക്കുക.",
    ),
    "translation": say(
        "Could not translate the text. Please try again.",
        "വാചകം മൊഴിമാറ്റാൻ കഴിഞ്ഞില്ല. വീണ്ടും ശ്രമിക്കുക.",
    ),
    "speech": say(
        "Could not make the audio. Please try again.",
        "ശബ്ദം ഉണ്ടാക്കാൻ കഴിഞ്ഞില്ല. വീണ്ടും ശ്രമിക്കുക.",
    ),
    "off": say(
        "This option is turned off right now.",
        "ഈ സൗകര്യം ഇപ്പോൾ ഓഫ് ആണ്.",
    ),
    "closed": say(
        "The site is being updated right now. Please come back soon.",
        "സൈറ്റ് ഇപ്പോൾ പുതുക്കിക്കൊണ്ടിരിക്കുകയാണ്. കുറച്ചു കഴിഞ്ഞ് വീണ്ടും വരിക.",
    ),
    "cap": say(
        "This app has reached today's limit of %d speeches. Please try again tomorrow.",
        "ഇന്നത്തെ പരിധിയായ %d ശബ്ദം പൂർത്തിയായി. നാളെ വീണ്ടും ശ്രമിക്കുക.",
    ),
    "admin_off": say(
        "The admin page is switched off. Set ADMIN_PASSWORD in Vercel to turn it on.",
        "അഡ്മിൻ പേജ് ഓഫ് ആണ്. ഓൺ ചെയ്യാൻ Vercel-ൽ ADMIN_PASSWORD സെറ്റ് ചെയ്യുക.",
    ),
}

TRANSLATE_SYSTEM = (
    "You are a careful translation engine. You receive one piece of text and a target "
    "language. Reply with the translation only: no notes, no quotes, no explanation, "
    "no romanisation. Keep names, numbers, punctuation and line breaks as they are. "
    "If the text is already in the target language, reply with the same text unchanged."
)

# The TTS model to try first, then the documented older one if the name is refused.
TTS_FALLBACK_MODEL = (os.environ.get("TTS_FALLBACK_MODEL") or "gemini-3.1-flash-tts-preview").strip()
TEXT_FALLBACK_MODEL = (os.environ.get("TEXT_FALLBACK_MODEL") or "gemini-3.5-flash-lite").strip()
DEBUG = clean_secret(os.environ.get("GEMINI_DEBUG")) in ("1", "true", "yes", "on")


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
        trace.append({"try": label, "status": 200, "body": body[:300]})
        return json.loads(body), None, 200
    except urllib.error.HTTPError as exc:
        try:
            text = exc.read().decode("utf-8", "replace")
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


def _audio_from(response):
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
                    return base64.b64encode(_get_bytes(uri, 60)).decode("ascii"), block.get("mime_type") or "", 24000
                except Exception:
                    return None, "", 0
    return None, "", 0


def translate_text(text, language_name, language_code, trace):
    """Ask the text model for the text in the chosen language."""
    prompt = "Target language: %s (%s)\n\nText to translate:\n%s" % (language_name, language_code, text)

    payload = {"model": TEXT_MODEL, "input": prompt, "system_instruction": TRANSLATE_SYSTEM,
               "generation_config": {"temperature": 0.1}}
    response, kind, code = _post_json(API_BASE + "/interactions", payload, 45, trace, "text:interactions:" + TEXT_MODEL)
    if response is not None:
        translated = _text_from(response)
        if translated:
            return translated, None
    if kind == "http" and code in (429, 403):
        return None, _error_message(kind, code)

    for model in (TEXT_MODEL, TEXT_FALLBACK_MODEL):
        payload = {
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "systemInstruction": {"parts": [{"text": TRANSLATE_SYSTEM}]},
            "generationConfig": {"temperature": 0.1},
        }
        url = API_BASE + "/models/" + model + ":generateContent"
        response, kind, code = _post_json(url, payload, 45, trace, "text:generateContent:" + model)
        if response is not None:
            translated = _text_from(response)
            if translated:
                return translated, None
        if kind == "http" and code in (429, 403):
            return None, _error_message(kind, code)
    return None, MSG["translation"]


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
            "interactions:wav",
            API_BASE + "/interactions",
            {"model": TTS_MODEL, "input": structured, "response_format": {"type": "audio"},
             "generation_config": speech_config},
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


def synthesize_speech(text, voice, trace):
    """Ask Gemini for spoken audio. Returns (bytes, mime, ext, seconds, error)."""
    last_error = MSG["speech"]
    for label, url, payload in _tts_payloads(text, voice):
        response, kind, code = _post_json(url, payload, 120, trace, label)
        if response is None:
            last_error = _error_message(kind, code)
            if kind == "http" and code in (429, 403):
                return None, None, None, 0, last_error
            continue
        data, mime, rate = _audio_from(response)
        if not data:
            continue
        audio, out_mime, ext, seconds = decode_audio(data, mime, rate)
        if audio:
            return audio, out_mime, ext, seconds, None
    return None, None, None, 0, last_error


BASE_CSS = """
*,*::before,*::after{box-sizing:border-box}
html{-webkit-text-size-adjust:100%}
body{margin:0;background:#000;color:#fff;font-family:system-ui,-apple-system,"Segoe UI",Roboto,"Noto Sans Malayalam",sans-serif;font-size:18px;line-height:1.55}
.aj-top{height:8px;background:linear-gradient(90deg,#FFD400 0%,#FF5DA2 33%,#4DA3FF 66%,#45E08A 100%)}
.aj-wrap{max-width:760px;margin:0 auto;padding:22px 18px 60px}
.aj-head{margin:14px 0 26px}
h1{font-size:clamp(1.9rem,7vw,2.7rem);line-height:1.15;margin:0 0 10px;color:#FFD400;letter-spacing:.2px}
.aj-lead{font-size:1.12rem;color:#DDE7F3;margin:0}
.aj-lead-ml{font-size:1.05rem;color:#A9BCD0;margin:6px 0 0}
.aj-card{background:#0C0C0C;border:2px solid #262626;border-radius:18px;padding:18px;margin:0 0 20px}
.aj-card h2{font-size:1.25rem;margin:0 0 14px;color:#8FD4FF}
label{display:block;font-weight:700;font-size:1.08rem;color:#F2F7FF;margin:0 0 8px}
.aj-ml{display:block;font-weight:400;font-size:.95em;color:#9FB3C8;margin-top:2px}
.aj-btn .aj-ml,summary .aj-ml{color:inherit;opacity:.85;font-weight:600}
.aj-hint{color:#A9BCD0;font-size:.98rem;margin:8px 0 0}
textarea,input[type=password],input[type=text],input[type=url],input[type=email],select{width:100%;background:#000;color:#fff;border:3px solid #3C4A5A;border-radius:14px;padding:14px;font-size:1.12rem;font-family:inherit;line-height:1.5}
textarea{min-height:170px;resize:vertical}
textarea::placeholder,input::placeholder{color:#8A9AAB;opacity:1}
select{min-height:56px}
input[type=password],input[type=text],input[type=url],input[type=email]{min-height:56px}
textarea:focus,input:focus,select:focus{outline:none;border-color:#4DA3FF}
textarea:focus-visible,input:focus-visible,select:focus-visible,button:focus-visible,a:focus-visible,summary:focus-visible{outline:none;box-shadow:0 0 0 3px #000,0 0 0 7px #FFFFFF}
.aj-field{margin:0 0 20px}
.aj-btn{display:flex;flex-direction:column;align-items:center;justify-content:center;gap:2px;width:100%;min-height:56px;padding:14px 18px;font-size:1.18rem;font-weight:800;font-family:inherit;border-radius:14px;border:3px solid transparent;cursor:pointer;text-align:center;text-decoration:none;line-height:1.3}
.aj-btn+.aj-btn{margin-top:14px}
.aj-play{background:#FFD400;color:#000}
.aj-download{background:#FF3B30;color:#fff}
.aj-contact{background:#101820;color:#fff;border-color:#4DA3FF}
.aj-donate{background:#45E08A;color:#04220F}
.aj-btn[aria-disabled=true],.aj-btn:disabled{opacity:.55;cursor:not-allowed}
.aj-status{margin:16px 0 0;padding:14px 16px;border-left:8px solid #4DA3FF;background:#0A1622;border-radius:10px;font-size:1.05rem;white-space:pre-line;min-height:60px}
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
.aj-card h2{font-size:1.2rem;margin:0 0 14px;color:#8FD4FF}
@media (min-width:700px){.aj-wrap{padding:30px 24px 70px}}
@media (prefers-reduced-motion:reduce){*{transition:none!important;animation:none!important}}
"""

PUBLIC_JS = """
(function(){
  var form=document.getElementById('aj-form');
  if(!form){return;}
  var textEl=document.getElementById('aj-text');
  var langEl=document.getElementById('aj-lang');
  var voiceEl=document.getElementById('aj-voice');
  var playBtn=document.getElementById('aj-play');
  var dlBtn=document.getElementById('aj-download');
  var statusEl=document.getElementById('aj-status');
  var alertEl=document.getElementById('aj-alert');
  var audioEl=document.getElementById('aj-audio');
  var counter=document.getElementById('aj-counter');
  var blobUrl=null, lastName='aj-speech', busy=false, unlocked=false;

  var SILENT='data:audio/wav;base64,UklGRiQAAABXQVZFZm10IBAAAAABAAEAgD4AAAB9AAACABAAZGF0YQAAAAA=';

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
    if(playBtn){playBtn.disabled=value;playBtn.textContent=value?'Working...':'Play';}
    if(dlBtn){dlBtn.disabled=value;}
  }
  function unlock(){
    if(unlocked||!audioEl){return;}
    unlocked=true;
    try{audioEl.src=SILENT;var p=audioEl.play();if(p&&p.catch){p.catch(function(){});}}catch(e){}
  }
  if(textEl&&counter){
    textEl.addEventListener('input',function(){counter.textContent=textEl.value.length+' of 1500 characters';});
  }
  function payload(mode){
    return JSON.stringify({
      text:textEl?textEl.value:'',
      language:langEl?langEl.value:'en-IN',
      voice:voiceEl?voiceEl.value:'Achird',
      mode:mode
    });
  }
  function ask(mode){
    return fetch('/api/speak',{method:'POST',headers:{'Content-Type':'application/json'},body:payload(mode)})
      .then(function(r){return r.json().catch(function(){return {ok:false,message:'Something went wrong. Please try again.'};});})
      .catch(function(){return {ok:false,message:'Could not reach the server. Check your internet connection.'};});
  }
  function toBlob(data,mime){
    var binary=atob(data),len=binary.length,bytes=new Uint8Array(len);
    for(var i=0;i<len;i++){bytes[i]=binary.charCodeAt(i);}
    return new Blob([bytes],{type:mime||'audio/mpeg'});
  }
  if(form){
    form.addEventListener('submit',function(event){
      event.preventDefault();
      if(busy){return;}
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
        if(audioEl){audioEl.src=blobUrl;var p=audioEl.play();if(p&&p.catch){p.catch(function(){});}}
        var msg=(data.message||'Audio ready.')+'\\nSpoken in '+data.language+'. Voice '+data.voice+'.';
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
      setBusy(true);
      setStatus('Making the file. This can take a few seconds.','');
      ask('download').then(function(data){
        setBusy(false);
        if(!data.ok){setStatus(data.message||'Something went wrong. Please try again.','error');return;}
        var blob=toBlob(data.audio,data.mime);
        var url=URL.createObjectURL(blob);
        var a=document.createElement('a');
        a.href=url;a.download=data.filename||'aj-speech.mp3';document.body.appendChild(a);a.click();document.body.removeChild(a);
        setTimeout(function(){URL.revokeObjectURL(url);},20000);
        setStatus('Download started. The audio file is saving to your phone.','ok');
      });
    });
  }
})();
"""


def esc(value):
    return (
        str(value)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def _link(kind, value):
    """Turn a stored contact value into a safe link, or '' when it is blank."""
    value = (value or "").strip()
    if not value:
        return ""
    if kind == "mail":
        return "mailto:" + value if "@" in value else ""
    if kind == "whatsapp":
        digits = re.sub(r"[^0-9]", "", value)
        if len(digits) >= 8:
            return "https://wa.me/" + digits
        return value if value.startswith("http") else ""
    if value.startswith("http://") or value.startswith("https://"):
        return value
    if kind == "donate":
        if "." in value and " " not in value:
            return "https://" + value.lstrip("/")
        return ""
    handle = value.lstrip("@")
    if kind == "instagram":
        return "https://instagram.com/" + handle
    if kind == "telegram":
        return "https://t.me/" + handle
    return ""


def _contact_rows(settings):
    rows = []
    for kind, label in (
        ("instagram", "Instagram"),
        ("telegram", "Telegram"),
        ("whatsapp", "WhatsApp"),
        ("mail", "Mail"),
    ):
        href = _link(kind, settings.get(kind))
        if href:
            rows.append((label, href))
    return rows


def _head(title):
    return (
        '<!DOCTYPE html>\n<html lang="en">\n<head>\n<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        '<meta name="theme-color" content="#000000">\n'
        "<title>" + esc(title) + "</title>\n<style>" + BASE_CSS + "</style>\n</head>\n"
    )


def _contact_block(settings):
    if not settings.get("show_contact", True):
        return ""
    rows = _contact_rows(settings)
    parts = ['<div class="aj-card">\n']
    parts.append('<details>\n<summary>Contact developer<span class="aj-ml" lang="ml">ഡെവലപ്പറെ ബന്ധപ്പെടുക</span></summary>\n')
    if rows:
        parts.append('<ul class="aj-links">\n')
        for label, href in rows:
            parts.append('<li><a href="' + esc(href) + '" rel="noopener">' + esc(label) + "</a></li>\n")
        parts.append("</ul>\n")
    else:
        parts.append('<p class="aj-note">Contact details are not filled in yet.</p>\n')
    parts.append("</details>\n</div>\n")
    return "".join(parts)


def closed_page(settings):
    parts = [_head(settings.get("site_name") or APP_TITLE)]
    parts.append(
        '<body>\n<div class="aj-top"></div>\n'
        '<a class="aj-skip" href="#aj-main">Skip to the message</a>\n<div class="aj-wrap">\n'
    )
    parts.append(
        '<header class="aj-head">\n<h1>' + esc(settings.get("site_name") or APP_TITLE) + "</h1>\n</header>\n<main id=\"aj-main\">\n"
    )
    parts.append(
        '<div class="aj-card">\n<p class="aj-lead">'
        + esc(settings.get("closed_message") or DEFAULT_SETTINGS["closed_message"])
        + "</p>\n</div>\n"
    )
    parts.append(_contact_block(settings))
    parts.append("</main>\n")
    parts.append('<footer class="aj-foot">Made by Ajeesh. Audio by Google Gemini.</footer>\n</div>\n</body>\n</html>\n')
    return "".join(parts)


def public_page(settings):
    play_on = settings.get("show_play", True)
    download_on = settings.get("show_download", True)
    lang_on = settings.get("show_language", True)
    voice_on = settings.get("show_voice", True)
    donate_on = settings.get("show_donate", False)
    play_colour = settings.get("play_color") or DEFAULT_SETTINGS["play_color"]
    download_colour = settings.get("download_color") or DEFAULT_SETTINGS["download_color"]
    languages = enabled_languages(settings)
    default_lang = settings.get("default_language")
    if languages and default_lang not in [item[0] for item in languages]:
        default_lang = languages[0][0]
    default_voice = settings.get("default_voice") or "Achird"

    html_parts = [_head(settings.get("site_name") or APP_TITLE)]
    html_parts.append(
        '<body>\n<div class="aj-top"></div>\n'
        '<a class="aj-skip" href="#aj-text">Skip to the text box</a>\n<div class="aj-wrap">\n'
    )

    banner_text = (settings.get("banner_text") or "").strip()
    if settings.get("show_banner") and banner_text:
        html_parts.append(
            '<div class="aj-banner" role="note">\n<span class="aj-banner-label">Announcement</span>\n'
            "<p>" + esc(banner_text) + "</p>\n</div>\n"
        )

    html_parts.append('<header class="aj-head">\n<h1>' + esc(settings.get("site_name") or APP_TITLE) + "</h1>\n")
    if settings.get("welcome"):
        html_parts.append('<p class="aj-lead">' + esc(settings["welcome"]) + "</p>\n")
    if settings.get("welcome_ml"):
        html_parts.append('<p class="aj-lead-ml" lang="ml">' + esc(settings["welcome_ml"]) + "</p>\n")
    html_parts.append("</header>\n")

    html_parts.append('<main id="aj-main">\n<form id="aj-form" novalidate>\n<div class="aj-card">\n<h2>Speak your text</h2>\n')
    html_parts.append(
        '<div class="aj-field">\n'
        '<label for="aj-text">Text to speak<span class="aj-ml" lang="ml">സംസാരിക്കേണ്ട വാചകം</span></label>\n'
        '<textarea id="aj-text" name="text" rows="7" maxlength="1500" aria-describedby="aj-text-hint" '
        'placeholder="Type or paste your text here"></textarea>\n'
        '<p class="aj-hint" id="aj-text-hint">Up to 1500 characters. / 1500 അക്ഷരം വരെ.</p>\n'
        '<p class="aj-counter" id="aj-counter" aria-hidden="true">0 of 1500 characters</p>\n'
        "</div>\n"
    )

    if lang_on and languages:
        options = []
        for code, name, native, _key in languages:
            label = name if native == name else name + " / " + native
            selected = ' selected' if code == default_lang else ""
            options.append('<option value="' + esc(code) + '"' + selected + ">" + esc(label) + "</option>")
        html_parts.append(
            '<div class="aj-field">\n'
            '<label for="aj-lang">Language to speak in<span class="aj-ml" lang="ml">സംസാരിക്കേണ്ട ഭാഷ</span></label>\n'
            '<select id="aj-lang" name="language">' + "".join(options) + "</select>\n"
            '<p class="aj-hint">Your text is translated into this language before it is spoken. / വാചകം ഈ ഭാഷയിലേക്ക് മൊഴിമാറ്റിയ ശേഷം സംസാരിക്കും.</p>\n'
            "</div>\n"
        )

    if voice_on:
        options = []
        for name, profile in VOICES:
            selected = ' selected' if name == default_voice else ""
            options.append(
                '<option value="' + esc(name) + '"' + selected + ">" + esc(name + " (" + profile + ")") + "</option>"
            )
        html_parts.append(
            '<div class="aj-field">\n'
            '<label for="aj-voice">Voice<span class="aj-ml" lang="ml">ശബ്ദം</span></label>\n'
            '<select id="aj-voice" name="voice">' + "".join(options) + "</select>\n"
            "</div>\n"
        )

    if play_on:
        html_parts.append(
            '<button class="aj-btn aj-play" id="aj-play" type="submit" style="background:'
            + esc(play_colour)
            + ";color:"
            + esc(ink_on(play_colour))
            + '">Play<span class="aj-ml" lang="ml">പ്ലേ ചെയ്യുക</span></button>\n'
        )
    if download_on:
        html_parts.append(
            '<button class="aj-btn aj-download" id="aj-download" type="button" style="background:'
            + esc(download_colour)
            + ";color:"
            + esc(ink_on(download_colour))
            + '">Download audio<span class="aj-ml" lang="ml">ഓഡിയോ ഡൗൺലോഡ്</span></button>\n'
        )
    if not play_on and not download_on:
        html_parts.append(
            '<p class="aj-off">Play and Download are switched off right now. / പ്ലേയും ഡൗൺലോഡും ഇപ്പോൾ ഓഫ് ആണ്.</p>\n'
        )

    html_parts.append(
        '<div class="aj-alert" id="aj-alert" role="alert" aria-live="assertive"></div>\n'
        '<div class="aj-status" id="aj-status" role="status" aria-live="polite" aria-atomic="true"></div>\n'
        '<audio id="aj-audio" controls preload="none" aria-label="Speech audio player. It is empty until you press Play."></audio>\n'
        "</div>\n</form>\n"
    )

    html_parts.append(_contact_block(settings))

    if donate_on:
        donate_url = _link("donate", settings.get("donate_url"))
        label = settings.get("donate_label") or "Donate"
        note = settings.get("donate_note") or ""
        html_parts.append('<div class="aj-card">\n<h2>' + esc(label) + "</h2>\n")
        if note:
            html_parts.append('<p class="aj-note">' + esc(note) + "</p>\n")
        if donate_url:
            html_parts.append(
                '<a class="aj-btn aj-donate" href="' + esc(donate_url) + '" rel="noopener">' + esc(label) + "</a>\n"
            )
        else:
            html_parts.append('<p class="aj-note">The donate link is not set yet.</p>\n')
        html_parts.append("</div>\n")

    html_parts.append(
        "</main>\n"
        '<footer class="aj-foot">Made by Ajeesh. Audio by Google Gemini.</footer>\n'
        "</div>\n<script>" + PUBLIC_JS + "</script>\n</body>\n</html>\n"
    )
    return "".join(html_parts)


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

SITE_FIELDS = ["site_name", "welcome", "welcome_ml", "closed_message", "banner_text"]
COLOUR_FIELDS = ["play_color", "download_color"]
LIMIT_FIELDS = ["daily_cap"]
CONTACT_FIELDS = ["instagram", "telegram", "whatsapp", "mail"]
DONATE_FIELDS = ["donate_label", "donate_note", "donate_url"]
SELECT_FIELDS = ["default_language", "default_voice"]


def admin_login_page(error=""):
    parts = [_head("Admin - " + APP_TITLE), '<body>\n<div class="aj-top"></div>\n'
             '<a class="aj-skip" href="#pw">Skip to the password box</a>\n<div class="aj-wrap">\n']
    parts.append("<h1>Admin</h1>\n")
    parts.append('<p class="aj-lead">Enter the admin password to change the app options.</p>\n')
    if error:
        parts.append('<div class="aj-status" data-kind="error" role="alert">' + esc(error) + "</div>\n")
    parts.append(
        '<form method="post" action="/admin/login" class="aj-card">\n<div class="aj-field">\n'
        '<label for="pw">Password<span class="aj-ml" lang="ml">പാസ്‌വേഡ്</span></label>\n'
        '<input id="pw" name="password" type="password" autocomplete="current-password" required>\n'
        "</div>\n"
        '<button class="aj-btn aj-play" type="submit">Log in<span class="aj-ml" lang="ml">ലോഗിൻ</span></button>\n'
        "</form>\n"
        '<p class="aj-foot"><a href="/">Back to the app</a></p>\n</div>\n</body>\n</html>\n'
    )
    return "".join(parts)


def _text_field(key, settings, input_type="text"):
    label = dict(TEXT_KEYS).get(key, key)
    hint = TEXT_HINTS.get(key, "")
    value = esc(settings.get(key, ""))
    parts = ['<div class="aj-field">\n<label for="f-' + key + '">' + esc(label) + "</label>\n"]
    if key in ("welcome", "welcome_ml", "closed_message", "banner_text"):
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
    parts = [_head("Admin - " + APP_TITLE), '<body>\n<div class="aj-top"></div>\n'
             '<a class="aj-skip" href="#aj-settings-start">Skip to the settings</a>\n<div class="aj-wrap">\n']
    parts.append("<h1>Admin</h1>\n")
    parts.append('<p class="aj-lead">Change what visitors see, the text on the page, the colours, and the daily limit.</p>\n')

    if saved:
        if write_ok:
            parts.append(
                '<div class="aj-saved" role="status" aria-live="polite">Saved. The public page shows these settings now.</div>\n'
            )
        else:
            parts.append(
                '<div class="aj-warn" role="alert">Saved for this server only. It could not be written to storage, so it may reset.</div>\n'
            )

    parts.append('<form method="post" action="/admin/save">\n')
    parts.append('<span id="aj-settings-start"></span>\n')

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

    # Languages
    parts.append('<div class="aj-card">\n<h2>Languages</h2>\n')
    for key, label in SWITCH_GROUPS[2][1]:
        parts.append(_switch_row(key, label, settings))
    parts.append('<div class="aj-field">\n<label for="f-default_language">Default language</label>\n')
    options = []
    for code, name, native, _key in LANGUAGES:
        selected = ' selected' if settings.get("default_language") == code else ""
        options.append('<option value="' + esc(code) + '"' + selected + ">" + esc(name + " / " + native) + "</option>")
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

    # Contact
    parts.append('<div class="aj-card">\n<h2>Contact details</h2>\n')
    for key in CONTACT_FIELDS:
        parts.append(_text_field(key, settings))
    parts.append("</div>\n")

    # Donate
    parts.append('<div class="aj-card">\n<h2>Donate</h2>\n')
    for key in DONATE_FIELDS:
        parts.append(_text_field(key, settings))
    parts.append("</div>\n")

    parts.append(
        '<button class="aj-btn aj-play" type="submit">Save settings<span class="aj-ml" lang="ml">സേവ് ചെയ്യുക</span></button>\n'
        "</form>\n"
    )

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
        '<button class="aj-btn aj-download" type="submit">Log out<span class="aj-ml" lang="ml">ലോഗ് ഔട്ട്</span></button>\n'
        "</form>\n"
    )
    parts.append('<footer class="aj-foot"><a href="/">Back to the app</a></footer>\n')
    parts.append("</div>\n<script>" + ADMIN_JS + "</script>\n</body>\n</html>\n")
    return "".join(parts)


def admin_disabled_page():
    parts = [_head("Admin - " + APP_TITLE), '<body>\n<div class="aj-top"></div>\n<div class="aj-wrap">\n']
    parts.append("<h1>Admin is off</h1>\n")
    parts.append('<div class="aj-status" role="alert">' + esc(MSG["admin_off"]) + "</div>\n")
    parts.append('<p class="aj-foot"><a href="/">Back to the app</a></p>\n</div>\n</body>\n</html>\n')
    return "".join(parts)


app = Flask(__name__)
app.json.ensure_ascii = False
app.config["MAX_CONTENT_LENGTH"] = MAX_BODY_BYTES
app.secret_key = os.environ.get("SECRET_KEY") or hashlib.sha256(("aj-tts:" + ADMIN_PASSWORD).encode("utf-8")).hexdigest()

LOGIN_FAILS = {}


def _admin_ready():
    return bool(ADMIN_PASSWORD)


def _logged_in():
    return bool(session.get("aj_admin"))


@app.after_request
def _headers(response):
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "same-origin"
    response.headers["X-Frame-Options"] = "SAMEORIGIN"
    if request.path.startswith("/admin"):
        response.headers["Cache-Control"] = "no-store"
    return response


def visitor_address():
    return (request.headers.get("x-forwarded-for") or request.remote_addr or "").split(",")[0].strip()


@app.route("/")
def home():
    settings = load_settings()
    try:
        record_visit(visitor_address())
    except Exception:
        pass
    if not settings.get("site_open", True):
        return Response(closed_page(settings), mimetype="text/html; charset=utf-8")
    return Response(public_page(settings), mimetype="text/html; charset=utf-8")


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
    if DEBUG:
        body["debug"] = trace[-6:]
    return _json(body, status)


def language_name_for(value):
    """The readable language name for a code, for the usage log."""
    text = str(value or "").strip()
    for code, name, _native, _key in LANGUAGES:
        if text == code or text == name:
            return name
    return "Default"


@app.route("/api/speak", methods=["POST"])
def api_speak():
    settings = load_settings()
    data = request.get_json(silent=True) or {}
    mode = "download" if str(data.get("mode") or "").strip().lower() == "download" else "play"

    if not settings.get("site_open", True):
        return _json({"ok": False, "message": MSG["closed"]}, 503)
    if mode == "play" and not settings.get("show_play", True):
        return _json({"ok": False, "message": MSG["off"]}, 403)
    if mode == "download" and not settings.get("show_download", True):
        return _json({"ok": False, "message": MSG["off"]}, 403)
    if not API_KEY:
        return _json({"ok": False, "message": MSG["no_key"]}, 503)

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
        return _json({"ok": False, "message": MSG["cap"] % (cap, cap)}, 429)

    languages = enabled_languages(settings) or LANGUAGES
    allowed = [item[0] for item in languages]
    lang_code = str(data.get("language") or "").strip()
    if lang_code not in allowed:
        lang_code = settings.get("default_language") if settings.get("default_language") in allowed else allowed[0]
    lang_name = "English"
    for code, name, _native, _key in LANGUAGES:
        if code == lang_code:
            lang_name = name
            break

    voice = str(data.get("voice") or "").strip()
    if voice not in VOICE_NAMES:
        voice = settings.get("default_voice") or "Achird"

    started = time.time()
    trace = []
    translated, error = translate_text(text, lang_name, lang_code, trace)
    if error:
        return _fail(error, 502, trace)
    if len(translated) > MAX_CHARS * 3:
        translated = translated[: MAX_CHARS * 3]

    audio, mime, ext, seconds, error = synthesize_speech(translated, voice, trace)
    if error or not audio:
        return _fail(error or MSG["speech"], 502, trace)
    if len(audio) > 3200000:
        return _json({"ok": False, "message": MSG["too_long"]}, 400)

    record_usage(lang_name, voice, len(text), "made", visitor_address())
    if mode == "download":
        record_download(visitor_address())
    filename = "aj-speech-" + lang_code.split("-")[0] + "." + (ext or "mp3")
    return _json(
        {
            "ok": True,
            "audio": base64.b64encode(audio).decode("ascii"),
            "mime": mime,
            "filename": filename,
            "language": lang_name,
            "voice": voice,
            "seconds": seconds,
            "chars": len(text),
            "took": round(time.time() - started, 1),
            "message": "Audio ready. Press the audio player to listen.",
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
            current[key] = (request.form.get(key) or "").strip()[:600]
    current = _clean_settings(current)
    stored = save_settings(current)
    return redirect(url_for("admin", saved=1, stored=1 if stored else 0))


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=int(os.environ.get("PORT") or 5000), debug=False)
