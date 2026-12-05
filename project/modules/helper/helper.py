from __future__ import annotations

import json
import base64
import ctypes
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, localcontext
from ctypes import wintypes
import difflib
import os
import ntpath
import queue
import re
import subprocess
import sys
import threading
import time
import uuid
import webbrowser
import urllib.parse
import urllib.request
from pathlib import Path
from contextlib import contextmanager

# helper owns its configuration, model, sound packs, and runtime data.
# PROJECT_ROOT remains the shared root for the other modules and their data.
MODULE_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = MODULE_DIR.parents[1]

def _module_or_legacy_file(name: str) -> Path:
    """Prefer the self-contained module path, but read the old project-root path during migration."""
    module_path = MODULE_DIR / name
    legacy_path = PROJECT_ROOT / name
    if module_path.is_file() or not legacy_path.is_file():
        return module_path
    return legacy_path

def _directory_has_files(path: Path) -> bool:
    try:
        return path.is_dir() and any(item.is_file() for item in path.rglob("*"))
    except OSError:
        return False

def _module_or_legacy_dir(name: str) -> Path:
    """Use module assets when populated; otherwise fall back to pre-migration assets."""
    module_path = MODULE_DIR / name
    legacy_path = PROJECT_ROOT / name
    if _directory_has_files(module_path):
        return module_path
    if _directory_has_files(legacy_path):
        return legacy_path
    return module_path

if str(MODULE_DIR) not in sys.path:
    sys.path.insert(0, str(MODULE_DIR))
from typing import Any

try:
    from vosk_path import ascii_model_path
except ImportError:
    try:
        from modules.helper.vosk_path import ascii_model_path
    except ImportError:
        def ascii_model_path(path):  # vosk_path.py is missing: load the model from the path as is
            return str(path)

try:
    from config_store import data_dir as helper_data_dir, ensure_data_layout, load_config as load_split_config, save_config as save_split_config
except ImportError:
    from modules.helper.config_store import data_dir as helper_data_dir, ensure_data_layout, load_config as load_split_config, save_config as save_split_config

from protocols.custom import match_custom_protocol, run_custom_protocol, migrate_legacy_protocols, browser_executable, open_url_in_browser
from protocols.runtime_control import (
    OperationCancelled, set_cancel_waiter, set_confirmation_waiter, wait_or_cancel,
)

import winsound
import sounddevice as sd
from vosk import KaldiRecognizer, Model, SetLogLevel

BASE_DIR = PROJECT_ROOT
DATA_DIR = helper_data_dir(PROJECT_ROOT)
# Ensure legacy user files are moved before constants are used by runtime workers.
ensure_data_layout(PROJECT_ROOT)
CONFIG_PATH = DATA_DIR / "config.json"  # small storage manifest; settings are split by feature
SOUND_DIR = DATA_DIR / "sounds"
REMINDERS_PATH = DATA_DIR / "reminders.json"
PANEL_STOP_SIGNAL = DATA_DIR / ".helper_panel_stop"
LEGACY_PANEL_STOP_SIGNALS = (PROJECT_ROOT / "data" / "jarvis" / ".helper_panel_stop", PROJECT_ROOT / "data" / "helper" / ".helper_panel_stop")

def stop_requested() -> bool:
    for signal_path in (PANEL_STOP_SIGNAL, *LEGACY_PANEL_STOP_SIGNALS):
        try:
            if signal_path.is_file():
                return True
        except OSError:
            continue
    return False
RUNTIME_CONTROL_PATH = DATA_DIR / ".helper_runtime_control.json"
COMMAND_ALIASES_PATH = DATA_DIR / "command_aliases.json"
_COMMAND_ALIAS_CACHE: dict[str, Any] = {"mtime_ns": None, "aliases": []}
REMINDERS: list[dict[str, Any]] = []
PENDING_MINIMIZE_CHOICES: list[dict[str, Any]] = []
SAMPLE_RATE = 16_000
BLOCK_SIZE = 1_600  # 0.1 seconds at 16 kHz; keeps recognition and the live mic meter responsive
AUDIO_QUEUE: queue.Queue[bytes] = queue.Queue(maxsize=40)
# Set by the main loop from Control Center's runtime control file. When disabled,
# the PortAudio callback drops incoming frames before they enter the in-memory queue.
MICROPHONE_CAPTURE_ENABLED = True
SPEAKER = None
ACTIVE_VOICE_PACK = "Jarvis"
ACTIVE_WAKE_WORDS: set[str] = {"джарвис", "жарвис", "джарвес"}
VOICE_PROFILE_CONFIG: dict[str, dict[str, Any]] = {}
PENDING_CHOICES: list[Path] = []
PENDING_KIND: str | None = None
PENDING_WINDOW_CHOICES: list[dict[str, Any]] = []
PENDING_WINDOW_CLOSE_MODE = "window"
PENDING_CODEWORD_FLOW: dict[str, Any] | None = None
# While a codeword-protected folder is being encrypted/decrypted, microphone
# frames are discarded at the audio callback boundary. The lock closes the tiny
# race between enabling this state and an in-flight callback enqueueing a chunk.
CODEWORD_OPERATION_ACTIVE = threading.Event()
CODEWORD_AUDIO_GUARD = threading.Lock()
CANCEL_VOICE_MODEL: Model | None = None
SEARCH_CANCEL_EVENT: threading.Event | None = None


# Live microphone meter for Control Center. The audio callback only stores a few
# peak values; the main loop prints them (never from the audio thread).
MIC_LEVELS: list[int] = [0, 0, 0, 0]
MIC_LEVELS_SEQ = 0
_MIC_LEVELS_EMITTED_SEQ = -1
_MIC_LEVELS_LAST_EMIT = 0.0


def update_mic_levels(chunk: bytes) -> None:
    """Split one capture block into four sub-windows and keep their loudness (0-100)."""
    global MIC_LEVELS, MIC_LEVELS_SEQ
    try:
        samples = memoryview(chunk[: len(chunk) // 2 * 2]).cast("h")
        total = len(samples)
        if total < 8:
            return
        parts = 4
        size = total // parts
        levels: list[int] = []
        for part in range(parts):
            window = samples[part * size:(part + 1) * size]
            step = max(1, len(window) // 200)
            acc = 0
            count = 0
            for index in range(0, len(window), step):
                value = window[index]
                acc += value * value
                count += 1
            rms = (acc / max(count, 1)) ** 0.5
            levels.append(int(min(1.0, (rms / 5000.0) ** 0.6) * 100))
        MIC_LEVELS = levels
        MIC_LEVELS_SEQ += 1
    except Exception:
        pass


def emit_mic_levels(enabled: bool) -> None:
    """Report the latest meter values to Control Center (throttled, silent on failure)."""
    global _MIC_LEVELS_EMITTED_SEQ, _MIC_LEVELS_LAST_EMIT
    try:
        now = time.monotonic()
        if not enabled:
            if now - _MIC_LEVELS_LAST_EMIT >= 1.0:
                _MIC_LEVELS_LAST_EMIT = now
                print("[CC_MIC_LEVEL] 0,0,0,0", flush=True)
            return
        if MIC_LEVELS_SEQ == _MIC_LEVELS_EMITTED_SEQ:
            return
        _MIC_LEVELS_EMITTED_SEQ = MIC_LEVELS_SEQ
        _MIC_LEVELS_LAST_EMIT = now
        print("[CC_MIC_LEVEL] " + ",".join(str(int(x)) for x in MIC_LEVELS), flush=True)
    except Exception:
        pass


def emit_control_event(stage: str, **payload: Any) -> None:
    """Send a structured, UTF-8-safe diagnostic event to Control Center."""
    try:
        event = {"stage": str(stage), **payload}
        print("[CC_EVENT] " + json.dumps(event, ensure_ascii=True, separators=(",", ":")), flush=True)
    except Exception:
        pass


def emit_folder_operation_progress(payload: dict[str, Any]) -> None:
    """Send real file-operation progress to Control Center without exposing secrets."""
    try:
        print("[CC_FOLDER_PROGRESS] " + json.dumps(payload, ensure_ascii=True, separators=(",", ":")), flush=True)
    except Exception:
        pass


def make_folder_operation_progress(operation: str, folder_name: str):
    """Build a throttled callback for progress measured by the Folders service."""
    last_emit = {"time": 0.0, "percent": -1, "phase": ""}
    def callback(stats: dict[str, Any]) -> None:
        now = time.monotonic()
        phase = str(stats.get("phase", "working"))
        percent = max(0, min(100, int(stats.get("percent", 0))))
        if (now - last_emit["time"] < 0.12 and percent == last_emit["percent"]
                and phase == last_emit["phase"] and percent not in {0, 100}):
            return
        last_emit.update(time=now, percent=percent, phase=phase)
        emit_folder_operation_progress({
            "active": True,
            "operation": operation,
            "folder_name": str(folder_name)[:120],
            "phase": phase,
            "percent": percent,
            "file_index": int(stats.get("file_index", 0) or 0),
            "file_count": int(stats.get("file_count", 0) or 0),
            "current_file": str(stats.get("current_file", ""))[:160],
        })
    return callback


class SearchCancelled(Exception):
    """Raised to abort a long file/folder search after a voice cancellation."""


# File extensions that commonly appear in a window title when a document is open.
# Numeric names (for example, "1") are matched only against these document names,
# never against unrelated title text such as "Profile 1" or "Telegram (1)".
DOCUMENT_EXTENSIONS = {
    ".pdf", ".dwg", ".dxf", ".rvt", ".rfa", ".doc", ".docx", ".odt",
    ".xls", ".xlsx", ".ods", ".ppt", ".pptx", ".txt", ".rtf", ".csv",
    ".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".tif", ".tiff",
    ".psd", ".ai", ".eps", ".svg", ".zip", ".rar", ".7z", ".mp3",
    ".mp4", ".wav", ".blend", ".unity", ".uproject", ".html", ".css",
    ".js", ".py", ".cs", ".json", ".xml", ".yaml", ".yml", ".md",
}

# Common close-only voice aliases. Closing still sends a normal WM_CLOSE request;
# it never kills a process. These aliases do not permit launching new programs.
CLOSE_APP_PROFILES: dict[str, dict[str, list[str]]] = {
    "edge": {
        "aliases": [
            "edge", "эдж", "эш", "эдже", "майкрософт edge", "microsoft edge",
            "майкрософт эдж", "майкрософт эш", "майкрософт эдже", "мэс эдж",
            "мэс эш", "мс эдж", "мс edge", "микрософт эдж", "микрософт эш",
            "браузер edge", "браузер эдж",
        ],
        "executables": ["msedge.exe"],
        "titles": ["microsoft edge"],
    },
    "nanocad": {
        "aliases": [
            "nanocad", "nano cad", "нано кад", "нанокад", "нано кан", "нанокан",
            "на накат", "нано кэд", "нанокэд", "платформа nanocad", "платформа нанокад",
            "нано кад 26", "нанокад 26", "nano cad 26", "нанокад двадцать шесть",
            "платформа nanocad 26", "платформа нанокад 26", "платформа нано как",
            "платформа нано как 26", "платформа нано как двадцать шесть",
            "платформа нано кад двадцать шесть", "платформа nano cad 26",
        ],
        # nanoCAD 26 installations commonly run ncad.exe; keep the other names
        # for installations whose executable name differs.
        "executables": ["ncad.exe", "nanocad.exe", "nanocad26.exe"],
        "titles": ["nanocad", "платформа nanocad", "нанокад", "платформа нанокад"],
    },
    "chrome": {
        "aliases": ["chrome", "хром", "гугл хром", "google chrome"],
        "executables": ["chrome.exe"],
        "titles": ["google chrome"],
    },
    "firefox": {
        "aliases": ["firefox", "фаерфокс", "файрфокс", "мозилла", "мозилла фаерфокс"],
        "executables": ["firefox.exe"],
        "titles": ["mozilla firefox", "firefox"],
    },
    "autocad": {
        "aliases": ["autocad", "автокад", "авто кад", "ауто кад"],
        "executables": ["acad.exe", "acadlt.exe"],
        "titles": ["autodesk autocad", "autocad"],
    },
    "revit": {
        "aliases": ["revit", "ревит", "ревитт"],
        "executables": ["revit.exe"],
        "titles": ["autodesk revit", "revit"],
    },
    "telegram": {
        "aliases": ["telegram", "телеграм", "телеграмм", "телеграмма", "телеграму", "telegram desktop"],
        "executables": ["telegram.exe"],
        "titles": ["telegram"],
    },
    "opera_gx": {
        "aliases": ["opera gx", "опера gx", "опера гх", "опера джи икс", "опера г икс", "опера гикс", "опера гэ икс", "opera", "опера", "оперу", "браузер опера"],
        "executables": ["opera.exe", "opera_gx.exe"],
        "titles": ["opera gx"],
    },
    "discord": {
        "aliases": ["discord", "дис", "дискорд", "дискорда", "дискорду"],
        "executables": ["discord.exe"],
        "titles": ["discord"],
    },
    "steam": {
        "aliases": ["steam", "стим"],
        "executables": ["steam.exe"],
        "titles": ["steam"],
    },
    "obsidian": {
        "aliases": ["obsidian", "обсидиан"],
        "executables": ["obsidian.exe"],
        "titles": ["obsidian"],
    },
    "xampp": {
        "aliases": ["xampp", "ксамп", "ксампа", "зэмп"],
        "executables": ["xampp-control.exe", "xampp_start.exe"],
        "titles": ["xampp control panel", "xampp"],
    },
    "word": {
        "aliases": ["word", "ворд", "майкрософт ворд", "микрософт ворд"],
        "executables": ["winword.exe"],
        "titles": ["microsoft word", "word"],
    },
    "excel": {
        "aliases": ["excel", "эксель", "ексель", "майкрософт эксель"],
        "executables": ["excel.exe"],
        "titles": ["microsoft excel", "excel"],
    },
    "photoshop": {
        "aliases": ["photoshop", "фотошоп", "адоб фотошоп"],
        "executables": ["photoshop.exe"],
        "titles": ["adobe photoshop", "photoshop"],
    },
}
# Each voice pack keeps the seven original fixed clips:
# 1=wake greeting, 2=generic success, 3=shutdown, 4=file opened,
# 5=error, 6=choice prompt, 7=confirmation. Additional events below
# have their own tags and can be assigned independently in the Voice UI.
SOUND_PHRASES: dict[str, str] = {
    "wake": "1.mp3",
    "open": "2.mp3",
    "shutdown": "3.mp3",
    "opened_file": "4.mp3",
    "error": "5.mp3",
    "choose": "6.mp3",
    "confirmation": "7.mp3",
    # New fixed phrases and dynamic-prefix clips. Prefix events play the clip,
    # then speak the variable part (number, reminder text, or percentage).
    "reminder_set": "reminder_set.mp3",
    "reminder_due": "reminder_due.mp3",
    "open_failed": "open_failed.mp3",
    "opened_folder": "opened_folder.mp3",
    "found_variants": "found_variants.mp3",
    "close_failed": "close_failed.mp3",
    "cancelled": "cancelled.mp3",
    "mic_volume_query": "mic_volume_query.mp3",
    "master_volume_query": "master_volume_query.mp3",
    "division_by_zero": "division_by_zero.mp3",
    "minimize_target": "minimize_target.mp3",
    "found_site_tabs": "found_site_tabs.mp3",
    "search_index_cleared": "search_index_cleared.mp3",
    # These events are private to the password-protected Folders settings.
    "folder_select": "folder_select.mp3",
    "folder_codeword_prompt": "folder_codeword_prompt.mp3",
    "folder_encrypt_start": "folder_encrypt_start.mp3",
    "folder_decrypt_start": "folder_decrypt_start.mp3",
}

# Default visible/spoken lines for each prerecorded sound situation. These texts can
# be overridden per voice profile in config.json without changing the audio filenames.
DEFAULT_VOICE_PROFILES: dict[str, dict[str, Any]] = {
    "Jarvis": {
        "wake_words": ["джарвис", "жарвис", "джарвес"],
        "phrases": {
            "wake": "К вашим услугам, сэр.",
            "open": "Как пожелаете, сэр.",
            "shutdown": "Выключаюсь. До встречи.",
            "opened_file": "Открыл файл.",
            "error": "Не удалось выполнить команду, сэр.",
            "choose": "Выбери номер варианта.",
            "confirmation": "Жду подтверждения.",
            "reminder_set": "Напомню вам через",
            "reminder_due": "Вы просили напомнить:",
            "open_failed": "Не удалось открыть, сэр",
            "opened_folder": "Открыл папку, сэр",
            "found_variants": "Нашёл вариантов:",
            "close_failed": "Не удалось закрыть, сэр",
            "cancelled": "Отменяю команду, сэр",
            "mic_volume_query": "Громкость микрофона сейчас",
            "master_volume_query": "Общая громкость компьютера сейчас",
            "division_by_zero": "На ноль делить нельзя",
            "minimize_target": "Скажи, какое окно свернуть. Например: «сверни окно калькулятор».",
            "found_site_tabs": "Нашёл несколько вкладок сайта",
            "search_index_cleared": "Индекс поиска очищен.",
            "folder_select": "Выберите папку, сэр.",
            "folder_codeword_prompt": "Назовите кодовое слово для папки",
            "folder_encrypt_start": "Начинаю шифрование, сэр",
            "folder_decrypt_start": "Начинаю расшифровку, сэр",
        },
    },
    "Eva": {
        "wake_words": ["ева"],
        "phrases": {
            "wake": "Привет-привет",
            "open": "Конечно, уже выполняю",
            "shutdown": "Отключаюсь",
            "opened_file": "Открыла тебе файл",
            "error": "Не получилось выполнить команду",
            "choose": "Выбери тот вариант который нужен",
            "confirmation": "Скажи если приложение запущено",
            "reminder_set": "Я напомню тебе через",
            "reminder_due": "Ты просил меня напомнить",
            "open_failed": "Не получилось открыть",
            "opened_folder": "Открыла тебе папку",
            "found_variants": "Нашла вариантов:",
            "close_failed": "Не получилось закрыть",
            "cancelled": "Отменила твою команду",
            "mic_volume_query": "Громкость твоего микрофона сейчас:",
            "master_volume_query": "Общая громкость компьютера сейчас:",
            "division_by_zero": "На ноль делить нельзя!",
            "minimize_target": "Уточни какое окно мне свернуть",
            "found_site_tabs": "Нашла несколько вкладок сайта",
            "search_index_cleared": "Очистила индекс поиска",
            "folder_select": "Выбери нужную папку",
            "folder_codeword_prompt": "Скажи мне кодовое слово для папки",
            "folder_encrypt_start": "Начинаю шифрование папки",
            "folder_decrypt_start": "Начинаю расшифровку папки",
        },
    },
}
SEARCH_INDEX_CACHE: dict[str, dict[str, Any]] = {}
SEARCH_INDEX_TTL_SECONDS = 300.0
CURRENT_ROOTS: list[dict[str, Any]] = []
WEATHER_COORDS_CACHE: dict[str, dict[str, Any]] = {}

# Do not run scripts or executable files found by voice search.
BLOCKED_EXTENSIONS = {
    ".exe", ".com", ".bat", ".cmd", ".ps1", ".psm1", ".vbs",
    ".js", ".msi", ".msp", ".scr", ".hta", ".reg", ".lnk",
}
IGNORED_DIRS = {
    ".git", ".venv", "venv", "node_modules", "__pycache__",
    "$recycle.bin", "system volume information",
}


def normalize(text: str) -> str:
    """Normalize Russian speech text for simple intent matching."""
    text = text.lower().replace("ё", "е")
    text = re.sub(r"[^\w\s.+*/^%×÷-]", " ", text, flags=re.UNICODE)
    return re.sub(r"\s+", " ", text).strip()


def normalize_command(text: str) -> str:
    """Normalize a recognized command and treat Russian forms of 'current' equally."""
    text = normalize(text)
    # Vosk may hear «текущий» as «текущей». Canonicalize common inflections so
    # command routing does not depend on the gender/case it happened to transcribe.
    text = re.sub(r"\bтекущ(?:ий|ая|ее|ую|ей|его|ему|ем|их|ими)\b", "текущий", text)
    return re.sub(r"\s+", " ", text).strip()


def apply_saved_command_aliases(command: str) -> str:
    """Map UI-managed spoken aliases to a canonical command prefix/phrase."""
    normalized = normalize_command(command)
    try:
        mtime_ns = COMMAND_ALIASES_PATH.stat().st_mtime_ns
    except OSError:
        mtime_ns = None
    if _COMMAND_ALIAS_CACHE.get("mtime_ns") != mtime_ns:
        loaded: list[dict[str, str]] = []
        if mtime_ns is not None:
            try:
                raw = json.loads(COMMAND_ALIASES_PATH.read_text(encoding="utf-8"))
                candidates = raw.get("aliases", []) if isinstance(raw, dict) else []
                if isinstance(candidates, list):
                    for item in candidates:
                        if not isinstance(item, dict) or item.get("enabled", True) is False:
                            continue
                        alias = normalize_command(str(item.get("phrase", "")))
                        target = normalize_command(str(item.get("target", "")))
                        mode = str(item.get("mode", "prefix"))
                        if alias and target and mode in {"prefix", "exact"}:
                            loaded.append({"phrase": alias, "target": target, "mode": mode})
            except (OSError, json.JSONDecodeError, TypeError, ValueError) as exc:
                print(f"[Команды] Не удалось прочитать command_aliases.json: {exc}")
        loaded.sort(key=lambda item: len(item["phrase"]), reverse=True)
        _COMMAND_ALIAS_CACHE["mtime_ns"] = mtime_ns
        _COMMAND_ALIAS_CACHE["aliases"] = loaded
    for item in _COMMAND_ALIAS_CACHE.get("aliases", []):
        phrase = item["phrase"]
        target = item["target"]
        mode = item["mode"]
        if normalized == phrase:
            print(f"[Команды] Вариант «{phrase}» сопоставлен с «{target}».")
            return target
        if mode == "prefix" and normalized.startswith(phrase + " "):
            mapped = target + normalized[len(phrase):]
            print(f"[Команды] Префикс «{phrase}» сопоставлен с «{target}».")
            return mapped
    return normalized


def protocol_is_enabled(config: dict[str, Any], protocol_id: str) -> bool:
    """Read the protocol toggle from config.json so panel changes apply without restart."""
    try:
        disk_config = load_split_config(PROJECT_ROOT)
        toggles = disk_config.get("protocols_enabled", {}) if isinstance(disk_config, dict) else {}
        if isinstance(toggles, dict):
            config["protocols_enabled"] = toggles
    except (OSError, json.JSONDecodeError):
        toggles = config.get("protocols_enabled", {})
    if not isinstance(toggles, dict):
        toggles = {}
    default_enabled = True
    if str(protocol_id).startswith("custom:"):
        custom_id = str(protocol_id).split(":", 1)[1]
        custom_items = config.get("custom_protocols", [])
        if isinstance(custom_items, list):
            custom_item = next((item for item in custom_items if isinstance(item, dict) and str(item.get("id", "")) == custom_id), None)
            if custom_item is not None:
                default_enabled = custom_item.get("enabled", True) is not False
    return toggles.get(protocol_id, default_enabled) is not False


def protocol_disabled_reply(protocol_name: str) -> None:
    message = f"Протокол «{protocol_name}» отключён в панели управления Helper."
    print(f"[Протокол] {message}")
    helper_response(message, sound_file="error", speech_text=f"Протокол {protocol_name} отключён.")


def canonicalize_number_words(text: str) -> str:
    """Treat spoken Russian number words as digits in file/folder names."""
    replacements = {
        "один": "1", "одна": "1", "одно": "1", "одну": "1", "одного": "1", "одной": "1",
        "два": "2", "две": "2", "двух": "2",
        "три": "3", "трех": "3", "трёх": "3",
        "четыре": "4", "четырех": "4", "четырёх": "4",
        "пять": "5", "пяти": "5",
        "шесть": "6", "шести": "6",
        "семь": "7", "семи": "7",
        "восемь": "8", "восьми": "8",
        "девять": "9", "девяти": "9",
        "десять": "10", "десяти": "10",
        "одиннадцать": "11", "двенадцать": "12", "тринадцать": "13",
        "четырнадцать": "14", "пятнадцать": "15", "шестнадцать": "16",
        "семнадцать": "17", "восемнадцать": "18", "девятнадцать": "19",
        "двадцать": "20", "тридцать": "30", "сорок": "40", "пятьдесят": "50",
        "шестьдесят": "60", "семьдесят": "70", "восемьдесят": "80", "девяносто": "90",
        "сто": "100", "сотня": "100", "сотни": "100", "сотню": "100", "сотен": "100",
    }
    result = normalize(text)
    # Convert common compound forms before individual words (e.g. "двадцать шесть" -> "26").
    units = {
        "один": "1", "одна": "1", "одно": "1", "одну": "1", "два": "2", "две": "2",
        "три": "3", "четыре": "4", "пять": "5", "шесть": "6", "семь": "7",
        "восемь": "8", "девять": "9",
    }
    tens = {"двадцать": 20, "тридцать": 30, "сорок": 40, "пятьдесят": 50,
            "шестьдесят": 60, "семьдесят": 70, "восемьдесят": 80, "девяносто": 90}
    for ten_word, ten_value in tens.items():
        for unit_word, unit_value in units.items():
            result = re.sub(
                rf"(?<!\w){re.escape(ten_word)}\s+{re.escape(unit_word)}(?!\w)",
                str(ten_value + int(unit_value)), result,
            )
    # Replace longer number words first so a shorter word cannot pre-empt them.
    for word, digit in sorted(replacements.items(), key=lambda item: len(item[0]), reverse=True):
        result = re.sub(rf"(?<!\w){re.escape(word)}(?!\w)", digit, result)
    # normalize() already converts ё -> е, so е/ё variants compare equally.
    return re.sub(r"\s+", " ", result).strip()


DEFAULT_FILE_SEARCH_TYPES: list[dict[str, Any]] = [
    {"name": "Чертёж", "phrases": ["чертёж", "чертеж"], "extensions": [".dwg"]},
    {"name": "Документ", "phrases": ["документ"], "extensions": [".docx"]},
]


def configured_file_search_types(config: dict[str, Any]) -> list[dict[str, Any]]:
    """Read user-configured spoken file categories, with legacy-safe defaults."""
    raw_types = config.get("file_types", DEFAULT_FILE_SEARCH_TYPES)
    if not isinstance(raw_types, list):
        raw_types = DEFAULT_FILE_SEARCH_TYPES
    result: list[dict[str, Any]] = []
    for item in raw_types:
        if not isinstance(item, dict):
            continue
        raw_phrases = item.get("phrases", [])
        raw_extensions = item.get("extensions", [])
        if isinstance(raw_phrases, str):
            raw_phrases = re.split(r"[\n,;]+", raw_phrases)
        if isinstance(raw_extensions, str):
            raw_extensions = re.split(r"[\n,;]+", raw_extensions)
        if not isinstance(raw_phrases, list):
            continue
        if not isinstance(raw_extensions, list):
            raw_extensions = []
        phrases = list(dict.fromkeys(normalize(str(x)) for x in raw_phrases if normalize(str(x))))
        extensions: set[str] = set()
        for raw_extension in raw_extensions:
            extension = str(raw_extension).strip().lower()
            if not extension:
                continue
            if not extension.startswith("."):
                extension = "." + extension
            if not re.fullmatch(r"\.[a-z0-9]{1,12}", extension):
                continue
            if extension in BLOCKED_EXTENSIONS:
                continue
            extensions.add(extension)
        if phrases:
            result.append({"name": str(item.get("name", "Тип файла")), "phrases": phrases, "extensions": extensions})
    if not result and "file_types" not in config:
        for item in DEFAULT_FILE_SEARCH_TYPES:
            result.append({"name": item["name"], "phrases": [normalize(x) for x in item["phrases"]], "extensions": set(item["extensions"])})
    # Longest phrases win, so e.g. a multiword type is not shadowed by a shorter one.
    result.sort(key=lambda item: max((len(x) for x in item["phrases"]), default=0), reverse=True)
    return result


def match_configured_file_type(command: str, config: dict[str, Any]) -> tuple[str, set[str] | None] | None:
    """Return (remaining filename query, extension filter) for «открой <type> <name>»."""
    command = normalize_command(command)
    tail = None
    for prefix in ("открой мне ", "открой "):
        if command.startswith(prefix):
            tail = command[len(prefix):].strip()
            break
    if tail is None:
        return None
    for file_type in configured_file_search_types(config):
        for phrase in file_type["phrases"]:
            if tail == phrase:
                return "", set(file_type["extensions"]) or None
            if tail.startswith(phrase + " "):
                query = tail[len(phrase):].strip()
                return query, set(file_type["extensions"]) or None
    return None


def expand_path(raw_path: str) -> Path:
    expanded = os.path.expandvars(os.path.expanduser(raw_path.strip()))
    return Path(expanded)


def load_config() -> dict[str, Any]:
    try:
        config = load_split_config(PROJECT_ROOT)
    except FileNotFoundError as exc:
        raise RuntimeError(f"Не найдены настройки Helper в {DATA_DIR}") from exc
    except (json.JSONDecodeError, OSError, ValueError, TimeoutError) as exc:
        raise RuntimeError(f"Ошибка настроек Helper в Data: {exc}") from exc

    if not isinstance(config.get("folders"), list):
        raise RuntimeError("В config.json параметр 'folders' должен быть списком.")
    if not isinstance(config.get("applications"), dict):
        raise RuntimeError("В config.json параметр 'applications' должен быть объектом.")
    # New voice-profile configurations may keep activation words only inside
    # voice_profiles.Jarvis/Eva. Keep compatibility with older config.json files
    # that use the top-level wake_words field, but do not require it when profiles
    # already provide their own words. If no words are configured anywhere, use
    # the safe built-in Jarvis defaults rather than aborting startup.
    top_wake_words = config.get("wake_words")
    has_top_wake_words = (
        isinstance(top_wake_words, list)
        and any(normalize(str(word)) for word in top_wake_words)
    )
    has_profile_wake_words = False
    raw_profiles = config.get("voice_profiles", {})
    if isinstance(raw_profiles, dict):
        for profile in raw_profiles.values():
            if not isinstance(profile, dict):
                continue
            words = profile.get("wake_words")
            if isinstance(words, list) and any(normalize(str(word)) for word in words):
                has_profile_wake_words = True
                break
    if not has_top_wake_words and not has_profile_wake_words:
        config["wake_words"] = list(DEFAULT_VOICE_PROFILES["Jarvis"]["wake_words"])
    # Convert the former code-bound VALORANT/XAMPP examples into ordinary,
    # editable protocols once. Existing user-authored protocols are preserved.
    try:
        if migrate_legacy_protocols(config, MODULE_DIR):
            save_config(config)
            print("[Протоколы] Старые сценарии перенесены в конструктор пользовательских протоколов.")
    except Exception as exc:
        print(f"[Протоколы] Не удалось автоматически перенести старые сценарии: {exc}")
    return config


def save_config(config: dict[str, Any]) -> bool:
    """Persist the merged config into feature-specific JSON files under data/helper."""
    try:
        save_split_config(PROJECT_ROOT, config)
        return True
    except (OSError, TypeError, ValueError, TimeoutError) as exc:
        print(f"[Настройки] Не удалось сохранить раздельные настройки в Data: {exc}")
        return False


def canonical_voice_pack(value: Any) -> str:
    """Resolve a configured voice profile name, including user-created profiles."""
    raw = str(value or "Jarvis").strip()
    normalized = normalize(raw)
    if normalized in {"eva", "ева"}:
        return "Eva"
    if normalized in {"jarvis", "джарвис"}:
        return "Jarvis"
    for name in VOICE_PROFILE_CONFIG:
        if normalize(str(name)) == normalized:
            return str(name)
    return raw if raw else "Jarvis"


def build_voice_profile_config(config: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Merge built-in defaults with every user-created profile and sound mapping."""
    raw_profiles = config.get("voice_profiles", {})
    if not isinstance(raw_profiles, dict):
        raw_profiles = {}

    profiles: dict[str, dict[str, Any]] = {}
    deleted_profiles = config.get("deleted_voice_profiles", [])
    if not isinstance(deleted_profiles, list):
        deleted_profiles = []
    deleted_keys = {normalize(str(name)) for name in deleted_profiles if normalize(str(name))}
    candidates = [name for name in ("Jarvis", "Eva") if normalize(name) not in deleted_keys]
    candidates.extend(str(name).strip() for name in raw_profiles if str(name).strip())
    names: list[str] = []
    seen_names: set[str] = set()
    for candidate in candidates:
        key = normalize(candidate)
        if key and key not in seen_names:
            seen_names.add(key)
            names.append(candidate)
    if not names:
        names = [str(config.get("voice_pack", "Jarvis") or "Jarvis").strip() or "Jarvis"]
    for pack_name in names:
        raw_profile: dict[str, Any] = {}
        for raw_name, candidate in raw_profiles.items():
            if normalize(str(raw_name)) == normalize(pack_name) and isinstance(candidate, dict):
                raw_profile = candidate
                break

        builtin_name = "Eva" if normalize(pack_name) in {"eva", "ева"} else "Jarvis"
        default_profile = DEFAULT_VOICE_PROFILES[builtin_name]
        profile_wake_words = raw_profile.get("wake_words")
        if not isinstance(profile_wake_words, list) or not profile_wake_words:
            if pack_name == "Jarvis":
                profile_wake_words = config.get("wake_words", default_profile["wake_words"])
            elif pack_name == "Eva":
                profile_wake_words = default_profile["wake_words"]
            else:
                profile_wake_words = []
        wake_words = list(dict.fromkeys(
            normalize(str(word))
            for word in profile_wake_words
            if normalize(str(word))
        )) if isinstance(profile_wake_words, list) else []

        phrases = dict(DEFAULT_VOICE_PROFILES["Jarvis"]["phrases"])
        if builtin_name == "Eva":
            phrases.update(DEFAULT_VOICE_PROFILES["Eva"]["phrases"])
        raw_phrases = raw_profile.get("phrases", {})
        if isinstance(raw_phrases, dict):
            for key, value in raw_phrases.items():
                if key in SOUND_PHRASES and isinstance(value, str) and value.strip():
                    phrases[key] = value.strip()

        raw_sounds = raw_profile.get("sounds", {})
        sounds: dict[str, str] = {}
        if isinstance(raw_sounds, dict):
            for event, filename in raw_sounds.items():
                value = str(filename or "").strip()
                if event in SOUND_PHRASES and value == Path(value).name and Path(value).suffix.lower() in {".mp3", ".wav"}:
                    sounds[str(event)] = value

        profiles[pack_name] = {"wake_words": wake_words, "phrases": phrases, "sounds": sounds}
    return profiles


def active_wake_words(pack_name: str | None = None) -> set[str]:
    """Return normalized activation aliases for the selected voice profile."""
    pack = canonical_voice_pack(pack_name or ACTIVE_VOICE_PACK)
    profile = VOICE_PROFILE_CONFIG.get(pack, {})
    words = profile.get("wake_words", [])
    return {normalize(str(word)) for word in words if normalize(str(word))}


def voice_phrase(event: str | None, pack_name: str | None = None) -> str | None:
    """Return the configured spoken line for a voice event, if one is defined."""
    if not event or event not in SOUND_PHRASES:
        return None
    pack = canonical_voice_pack(pack_name or ACTIVE_VOICE_PACK)
    profile = VOICE_PROFILE_CONFIG.get(pack, {})
    phrases = profile.get("phrases", {})
    phrase = phrases.get(event) if isinstance(phrases, dict) else None
    if isinstance(phrase, str) and phrase.strip():
        return phrase
    fallback = DEFAULT_VOICE_PROFILES["Jarvis"]["phrases"].get(event)
    return str(fallback) if fallback else None


def voice_sound_file(event: str | None, pack_name: str | None = None) -> str | None:
    """Resolve an event to its assigned profile audio, falling back to legacy 1–7 clips."""
    if not event or event not in SOUND_PHRASES:
        return None
    pack = canonical_voice_pack(pack_name or ACTIVE_VOICE_PACK)
    profile = VOICE_PROFILE_CONFIG.get(pack, {})
    sounds = profile.get("sounds", {})
    filename = sounds.get(event) if isinstance(sounds, dict) else None
    if isinstance(filename, str) and filename == Path(filename).name and Path(filename).suffix.lower() in {".mp3", ".wav"}:
        return filename
    return SOUND_PHRASES.get(event)


_LAST_RUNTIME_CONTROL_STATE: dict[str, Any] | None = None


def read_runtime_control_state() -> dict[str, Any]:
    """Read the tiny control signal shared with the Atroba panel.

    A single failed read (file being replaced, antivirus lock, file removed) must not
    be treated as "Push-to-talk was switched off": the helper would fall back to
    wake-word listening and hear the user without the key pressed. After a successful
    read, a failed read keeps the last known mode and only releases the hotkey.
    """
    global _LAST_RUNTIME_CONTROL_STATE
    for attempt in range(3):
        try:
            with RUNTIME_CONTROL_PATH.open("r", encoding="utf-8-sig") as stream:
                value = json.load(stream)
            if isinstance(value, dict):
                state = {
                    "push_to_talk_enabled": bool(value.get("push_to_talk_enabled", False)),
                    "hotkey_down": bool(value.get("hotkey_down", False)),
                    "microphone_enabled": value.get("microphone_enabled", True) is not False,
                }
                _LAST_RUNTIME_CONTROL_STATE = state
                return dict(state)
        except FileNotFoundError:
            break
        except (OSError, json.JSONDecodeError, TypeError):
            time.sleep(0.01 * (attempt + 1))
    if _LAST_RUNTIME_CONTROL_STATE is not None:
        return {**_LAST_RUNTIME_CONTROL_STATE, "hotkey_down": False}
    return {"push_to_talk_enabled": False, "hotkey_down": False, "microphone_enabled": True}

def strip_active_wake_prefix(text: str) -> str:
    """Remove the selected voice's activation word if Vosk included it in a command."""
    command = normalize_command(text)
    for word in sorted(ACTIVE_WAKE_WORDS, key=len, reverse=True):
        if command == word:
            return ""
        if command.startswith(word + " "):
            return command[len(word):].strip()
    return command


# ----- Local reminders (stored in reminders.json, no network access) -----

def load_saved_reminders() -> None:
    """Load locally persisted reminders. Invalid entries are ignored safely."""
    global REMINDERS
    if not REMINDERS_PATH.is_file():
        REMINDERS = []
        return
    try:
        with REMINDERS_PATH.open("r", encoding="utf-8") as file:
            raw = json.load(file)
        if not isinstance(raw, list):
            raise ValueError("Корнем файла должен быть список.")
        loaded: list[dict[str, Any]] = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            try:
                due_at = float(item["due_at"])
                message = str(item["message"]).strip()
            except (KeyError, TypeError, ValueError):
                continue
            if message:
                loaded.append({"due_at": due_at, "message": message})
        REMINDERS = sorted(loaded, key=lambda item: item["due_at"])
        print(f"[Напоминания] Загружено напоминаний: {len(REMINDERS)}")
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        REMINDERS = []
        print(f"[Напоминания] Не удалось прочитать {REMINDERS_PATH.name}: {exc}")


def save_saved_reminders() -> None:
    """Atomically save reminders locally to avoid losing the file on partial writes."""
    temporary = REMINDERS_PATH.with_suffix(".json.tmp")
    try:
        with temporary.open("w", encoding="utf-8") as file:
            json.dump(REMINDERS, file, ensure_ascii=False, indent=2)
        temporary.replace(REMINDERS_PATH)
    except OSError as exc:
        print(f"[Напоминания] Не удалось сохранить напоминания: {exc}")
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass


def _parse_russian_integer(phrase: str) -> int | None:
    """Parse a non-negative integer written as digits or ordinary Russian number words."""
    text = normalize(phrase)
    if not text:
        return None
    compact_digit = re.fullmatch(r"\d{1,3}(?:[ \u00a0]\d{3})+", text)
    if compact_digit:
        try:
            return int(re.sub(r"[ \u00a0]", "", text))
        except ValueError:
            return None
    if re.fullmatch(r"\d+", text):
        try:
            value = int(text)
            return value if value >= 0 else None
        except ValueError:
            return None

    small = {
        "ноль": 0, "нуль": 0,
        "один": 1, "одна": 1, "одно": 1, "одну": 1, "одного": 1, "одной": 1, "одном": 1,
        "два": 2, "две": 2, "двух": 2, "двум": 2,
        "три": 3, "трех": 3, "трем": 3,
        "четыре": 4, "четырех": 4, "четырем": 4,
        "пять": 5, "пяти": 5, "пятью": 5,
        "шесть": 6, "шести": 6, "шестью": 6,
        "семь": 7, "семи": 7, "семью": 7,
        "восемь": 8, "восьми": 8, "восемью": 8,
        "девять": 9, "девяти": 9,
        "десять": 10, "десяти": 10,
        "одиннадцать": 11, "одиннадцати": 11,
        "двенадцать": 12, "двенадцати": 12,
        "тринадцать": 13, "тринадцати": 13,
        "четырнадцать": 14, "четырнадцати": 14,
        "пятнадцать": 15, "пятнадцати": 15,
        "шестнадцать": 16, "шестнадцати": 16,
        "семнадцать": 17, "семнадцати": 17,
        "восемнадцать": 18, "восемнадцати": 18,
        "девятнадцать": 19, "девятнадцати": 19,
    }
    tens = {
        "двадцать": 20, "тридцать": 30, "сорок": 40, "пятьдесят": 50,
        "шестьдесят": 60, "семьдесят": 70, "восемьдесят": 80, "девяносто": 90,
    }
    hundreds = {
        "сто": 100, "двести": 200, "триста": 300, "четыреста": 400,
        "пятьсот": 500, "шестьсот": 600, "семьсот": 700,
        "восемьсот": 800, "девятьсот": 900,
    }
    scales = {
        "тысяча": 1_000, "тысячи": 1_000, "тысяч": 1_000, "тысячу": 1_000,
        "тысяче": 1_000, "тысячей": 1_000,
        "миллион": 1_000_000, "миллиона": 1_000_000, "миллионов": 1_000_000,
    }
    total = 0
    group = 0
    tokens = text.split()
    for token in tokens:
        if token in {"и"}:
            continue
        if token.isdigit():
            group += int(token)
        elif token in small:
            group += small[token]
        elif token in tens:
            group += tens[token]
        elif token in hundreds:
            group += hundreds[token]
        elif token in scales:
            scale = scales[token]
            total += (group or 1) * scale
            group = 0
        else:
            return None
    value = total + group
    return value if value >= 0 else None


def _parse_russian_number(phrase: str) -> Decimal | None:
    """Parse a non-negative spoken Russian integer or a numeric decimal literal."""
    text = normalize(phrase).strip()
    if not text:
        return None

    # Numeric input supports dot decimals and digit-grouped integers.
    compact_grouped = re.fullmatch(r"\d{1,3}(?:[ \u00a0]\d{3})+(?:\.\d+)?", text)
    if compact_grouped:
        text = re.sub(r"[ \u00a0]", "", text)
    if re.fullmatch(r"[+-]?\d+(?:\.\d+)?", text):
        try:
            value = Decimal(text)
            return value if abs(value) <= Decimal("1e15") else None
        except InvalidOperation:
            return None

    integer = _parse_russian_integer(text)
    if integer is None or integer > 1_000_000_000_000_000:
        return None
    return Decimal(integer)


def format_calculation_result(value: Decimal) -> str:
    """Format arithmetic results without scientific notation or noisy trailing zeros."""
    if not value.is_finite():
        raise ValueError("Результат не является конечным числом.")
    if value.adjusted() > 30:
        raise ValueError("Получилось слишком большое число для голосового ответа.")

    with localcontext() as context:
        context.prec = 40
        if value == value.to_integral_value():
            return format(value.quantize(Decimal("1")), "f")
        rounded = value.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)
        if rounded == 0 and value != 0:
            rounded = value.quantize(Decimal("0.000000000001"), rounding=ROUND_HALF_UP)
        if rounded == rounded.to_integral_value():
            return format(rounded.quantize(Decimal("1")), "f")
        return format(rounded.normalize(), "f")


def parse_calculation_command(command: str) -> tuple[str, Decimal] | None:
    """Parse and calculate one arithmetic expression in Russian."""
    text = normalize(command)
    # The only supported spoken entry point is «вычисли <expression>».
    # All operations (including roots and percentages) must use this prefix.
    if text == "вычисли":
        expression = ""
    elif text.startswith("вычисли "):
        expression = text[len("вычисли "):].strip()
    else:
        return None

    def number(raw: str) -> Decimal:
        parsed = _parse_russian_number(raw)
        if parsed is None:
            raise ValueError("Не удалось распознать одно из чисел.")
        return parsed

    # Square root: «корень из 81», «квадратный корень из 81».
    root_match = re.fullmatch(r"(?:(?:извлеки\s+)?(?:квадратный\s+)?корень\s+из)\s*(.+)", expression)
    if root_match:
        radicand = number(root_match.group(1))
        if radicand < 0:
            raise ValueError("Нельзя извлечь квадратный корень из отрицательного числа.")
        with localcontext() as context:
            context.prec = 40
            result = radicand.sqrt()
        return f"√{format_calculation_result(radicand)}", result

    # Percentage of a number: «15 процентов от 200» or «15% от 200».
    percent_match = re.fullmatch(r"(.+?)\s*(?:%|процент(?:а|ов)?)\s+от\s+(.+)", expression)
    if percent_match:
        percentage = number(percent_match.group(1))
        whole = number(percent_match.group(2))
        with localcontext() as context:
            context.prec = 40
            result = percentage * whole / Decimal(100)
        return f"{format_calculation_result(percentage)}% от {format_calculation_result(whole)}", result

    # Powers: «2 в степени 3», «5 в квадрате», «2 в кубе».
    power_match = re.fullmatch(r"возведи\s+(.+?)\s+в\s+степень\s+(.+)", expression)
    if not power_match:
        power_match = re.fullmatch(r"(.+?)\s+в\s+степен(?:и|ь)\s+(.+)", expression)
    if power_match:
        base = number(power_match.group(1))
        exponent = number(power_match.group(2))
        if exponent != exponent.to_integral_value() or exponent < 0 or exponent > 100:
            raise ValueError("Степень должна быть целым числом от нуля до ста.")
        with localcontext() as context:
            context.prec = 40
            result = base ** int(exponent)
        if result.adjusted() > 30:
            raise ValueError("Получилось слишком большое число для голосового ответа.")
        return f"{format_calculation_result(base)} в степени {int(exponent)}", result

    square_cube_match = re.fullmatch(r"(.+?)\s+в\s+(квадрате|кубе)", expression)
    if square_cube_match:
        base = number(square_cube_match.group(1))
        exponent = 2 if square_cube_match.group(2) == "квадрате" else 3
        with localcontext() as context:
            context.prec = 40
            result = base ** exponent
        return f"{format_calculation_result(base)} в степени {exponent}", result

    # «вычти 3 из 10» means 10 - 3.
    reverse_subtraction = re.fullmatch(r"вычти\s+(.+?)\s+из\s+(.+)", expression)
    if reverse_subtraction:
        subtrahend = number(reverse_subtraction.group(1))
        minuend = number(reverse_subtraction.group(2))
        return (
            f"{format_calculation_result(minuend)} - {format_calculation_result(subtrahend)}",
            minuend - subtrahend,
        )

    operators = (
        ("+", r"\s*(?:плюс|\+)\s*"),
        ("-", r"\s*(?:минус|-)\s*"),
        ("×", r"\s*(?:умножить\s+на|умножь\s+на|умножить|умножь|×|\*)\s*"),
        ("÷", r"\s*(?:разделить\s+на|поделить\s+на|делить\s+на|раздели\s+на|÷|/)\s*"),
    )
    for symbol, pattern in operators:
        pieces = re.split(pattern, expression, maxsplit=1)
        if len(pieces) != 2:
            continue
        left = number(pieces[0])
        right = number(pieces[1])
        with localcontext() as context:
            context.prec = 40
            if symbol == "+":
                result = left + right
            elif symbol == "-":
                result = left - right
            elif symbol == "×":
                result = left * right
            else:
                if right == 0:
                    raise ZeroDivisionError("На ноль делить нельзя.")
                result = left / right
        label = f"{format_calculation_result(left)} {symbol} {format_calculation_result(right)}"
        return label, result

    return None


def _russian_count_form(amount: int, one: str, few: str, many: str) -> str:
    """Choose a simple Russian noun form after a number."""
    last_two = amount % 100
    last = amount % 10
    if 11 <= last_two <= 14:
        form = many
    elif last == 1:
        form = one
    elif 2 <= last <= 4:
        form = few
    else:
        form = many
    return f"{amount} {form}"


def parse_reminder_command(command: str) -> tuple[int, str, str] | None:
    """Return (seconds, reminder text, spoken duration) for relative reminders."""
    text = normalize(command)
    if not text.startswith(("напомни ", "напомни мне ")):
        return None
    half_hour = re.match(r"^напомни(?: мне)? через полчаса\s+(.+)$", text)
    if half_hour:
        reminder_text = half_hour.group(1).strip(" .,!?")
        return (1800, reminder_text, "30 минут") if reminder_text else None
    match = re.match(
        r"^напомни(?: мне)? через (.+?)\s+(секунд[а-я]*|минут[а-я]*|час[а-я]*|день|дня|дней|сутки|суток)\s+(.+)$",
        text,
    )
    if not match:
        return None
    amount_raw, unit, reminder_text = match.groups()
    amount = _parse_russian_integer(canonicalize_number_words(amount_raw))
    reminder_text = reminder_text.strip(" .,!?")
    if amount is None or amount <= 0 or not reminder_text:
        return None
    if unit.startswith("секунд"):
        multiplier = 1
        duration_label = _russian_count_form(amount, "секунду", "секунды", "секунд")
    elif unit.startswith("минут"):
        multiplier = 60
        duration_label = _russian_count_form(amount, "минуту", "минуты", "минут")
    elif unit.startswith("час"):
        multiplier = 3600
        duration_label = _russian_count_form(amount, "час", "часа", "часов")
    else:
        multiplier = 86400
        duration_label = _russian_count_form(amount, "день", "дня", "дней")
    seconds = amount * multiplier
    if seconds > 365 * 86400:
        return None
    return seconds, reminder_text, duration_label


def add_reminder(seconds: int, message: str, duration_label: str) -> None:
    due_at = time.time() + seconds
    REMINDERS.append({"due_at": due_at, "message": message})
    REMINDERS.sort(key=lambda item: item["due_at"])
    save_saved_reminders()
    due_clock = time.strftime("%H:%M:%S", time.localtime(due_at))
    print(f"[Напоминания] Добавлено: {message!r}; сработает примерно в {due_clock}.")
    helper_response(
        f"Хорошо, напомню через {duration_label}: {message}.",
        sound_file="reminder_set",
        speech_text=f"{duration_label}, сэр.",
        sound_prefix=True,
    )


def process_due_reminders() -> bool:
    """Speak one due reminder in the audio loop; return True if a reminder fired."""
    if not REMINDERS:
        return False
    now = time.time()
    due_index = next((i for i, item in enumerate(REMINDERS) if float(item.get("due_at", now + 1)) <= now), None)
    if due_index is None:
        return False
    reminder = REMINDERS.pop(due_index)
    save_saved_reminders()
    message = str(reminder.get("message", "")).strip() or "Время выполнить задачу."
    print(f"[Напоминания] Срок наступил: {message}")
    helper_response(
        f"Напоминание. {message}",
        sound_file="reminder_due",
        speech_text=message,
        sound_prefix=True,
    )
    return True

def audio_callback(indata, frames, time_info, status) -> None:
    # Do not save microphone audio to disk. If voice input is disabled or a
    # codeword folder operation is running, discard frames before buffering them.
    if not MICROPHONE_CAPTURE_ENABLED or CODEWORD_OPERATION_ACTIVE.is_set():
        return
    if status:
        print(f"[Микрофон] {status}", file=sys.stderr)
    chunk = bytes(indata)
    update_mic_levels(chunk)
    # Never block PortAudio's callback thread. If the operation is being toggled
    # or the main loop is clearing the queue, dropping this one frame is safer.
    if not CODEWORD_AUDIO_GUARD.acquire(blocking=False):
        return
    try:
        if CODEWORD_OPERATION_ACTIVE.is_set():
            return
        try:
            AUDIO_QUEUE.put_nowait(chunk)
        except queue.Full:
            # Drop the oldest chunk rather than letting latency grow indefinitely.
            try:
                AUDIO_QUEUE.get_nowait()
            except queue.Empty:
                pass
            try:
                AUDIO_QUEUE.put_nowait(chunk)
            except queue.Full:
                pass
    finally:
        CODEWORD_AUDIO_GUARD.release()


def clear_audio_queue() -> None:
    """Discard microphone chunks captured while Helper was speaking."""
    while True:
        try:
            AUDIO_QUEUE.get_nowait()
        except queue.Empty:
            break


def _set_codeword_operation_active(active: bool) -> None:
    """Atomically gate microphone capture around a blocking folder operation."""
    global MIC_LEVELS, MIC_LEVELS_SEQ
    with CODEWORD_AUDIO_GUARD:
        if active:
            CODEWORD_OPERATION_ACTIVE.set()
            MIC_LEVELS = [0, 0, 0, 0]
            MIC_LEVELS_SEQ += 1
            clear_audio_queue()
        else:
            # Drain anything captured before the gate was raised, then reopen
            # capture. The caller keeps this active through Helper's completion
            # announcement so the announcement itself cannot be recognized.
            clear_audio_queue()
            CODEWORD_OPERATION_ACTIVE.clear()


POWERSHELL_VOICE_DISCOVERY = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
Add-Type -AssemblyName System.Speech
$synth = New-Object System.Speech.Synthesis.SpeechSynthesizer
try {
    $voices = @($synth.GetInstalledVoices() | Where-Object { $_.Enabled })
    $voice = $voices |
        Where-Object {
            $_.VoiceInfo.Culture.Name -like 'ru-*' -or
            $_.VoiceInfo.Name -match '(?i)russian|irina|русск'
        } |
        Select-Object -First 1
    if ($voice) {
        [Console]::Out.WriteLine($voice.VoiceInfo.Name)
    } else {
        [Console]::Error.WriteLine('Не найден включённый русский голос Windows System.Speech.')
        exit 3
    }
} finally {
    $synth.Dispose()
}
"""

POWERSHELL_SPEAK = r"""
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Speech
$synth = New-Object System.Speech.Synthesis.SpeechSynthesizer
try {
    $voices = @($synth.GetInstalledVoices() | Where-Object { $_.Enabled })
    $wantedName = $env:helper_VOICE
    $voice = $voices |
        Where-Object { $_.VoiceInfo.Name -eq $wantedName } |
        Select-Object -First 1
    if (-not $voice) {
        $voice = $voices |
            Where-Object {
                $_.VoiceInfo.Culture.Name -like 'ru-*' -or
                $_.VoiceInfo.Name -match '(?i)russian|irina|русск'
            } |
            Select-Object -First 1
    }
    if (-not $voice) { throw 'Русский голос Windows не найден.' }
    $synth.SelectVoice($voice.VoiceInfo.Name)

    # pyttsx3 rates are words per minute; System.Speech uses a -10..10 scale.
    $wpm = [int]$env:helper_RATE
    $mappedRate = [int][Math]::Max(-10, [Math]::Min(10, [Math]::Round(($wpm - 180) / 10.0)))
    $synth.Rate = $mappedRate
    $volume = [int]$env:helper_VOLUME
    $synth.Volume = [int][Math]::Max(0, [Math]::Min(100, $volume))
    $synth.Speak([string]$env:helper_TEXT)
} finally {
    $synth.Dispose()
}
"""

class LocalSpeaker:
    """Offline Windows System.Speech; each utterance gets a fresh process/engine."""

    def __init__(self, voice_name: str, rate: int, volume: float) -> None:
        self.voice_name = voice_name
        self.rate = rate
        self.volume = max(0.0, min(1.0, volume))

    @staticmethod
    def _run_powershell(script: str, env: dict[str, str], timeout: float = 15.0):
        encoded_script = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
        return subprocess.run(
            ["powershell.exe", "-NoLogo", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded_script],
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )

    def say(self, text: str) -> None:
        # Drop stale audio before speaking; discard speaker echo after speaking.
        clear_audio_queue()
        env = os.environ.copy()
        env.update({
            "helper_VOICE": self.voice_name,
            "helper_RATE": str(self.rate),
            "helper_VOLUME": str(round(self.volume * 100)),
            "helper_TEXT": text,
        })
        timeout = max(20.0, min(60.0, 10.0 + len(text) * 0.35))
        try:
            result = self._run_powershell(POWERSHELL_SPEAK, env, timeout=timeout)
            if result.returncode != 0:
                detail = (result.stderr or result.stdout or "PowerShell не сообщил причину ошибки.").strip()
                raise RuntimeError(detail[-1200:])
        finally:
            clear_audio_queue()


def create_local_speaker(config: dict[str, Any]):
    if not bool(config.get("voice_enabled", True)):
        return None, "Голосовые ответы выключены. Проверь data\\helper\\settings.json."
    env = os.environ.copy()
    try:
        result = LocalSpeaker._run_powershell(POWERSHELL_VOICE_DISCOVERY, env, timeout=15.0)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, f"Не удалось проверить голоса Windows System.Speech: {exc}"
    voice_name = result.stdout.strip().splitlines()[-1].strip() if result.stdout.strip() else ""
    if result.returncode != 0 or not voice_name:
        detail = (result.stderr or result.stdout or "Русский голос не найден.").strip()
        return None, f"Не удалось найти локальный русский голос Windows: {detail[-800:]}"
    try:
        speaker = LocalSpeaker(
            voice_name,
            int(config.get("voice_rate", 185)),
            float(config.get("voice_volume", 0.9)),
        )
        return speaker, ""
    except Exception as exc:
        return None, f"Не удалось настроить локальную озвучку: {exc}"


def _play_mp3(path: Path) -> None:
    """Play a local MP3 via Windows MCI; no third-party audio package is needed."""
    winmm = ctypes.WinDLL("winmm", use_last_error=True)
    send = winmm.mciSendStringW
    send.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.UINT, wintypes.HWND]
    send.restype = wintypes.UINT
    get_error = winmm.mciGetErrorStringW
    get_error.argtypes = [wintypes.UINT, wintypes.LPWSTR, wintypes.UINT]
    get_error.restype = wintypes.BOOL

    alias = f"helper_audio_{time.monotonic_ns()}"
    # Windows paths cannot contain a literal double quote. MCI accepts Unicode paths.
    open_command = f'open "{path}" type mpegvideo alias {alias}'
    err = send(open_command, None, 0, None)
    if err:
        buf = ctypes.create_unicode_buffer(512)
        detail = ""
        if get_error(err, buf, len(buf)):
            detail = buf.value
        raise RuntimeError(detail or f"MCI error {err} while opening MP3")
    try:
        # Keep the recording's original speed and pitch.
        err = send(f"play {alias} wait", None, 0, None)
        if err:
            buf = ctypes.create_unicode_buffer(512)
            detail = ""
            if get_error(err, buf, len(buf)):
                detail = buf.value
            raise RuntimeError(detail or f"MCI error {err} while playing MP3")
    finally:
        send(f"close {alias}", None, 0, None)


def _play_mp3_sequence(paths: list[Path]) -> None:
    """Play number fragments with all MP3s opened in advance to minimize gaps.

    Opening and closing the Windows MCI decoder around every digit adds a pause.
    Pre-open each fragment, then only issue play commands between fragments.
    If this Windows MPEG driver cannot keep several files open, fall back to the
    normal single-file player. No recording is re-encoded or modified.
    """
    if not paths:
        return

    winmm = ctypes.WinDLL("winmm", use_last_error=True)
    send = winmm.mciSendStringW
    send.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.UINT, wintypes.HWND]
    send.restype = wintypes.UINT
    get_error = winmm.mciGetErrorStringW
    get_error.argtypes = [wintypes.UINT, wintypes.LPWSTR, wintypes.UINT]
    get_error.restype = wintypes.BOOL

    opened: list[str] = []

    def error_text(code: int) -> str:
        buf = ctypes.create_unicode_buffer(512)
        if get_error(code, buf, len(buf)):
            return buf.value
        return f"MCI error {code}"

    # Open all clips before the first fragment starts, so decoder initialization
    # does not occur between the components of a spoken number.
    try:
        for path in paths:
            alias = f"helper_audio_{time.monotonic_ns()}_{len(opened)}"
            command = f'open "{path}" type mpegvideo alias {alias}'
            err = send(command, None, 0, None)
            if err:
                raise RuntimeError(error_text(err))
            opened.append(alias)
    except Exception as exc:
        for alias in reversed(opened):
            send(f"close {alias}", None, 0, None)
        print(f"[Числа] Не удалось заранее открыть аудиофрагменты ({exc}); использую обычное последовательное воспроизведение.")
        for path in paths:
            _play_mp3(path)
        return

    try:
        for alias in opened:
            err = send(f"play {alias} wait", None, 0, None)
            if err:
                raise RuntimeError(error_text(err))
    finally:
        for alias in reversed(opened):
            send(f"close {alias}", None, 0, None)


def play_sound(sound_file: str) -> bool:
    """Play a clip from sounds/<active voice pack>/; old flat sounds/ is a migration fallback.

    Only simple filenames are accepted; voice commands cannot provide arbitrary paths.
    """
    filename = Path(str(sound_file)).name
    if filename != str(sound_file) or filename in {".", ".."}:
        print("[Звуки] Разрешено указывать только имя файла внутри sounds/.")
        return False

    pack = canonical_voice_pack(ACTIVE_VOICE_PACK)
    pack_dir = SOUND_DIR / pack
    # Keep legacy flat helper clips working while they are copied into sounds/Jarvis.
    # Never use the flat legacy folder for Eva, because those clips may belong to Jarvis.
    if pack_dir.is_dir():
        clip_path = pack_dir / filename
        permitted_parent = pack_dir
        legacy_clip = SOUND_DIR / filename
        if pack == "Jarvis" and not clip_path.is_file() and legacy_clip.is_file():
            clip_path = legacy_clip
            permitted_parent = SOUND_DIR
    else:
        clip_path = SOUND_DIR / filename
        permitted_parent = SOUND_DIR
    clip_path = clip_path.resolve()
    permitted_parent = permitted_parent.resolve()
    if clip_path.parent != permitted_parent or not clip_path.is_file():
        return False
    try:
        clear_audio_queue()
        suffix = clip_path.suffix.lower()
        if suffix == ".wav":
            winsound.PlaySound(str(clip_path), winsound.SND_FILENAME)
        elif suffix == ".mp3":
            _play_mp3(clip_path)
        else:
            print(f"[Звуки] Неподдерживаемый формат: {clip_path.name}")
            return False
        clear_audio_queue()
        return True
    except Exception as exc:
        clear_audio_queue()
        print(f"[Звуки] Не удалось воспроизвести {clip_path.name}: {exc}")
        return False


# Number component recordings live under sounds/<Jarvis|Eva>/numbers/.
# They are profile-specific so the two voices may pronounce numbers differently.
_NUMBER_TOKEN_RE = re.compile(r"(?<![\w])(-?\d+(?:[.,]\d+)?)(?![\w])")


def _plural_category(number: int) -> str:
    last_two = number % 100
    if 11 <= last_two <= 14:
        return "many"
    last = number % 10
    if last == 1:
        return "one"
    if last in {2, 3, 4}:
        return "few"
    return "many"


def _spell_number_group(number: int, feminine: bool = False) -> list[str]:
    """Return component filenames for a 1..999 cardinal number."""
    if number <= 0 or number > 999:
        return []
    clips: list[str] = []
    hundreds = number // 100 * 100
    remainder = number % 100
    if hundreds:
        clips.append(f"{hundreds}.mp3")
    if 10 < remainder < 20:
        clips.append(f"{remainder}.mp3")
        return clips
    tens = remainder // 10 * 10
    units = remainder % 10
    if tens >= 20:
        clips.append(f"{tens}.mp3")
    elif tens == 10:
        clips.append("10.mp3")
        return clips
    if units:
        if feminine and units == 1:
            clips.append("1_f.mp3")
        elif feminine and units == 2:
            clips.append("2_f.mp3")
        else:
            clips.append(f"{units}.mp3")
    return clips


def _number_component_filenames(raw_number: str) -> list[str] | None:
    """Map an integer up to 999,999,999 to local MP3 components.

    Decimal values and unsupported magnitudes intentionally fall back to local Windows TTS.
    """
    text = raw_number.strip().replace(" ", "")
    if not re.fullmatch(r"-?\d+", text):
        return None
    value = int(text)
    negative = value < 0
    value = abs(value)
    if value > 999_999_999:
        return None

    if value == 0:
        return (["minus.mp3"] if negative else []) + ["0.mp3"]

    clips: list[str] = ["minus.mp3"] if negative else []
    millions = value // 1_000_000
    remaining = value % 1_000_000
    if millions:
        clips.extend(_spell_number_group(millions, feminine=False))
        category = _plural_category(millions)
        clips.append({
            "one": "1000000.mp3",
            "few": "1000000_2_4.mp3",
            "many": "1000000_5_0.mp3",
        }[category])

    thousands = remaining // 1000
    remainder = remaining % 1000
    if thousands:
        clips.extend(_spell_number_group(thousands, feminine=True))
        category = _plural_category(thousands)
        clips.append({
            "one": "1000.mp3",
            "few": "1000_2_4.mp3",
            "many": "1000_5_0.mp3",
        }[category])

    if remainder:
        clips.extend(_spell_number_group(remainder, feminine=False))
    return clips


def _number_clip_paths(raw_number: str) -> list[Path] | None:
    filenames = _number_component_filenames(raw_number)
    if not filenames:
        return None
    number_dir = SOUND_DIR / canonical_voice_pack(ACTIVE_VOICE_PACK) / "numbers"
    paths = [number_dir / filename for filename in filenames]
    # Never play only part of a number. If any required component is missing, use TTS for the whole token.
    if not all(path.is_file() for path in paths):
        missing = [path.name for path in paths if not path.is_file()]
        print(f"[Числа] Нет MP3 в {number_dir}: {', '.join(missing)}; для этого числа использую локальный TTS.")
        return None
    return paths


def speak_text_with_number_clips(text: str) -> None:
    """Speak ordinary text using local TTS, replacing integer tokens with recorded MP3 sequences."""
    if not text:
        return
    cursor = 0
    matches = list(_NUMBER_TOKEN_RE.finditer(text))
    if not matches:
        if SPEAKER is not None:
            SPEAKER.say(text)
        return

    for match in matches:
        before = text[cursor:match.start()]
        if before.strip() and SPEAKER is not None:
            SPEAKER.say(before)
        token = match.group(1)
        paths = _number_clip_paths(token)
        if paths:
            # Drain queued microphone frames once per complete number, not between
            # every MP3 fragment; playback speed of each recording remains unchanged.
            clear_audio_queue()
            try:
                _play_mp3_sequence(paths)
            except Exception as exc:
                print(f"[Числа] Не удалось воспроизвести последовательность {token}: {exc}; использую локальный TTS.")
                if SPEAKER is not None:
                    SPEAKER.say(token)
            finally:
                clear_audio_queue()
        elif SPEAKER is not None:
            SPEAKER.say(token)
        cursor = match.end()
    after = text[cursor:]
    if after.strip() and SPEAKER is not None:
        SPEAKER.say(after)



def helper_response(
    message: str,
    sound_file: str | None = None,
    speech_text: str | None = None,
    speak: bool = True,
    pipeline_status: str | None = None,
    sound_prefix: bool = False,
) -> None:
    """Print the active profile's line, play fixed clips, and speak dynamic tails when requested."""
    pack = canonical_voice_pack(ACTIVE_VOICE_PACK)
    label = "Ева" if pack == "Eva" else ("Джарвис" if pack == "Jarvis" else pack)
    profile_line = voice_phrase(sound_file, pack)
    if _ACTIVE_PANEL_PIPELINE is not None:
        message_text = str(message or "")
        lowered_message = message_text.casefold()
        failed_tokens = ("не удалось", "не наш", "не найден", "не распознал", "ошибка", "не получилось", "не могу", "отсутствует", "недоступ", "пока не знаю", "не поддерживается", "не удалось подтвердить")
        failed = any(token in lowered_message for token in failed_tokens)
        resolved_status = pipeline_status or ("failed" if failed else "completed")
        _ACTIVE_PANEL_PIPELINE["result"] = {"status": resolved_status, "reason": message_text}
        emit_control_event("result", id=_ACTIVE_PANEL_PIPELINE.get("id", ""), status=resolved_status, reason=message_text)
    requested_speech = speech_text if speech_text is not None else message
    requested_speech = str(requested_speech or "")
    has_numeric_detail = bool(_NUMBER_TOKEN_RE.search(requested_speech))

    if profile_line is not None:
        print(f"[{label}] {profile_line}")
        known_lines = {
            normalize(str(phrase))
            for profile in DEFAULT_VOICE_PROFILES.values()
            for phrase in profile.get("phrases", {}).values()
        }
        known_lines.update(
            normalize(str(phrase))
            for profile in VOICE_PROFILE_CONFIG.values()
            for phrase in profile.get("phrases", {}).values()
        )
        message_key = normalize(message)
        if message.strip() and message_key not in known_lines and message_key != normalize(profile_line):
            print(f"[Подробности] {message}")
        # Dynamic numeric replies normally speak their details rather than a generic
        # success/error clip. Prefix events are the exception: the assigned recording
        # says the fixed lead-in, then the dynamic tail is spoken separately.
        if not has_numeric_detail and not sound_prefix:
            requested_speech = profile_line
    else:
        print(f"[{label}] {message}")

    # Some choice/result notices are intentionally console-only: they must not
    # play sound 6.mp3 or invoke TTS, which slows down numbered selection.
    if not speak:
        return

    # The visual orb follows the user's wake-word/listening state, not assistant TTS.
    # Speech playback deliberately emits no orb activity markers.
    if sound_prefix and sound_file:
        filename = voice_sound_file(sound_file, pack) if sound_file in SOUND_PHRASES else str(sound_file)
        played_prefix = bool(filename and play_sound(filename))
        if not played_prefix and profile_line:
            # Until a recording is assigned, preserve the complete phrase through TTS.
            speak_text_with_number_clips(profile_line)
        if requested_speech:
            speak_text_with_number_clips(requested_speech)
        return

    if sound_file and not has_numeric_detail:
        filename = voice_sound_file(sound_file, pack) if sound_file in SOUND_PHRASES else str(sound_file)
        if filename and play_sound(filename):
            return
        # Missing clips are expected while the user records new responses. Fall back to TTS.

    if requested_speech:
        try:
            speak_text_with_number_clips(requested_speech)
        except Exception as exc:
            print(f"[Озвучка] Ошибка, продолжаю без голоса: {exc}")


# ----- Weather and Telegram helpers (Weather uses the network; Telegram opens a link only) -----

WEATHER_COMMANDS = {
    "погода", "какая погода", "какая сейчас погода", "какая погода сейчас",
    "что с погодой", "скажи погоду", "прогноз погоды", "какой прогноз погоды",
    "что на улице", "узнай погоду",
}


def weather_description(code: int, is_day: bool = True) -> str:
    """Convert Open-Meteo/WMO weather codes into a short Russian description."""
    if code == 0:
        return "солнечно" if is_day else "ясно"
    if code == 1:
        return "преимущественно ясно"
    if code == 2:
        return "переменная облачность"
    if code == 3:
        return "облачно"
    if code in {45, 48}:
        return "туман"
    if code in {51, 53, 55}:
        return "морось"
    if code in {56, 57}:
        return "ледяная морось"
    if code == 61:
        return "небольшой дождь"
    if code == 63:
        return "дождь"
    if code == 65:
        return "сильный дождь"
    if code in {66, 67}:
        return "ледяной дождь"
    if code in {71, 73, 75, 77, 85, 86}:
        return "снег"
    if code in {80, 81, 82}:
        return "дождевые ливни"
    if code in {95, 96, 99}:
        return "гроза"
    return "погодные условия не уточнены"


def _russian_degree_word(value: int) -> str:
    n = abs(value) % 100
    last = n % 10
    if 11 <= n <= 14:
        return "градусов"
    if last == 1:
        return "градус"
    if last in {2, 3, 4}:
        return "градуса"
    return "градусов"


def _request_json_via_powershell(url: str, timeout: float) -> dict[str, Any]:
    """Request JSON through Windows/.NET as a fallback networking route.

    Uses Invoke-RestMethod for a GET request to Helper's own fixed weather/geocoding URLs.
    No remote script is downloaded or executed. This can use Windows proxy settings that
    differ from Python's urllib configuration.
    """
    if os.name != "nt":
        raise OSError("Резервный сетевой способ доступен только в Windows.")
    system_root = os.environ.get("SystemRoot", r"C:\Windows")
    powershell = Path(system_root) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    if not powershell.is_file():
        raise OSError("Windows PowerShell не найден.")

    safe_url = url.replace("'", "''")
    ps_timeout = min(6, max(3, int(timeout)))
    ps_script = (
        "$ErrorActionPreference='Stop'; $ProgressPreference='SilentlyContinue'; "
        "[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false); "
        "$OutputEncoding = [Console]::OutputEncoding; "
        f"$u='{safe_url}'; "
        f"$t={ps_timeout}; "
        "try { $r=Invoke-RestMethod -Uri $u -Method Get -TimeoutSec $t; "
        "$r | ConvertTo-Json -Depth 20 -Compress } "
        "catch { [Console]::Error.WriteLine($_.Exception.Message); exit 1 }"
    )
    encoded = base64.b64encode(ps_script.encode("utf-16le")).decode("ascii")
    try:
        result = subprocess.run(
            [str(powershell), "-NoLogo", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=min(8, ps_timeout + 2), check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired as exc:
        raise TimeoutError(f"Windows PowerShell тоже превысил тайм-аут {ps_timeout} с") from exc
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "без подробностей").strip()
        raise OSError(f"запрос через Windows PowerShell не удался: {detail[:300]}")
    try:
        payload = json.loads((result.stdout or "").strip())
    except json.JSONDecodeError as exc:
        raise ValueError("Windows PowerShell вернул некорректный JSON.") from exc
    if not isinstance(payload, dict):
        raise ValueError("Неожиданный формат ответа сервиса.")
    return payload


def _request_json(url: str, timeout: float) -> dict[str, Any]:
    """Fetch one JSON object, trying Windows networking before Python urllib."""
    request = urllib.request.Request(
        url,
        headers={"User-Agent": "helperLocal/1.0 (personal desktop assistant)", "Accept": "application/json"},
        method="GET",
    )
    if os.name == "nt":
        try:
            return _request_json_via_powershell(url, timeout)
        except (OSError, TimeoutError, ValueError, subprocess.SubprocessError) as powershell_error:
            try:
                with urllib.request.urlopen(request, timeout=min(timeout, 5.0)) as response:
                    if response.status != 200:
                        raise OSError(f"HTTP {response.status}")
                    payload = json.loads(response.read().decode("utf-8"))
                if not isinstance(payload, dict):
                    raise ValueError("Неожиданный формат ответа сервиса.")
                return payload
            except (OSError, TimeoutError, ValueError, json.JSONDecodeError) as urllib_error:
                raise OSError(
                    f"Windows PowerShell: {powershell_error}; Python urllib: {urllib_error}"
                ) from urllib_error

    with urllib.request.urlopen(request, timeout=timeout) as response:
        if response.status != 200:
            raise OSError(f"HTTP {response.status}")
        payload = json.loads(response.read().decode("utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("Неожиданный формат ответа сервиса.")
    return payload


def _wttr_condition_ru(weather_code: int, description: str = "") -> str:
    """Map wttr.in/WorldWeatherOnline condition codes to a short Russian phrase."""
    if weather_code == 113:
        text = normalize(description)
        return "ясно" if "clear" in text or "ясно" in text else "солнечно"
    if weather_code == 116:
        return "переменная облачность"
    if weather_code in {119, 122}:
        return "облачно"
    if weather_code in {143, 248, 260}:
        return "туман"
    if weather_code in {263, 266, 281, 284}:
        return "морось"
    if weather_code in {176, 293, 296, 299, 302, 305, 308, 311, 314, 353, 356, 359}:
        return "дождь"
    if weather_code in {179, 182, 185, 227, 230, 317, 320, 323, 326, 329, 332, 335, 338, 362, 365, 368, 371, 374, 377}:
        return "снег"
    if weather_code in {200, 386, 389, 392, 395}:
        return "гроза"

    text = normalize(description)
    if any(word in text for word in ("thunder", "гроза", "гроз")):
        return "гроза"
    if any(word in text for word in ("snow", "снег", "sleet", "мокрый снег")):
        return "снег"
    if any(word in text for word in ("rain", "дожд", "shower", "ливень")):
        return "дождь"
    if any(word in text for word in ("fog", "mist", "туман")):
        return "туман"
    if any(word in text for word in ("overcast", "cloudy", "облачно")):
        return "облачно"
    if any(word in text for word in ("partly cloudy", "переменная облачность")):
        return "переменная облачность"
    if any(word in text for word in ("sunny", "солнечно")):
        return "солнечно"
    if any(word in text for word in ("clear", "ясно")):
        return "ясно"
    return "погодные условия не уточнены"


def _get_wttr_fallback(city: str, timeout: float) -> tuple[str | None, str | None]:
    """Fallback weather provider used only if Open-Meteo cannot be reached."""
    place = urllib.parse.quote(city.strip().replace(" ", "+"), safe="+,-")
    url = f"https://wttr.in/{place}?format=j1&lang=ru"
    try:
        payload = _request_json(url, timeout)
        conditions = payload.get("current_condition")
        if not isinstance(conditions, list) or not conditions or not isinstance(conditions[0], dict):
            return None, "Резервный сервис не вернул текущие погодные условия."
        current = conditions[0]
        temperature = float(current["temp_C"])
        code = int(current.get("weatherCode", -1))
        descriptions = current.get("weatherDesc", [])
        description = ""
        if isinstance(descriptions, list) and descriptions and isinstance(descriptions[0], dict):
            description = str(descriptions[0].get("value", ""))
        rounded_temp = int(round(temperature))
        temp_text = f"минус {abs(rounded_temp)}" if rounded_temp < 0 else str(rounded_temp)
        degree_word = _russian_degree_word(rounded_temp)
        condition = _wttr_condition_ru(code, description)
        return f"В городе {city} сейчас {temp_text} {degree_word}, {condition}.", None
    except (OSError, TimeoutError, ValueError, TypeError, KeyError, json.JSONDecodeError) as exc:
        return None, str(exc)


def _weather_fallback_or_error(city: str, primary_error: Exception, timeout: float) -> tuple[str | None, str | None]:
    """Try the secondary public endpoint so a single provider timeout is not fatal."""
    print(f"[Погода] Open-Meteo недоступен ({primary_error}); пробую резервный источник wttr.in…")
    result, error = _get_wttr_fallback(city, min(10.0, max(4.0, timeout)))
    if result:
        print("[Погода] Ответ получен через резервный источник wttr.in.")
        return result, None
    return None, (
        "Не удалось получить погоду ни через Open-Meteo, ни через резервный сервис wttr.in. "
        f"Open-Meteo: {primary_error}; wttr.in: {error or 'нет данных'}. "
        "API-ключ не нужен. Проверь подключение, VPN/прокси и разрешения Windows Firewall для Python/PowerShell; "
        "проверь также город в data\\helper\\weather.json."
    )


def _refresh_weather_city_from_disk(config: dict[str, Any]) -> None:
    """Refresh only the shared weather city so a running Helper sees Weather edits."""
    try:
        disk_config = load_split_config(PROJECT_ROOT)
        disk_weather = disk_config.get("weather") if isinstance(disk_config, dict) else None
        if isinstance(disk_weather, dict) and "city" in disk_weather:
            active_weather = config.get("weather")
            if not isinstance(active_weather, dict):
                active_weather = {}
                config["weather"] = active_weather
            active_weather["city"] = str(disk_weather.get("city") or "").strip()
    except (OSError, json.JSONDecodeError, TypeError, AttributeError):
        # A missing or temporarily half-written file must not break Helper weather.
        pass


def get_current_weather(config: dict[str, Any]) -> tuple[str | None, str | None]:
    """Return a fixed-city current-weather report; city coordinates can be supplied or geocoded."""
    _refresh_weather_city_from_disk(config)
    weather = config.get("weather")
    if not isinstance(weather, dict):
        return None, (
            "Погода не настроена. Добавь раздел weather с названием города в data\\helper\\weather.json."
        )
    city = str(weather.get("city", "")).strip()
    if not city or city.casefold() in {"укажи город", "мой город", "город"}:
        return None, "Не задан город погоды. Заполни city в файле data\\helper\\weather.json."

    try:
        timeout = min(20.0, max(3.0, float(weather.get("timeout_seconds", 8))))
    except (TypeError, ValueError):
        timeout = 8.0

    # Coordinates are optional. If omitted, resolve the fixed city via Open-Meteo Geocoding.
    latitude_value = weather.get("latitude")
    longitude_value = weather.get("longitude")
    try:
        has_coordinates = latitude_value is not None and longitude_value is not None
        latitude = float(latitude_value) if has_coordinates else None
        longitude = float(longitude_value) if has_coordinates else None
    except (TypeError, ValueError):
        return None, "Координаты в разделе weather должны быть числами или null."

    display_city = city
    cache_key = normalize(city)
    if latitude is None or longitude is None:
        cached = WEATHER_COORDS_CACHE.get(cache_key)
        if cached:
            latitude = float(cached["latitude"])
            longitude = float(cached["longitude"])
            display_city = str(cached.get("display_city") or city)
        else:
            geo_params = {
                "name": city,
                "count": "10",
                "language": "ru",
                "format": "json",
            }
            geo_url = "https://geocoding-api.open-meteo.com/v1/search?" + urllib.parse.urlencode(geo_params)
            try:
                geo_payload = _request_json(geo_url, timeout)
            except (OSError, TimeoutError, ValueError, json.JSONDecodeError) as exc:
                # The fallback accepts a city name directly and does not depend on Open-Meteo geocoding.
                return _weather_fallback_or_error(city, exc, timeout)
            results = geo_payload.get("results")
            if not isinstance(results, list) or not results:
                fallback_result, fallback_error = _get_wttr_fallback(city, min(10.0, max(4.0, timeout)))
                if fallback_result:
                    print("[Погода] Open-Meteo не нашёл город; ответ получен через wttr.in.")
                    return fallback_result, None
                return None, (
                    f"Open-Meteo не нашёл город «{city}», а резервный сервис не ответил: "
                    f"{fallback_error or 'нет данных'}. Укажи город и страну в data\\helper\\weather.json."
                )
            # The fixed city is configured by the user. Use the top geocoding result and show
            # its country in the spoken report; users can narrow ambiguous names with "City, Country".
            first = results[0]
            try:
                latitude = float(first["latitude"])
                longitude = float(first["longitude"])
            except (KeyError, TypeError, ValueError):
                return None, "Сервис геокодирования не вернул координаты выбранного города."
            display_city = str(first.get("name") or city)
            if first.get("country"):
                display_city = f"{display_city}, {first['country']}"
            WEATHER_COORDS_CACHE[cache_key] = {
                "latitude": latitude,
                "longitude": longitude,
                "display_city": display_city,
            }

    assert latitude is not None and longitude is not None
    if not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
        return None, "Координаты погоды в data\\helper\\weather.json находятся вне допустимого диапазона."

    params = {
        "latitude": f"{latitude:.6f}",
        "longitude": f"{longitude:.6f}",
        "current": "temperature_2m,weather_code,is_day",
        "timezone": str(weather.get("timezone") or "auto"),
        "temperature_unit": "celsius",
    }
    url = "https://api.open-meteo.com/v1/forecast?" + urllib.parse.urlencode(params)
    try:
        payload = _request_json(url, timeout)
        current = payload.get("current")
        if not isinstance(current, dict):
            return None, "Сервис погоды не вернул текущие условия."
        temperature = float(current["temperature_2m"])
        code = int(current["weather_code"])
        is_day = bool(int(current.get("is_day", 1)))
    except (OSError, TimeoutError, ValueError, TypeError, KeyError, json.JSONDecodeError) as exc:
        # Open-Meteo can occasionally time out on some networks; wttr.in is a no-key fallback.
        return _weather_fallback_or_error(city, exc, timeout)

    rounded_temp = int(round(temperature))
    temp_text = f"минус {abs(rounded_temp)}" if rounded_temp < 0 else str(rounded_temp)
    degree_word = _russian_degree_word(rounded_temp)
    description = weather_description(code, is_day)
    city_text = f"В городе {display_city} сейчас {temp_text} {degree_word}, {description}."
    return city_text, None

def request_control_center_weather_action(action: str) -> dict[str, Any]:
    """Ask the parent Control Center process to operate its Weather engine."""
    allowed = {"enableEffects", "disableEffects", "shake", "dozer"}
    if action not in allowed:
        return {"ok": False, "error": "Неизвестная команда управления Weather."}
    request_id = uuid.uuid4().hex
    result_path = CONFIG_PATH.parent / f".cc_weather_action_{request_id}.json"
    try:
        result_path.unlink(missing_ok=True)
    except OSError:
        pass
    print("[CC_WEATHER_ACTION] " + json.dumps({"id": request_id, "action": action}, ensure_ascii=False), flush=True)
    deadline = time.monotonic() + 20.0
    while time.monotonic() < deadline:
        if result_path.is_file():
            try:
                result = json.loads(result_path.read_text(encoding="utf-8-sig"))
                if isinstance(result, dict):
                    result_path.unlink(missing_ok=True)
                    return result
            except (OSError, json.JSONDecodeError):
                pass
        if stop_requested():
            break
        time.sleep(0.05)
    try:
        result_path.unlink(missing_ok=True)
    except OSError:
        pass
    return {"ok": False, "error": "Control Center не ответил на команду Weather. Проверь, что панель и модуль Weather запущены."}


def handle_weather_effect_command(command: str) -> bool:
    """Handle voice commands for Weather actions hosted by Control Center."""
    normalized = normalize_command(command)
    actions = {
        "включи эффекты": "enableEffects",
        "включи погодные эффекты": "enableEffects",
        "включи эффекты погоды": "enableEffects",
        "выключи эффекты": "disableEffects",
        "выключи погодные эффекты": "disableEffects",
        "выключи эффекты погоды": "disableEffects",
        "отключи эффекты": "disableEffects",
        "отключи погодные эффекты": "disableEffects",
        "отключи эффекты погоды": "disableEffects",
        "встряхни эффекты": "shake",
        "встряхни погодные эффекты": "shake",
        "встряхни эффекты погоды": "shake",
        "вызови уборщик": "dozer",
        "вызови уборщика": "dozer",
        "вызови уборщик снега": "dozer",
        "вызови уборщика снега": "dozer",
    }
    action = actions.get(normalized)
    if not action:
        return False
    result = request_control_center_weather_action(action)
    if not result.get("ok"):
        helper_response(str(result.get("error", "Не удалось выполнить команду Weather.")), sound_file="error")
        return True
    if action == "enableEffects":
        message = str(result.get("message", "Погодные эффекты включены."))
    elif action == "disableEffects":
        message = str(result.get("message", "Погодные эффекты выключены."))
    elif action == "shake":
        message = "Встряхиваю погодные эффекты."
    else:
        message = "Вызываю уборщик."
    helper_response(message, sound_file="open")
    return True


def handle_weather_command(command: str, config: dict[str, Any]) -> bool:
    """Handle fixed-city current-weather requests; return True if routed."""
    if command not in WEATHER_COMMANDS:
        return False
    print("[Погода] Запрашиваю текущую погоду для настроенного города…")
    result, error = get_current_weather(config)
    if error:
        print(f"[Погода] {error}")
        helper_response(error, sound_file="error", speech_text="Не удалось получить погоду.")
    else:
        print(f"[Погода] {result}")
        helper_response(result or "Не удалось получить погоду.", speech_text=result or "Не удалось получить погоду.")
    return True


def _extract_telegram_contact_target(command: str) -> str | None:
    """Recognize concise contact-chat intents and retain the older explicit forms."""
    patterns = (
        r"^чат\s+с\s+(.+?)(?:\s+в\s+(?:телеграм(?:е|ме)?|telegram))?$",
        r"^переписка\s+с\s+(.+?)(?:\s+в\s+(?:телеграм(?:е|ме)?|telegram))?$",
        r"^открой(?: мне)?\s+(?:(?:телеграм(?:м)?|telegram)\s+)?(?:чат|переписку)\s+с\s+(.+?)(?:\s+в\s+(?:телеграм(?:е|ме)?|telegram))?$",
        r"^открой(?: мне)?\s+(?:чат|переписку)\s+с\s+(.+?)\s+в\s+(?:телеграм(?:е|ме)?|telegram)$",
    )
    for pattern in patterns:
        match = re.fullmatch(pattern, command)
        if match:
            return match.group(1).strip(" .,!?؛:")
    return None


def _telegram_contacts(config: dict[str, Any]) -> list[dict[str, Any]]:
    """Read contacts in either {'Name':'username'} or {'Name': {'username':..., 'aliases':[...]}} form."""
    raw = config.get("telegram_contacts", {})
    if not isinstance(raw, dict):
        return []
    result: list[dict[str, Any]] = []
    for name, value in raw.items():
        if isinstance(value, str):
            username = value
            aliases: list[str] = []
        elif isinstance(value, dict):
            username = str(value.get("username", ""))
            aliases_raw = value.get("aliases", [])
            aliases = [str(item) for item in aliases_raw] if isinstance(aliases_raw, list) else []
        else:
            continue
        username = username.strip().lstrip("@")
        # Telegram public usernames are only allowed through a tight character whitelist.
        if not re.fullmatch(r"[A-Za-z0-9_]{5,32}", username):
            print(f"[Telegram] Пропускаю контакт {name!r}: username в data\\helper\\telegram.json выглядит неверно.")
            continue
        result.append({
            "name": str(name).strip(),
            "username": username,
            "aliases": [str(name).strip(), *aliases],
        })
    return result


def _open_telegram_username(username: str) -> None:
    """Open a public-username deep link while preserving Telegram's prior maximized state."""
    was_maximized = _telegram_window_is_maximized(_find_telegram_window())
    deep_link = f"tg://resolve?domain={username}"
    https_link = f"https://t.me/{username}"
    if os.name == "nt" and hasattr(os, "startfile"):
        try:
            os.startfile(deep_link)  # type: ignore[attr-defined]
            _preserve_telegram_maximized_state(was_maximized)
            return
        except OSError:
            pass
    if not webbrowser.open(https_link):
        raise OSError("Windows не смог открыть ссылку Telegram.")
    _preserve_telegram_maximized_state(was_maximized)


def handle_telegram_chat_command(command: str, config: dict[str, Any]) -> bool:
    """Open a configured Telegram contact chat, without reading or sending messages."""
    target = _extract_telegram_contact_target(command)
    if target is None:
        return False

    contacts = _telegram_contacts(config)
    normalized_target = normalize(target).lstrip("@").strip()
    matched = None
    for contact in contacts:
        variants = {normalize(alias).lstrip("@").strip() for alias in contact["aliases"] if normalize(alias)}
        if normalized_target in variants or normalized_target == normalize(contact["username"]).lstrip("@"):
            matched = contact
            break

    # A direct public username is also allowed if the user explicitly says it after "open chat with".
    # normalize() strips '@' as punctuation, so validate the resulting ASCII username directly.
    if matched is None and re.fullmatch(r"[A-Za-z0-9_]{5,32}", target.strip().lstrip("@")):
        direct_username = target.strip().lstrip("@")
        matched = {"name": direct_username, "username": direct_username}

    if matched is None:
        if not contacts:
            helper_response(
                "Список Telegram-контактов не настроен. Добавь telegram_contacts в data\\helper\\telegram.json или назови публичный username.",
                sound_file="error",
            )
            return True
        contact_names = ", ".join(contact["name"] for contact in contacts[:12])
        note = f" Настроенные имена: {contact_names}." if contact_names else ""
        helper_response(
            f"Не нашёл контакт «{target}» в telegram_contacts в data\\helper\\telegram.json.{note}",
            sound_file="error",
        )
        return True

    try:
        _open_telegram_username(str(matched["username"]))
        display_name = str(matched.get("name") or matched["username"])
        print(f"[Telegram] Контакт: {display_name}; username: @{matched['username']}")
        helper_response(
            f"Открываю чат Telegram с {display_name}.",
            sound_file="open",
            speech_text="Как пожелаете, сэр.",
        )
    except OSError as exc:
        print(f"[Telegram] Не удалось открыть чат: {exc}")
        helper_response("Не удалось открыть ссылку Telegram. Проверь, установлен ли Telegram Desktop.", sound_file="error")
    return True

def _configured_app_alias_entries(applications: dict[str, Any]) -> list[tuple[str, str, str]]:
    """Return (spoken_alias, config_key, configured_path) without a second app map."""
    entries: list[tuple[str, str, str]] = []
    seen: set[tuple[str, str]] = set()
    non_app_dirs = {
        "application", "applications", "bin", "system32", "windows", "program files",
        "program files (x86)", "program files x86", "programdata", "users", "desktop",
        "games", "drivec", "appdata", "local", "roaming", "programs",
    }
    for config_alias, raw_path in applications.items():
        config_alias = str(config_alias)
        configured_path = str(raw_path or "")
        aliases = [config_alias]
        # English names are derived from paths already supplied by the user in config.json;
        # this is not a second hard-coded application-to-path table.
        if configured_path and not configured_path.startswith("app:"):
            parts = [part for part in re.split(r"[\\/]+", configured_path.strip()) if part]
            path_names: list[str] = []
            if parts:
                leaf = parts[-1]
                stem = re.sub(r"(?i)\.(?:exe|lnk|url)$", "", leaf).strip()
                if stem:
                    path_names.append(stem)
                if len(parts) >= 2:
                    parent = parts[-2].strip()
                    parent_norm = normalize(parent)
                    if parent and parent_norm not in non_app_dirs and len(parent) >= 4:
                        path_names.append(parent)
            # Split camel-case folder/executable names (MyAppLauncher -> My App Launcher)
            # and provide a compact suffix alias (Microsoft VS Code -> VSCode). These are
            # derived directly from config paths and remain tied to their original config key.
            for path_name in path_names:
                aliases.append(path_name)
                spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", path_name)
                spaced = re.sub(r"(?<=[A-Z])(?=[A-Z][a-z])", " ", spaced)
                aliases.append(spaced)
                parts_name = normalize(spaced).split()
                if len(parts_name) >= 2:
                    aliases.append(" ".join(parts_name[-2:]))
                    aliases.append("".join(parts_name[-2:]))
                if len(parts_name) >= 3:
                    aliases.append(" ".join(parts_name[-3:]))
        for alias in aliases:
            normalized_alias = normalize(alias)
            key = (normalized_alias, config_alias)
            if normalized_alias and key not in seen:
                entries.append((normalized_alias, config_alias, configured_path))
                seen.add(key)
    return entries


def find_application_match(command: str, applications: dict[str, Any]):
    """Match an allowlisted application from config.json; no separate opening list."""
    action_prefixes = (
        "открой мне приложение ", "открой приложение ", "запусти приложение ",
        "открой мне программу ", "открой программу ", "запусти программу ",
        "открой мне ", "открой ", "запусти ", "включи ",
    )
    tail = None
    for prefix in action_prefixes:
        if command.startswith(prefix):
            tail = command[len(prefix):].strip()
            break
    if tail is None:
        return None, False

    entries = _configured_app_alias_entries(applications)
    exact_hits = [
        (alias, config_alias, path)
        for alias, config_alias, path in entries
        if re.search(rf"(?<!\w){re.escape(alias)}(?!\w)", tail)
    ]
    if exact_hits:
        targets: dict[str, list[tuple[str, str]]] = {}
        for alias, config_alias, path in exact_hits:
            targets.setdefault(path, []).append((alias, config_alias))
        if len(targets) == 1:
            # Return a real config.json key, choosing its clearest/most descriptive synonym
            # when multiple aliases point to the same executable.
            matched_values = next(iter(targets.values()))
            return max((config_alias for _, config_alias in matched_values), key=lambda item: len(normalize(item))), False
        return None, True

    # Fuzzy matching is only used for sufficiently long, one-word names and must be unique.
    tokens = tail.split()
    best_by_target: dict[str, tuple[float, str]] = {}
    for alias, config_alias, path in entries:
        if len(alias.split()) != 1 or len(alias) < 5:
            continue
        score = max((difflib.SequenceMatcher(None, token, alias).ratio() for token in tokens), default=0.0)
        if score >= 0.86:
            previous = best_by_target.get(path)
            candidate = (score, config_alias)
            if previous is None or candidate[0] > previous[0] or (
                candidate[0] == previous[0] and len(normalize(candidate[1])) > len(normalize(previous[1]))
            ):
                best_by_target[path] = candidate
    scored = sorted(((score, config_alias, path) for path, (score, config_alias) in best_by_target.items()), reverse=True)
    if scored and (len(scored) == 1 or scored[0][0] - scored[1][0] >= 0.10):
        return scored[0][1], False
    if scored:
        return None, True
    return None, False


def make_recognizer(model: Model) -> KaldiRecognizer:
    return KaldiRecognizer(model, SAMPLE_RATE)


def result_text(result_json: str) -> str:
    try:
        return normalize(json.loads(result_json).get("text", ""))
    except (json.JSONDecodeError, AttributeError):
        return ""


def partial_result_text(result_json: str) -> str:
    """Read Vosk's `partial` field; final results use `text` instead."""
    try:
        return normalize(json.loads(result_json).get("partial", ""))
    except (json.JSONDecodeError, AttributeError):
        return ""


def find_wake_word(text: str, wake_words: set[str]) -> int | None:
    tokens = normalize(text).split()
    for index, token in enumerate(tokens):
        if token in wake_words:
            return index
    return None


def clean_command_after_wake(text: str, wake_words: set[str]) -> str:
    tokens = normalize(text).split()
    index = find_wake_word(text, wake_words)
    if index is None:
        return ""
    return " ".join(tokens[index + 1 :]).strip()


def _is_cancel_utterance(text: str) -> bool:
    normalized_text = normalize(text)
    tokens = normalized_text.split()
    if not tokens:
        return False
    cancel_words = {"отмена", "отмени", "отменить", "прекрати"}
    if len(tokens) == 1 and tokens[0] in cancel_words:
        return True
    all_wake_words = set().union(*(active_wake_words(pack) for pack in ("Jarvis", "Eva")))
    return bool(tokens[-1] in cancel_words and any(token in all_wake_words for token in tokens[:-1]))


def _voice_confirmation_action(text: str) -> str | None:
    """Return continue/cancel for the protocol's no-wake-word confirmation mode."""
    candidate = normalize_command(text)
    candidate = strip_active_wake_prefix(candidate)
    candidate = re.sub(r"^(?:пожалуйста|ну|ладно)[\s,.-]+", "", candidate).strip()
    if not candidate:
        return None
    tokens = candidate.split()
    cancel_words = {"отмена", "отмени", "отменить", "прекрати"}
    if tokens[-1] in cancel_words and (len(tokens) == 1 or _is_cancel_utterance(text)):
        return "cancel"
    continue_words = {
        "продолжай", "продолжи", "продолжить", "продолжайте",
        "дальше", "далее", "вперед", "вперёд",
    }
    if candidate in continue_words:
        return "continue"
    # Accept brief ASR additions such as «продолжай, Джарвис», but not «не продолжай».
    if tokens and tokens[0] in continue_words and len(tokens) <= 3:
        return "continue"
    return None


def _wait_for_voice_confirmation(prompt: str) -> str:
    """Play clip 7 and listen locally until the user says «Продолжай» or «Отмена»."""
    model = CANCEL_VOICE_MODEL
    clear_audio_queue()
    helper_response(
        f"Жду подтверждения. {prompt}",
        sound_file="confirmation",
        speech_text="Жду подтверждения.",
    )
    clear_audio_queue()
    if model is None:
        print("[Подтверждение] Нет активной модели Vosk; безопасно отменяю протокол.")
        return "cancel"

    recognizer = make_recognizer(model)
    print(f"[Подтверждение] {prompt}")
    print("[Подтверждение] Скажи «Продолжай» / «Продолжить» для следующего этапа или «Отмена» для остановки. Слово активации не нужно.")
    while True:
        try:
            chunk = AUDIO_QUEUE.get(timeout=0.2)
        except queue.Empty:
            continue
        try:
            if recognizer.AcceptWaveform(chunk):
                heard = result_text(recognizer.Result())
            else:
                heard = partial_result_text(recognizer.PartialResult())
            action = _voice_confirmation_action(heard)
            if action:
                clear_audio_queue()
                print(f"[Подтверждение] Распознано: {heard!r} → {action}.")
                return action
        except Exception as exc:
            print(f"[Подтверждение] Ошибка распознавания; продолжаю слушать: {exc}")


def _wait_for_voice_cancel(seconds: float) -> bool:
    """Listen to the existing in-memory microphone queue while a GUI protocol is waiting."""
    model = CANCEL_VOICE_MODEL
    if model is None:
        time.sleep(max(0.0, seconds))
        return False
    deadline = time.monotonic() + max(0.0, seconds)
    recognizer = make_recognizer(model)
    while time.monotonic() < deadline:
        remaining = deadline - time.monotonic()
        try:
            chunk = AUDIO_QUEUE.get(timeout=min(0.2, max(0.01, remaining)))
        except queue.Empty:
            continue
        try:
            if recognizer.AcceptWaveform(chunk):
                heard = result_text(recognizer.Result())
                if _is_cancel_utterance(heard):
                    clear_audio_queue()
                    print(f"[Отмена] Распознана команда отмены: {heard}")
                    return True
            else:
                heard = partial_result_text(recognizer.PartialResult())
                if _is_cancel_utterance(heard):
                    clear_audio_queue()
                    print(f"[Отмена] Распознана команда отмены: {heard}")
                    return True
        except Exception as exc:
            print(f"[Отмена] Ошибка распознавания отмены (ожидание продолжается): {exc}")
    return False


def _search_cancel_listener(stop_event: threading.Event, cancel_event: threading.Event) -> None:
    """Consume microphone audio while a recursive search runs and listen only for cancellation."""
    model = CANCEL_VOICE_MODEL
    if model is None:
        print("[Поиск] Нет модели распознавания для голосовой отмены.")
        return
    recognizer = make_recognizer(model)
    last_logged = ""
    while not stop_event.is_set() and not cancel_event.is_set():
        try:
            chunk = AUDIO_QUEUE.get(timeout=0.1)
        except queue.Empty:
            continue
        try:
            if recognizer.AcceptWaveform(chunk):
                heard = result_text(recognizer.Result())
            else:
                heard = partial_result_text(recognizer.PartialResult())
            if heard and _is_cancel_utterance(heard):
                cancel_event.set()
                if heard != last_logged:
                    print(f"[Поиск] Получена голосовая отмена: {heard!r}")
                    last_logged = heard
                return
        except Exception as exc:
            print(f"[Поиск] Не удалось проверить команду отмены: {exc}")


def _check_search_cancel() -> None:
    event = SEARCH_CANCEL_EVENT
    if event is not None and event.is_set():
        raise SearchCancelled("Поиск отменён голосовой командой.")


@contextmanager
def _cancellable_search():
    """Run search with a separate local Vosk consumer for «Джарвис, отмена» / «Ева, отмена»."""
    global SEARCH_CANCEL_EVENT
    clear_audio_queue()
    stop_event = threading.Event()
    cancel_event = threading.Event()
    SEARCH_CANCEL_EVENT = cancel_event
    listener = threading.Thread(
        target=_search_cancel_listener,
        args=(stop_event, cancel_event),
        name="helperSearchCancelListener",
        daemon=True,
    )
    listener.start()
    try:
        yield
        _check_search_cancel()
    finally:
        stop_event.set()
        listener.join(timeout=1.0)
        SEARCH_CANCEL_EVENT = None
        clear_audio_queue()


def configured_folders(config: dict[str, Any], report_unavailable: bool = True) -> list[dict[str, Any]]:
    """Return currently available roots, resolving relative paths from the project folder.

    Roots are recalculated before every command so disks mounted after Windows startup become available.
    """
    roots: list[dict[str, Any]] = []
    for item in config["folders"]:
        try:
            name = str(item["name"])
            path = expand_path(str(item["path"]))
            if not path.is_absolute():
                path = BASE_DIR / path
            aliases = [normalize(str(alias)) for alias in item.get("aliases", [])]
        except (KeyError, TypeError):
            print(f"[Настройки] Пропускаю некорректную запись папки: {item!r}")
            continue

        if not path.exists() or not path.is_dir():
            if report_unavailable:
                print(f"[Настройки] Папка сейчас недоступна: {name} — {path} (перепроверю перед следующей командой)")
            continue
        try:
            resolved = path.resolve(strict=True)
        except OSError:
            continue
        roots.append({"name": name, "path": resolved, "aliases": aliases})
    return roots


def match_configured_root_folder(target: str, roots: list[dict[str, Any]]) -> tuple[dict[str, Any] | None, bool]:
    """Match a configured search root by its name or config.json aliases."""
    normalized_target = normalize_command(target).strip()
    for prefix in ("папку ", "папка ", "каталог ", "папке ", "каталоге "):
        if normalized_target.startswith(prefix):
            normalized_target = normalized_target[len(prefix):].strip()
            break
    if not normalized_target:
        return None, False
    query_forms = {normalized_target, canonicalize_number_words(normalized_target)}
    matches: dict[str, dict[str, Any]] = {}
    for root in roots:
        aliases = [str(root.get("name", "")), *[str(a) for a in root.get("aliases", [])]]
        for alias in aliases:
            normalized_alias = normalize_command(alias)
            if not normalized_alias:
                continue
            alias_forms = {normalized_alias, canonicalize_number_words(normalized_alias)}
            if query_forms & alias_forms:
                matches[str(root["path"]).casefold()] = root
                break
    if len(matches) == 1:
        return next(iter(matches.values())), False
    if len(matches) > 1:
        return None, True
    return None, False


def _open_configured_root_if_match(
    target: str,
    roots: list[dict[str, Any]],
    folder_definitions: list[dict[str, Any]] | None = None,
) -> bool:
    root, ambiguous = match_configured_root_folder(target, roots)
    if ambiguous:
        candidates = ", ".join(str(item.get("name", "папка")) for item in roots if normalize_command(str(item.get("name", ""))) == normalize_command(target))
        message = "Имя совпадает с несколькими разрешёнными папками. Уточни название."
        print(f"[Папки] Неоднозначный корень {target!r}; кандидаты: {candidates or 'несколько совпадений'}")
        helper_response(message, sound_file="error")
        return True
    if root is None:
        # If an alias belongs to a configured root that is unavailable right now, do not
        # accidentally recurse through every other root looking for that root's name.
        wanted = {normalize_command(target), canonicalize_number_words(normalize_command(target))}
        for definition in folder_definitions or []:
            if not isinstance(definition, dict):
                continue
            variants = [str(definition.get("name", "")), *[str(a) for a in definition.get("aliases", [])]]
            forms = set()
            for value in variants:
                value_norm = normalize_command(value)
                if value_norm:
                    forms.add(value_norm)
                    forms.add(canonicalize_number_words(value_norm))
            if wanted & forms:
                name = str(definition.get("name", target))
                path = expand_path(str(definition.get("path", "")))
                print(f"[Папки] Корень из data\\helper\\search.json «{name}» сейчас недоступен: {path}")
                helper_response(f"Папка «{name}» сейчас недоступна. Проверь путь в data\\helper\\search.json или подключи диск.", sound_file="error")
                return True
        return False
    root_path = Path(root["path"])
    print(f"[Папки] Совпало с корнем из config.json: {root.get('name')} -> {root_path}")
    open_path(root_path, "folder")
    return True


def get_scope_and_query(query: str, roots: list[dict[str, Any]]) -> tuple[str, list[dict[str, Any]]]:
    """Detect a configured search scope at the end of a spoken query."""
    normalized_query = normalize(query)
    candidates: list[tuple[int, int, str, dict[str, Any]]] = []
    scope_markers = r"(?:в|во|из|с|со|на|по)"
    optional_container = r"(?:(?:папк(?:е|у|а|и|ах)|каталог(?:е|у|ах|а)?|директори(?:и|ю|ях)|диск(?:е|а|у)?|флешк(?:е|у|а|и))\s+)?"
    for root in roots:
        aliases = list(root.get("aliases", [])) + [normalize(str(root.get("name", "")))]
        # Include common declensions for a friendly voice request (e.g. "в данных").
        expanded: set[str] = set()
        for alias in aliases:
            alias = normalize(str(alias))
            if not alias:
                continue
            expanded.add(alias)
            if alias.endswith("ые"):
                expanded.add(alias[:-2] + "ых")
            if alias.endswith("ие"):
                expanded.add(alias[:-2] + "их")
            if alias.endswith("а"):
                expanded.add(alias[:-1] + "е")
            if alias.endswith("ка"):
                expanded.add(alias[:-2] + "ке")
                expanded.add(alias[:-2] + "ку")
        for alias in expanded:
            # Accept both "файл на флешке" and a query that starts with a scope,
            # such as "на флешке", to ensure the search is actually root-scoped.
            pattern = rf"(?:^|\s+){scope_markers}\s+{optional_container}{re.escape(alias)}$"
            match = re.search(pattern, normalized_query)
            if match:
                candidates.append((len(alias), match.start(), match.group(0), root))
    if not candidates:
        return normalized_query, roots
    # Prefer the most specific alias; ties prefer the alias appearing latest in text.
    _, start_pos, suffix, selected_root = max(candidates, key=lambda item: (item[0], item[1]))
    remaining = (normalized_query[:start_pos] + " " + normalized_query[start_pos + len(suffix):]).strip()
    remaining = re.sub(r"\s+", " ", remaining).strip()
    return remaining, [selected_root]


LATIN_DIGRAPHS_TO_RUSSIAN = (
    # Common English spellings that are closer to the way a Russian speaker pronounces them.
    ("tch", "ч"), ("sch", "ш"), ("sh", "ш"), ("ch", "ч"),
    ("ph", "ф"), ("th", "т"), ("ck", "к"), ("qu", "кв"),
    ("tion", "шн"), ("ee", "и"), ("ea", "и"), ("oo", "у"),
    ("ou", "ау"), ("ow", "ау"), ("ya", "я"), ("yu", "ю"), ("yo", "ё"),
)
LATIN_LETTERS_TO_RUSSIAN = {
    "a": "а", "b": "б", "c": "к", "d": "д", "e": "е", "f": "ф",
    "g": "г", "h": "х", "i": "и", "j": "дж", "k": "к", "l": "л",
    "m": "м", "n": "н", "o": "о", "p": "п", "q": "к", "r": "р",
    "s": "с", "t": "т", "u": "у", "v": "в", "w": "в", "x": "кс",
    "y": "й", "z": "з",
}


def latin_name_as_russian(text: str) -> str:
    """Make a loose Cyrillic pronunciation of an English name for Russian ASR matching.

    This is only a search aid, not a general-purpose transliterator. The original name
    remains unchanged on disk and will be shown in the result list.
    """
    text = normalize(text)
    if not re.search(r"[a-z]", text):
        return text

    output: list[str] = []
    index = 0
    while index < len(text):
        matched = False
        for latin, cyrillic in LATIN_DIGRAPHS_TO_RUSSIAN:
            if text.startswith(latin, index):
                output.append(cyrillic)
                index += len(latin)
                matched = True
                break
        if matched:
            continue
        char = text[index]
        output.append(LATIN_LETTERS_TO_RUSSIAN.get(char, char))
        index += 1

    result = normalize("".join(output))
    # English names often end in -y, which Russian speakers usually pronounce as -и.
    variants = [result]
    if result.endswith("й"):
        variants.append(result[:-1] + "и")
    # `j` can be spoken either as /дж/ (literal) or simplified when Russian ASR hears the name.
    if "дж" in result:
        variants.append(result.replace("дж", "ж"))
    return variants[0] if len(variants) == 1 else max(variants, key=lambda item: item == normalize(text))


def _compact_for_match(text: str) -> str:
    """Remove spaces and punctuation for spoken names such as 'grid battle'."""
    return re.sub(r"[^\w]", "", normalize(text), flags=re.UNICODE)


def _basic_filename_match_score(query: str, candidate: str) -> float:
    """Score a name conservatively; avoid matching on tiny substrings like 'с'."""
    q = canonicalize_number_words(query).strip(" .")
    name = canonicalize_number_words(candidate).strip(" .")
    if not q or not name:
        return 0.0

    q_compact = _compact_for_match(q)
    name_compact = _compact_for_match(name)
    if not q_compact or not name_compact:
        return 0.0

    # Literal or pronunciation-equivalent full-name match.
    if q == name or q_compact == name_compact:
        return 1.0

    # Exact complete word within a compound folder name is useful, but must rank
    # below a standalone exact match (e.g. Android should outrank com.android.*).
    name_tokens = [token for token in re.split(r"[^\w]+", name) if token]
    q_tokens = [token for token in re.split(r"[^\w]+", q) if token]
    if q in name_tokens or (len(q_tokens) > 1 and all(token in name_tokens for token in q_tokens)):
        return 0.94

    # Compare compact forms to handle ASR splitting one English name into words:
    # 'диск орды' -> 'дискорд', 'грид батл' -> 'гридбаттле'.
    whole_ratio = difflib.SequenceMatcher(None, q_compact, name_compact).ratio()

    # Token similarity is allowed only for meaningful words. Short common words
    # such as 'с', 'в', 'на' must never make an unrelated folder look relevant.
    token_ratios: list[float] = []
    for token in name_tokens:
        token_compact = _compact_for_match(token)
        if len(token_compact) < 4 or len(q_compact) < 4:
            continue
        token_ratios.append(difflib.SequenceMatcher(None, q_compact, token_compact).ratio())

    best_token_ratio = max(token_ratios, default=0.0)
    # Whole compound match is usually more useful than similarity to one component.
    score = max(whole_ratio, best_token_ratio * 0.98)
    return score


def _filename_match_score(query: str, candidate: str) -> float:
    """Match names, including common Russian pronunciations of Latin folder names."""
    q = normalize(query).strip(" .")
    name = normalize(candidate).strip(" .")
    if not q or not name:
        return 0.0

    # First score the whole basename. A standalone `Android` should outrank
    # package folders such as `com.google.android.gms`.
    whole_variants = {name}
    russian_pronunciation = latin_name_as_russian(name)
    if russian_pronunciation:
        whole_variants.add(russian_pronunciation)
        if russian_pronunciation.endswith("й"):
            whole_variants.add(russian_pronunciation[:-1] + "и")
        if "дж" in russian_pronunciation:
            whole_variants.add(russian_pronunciation.replace("дж", "ж"))

    best = max((_basic_filename_match_score(q, variant) for variant in whole_variants), default=0.0)

    # Component words can help find compound names, but cap their score below a
    # standalone complete-name match. This prevents Android from tying with every
    # nested `com.android.*` package directory.
    tokens = [token for token in re.split(r"[^\w]+", name) if token]
    for token in tokens:
        token_variants = {token, latin_name_as_russian(token)}
        token_pronunciation = latin_name_as_russian(token)
        if token_pronunciation.endswith("й"):
            token_variants.add(token_pronunciation[:-1] + "и")
        if "дж" in token_pronunciation:
            token_variants.add(token_pronunciation.replace("дж", "ж"))
        token_score = max((_basic_filename_match_score(q, value) for value in token_variants), default=0.0)
        best = max(best, min(token_score, 0.90))

    return best


def _root_cache_key(root: Path, kind: str) -> str:
    return f"{str(root.resolve()).casefold()}|{kind}"


def _index_root(root: Path, kind: str, per_root_scan_limit: int = 100_000) -> list[Path]:
    """Lazily index one approved root and one item kind, then reuse briefly."""
    cache_key = _root_cache_key(root, kind)
    now = time.monotonic()
    cached = SEARCH_INDEX_CACHE.get(cache_key)
    if cached and now - cached["created"] < SEARCH_INDEX_TTL_SECONDS:
        print(f"[Поиск] Индекс уже готов: {root} ({len(cached['items'])} элементов)")
        return cached["items"]

    began = time.perf_counter()
    items: list[Path] = []
    visited = 0
    root_resolved = root.resolve()
    try:
        # Top-down traversal, no following symlinks. Check a candidate's resolved path
        # only when opening a match, avoiding expensive resolve() calls for every entry.
        for current, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
            _check_search_cancel()
            visited += 1  # Count traversed directories as well as candidate entries.
            dirnames[:] = [d for d in dirnames if d.lower() not in IGNORED_DIRS and not os.path.islink(os.path.join(current, d))]
            names = dirnames if kind == "folder" else filenames
            for name in names:
                if (visited & 127) == 0:
                    _check_search_cancel()
                visited += 1
                if visited > per_root_scan_limit:
                    print(f"[Поиск] Достигнут лимит индекса ({per_root_scan_limit}) для {root}")
                    break
                path = Path(current) / name
                try:
                    if path.is_symlink():
                        continue
                except OSError:
                    continue
                items.append(path)
            if visited > per_root_scan_limit:
                break
    except (PermissionError, OSError) as exc:
        print(f"[Поиск] Часть каталога недоступна {root}: {exc}")

    SEARCH_INDEX_CACHE[cache_key] = {"created": time.monotonic(), "items": items}
    elapsed = time.perf_counter() - began
    print(f"[Поиск] Индекс построен: {root}; элементов {len(items)}; время {elapsed:.2f} с")
    return items


def _score_exact_candidates(query: str, paths: list[Path], kind: str) -> list[Path]:
    exact: list[Path] = []
    for path in paths:
        _check_search_cancel()
        basename = path.stem if kind == "file" else path.name
        if _filename_match_score(query, basename) >= 0.995:
            exact.append(path)
    return exact


def search_items(
    query: str,
    kind: str,
    roots: list[dict[str, Any]],
    per_root_scan_limit: int = 100_000,
    allowed_extensions: set[str] | None = None,
) -> list[Path]:
    """Search only scoped roots; fast-path exact top-level hits and cache recursive indexes."""
    query = normalize(query).strip(" .")
    if not query:
        return []

    compact_query = _compact_for_match(canonicalize_number_words(query))
    if len(compact_query) <= 3:
        minimum_score = 0.94
    elif len(compact_query) <= 5:
        minimum_score = 0.86
    elif len(compact_query) <= 7:
        minimum_score = 0.85
    else:
        minimum_score = 0.84

    roots_label = ", ".join(f"{r['name']} ({r['path']})" for r in roots)
    print(f"[Поиск] Ищу {('файлы' if kind == 'file' else 'папки')} только в: {roots_label}")

    # The common case (a file placed directly in the requested folder) should not
    # require a recursive walk of all subfolders. Check only the selected root level first.
    top_level: list[Path] = []
    for root_info in roots:
        root: Path = root_info["path"]
        try:
            for entry in root.iterdir():
                _check_search_cancel()
                try:
                    if entry.is_symlink():
                        continue
                    if kind == "file" and entry.is_file():
                        if allowed_extensions is None or entry.suffix.lower() in allowed_extensions:
                            top_level.append(entry)
                    elif kind == "folder" and entry.is_dir() and entry.name.lower() not in IGNORED_DIRS:
                        top_level.append(entry)
                except OSError:
                    continue
        except (PermissionError, OSError) as exc:
            print(f"[Поиск] Не удалось прочитать верхний уровень {root}: {exc}")

    top_exact = _score_exact_candidates(query, top_level, kind)
    if top_exact:
        print(f"[Поиск] Точное совпадение на верхнем уровне: {len(top_exact)}; рекурсивный поиск не требуется")
        return top_exact[:8]

    # A strong fuzzy hit directly inside the chosen root is also useful to return
    # immediately; this covers speech-split English names such as "грид батл".
    top_scored = []
    for path in top_level:
        _check_search_cancel()
        basename = path.stem if kind == "file" else path.name
        score = _filename_match_score(query, basename)
        if score >= minimum_score:
            top_scored.append((score, path))
    if top_scored:
        top_scored.sort(key=lambda item: (-item[0], len(item[1].name), str(item[1]).casefold()))
        top_best = top_scored[0][0]
        top_near = [path for score, path in top_scored if score >= top_best - 0.015]
        if top_best >= max(minimum_score, 0.88):
            print(f"[Поиск] Сильное совпадение на верхнем уровне: {len(top_near)}; рекурсивный поиск не требуется")
            return top_near[:8]

    found: list[tuple[float, Path]] = []
    for root_info in roots:
        root: Path = root_info["path"]
        items = _index_root(root, kind, per_root_scan_limit)
        root_resolved = root.resolve()
        for path in items:
            _check_search_cancel()
            # Since index ignores symlinks and starts at a validated root, resolve only
            # the final candidate match to enforce the approved-root boundary.
            if kind == "file" and allowed_extensions is not None and path.suffix.lower() not in allowed_extensions:
                continue
            basename = path.stem if kind == "file" else path.name
            score = _filename_match_score(query, normalize(basename))
            if score < minimum_score:
                continue
            try:
                resolved = path.resolve(strict=True)
                if not resolved.is_relative_to(root_resolved):
                    continue
                if kind == "file" and not resolved.is_file():
                    continue
                if kind == "folder" and not resolved.is_dir():
                    continue
            except (OSError, RuntimeError):
                continue
            found.append((score, path))

    unique: dict[str, tuple[float, Path]] = {}
    for score, path in found:
        _check_search_cancel()
        key = str(path.resolve()).casefold()
        if key not in unique or score > unique[key][0]:
            unique[key] = (score, path)
    if not unique:
        return []

    ranked = sorted(unique.values(), key=lambda item: (-item[0], len(item[1].name), str(item[1]).casefold()))
    best_score = ranked[0][0]
    near_best = [item for item in ranked if item[0] >= best_score - 0.015]
    return [path for _, path in near_best[:8]]


def open_path(path: Path, kind: str) -> None:
    try:
        if kind == "file" and path.suffix.lower() in BLOCKED_EXTENSIONS:
            print(f"[Открытие] Запрещённый для голосового запуска тип файла: {path}")
            helper_response("Не удалось открыть, сэр", sound_file="open_failed")
            return
        # Verify the resolved result remains within one configured root before opening.
        # The search layer already enforces this; this second check protects stale index entries.
        allowed = any(path.resolve(strict=True).is_relative_to(root["path"].resolve()) for root in CURRENT_ROOTS)
        if not allowed:
            print(f"[Открытие] Путь вне разрешённых папок: {path}")
            helper_response("Не удалось открыть, сэр", sound_file="open_failed")
            return
        # os.startfile uses Windows file associations; no shell command is constructed.
        os.startfile(str(path))  # type: ignore[attr-defined]
        print(f"[Открытие] Успешно: {path}")
        if kind == "folder":
            helper_response("Открыл папку, сэр", sound_file="opened_folder")
        else:
            helper_response("Открыл файл.", sound_file="opened_file", speech_text="Открыл файл.")
    except OSError as exc:
        print(f"[Открытие] Не удалось открыть {path}: {exc}")
        helper_response("Не удалось открыть, сэр", sound_file="open_failed")


def _open_admin_console() -> None:
    """Launch cmd.exe elevated using the normal Windows UAC consent prompt."""
    if os.name != "nt":
        raise OSError("Консоль администратора поддерживается только в Windows.")
    windir = os.environ.get("WINDIR", r"C:\Windows")
    cmd_path = str(Path(windir) / "System32" / "cmd.exe")
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    shell_execute = shell32.ShellExecuteW
    shell_execute.argtypes = [
        wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR,
        wintypes.LPCWSTR, wintypes.LPCWSTR, ctypes.c_int,
    ]
    shell_execute.restype = ctypes.c_void_p
    result = shell_execute(None, "runas", cmd_path, None, None, 1)
    # ShellExecute returns an integer <= 32 on failure (including a dismissed UAC prompt).
    if not result or int(result) <= 32:
        raise OSError("Windows не запустил консоль администратора; возможно, запрос UAC был отменён.")


def open_application(alias: str, raw_path: str) -> None:
    """Open only the exact application path configured by the user in config.json."""
    raw_path = str(raw_path or "").strip()
    normalized_alias = normalize(alias)
    admin_console_aliases = {"консоль администратора", "консоль админа"}

    if not raw_path and normalized_alias in admin_console_aliases:
        try:
            _open_admin_console()
            print("[Приложения] Запущена консоль администратора через стандартный UAC Windows.")
            helper_response(
                "Запускаю консоль администратора. Подтверди запрос контроля учётных записей Windows.",
                sound_file="open",
                speech_text="Запускаю консоль администратора.",
            )
        except OSError as exc:
            print(f"[Приложения] Не удалось запустить консоль администратора: {exc}")
            helper_response("Не удалось открыть консоль администратора.", sound_file="error")
        return

    if not raw_path:
        print(f"[Приложения] Для {alias!r} не задан путь в data\\helper\\applications.json.")
        helper_response("Для этого приложения не указан путь в data\\helper\\applications.json.", sound_file="error")
        return

    if raw_path.startswith("app:"):
        print(f"[Приложения] Устаревшая запись {raw_path!r}: укажи реальный путь в data\\helper\\applications.json.")
        helper_response("Укажи реальный путь приложения в data\\helper\\applications.json.", sound_file="error")
        return

    telegram_aliases = {"telegram", "telegram desktop", "телеграм", "телеграмм", "телега"}
    try:
        path = expand_path(raw_path)
        is_telegram_app = normalized_alias in telegram_aliases or path.name.casefold() == "telegram.exe"
        telegram_was_maximized = _telegram_window_is_maximized(_find_telegram_window()) if is_telegram_app else False

        if not path.exists():
            print(f"[Приложения] Не найден путь для {alias}: {path}")
            helper_response("Не удалось открыть приложение: путь из data\\helper\\applications.json не найден.", sound_file="error")
            return
        if path.is_dir():
            print(f"[Приложения] В data\\helper\\applications.json указан каталог вместо исполняемого файла: {path}")
            helper_response("В data\\helper\\applications.json у приложения указан каталог, а не файл запуска.", sound_file="error")
            return

        suffix = path.suffix.lower()
        if suffix in {".lnk", ".url"}:
            # Let Windows resolve a shortcut via the registered shell handler.
            os.startfile(str(path))  # type: ignore[attr-defined]
        elif suffix in {".bat", ".cmd"}:
            # Do not run shell scripts as an ordinary application alias.
            print(f"[Приложения] Голосовой запуск BAT/CMD запрещён: {path}")
            helper_response("Голосовой запуск BAT и CMD файлов запрещён.", sound_file="error")
            return
        else:
            subprocess.Popen([str(path)], shell=False, cwd=str(path.parent))
        if is_telegram_app:
            _preserve_telegram_maximized_state(telegram_was_maximized)
        print(f"[Приложения] Запущено по data\\helper\\applications.json: {alias} -> {path}")
        helper_response(f"Запускаю {alias}.", sound_file="open")
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"[Приложения] Не удалось запустить {alias}: {exc}")
        helper_response("Не удалось открыть приложение.", sound_file="error")


# Windows window-management helpers: WM_CLOSE asks an application to close normally.
# This does NOT terminate processes forcibly and allows save dialogs to appear.
WM_CLOSE = 0x0010

def _process_image_path(pid: int) -> str:
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(32768)
        size = wintypes.DWORD(len(buf))
        if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return buf.value
        return ""
    finally:
        kernel32.CloseHandle(handle)


def enumerate_visible_windows() -> list[dict[str, Any]]:
    """Collect visible titled windows without using taskkill or terminating processes."""
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user32.EnumWindows.argtypes = [callback_type, wintypes.LPARAM]
    user32.EnumWindows.restype = wintypes.BOOL
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    user32.GetWindowTextLengthW.restype = ctypes.c_int
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowTextW.restype = ctypes.c_int
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD

    windows: list[dict[str, Any]] = []
    user32.EnumChildWindows.argtypes = [wintypes.HWND, callback_type, wintypes.LPARAM]
    user32.EnumChildWindows.restype = wintypes.BOOL

    def read_window_text(hwnd: Any) -> str:
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return ""
        buffer = ctypes.create_unicode_buffer(min(length + 1, 4096))
        user32.GetWindowTextW(hwnd, buffer, len(buffer))
        return buffer.value.strip()

    def callback(hwnd, lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        title = read_window_text(hwnd)
        if not title:
            return True
        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        image_path = _process_image_path(pid.value) if pid.value else ""
        image_name = Path(image_path).name.casefold()
        child_titles: list[str] = []

        # CAD programs can show drawing tabs as child controls while the main title
        # contains only "nanoCAD 26". Record child captions for diagnostics, but do
        # not treat them as safely closable files unless they are the active caption:
        # Ctrl+F4 always closes the active drawing, not an arbitrary inactive tab.
        if image_name in {"ncad.exe", "nanocad.exe", "nanocad26.exe", "acad.exe", "acadlt.exe"}:
            def child_callback(child_hwnd, child_lparam):
                child_title = read_window_text(child_hwnd)
                if child_title and child_title.casefold() != title.casefold() and child_title not in child_titles:
                    child_titles.append(child_title)
                return True

            child_callback_ref = callback_type(child_callback)
            user32.EnumChildWindows(hwnd, child_callback_ref, 0)

        windows.append({
            "hwnd": hwnd,
            "title": title,
            "pid": pid.value,
            "image_path": image_path,
            "child_titles": child_titles,
        })
        return True

    callback_ref = callback_type(callback)
    user32.EnumWindows(callback_ref, 0)
    return windows



# Browser names whose tabs can be inspected through Windows UI Automation.
# This is an on-demand operation: no browser polling runs in the background.
BROWSER_PROCESS_LABELS = {
    "msedge.exe": "Microsoft Edge",
    "chrome.exe": "Google Chrome",
    "opera.exe": "Opera / Opera GX",
    "opera_gx.exe": "Opera GX",
    "firefox.exe": "Mozilla Firefox",
    "brave.exe": "Brave",
    "vivaldi.exe": "Vivaldi",
}
# These are exact command intents. They are handled only while a YouTube page is
# the foreground browser tab, so words like "пауза" never become file searches.
YOUTUBE_PLAYER_COMMANDS: dict[str, tuple[str, ...]] = {
    # Opera GX's own floating Video Popout is triggered by a local extension
    # shortcut (Ctrl+Shift+Y), not YouTube's I/miniplayer shortcut.
    "opera_pip": (
        "всплывающее окно", "открой всплывающее окно", "картинка в картинке",
        "режим картинка в картинке", "видео поверх окон", "открой видео поверх окон",
        "поп аут", "попаут",
    ),
    "next": (
        "следующее видео", "следующий ролик", "следующий видос", "следующее",
        "следующий видеоролик",
    ),
    # Both spoken intents deliberately send K, matching YouTube's toggle shortcut.
    "toggle_playback": (
        "пауза", "на паузу", "поставь на паузу", "поставь видео на паузу",
        "останови видео", "останови воспроизведение", "пуск", "воспроизведение",
        "запусти видео", "продолжи видео", "возобнови воспроизведение",
        "возобнови видео", "включи видео",
    ),
    "fullscreen": (
        "на полный экран", "полный экран", "на весь экран", "разверни видео",
        "полноэкранный режим",
    ),
}


def _browser_tab_controls(uia_window: Any) -> list[Any]:
    """Return browser chrome TabItem controls, avoiding page-content controls where possible."""
    controls: list[Any] = []
    try:
        tab_containers = uia_window.descendants(control_type="Tab")
    except Exception:
        tab_containers = []

    for container in tab_containers:
        try:
            children = container.children(control_type="TabItem")
        except Exception:
            children = []
        if not children:
            try:
                children = container.descendants(control_type="TabItem")
            except Exception:
                children = []
        controls.extend(children)

    # Some browser builds expose TabItem elements directly without a Tab parent.
    if not controls:
        try:
            controls = uia_window.descendants(control_type="TabItem")
        except Exception:
            controls = []

    # De-duplicate wrappers by UIA runtime identity or screen rectangle. Do not
    # collapse tabs merely because two tabs have the same title/AutomationId.
    unique: list[Any] = []
    seen: set[tuple[Any, ...]] = set()
    for control in controls:
        try:
            info = control.element_info
            runtime_id = getattr(info, "runtime_id", None)
            if runtime_id:
                key = ("runtime", tuple(runtime_id))
            else:
                rect = control.rectangle()
                key = ("rect", int(rect.left), int(rect.top), int(rect.right), int(rect.bottom))
        except Exception:
            key = ("object", id(control))
        if key not in seen:
            seen.add(key)
            unique.append(control)
    return unique


def _browser_tab_name(control: Any) -> str:
    try:
        name = str(control.window_text() or "").strip()
    except Exception:
        name = ""
    if not name:
        try:
            name = str(getattr(control.element_info, "name", "") or "").strip()
        except Exception:
            name = ""
    return name


def _browser_process_labels(config: dict[str, Any] | None = None) -> dict[str, str]:
    """Known browser process names plus any EXEs explicitly configured in Control Center."""
    labels = dict(BROWSER_PROCESS_LABELS)
    if not isinstance(config, dict):
        return labels
    configured = []
    default_exe = str(config.get("default_browser_exe", "") or "").strip().strip('"')
    if default_exe:
        configured.append((default_exe, "Браузер по умолчанию"))
    profiles = config.get("browser_profiles", [])
    if isinstance(profiles, list):
        for profile in profiles:
            if isinstance(profile, dict):
                path = str(profile.get("path", "") or "").strip().strip('"')
                name = str(profile.get("name", "браузер")).strip() or "браузер"
                if path:
                    configured.append((path, name))
    for raw_path, label in configured:
        process_name = ntpath.basename(os.path.expandvars(os.path.expanduser(raw_path)).replace("/", "\\")).casefold()
        if process_name.endswith(".exe"):
            labels.setdefault(process_name, label)
    return labels


def _site_host(value: str) -> str:
    """Return a normalized host from a saved URL or a browser address-bar value."""
    raw = str(value or "").strip().strip('"\'<>[](),;')
    if not raw:
        return ""
    if not re.match(r"^[a-z][a-z0-9+.-]*://", raw, re.IGNORECASE):
        raw = "https://" + raw
    try:
        host = (urllib.parse.urlsplit(raw).hostname or "").casefold().rstrip(".")
    except ValueError:
        return ""
    if host.startswith("www."):
        host = host[4:]
    return host


def _site_domain_matches(candidate: str, target_host: str) -> bool:
    host = _site_host(candidate)
    target = _site_host(target_host)
    return bool(host and target and (host == target or host.endswith("." + target)))


def _extract_browser_urls(value: str) -> list[str]:
    """Extract URLs/hostnames visible in browser accessibility metadata."""
    text_value = str(value or "").strip()
    if not text_value:
        return []
    # Match complete URLs and bare hostnames even when they are embedded in a
    # larger accessibility string (for example: "YouTube — https://youtube.com/").
    pattern = r"(?i)(?:https?://)?(?:www\.)?[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9-]+)+(?:[:][0-9]+)?(?:/[^\s\"'<>]*)?"
    found = re.findall(pattern, text_value)
    cleaned: list[str] = []
    for item in found:
        candidate = item.rstrip(".,;:!?)］】}")
        if candidate and candidate not in cleaned:
            cleaned.append(candidate)
    return cleaned


def _browser_control_strings(control: Any) -> list[str]:
    """Collect the useful textual properties of a UIA control without assuming a browser."""
    values: list[str] = []
    try:
        values.append(str(control.window_text() or ""))
    except Exception:
        pass
    try:
        values.append(str(getattr(control.element_info, "name", "") or ""))
    except Exception:
        pass
    try:
        properties = control.get_properties()
        for key in ("name", "help_text", "value", "item_status", "automation_id"):
            value = properties.get(key)
            if value not in (None, ""):
                values.append(str(value))
    except Exception:
        pass
    for getter_name in ("get_value",):
        try:
            value = getattr(control, getter_name)()
            if value not in (None, ""):
                values.append(str(value))
        except Exception:
            pass
    try:
        value = control.iface_value.CurrentValue
        if value not in (None, ""):
            values.append(str(value))
    except Exception:
        pass
    return values


def _browser_tab_metadata_matches(control: Any, target_host: str) -> str | None:
    """Return a URL only when the tab's own accessibility metadata exposes its host."""
    for value in _browser_control_strings(control):
        for candidate in _extract_browser_urls(value):
            if _site_domain_matches(candidate, target_host):
                return candidate
    return None


def _browser_tab_matches_site_name(control: Any, site_terms: list[str] | None = None) -> bool:
    """Fallback for browsers that expose a tab title but not its background URL."""
    tab_name = normalize_command(_browser_tab_name(control))
    if not tab_name:
        return False
    for term in site_terms or []:
        normalized_term = normalize_command(str(term))
        if not normalized_term:
            continue
        # Match a complete word/phrase in the title, never a loose substring
        # such as "art" inside "cartoon".
        padded_title = f" {tab_name} "
        padded_term = f" {normalized_term} "
        if padded_term in padded_title:
            return True
    return False


def _read_active_browser_url(uia_window: Any) -> tuple[str, bool]:
    """Return (URL, readable) for the active tab's address bar.

    An empty but readable address bar (for example a new tab) is not an error.
    """
    controls: list[Any] = []
    for control_type in ("Edit", "ComboBox"):
        try:
            controls.extend(uia_window.descendants(control_type=control_type))
        except Exception:
            pass

    candidates: list[tuple[int, Any]] = []
    seen: set[int] = set()
    for control in controls:
        if id(control) in seen:
            continue
        seen.add(id(control))
        score = 0
        try:
            info = control.element_info
            automation_id = str(getattr(info, "automation_id", "") or "").casefold()
            name = str(getattr(info, "name", "") or "").casefold()
            control_type = str(getattr(info, "control_type", "") or "").casefold()
            combined = automation_id + " " + name
            if any(token in combined for token in ("address", "urlbar", "omnibox", "location", "адрес")):
                score += 100
            if control_type == "edit":
                score += 10
        except Exception:
            pass
        candidates.append((score, control))

    address_bar_readable = False
    for score, control in sorted(candidates, key=lambda item: item[0], reverse=True):
        raw_values: list[str] = []
        value_readable = False
        try:
            value = control.get_value()
            value_readable = True
            if value not in (None, ""):
                raw_values.append(str(value))
        except Exception:
            pass
        try:
            value = control.iface_value.CurrentValue
            value_readable = True
            if value not in (None, ""):
                raw_values.append(str(value))
        except Exception:
            pass

        # A known address-bar automation id is enough to confirm that an empty
        # address is a valid, inspected state (not an inaccessible tab).
        if score >= 100 and value_readable:
            address_bar_readable = True

        for value in raw_values:
            urls = _extract_browser_urls(value)
            if urls:
                return urls[0], True

        # Some browsers expose the address as a control's accessible name/help text.
        for value in _browser_control_strings(control):
            urls = _extract_browser_urls(value)
            if urls:
                return urls[0], True

    return "", address_bar_readable


def _browser_tab_is_selected(control: Any) -> bool | None:
    try:
        return bool(control.is_selected())
    except Exception:
        pass
    try:
        return bool(control.iface_selection_item.CurrentIsSelected)
    except Exception:
        pass
    try:
        value = control.get_properties().get("is_selected")
        if value is not None:
            return bool(value)
    except Exception:
        pass
    return None


def _select_browser_tab(control: Any) -> bool:
    try:
        control.select()
        return True
    except Exception:
        try:
            control.click_input()
            return True
        except Exception:
            return False


def _windows_default_browser_executable() -> str:
    """Resolve Windows' registered HTTPS handler when Control Center has no override."""
    if os.name != "nt":
        return ""
    try:
        import winreg
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\Shell\Associations\UrlAssociations\https\UserChoice",
        ) as key:
            prog_id = str(winreg.QueryValueEx(key, "ProgId")[0])
        command = ""
        for root, subkey in (
            (winreg.HKEY_CURRENT_USER, rf"Software\Classes\{prog_id}\shell\open\command"),
            (winreg.HKEY_CLASSES_ROOT, rf"{prog_id}\shell\open\command"),
        ):
            try:
                with winreg.OpenKey(root, subkey) as key:
                    command = str(winreg.QueryValueEx(key, None)[0])
                if command:
                    break
            except OSError:
                continue
        if not command:
            return ""
        match = re.match(r'^\s*"([^\"]+\.exe)"|^\s*([^\s]+\.exe)', command, re.IGNORECASE)
        executable = (match.group(1) or match.group(2)) if match else ""
        return os.path.expandvars(executable.strip()) if executable else ""
    except Exception:
        return ""


def _default_browser_executable_path(config: dict[str, Any]) -> str:
    """Use Control Center's configured default browser, then the Windows HTTPS default."""
    configured = browser_executable(config, "default")
    if configured:
        return configured
    return _windows_default_browser_executable()


def find_open_site_tabs(
    config: dict[str, Any] | None,
    site_url: str,
    site_terms: list[str] | None = None,
) -> tuple[list[dict[str, Any]], int, list[str]]:
    """Inspect the default browser's existing tabs without activating any of them.

    URL hosts are matched wherever the browser exposes them in tab accessibility
    metadata. The active tab's address bar is read once as an additional exact-URL
    source. If a browser does not expose a background tab URL, its title/aliases are
    used as a fallback; no tab is opened just to read its address.
    """
    target_host = _site_host(site_url)
    if not target_host:
        raise RuntimeError("Не удалось определить домен сохранённого сайта.")

    browser_executable_path = _default_browser_executable_path(config or {})
    if not browser_executable_path:
        raise RuntimeError(
            "Не удалось определить браузер по умолчанию. Укажи его EXE в настройках Control Center "
            "или назначь браузер по умолчанию в Windows."
        )
    default_process = Path(browser_executable_path).name.casefold()
    browser_labels = _browser_process_labels(config)
    default_label = browser_labels.get(default_process, Path(browser_executable_path).stem)

    browser_windows = []
    for window in enumerate_visible_windows():
        process_name = Path(str(window.get("image_path", ""))).name.casefold()
        if process_name == default_process:
            item = dict(window)
            item["browser_process"] = process_name
            item["browser_label"] = default_label
            browser_windows.append(item)

    if not browser_windows:
        return [], 0, []

    try:
        from pywinauto import Desktop
    except ImportError as exc:
        raise RuntimeError(
            "Не установлена библиотека pywinauto. Выполни: "
            ".\\.venv\\Scripts\\python.exe -m pip install pywinauto==0.6.9"
        ) from exc

    desktop = Desktop(backend="uia")
    matches: list[dict[str, Any]] = []
    inspected = 0
    inaccessible: list[str] = []

    for browser_window in browser_windows:
        hwnd = int(browser_window.get("hwnd", 0) or 0)
        window_title = str(browser_window.get("title", "окно без названия"))
        window_label = f"{browser_window['browser_label']} — {window_title}"
        if not hwnd:
            inaccessible.append(window_label)
            continue

        try:
            uia_window = desktop.window(handle=hwnd)
            controls = _browser_tab_controls(uia_window)
        except Exception as exc:
            inaccessible.append(f"{window_label} ({exc})")
            continue

        inspected += 1
        selected_indices = [
            index for index, control in enumerate(controls)
            if _browser_tab_is_selected(control) is True
        ]
        if selected_indices:
            active_index: int | None = selected_indices[0]
        else:
            title_norm = normalize(window_title)
            title_matches = [
                index for index, control in enumerate(controls)
                if (tab_name := normalize(_browser_tab_name(control)))
                and (tab_name == title_norm or title_norm.startswith(tab_name))
            ]
            active_index = title_matches[0] if len(title_matches) == 1 else None

        if not controls:
            # Some browser builds hide their tab strip from UIA. We still inspect
            # the currently active address once, but never cycle through tabs.
            active_url, _ = _read_active_browser_url(uia_window)
            if active_url and _site_domain_matches(active_url, target_host):
                active = dict(browser_window)
                active.update({
                    "title": window_title,
                    "window_title": window_title,
                    "tab_name": window_title,
                    "tab_index": None,
                    "tab_url": active_url,
                    "browser_tab_fallback": True,
                })
                matches.append(active)
            else:
                inaccessible.append(window_label + " (браузер не предоставил список вкладок)")
            continue

        # Read each tab's current accessibility properties only. Do not select,
        # click, focus, or otherwise activate tabs during this inventory pass.
        for tab_index, control in enumerate(controls):
            tab_name = _browser_tab_name(control) or "Вкладка без названия"
            matched_url = _browser_tab_metadata_matches(control, target_host)
            matched_by_title = False
            if not matched_url and _browser_tab_matches_site_name(control, site_terms):
                matched_by_title = True

            if matched_url or matched_by_title:
                match = dict(browser_window)
                match.update({
                    "title": tab_name,
                    "window_title": window_title,
                    "tab_name": tab_name,
                    "tab_index": tab_index,
                    "tab_url": matched_url or "",
                    "tab_match_type": "url" if matched_url else "title",
                    "browser_tab_fallback": False,
                })
                matches.append(match)

        # Read the active address bar once. This finds the exact URL even when
        # a browser's tab label omits the domain. It never changes the active tab.
        active_url, _address_readable = _read_active_browser_url(uia_window)
        if active_url and _site_domain_matches(active_url, target_host):
            active_name = (
                _browser_tab_name(controls[active_index])
                if active_index is not None and active_index < len(controls)
                else window_title
            ) or window_title
            active_match = dict(browser_window)
            active_match.update({
                "title": active_name,
                "window_title": window_title,
                "tab_name": active_name,
                "tab_index": active_index,
                "tab_url": active_url,
                "tab_match_type": "url",
                "browser_tab_fallback": active_index is None,
            })
            # Replace a title-only match for the active tab with the exact URL.
            replaced = False
            for index, existing in enumerate(matches):
                if int(existing.get("hwnd", 0) or 0) == hwnd and existing.get("tab_index") == active_index:
                    matches[index] = active_match
                    replaced = True
                    break
            if not replaced:
                matches.append(active_match)

    # Keep duplicate tabs separate (their tab indices differ), but remove repeated
    # UIA wrappers representing the same tab in the same browser window.
    unique: dict[tuple[int, int | None, str], dict[str, Any]] = {}
    for match in matches:
        key = (
            int(match.get("hwnd", 0) or 0),
            match.get("tab_index"),
            _site_host(str(match.get("tab_url", ""))) or normalize(str(match.get("tab_name", ""))),
        )
        unique[key] = match
    return list(unique.values()), inspected, inaccessible


def activate_browser_tab_choice(choice: dict[str, Any]) -> bool:
    """Select the one user-requested match after discovery, then bring its browser window forward."""
    hwnd = int(choice.get("hwnd", 0) or 0)
    if not hwnd:
        return False
    if not activate_existing_window(choice):
        # Still attempt UIA selection: Windows may allow a UIA Select even when
        # SetForegroundWindow is denied by foreground-lock rules.
        print("[Сайты] Не удалось сразу вывести браузер на передний план; пробую выбрать вкладку через UI Automation.")

    if choice.get("tab_index") is None:
        # Fallback: the active URL matched, but the browser did not expose a tab index.
        return activate_existing_window(choice)

    try:
        from pywinauto import Desktop
        desktop = Desktop(backend="uia")
        uia_window = desktop.window(handle=hwnd)
        controls = _browser_tab_controls(uia_window)
        if not controls:
            print("[Сайты] Вкладки браузера больше не доступны через UI Automation.")
            return False

        expected_name = normalize(str(choice.get("tab_name", "")))
        expected_index = int(choice.get("tab_index", -1))
        target_control = None
        if 0 <= expected_index < len(controls):
            candidate = controls[expected_index]
            if normalize(_browser_tab_name(candidate)) == expected_name:
                target_control = candidate
        if target_control is None:
            exact = [control for control in controls if normalize(_browser_tab_name(control)) == expected_name]
            if len(exact) == 1:
                target_control = exact[0]
        if target_control is None:
            print(f"[Сайты] Не удалось однозначно восстановить вкладку {choice.get('tab_name')!r}.")
            return False

        try:
            target_control.select()
        except Exception:
            target_control.click_input()
        time.sleep(0.12)
        return activate_existing_window(choice)
    except Exception as exc:
        print(f"[Сайты] Ошибка выбора вкладки через UI Automation: {exc}")
        return False


def _launch_configured_default_browser(config: dict[str, Any]) -> str:
    """Start the configured default browser, or ask Windows to open its default browser."""
    executable = browser_executable(config, "default")
    if executable:
        path = Path(executable)
        subprocess.Popen([str(path)], cwd=str(path.parent), shell=False)
        return path.name
    if not webbrowser.open("about:blank", new=2, autoraise=True):
        if os.name == "nt":
            os.startfile("about:blank")  # type: ignore[attr-defined]
        else:
            raise RuntimeError("Не удалось запустить браузер Windows по умолчанию.")
    return "браузер Windows по умолчанию"


def _handle_site_tab_results(
    matches: list[dict[str, Any]],
    inaccessible: list[str],
    site_name: str,
    site_host: str,
) -> bool:
    """Activate one matching tab, or ask which one when several match the site's domain."""
    global PENDING_WINDOW_CHOICES, PENDING_WINDOW_CLOSE_MODE
    if not matches:
        return False
    if len(matches) == 1:
        selected = matches[0]
        print(
            f"[Сайты] Найдена вкладка домена {site_host}: {selected.get('tab_name')!r}; "
            f"URL: {selected.get('tab_url', '')}; браузер: {selected.get('browser_label')}"
        )
        if activate_browser_tab_choice(selected):
            message = f"Переключилась на уже открытую вкладку сайта {site_name}."
            if inaccessible:
                message += " Некоторые вкладки не удалось проверить, поэтому список совпадений может быть неполным."
            helper_response(message, sound_file="open", speech_text=message)
        else:
            helper_response(
                f"Нашла вкладку сайта {site_name}, но не смогла её активировать. Попробуй переключиться вручную.",
                sound_file="error",
                pipeline_status="failed",
            )
        return True

    PENDING_WINDOW_CHOICES = matches[:8]
    PENDING_WINDOW_CLOSE_MODE = "site_tab"
    choice_id = uuid.uuid4().hex
    emit_control_event(
        "choices",
        title=f"Найдено несколько вкладок сайта {site_name}",
        kind="window",
        choice_id=choice_id,
        items=[
            {
                "title": str(tab.get("tab_name", "Вкладка браузера")),
                "detail": f"{tab.get('browser_label', 'браузер')} · {tab.get('tab_url', site_host)}",
            }
            for tab in PENDING_WINDOW_CHOICES
        ],
    )
    print(f"[Сайты] Найдено несколько вкладок домена {site_host}:")
    for index, tab in enumerate(PENDING_WINDOW_CHOICES, start=1):
        extra = f" — {tab.get('tab_url', '')}" if tab.get("tab_url") else ""
        print(f"  {index}. {tab.get('tab_name', 'Вкладка браузера')} — {tab.get('browser_label', 'браузер')}{extra}")
    choice_message = f"Найдено {len(PENDING_WINDOW_CHOICES)} вкладок сайта {site_name}. Скажи номер нужной вкладки."
    if inaccessible:
        choice_message += " Часть вкладок проверить не удалось, список может быть неполным."
    site_tab_tail = f"{site_name}. {len(PENDING_WINDOW_CHOICES)}. Скажи номер нужной вкладки."
    if inaccessible:
        site_tab_tail += " Часть вкладок проверить не удалось, список может быть неполным."
    helper_response(
        choice_message, sound_file="found_site_tabs", speech_text=site_tab_tail,
        sound_prefix=True, pipeline_status="pending",
    )
    return True

def handle_custom_site_open_command(command: str, config: dict[str, Any]) -> bool:
    """Find a saved site, inspect its domain in the default browser, and activate/open it."""
    normalized = normalize_command(command)
    prefixes = ("открой мне сайт ", "открой вебсайт ", "открой сайт ", "запусти сайт ")
    prefix = next((value for value in prefixes if normalized.startswith(value)), None)
    if prefix is None:
        if normalized in {"открой сайт", "открой мне сайт", "запусти сайт"}:
            helper_response("Назови сайт после команды «открой сайт».", sound_file="choose")
            return True
        return False

    target = normalized[len(prefix):].strip()
    if not target:
        helper_response("Назови сайт, который нужно открыть.", sound_file="choose")
        return True

    # The Control Center edits sites while helper may already be running. Read the
    # latest list on each invocation so additions and changes take effect immediately.
    site_config = dict(config) if isinstance(config, dict) else {}
    try:
        latest_config = load_split_config(PROJECT_ROOT)
        if isinstance(latest_config, dict):
            if "custom_sites" in latest_config:
                site_config["custom_sites"] = latest_config.get("custom_sites", [])
            else:
                site_config["custom_sites"] = [{
                    "id": "youtube",
                    "name": "YouTube",
                    "url": "https://www.youtube.com/",
                    "aliases": ["ютуб", "ютуба", "ютюб", "ютьюб", "youtube com"],
                }]
    except (OSError, json.JSONDecodeError):
        pass

    sites = site_config.get("custom_sites", [])
    if not isinstance(sites, list):
        sites = []
    matched_site = None
    for site in sites:
        if not isinstance(site, dict):
            continue
        name = str(site.get("name", "")).strip()
        url = str(site.get("url", "")).strip()
        aliases = site.get("aliases", [])
        if isinstance(aliases, str):
            aliases = re.split(r"[\n,;]+", aliases)
        if not isinstance(aliases, list):
            aliases = []
        host = _site_host(url)
        phrases = [name, *(str(alias) for alias in aliases), host, host.replace(".", " ")]
        if target in {normalize_command(phrase) for phrase in phrases if normalize_command(phrase)}:
            matched_site = site
            break

    if matched_site is None:
        helper_response(f"Не нашёл сайт «{target}». Добавь его в разделе «Сайты» в Control Center.", sound_file="error")
        return True

    clear_pending_choices()
    clear_pending_window_choices()
    clear_pending_minimize_choices()
    name = str(matched_site.get("name", target)).strip() or target
    url = str(matched_site.get("url", "")).strip()
    host = _site_host(url)
    if not host:
        helper_response(f"У сайта «{name}» некорректная ссылка. Проверь её в разделе «Сайты».", sound_file="error")
        return True

    try:
        site_aliases = matched_site.get("aliases", [])
        if isinstance(site_aliases, str):
            site_aliases = re.split(r"[\n,;]+", site_aliases)
        if not isinstance(site_aliases, list):
            site_aliases = []
        site_terms = [name, host, host.replace(".", " "), *(str(alias) for alias in site_aliases)]
        matches, inspected, inaccessible = find_open_site_tabs(site_config, url, site_terms)

        # No visible window for the configured default browser: start it first,
        # wait for its tab strip, then inspect tabs before opening another URL.
        if inspected == 0 and not inaccessible and not matches:
            browser_name = _launch_configured_default_browser(site_config)
            print(f"[Сайты] Запущен браузер по умолчанию: {browser_name}. Проверяю его вкладки.")
            deadline = time.monotonic() + 10.0
            browser_ready = False
            last_inaccessible: list[str] = []
            while time.monotonic() < deadline:
                time.sleep(0.35)
                matches, inspected, inaccessible = find_open_site_tabs(site_config, url, site_terms)
                if matches:
                    return _handle_site_tab_results(matches, inaccessible, name, host)
                if inaccessible:
                    last_inaccessible = inaccessible
                    continue
                if inspected > 0:
                    browser_ready = True
                    break
            if not browser_ready:
                detail = f" ({'; '.join(last_inaccessible[:2])})" if last_inaccessible else ""
                raise RuntimeError("Браузер не появился или его вкладки не удалось прочитать за 10 секунд" + detail)

        if matches:
            return _handle_site_tab_results(matches, inaccessible, name, host)

        # An existing but unreadable browser must not be treated as an empty one:
        # doing so could create a duplicate tab while a matching URL is already open.
        if inaccessible:
            details = "; ".join(inaccessible[:3])
            raise RuntimeError(
                "Не получилось проверить все вкладки браузера по умолчанию. "
                "Новую вкладку не открываю, чтобы не создавать дубликат. " + details
            )

        open_url_in_browser(url, site_config, "default")
        helper_response(f"Вкладка сайта {name} не найдена. Открываю его.", sound_file="open")
    except Exception as exc:
        print(f"[Сайты] Не удалось открыть «{name}»: {exc}")
        helper_response(f"Не удалось открыть сайт «{name}». {exc}", sound_file="error")
    return True

def _foreground_youtube_window(config: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """Return the foreground browser window only when its active tab is YouTube."""
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.GetForegroundWindow.argtypes = []
    user32.GetForegroundWindow.restype = wintypes.HWND
    foreground = int(user32.GetForegroundWindow() or 0)
    if not foreground:
        return None

    try:
        windows = enumerate_visible_windows()
    except Exception as exc:
        print(f"[YouTube] Не удалось проверить активное окно: {exc}")
        return None

    youtube_tokens = ("youtube", "ютуб", "ютюб", "ютьюб")
    browser_labels = _browser_process_labels(config)
    for window in windows:
        if int(window.get("hwnd", 0) or 0) != foreground:
            continue
        process_name = Path(str(window.get("image_path", ""))).name.casefold()
        title = normalize(str(window.get("title", "")))
        if process_name not in browser_labels:
            return None
        if not any(token in title for token in youtube_tokens):
            return None
        result = dict(window)
        result["browser_process"] = process_name
        result["browser_label"] = browser_labels[process_name]
        return result
    return None


def _youtube_send_shortcut(hwnd: int, shortcut: str) -> bool:
    """Send a browser/extension shortcut via Win32 SendInput with real scan codes.

    Chromium silently drops synthetic keydown events whose scan code is 0 — which is
    what pyautogui's keybd_event produces. Genuine hardware make-codes pass the
    security check. The browser's focused thread is temporarily switched to US
    English so YouTube's `event.key` handlers receive Latin letters.
    """
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    user32.GetForegroundWindow.argtypes = []
    user32.GetForegroundWindow.restype = wintypes.HWND
    foreground = int(user32.GetForegroundWindow() or 0)
    if not hwnd or foreground != int(hwnd):
        print(f"[YouTube] Не отправляю клавишу: активное окно изменилось "
              f"(ожидалось {hwnd}, сейчас {foreground}).")
        return False

    # Set-1 make codes (physical key positions). Layout-independent.
    SCAN = {"k": 0x25, "f": 0x21, "n": 0x31, "y": 0x15,
            "ctrl": 0x1D, "shift": 0x2A}
    KEYS = {
        "k":            ("k",),
        "f":            ("f",),
        "shift+n":      ("shift", "n"),
        "ctrl+shift+y": ("ctrl", "shift", "y"),
    }
    names = KEYS.get(shortcut.casefold())
    if not names:
        return False
    scan_codes = [SCAN[n] for n in names]

    # Complete INPUT struct (SendInput strictly validates cbSize).
    ULONG_PTR = ctypes.c_size_t
    class MOUSEINPUT(ctypes.Structure):
        _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG),
                    ("mouseData", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
                    ("time", wintypes.DWORD), ("dwExtraInfo", ULONG_PTR)]
    class KEYBDINPUT(ctypes.Structure):
        _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD),
                    ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD),
                    ("dwExtraInfo", ULONG_PTR)]
    class HARDWAREINPUT(ctypes.Structure):
        _fields_ = [("uMsg", wintypes.DWORD), ("wParamL", wintypes.WORD),
                    ("wParamH", wintypes.WORD)]
    class _IUNION(ctypes.Union):
        _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]
    class INPUT(ctypes.Structure):
        _anonymous_ = ("u",)
        _fields_ = [("type", wintypes.DWORD), ("u", _IUNION)]

    KEYEVENTF_KEYUP = 0x0002
    KEYEVENTF_SCANCODE = 0x0008
    INPUT_KEYBOARD = 1
    user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
    user32.SendInput.restype = wintypes.UINT

    def press(sc: int, up: bool) -> bool:
        flags = KEYEVENTF_SCANCODE | (KEYEVENTF_KEYUP if up else 0)
        ev = INPUT(type=INPUT_KEYBOARD,
                   u=_IUNION(ki=KEYBDINPUT(0, sc, flags, 0, 0)))
        return user32.SendInput(1, ctypes.byref(ev), ctypes.sizeof(INPUT)) == 1

    # --- Locate the focused child window inside the browser thread ---
    class GUITHREADINFO(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD), ("flags", wintypes.DWORD),
            ("hwndActive", wintypes.HWND), ("hwndFocus", wintypes.HWND),
            ("hwndCapture", wintypes.HWND), ("hwndMenuOwner", wintypes.HWND),
            ("hwndMoveSize", wintypes.HWND), ("hwndCaret", wintypes.HWND),
            ("rcCaret", wintypes.RECT),
        ]
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.GetGUIThreadInfo.argtypes = [wintypes.DWORD, ctypes.POINTER(GUITHREADINFO)]
    user32.GetGUIThreadInfo.restype = wintypes.BOOL

    target_tid = int(user32.GetWindowThreadProcessId(wintypes.HWND(int(hwnd)), None) or 0)
    focused = int(hwnd)
    info = GUITHREADINFO(cbSize=ctypes.sizeof(GUITHREADINFO))
    if target_tid and user32.GetGUIThreadInfo(target_tid, ctypes.byref(info)) and info.hwndFocus:
        focused = int(info.hwndFocus)

    # --- Switch the browser thread to US layout for the duration of the press ---
    user32.LoadKeyboardLayoutW.argtypes = [wintypes.LPCWSTR, wintypes.UINT]
    user32.LoadKeyboardLayoutW.restype = ctypes.c_void_p
    english_hkl = user32.LoadKeyboardLayoutW("00000409", 0x00000001)  # KLF_ACTIVATE

    user32.GetKeyboardLayout.argtypes = [wintypes.DWORD]
    user32.GetKeyboardLayout.restype = ctypes.c_void_p
    prev_hkl = user32.GetKeyboardLayout(target_tid) if target_tid else None

    WM_INPUTLANGCHANGEREQUEST = 0x0050
    user32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT,
                                    wintypes.WPARAM, wintypes.LPARAM]
    user32.SendMessageW.restype = ctypes.c_ssize_t
    if english_hkl:
        try:
            # SendMessage (sync) to the focused child — that is what handles WM_KEYDOWN.
            user32.SendMessageW(wintypes.HWND(focused), WM_INPUTLANGCHANGEREQUEST, 0, english_hkl)
            if focused != int(hwnd):
                user32.SendMessageW(wintypes.HWND(int(hwnd)), WM_INPUTLANGCHANGEREQUEST, 0, english_hkl)
        except Exception as exc:
            print(f"[YouTube] Не удалось переключить раскладку браузера: {exc}")
        time.sleep(0.10)

    try:
        ok = True
        for sc in scan_codes:
            if not press(sc, up=False):
                ok = False
            time.sleep(0.02)
        time.sleep(0.06)
        for sc in reversed(scan_codes):
            if not press(sc, up=True):
                ok = False
            time.sleep(0.02)
    finally:
        if english_hkl and prev_hkl:
            try:
                user32.SendMessageW(wintypes.HWND(focused), WM_INPUTLANGCHANGEREQUEST, 0, prev_hkl)
                if focused != int(hwnd):
                    user32.SendMessageW(wintypes.HWND(int(hwnd)), WM_INPUTLANGCHANGEREQUEST, 0, prev_hkl)
            except Exception:
                pass

    if not ok:
        print(f"[YouTube] SendInput не доставил все скан-коды для {shortcut!r}. "
              f"Проверь UIPI: helper и браузер должны быть запущены с одинаковым уровнем прав.")
        return False
    print(f"[YouTube] Отправлены скан-коды {[hex(c) for c in scan_codes]} для {shortcut!r} "
          f"(focused HWND {focused}, раскладка временно US).")
    return True


def handle_youtube_player_command(command: str, config: dict[str, Any] | None = None) -> bool:
    """Send native YouTube shortcuts; use the Opera extension only for PiP."""
    action = next(
        (action_name for action_name, phrases in YOUTUBE_PLAYER_COMMANDS.items() if command in phrases),
        None,
    )
    if action is None:
        return False

    active_window = _foreground_youtube_window(config)
    if active_window is None:
        print(
            f"[YouTube] Команда {command!r} не выполнена: "
            "активное окно браузера с YouTube не найдено."
        )
        helper_response(
            "Сначала открой вкладку YouTube и сделай её активной.",
            sound_file="error",
        )
        return True

    browser_process = str(active_window.get("browser_process", "")).casefold()
    if action == "opera_pip" and browser_process not in {"opera.exe", "opera_gx.exe"}:
        helper_response(
            "Всплывающее окно настроено через расширение Opera GX. Открой YouTube в Opera GX.",
            sound_file="error",
        )
        return True

    shortcuts = {
        "toggle_playback": "k",
        "fullscreen": "f",
        "next": "shift+n",
        "opera_pip": "ctrl+shift+y",
    }
    shortcut = shortcuts.get(action)
    if shortcut is None:
        return True

    hwnd = int(active_window.get("hwnd", 0) or 0)
    if not _youtube_send_shortcut(hwnd, shortcut):
        helper_response(
            "Не удалось отправить клавишу в активное окно YouTube.",
            sound_file="error",
        )
        return True

    messages = {
        "toggle_playback": "Отправила K в YouTube.",
        "fullscreen": "Отправила F в YouTube.",
        "next": "Отправила Shift и N в YouTube.",
        "opera_pip": "Отправила Ctrl, Shift и Y расширению Opera.",
    }
    message = messages[action]
    print(
        f"[YouTube] Команда {action!r}: {message} "
        f"Браузер: {active_window.get('browser_label')}; "
        f"вкладка: {active_window.get('title')!r}"
    )
    helper_response(message, sound_file="open", speech_text=message)
    return True

SW_MINIMIZE = 6
SW_RESTORE = 9


def minimize_window(window: dict[str, Any]) -> bool:
    """Minimize one visible window using the documented Win32 ShowWindow API."""
    hwnd_value = int(window.get("hwnd", 0))
    if not hwnd_value:
        return False
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.IsWindow.argtypes = [wintypes.HWND]
    user32.IsWindow.restype = wintypes.BOOL
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wintypes.BOOL
    if not user32.IsWindow(hwnd_value):
        return False
    user32.ShowWindow(hwnd_value, SW_MINIMIZE)
    time.sleep(0.05)
    user32.IsIconic.argtypes = [wintypes.HWND]
    user32.IsIconic.restype = wintypes.BOOL
    return bool(user32.IsIconic(hwnd_value))


def activate_existing_window(window: dict[str, Any]) -> bool:
    """Bring an already-open window to the foreground without launching its app.

    Restore a window only if it is minimized. In particular, do not call
    SW_RESTORE on a normal/maximized window because that can change its visual
    state from maximized to a regular window on some applications.
    """
    hwnd_value = int(window.get("hwnd", 0))
    if not hwnd_value:
        return False

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    user32.IsWindow.argtypes = [wintypes.HWND]
    user32.IsWindow.restype = wintypes.BOOL
    user32.IsIconic.argtypes = [wintypes.HWND]
    user32.IsIconic.restype = wintypes.BOOL
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wintypes.BOOL
    user32.BringWindowToTop.argtypes = [wintypes.HWND]
    user32.BringWindowToTop.restype = wintypes.BOOL
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow.restype = wintypes.BOOL
    user32.GetForegroundWindow.argtypes = []
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    kernel32.GetCurrentThreadId.argtypes = []
    kernel32.GetCurrentThreadId.restype = wintypes.DWORD
    user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
    user32.AttachThreadInput.restype = wintypes.BOOL

    hwnd = wintypes.HWND(hwnd_value)
    if not user32.IsWindow(hwnd):
        return False

    # Restore only minimized windows; preserve the existing normal/maximized state.
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, SW_RESTORE)
        time.sleep(0.08)

    # Windows may refuse SetForegroundWindow when the target belongs to another
    # input thread. Temporarily attach to the target thread and try again.
    user32.BringWindowToTop(hwnd)
    user32.SetForegroundWindow(hwnd)
    time.sleep(0.08)
    foreground = user32.GetForegroundWindow()
    if int(foreground or 0) == hwnd_value:
        return True

    target_pid = wintypes.DWORD(0)
    target_thread = user32.GetWindowThreadProcessId(hwnd, ctypes.byref(target_pid))
    current_thread = kernel32.GetCurrentThreadId()
    if target_thread and current_thread and target_thread != current_thread:
        attached = bool(user32.AttachThreadInput(current_thread, target_thread, True))
        try:
            user32.BringWindowToTop(hwnd)
            user32.SetForegroundWindow(hwnd)
            time.sleep(0.08)
        finally:
            if attached:
                user32.AttachThreadInput(current_thread, target_thread, False)

    foreground = user32.GetForegroundWindow()
    return int(foreground or 0) == hwnd_value


def _find_windows_for_activation_target(target: str) -> list[dict[str, Any]]:
    """Find existing windows by caption, with a process-name rule for nanoCAD.

    Other applications are matched by their visible window titles, never by
    launching their EXE. nanoCAD is the exception because its caption often
    only says something generic like "Платформа ..."; it is matched by process.
    """
    windows = enumerate_visible_windows()
    known_alias = _known_close_app_for_target(target)

    if known_alias == "nanocad":
        profile = CLOSE_APP_PROFILES.get("nanocad", {})
        executables = {str(name).casefold() for name in profile.get("executables", [])}
        profile_titles = [normalize(str(item)) for item in profile.get("titles", [])]
        matches = []
        for window in windows:
            image_name = Path(str(window.get("image_path", ""))).name.casefold()
            title = normalize(str(window.get("title", "")))
            if image_name in executables or any(name and name in title for name in profile_titles):
                matches.append(window)
    else:
        matches = [window for window in windows if _target_matches_window(target, str(window.get("title", "")))]
        # These aliases still use title matching, not process matching. This helps
        # resolve short spoken names when the window title contains the app brand.
        if known_alias:
            profile_titles = CLOSE_APP_PROFILES.get(known_alias, {}).get("titles", [])
            for window in windows:
                title = normalize(str(window.get("title", "")))
                if any(normalize(str(name)) in title for name in profile_titles):
                    matches.append(window)

    unique = {int(window.get("hwnd", 0)): window for window in matches if int(window.get("hwnd", 0))}
    return list(unique.values())


def open_existing_window_by_target(target: str) -> None:
    """Activate a matching existing window; never launch a new application instance."""
    global PENDING_WINDOW_CHOICES, PENDING_WINDOW_CLOSE_MODE
    target = target.strip()
    if not target:
        helper_response("Скажи название уже открытого окна. Например: «открой окно Telegram». ", sound_file="error")
        return

    clear_pending_choices()
    clear_pending_minimize_choices()
    clear_pending_window_choices()
    try:
        matches = _find_windows_for_activation_target(target)
    except Exception as exc:
        print(f"[Открытие окна] Не удалось получить список окон: {exc}")
        helper_response("Не удалось найти окно.", sound_file="error")
        return

    if not matches:
        print(f"[Открытие окна] Уже открытое окно для {target!r} не найдено; приложение не запускалось.")
        helper_response(f"Не нашёл уже открытого окна «{target}». Новое приложение не запускал.", sound_file="error")
        return

    if len(matches) > 1:
        PENDING_WINDOW_CHOICES = matches[:8]
        PENDING_WINDOW_CLOSE_MODE = "activate"
        emit_control_event("choices", title="Найдено несколько открытых окон", kind="window", items=[{"title": str(w.get("title", "Окно")), "detail": Path(str(w.get("image_path", ""))).name or "Приложение"} for w in PENDING_WINDOW_CHOICES])
        print("[Открытие окна] Найдено несколько подходящих окон:")
        for index, window in enumerate(PENDING_WINDOW_CHOICES, start=1):
            process_name = Path(str(window.get("image_path", ""))).name or "неизвестен"
            print(f"  {index}. {window['title']} (процесс: {process_name})")
        helper_response(
            f"Найдено {len(PENDING_WINDOW_CHOICES)} окон.", sound_file="found_variants",
            speech_text=str(len(PENDING_WINDOW_CHOICES)), sound_prefix=True, pipeline_status="pending",
        )
        return

    selected = matches[0]
    print(
        f"[Открытие окна] Активирую существующее окно: {selected['title']!r}; "
        f"процесс: {Path(str(selected.get('image_path', ''))).name or 'неизвестен'}; "
        f"PID: {selected.get('pid', 0)}"
    )
    if activate_existing_window(selected):
        helper_response(f"Переключился на уже открытое окно «{selected['title']}».", sound_file="open")
    else:
        helper_response(
            f"Нашёл окно «{selected['title']}», но Windows не разрешила переключиться на него. Попробуй щёлкнуть по окну вручную.",
            sound_file="error",
        )


def minimize_all_windows() -> int:
    """Minimize all visible, titled top-level windows, including the Helper console."""
    windows = enumerate_visible_windows()
    minimized = 0
    for window in windows:
        try:
            if minimize_window(window):
                minimized += 1
        except Exception as exc:
            print(f"[Сворачивание] Не удалось свернуть окно {window.get('title', '')!r}: {exc}")
    return minimized


def minimize_window_by_target(target: str, applications: dict[str, Any]) -> None:
    """Minimize a window matched by its title or a configured application's executable."""
    global PENDING_MINIMIZE_CHOICES
    target = target.strip()
    if not target:
        helper_response("Скажи, какое окно свернуть.", sound_file="error")
        return
    try:
        windows = enumerate_visible_windows()
    except Exception as exc:
        print(f"[Сворачивание] Не удалось получить список окон: {exc}")
        helper_response("Не удалось свернуть окно", sound_file="error")
        return

    configured_alias = _configured_app_for_close(target, applications)
    known_alias = _known_close_app_for_target(target)
    target_exe_names: set[str] = set()
    if configured_alias:
        raw_path = str(applications.get(configured_alias, ""))
        try:
            expanded = os.path.expandvars(os.path.expanduser(raw_path))
            target_exe_names.add(Path(expanded).name.casefold())
        except Exception:
            pass
    if known_alias:
        profile = CLOSE_APP_PROFILES.get(known_alias, {})
        target_exe_names.update(str(name).casefold() for name in profile.get("executables", []))

    matches = []
    for window in windows:
        title_match = _target_matches_window(target, str(window.get("title", "")))
        executable_name = Path(str(window.get("image_path", ""))).name.casefold()
        executable_match = executable_name in target_exe_names if target_exe_names else False
        profile_title_match = False
        if known_alias:
            profile_titles = CLOSE_APP_PROFILES.get(known_alias, {}).get("titles", [])
            profile_title_match = any(normalize(str(candidate)) in normalize(str(window.get("title", ""))) for candidate in profile_titles)
        if title_match or executable_match or profile_title_match:
            matches.append(window)

    # Deduplicate repeated HWNDs if multiple match paths applied.
    matches = list({int(item["hwnd"]): item for item in matches}.values())
    if not matches:
        print(f"[Сворачивание] Не найдено окно для запроса {target!r}.")
        helper_response(f"Не нашёл открытого окна «{target}».", sound_file="error")
        return
    if len(matches) > 1:
        PENDING_MINIMIZE_CHOICES = matches[:8]
        emit_control_event("choices", title="Найдено несколько окон для сворачивания", kind="window", items=[{"title": str(w.get("title", "Окно")), "detail": Path(str(w.get("image_path", ""))).name or "Приложение"} for w in PENDING_MINIMIZE_CHOICES])
        print("[Окна] Нашёл несколько окон для сворачивания:")
        for index, window in enumerate(PENDING_MINIMIZE_CHOICES, start=1):
            process_name = Path(str(window.get("image_path", ""))).name or "неизвестен"
            print(f"  {index}. {window['title']} (процесс: {process_name})")
        helper_response(
            f"Найдено {len(PENDING_MINIMIZE_CHOICES)} окон.", sound_file="found_variants",
            speech_text=str(len(PENDING_MINIMIZE_CHOICES)), sound_prefix=True, pipeline_status="pending",
        )
        return
    if minimize_window(matches[0]):
        helper_response(f"Свернул окно «{matches[0]['title']}».", sound_file="open", speech_text="Как пожелаете, сэр.")
    else:
        helper_response(f"Не удалось подтвердить сворачивание окна «{matches[0]['title']}».", sound_file="error")


def clear_pending_minimize_choices() -> None:
    global PENDING_MINIMIZE_CHOICES
    PENDING_MINIMIZE_CHOICES = []
    emit_control_event("choices_clear")

def _title_components(title: str) -> list[str]:
    """Split a window caption into parts, preserving likely document names."""
    components: list[str] = []
    for part in re.split(r"\s+(?:[-–—|•])\s+", title):
        part = normalize(part).strip(" *-–—|•[](){}")
        if not part:
            continue
        components.append(part)
        # Document windows commonly include their extension before the app name.
        stem = normalize(Path(part).stem)
        if stem and stem != part:
            components.append(stem)
    return list(dict.fromkeys(components))


def _target_variants(target: str) -> set[str]:
    """Normal and speech-friendly variants of a requested name."""
    q = normalize(target).strip(" .")
    variants: set[str] = set()
    if not q:
        return variants
    candidates = {q, canonicalize_number_words(q), latin_name_as_russian(q)}
    # Vosk often transcribes "дом точка двг" or even "дом точка нтв" instead of
    # writing the file extension correctly. For an explicit file-close command,
    # the part before the spoken word "точка" is still an unambiguous useful name.
    if " точка " in q:
        candidates.add(q.split(" точка ", 1)[0].strip(" ."))
    suffix = Path(q).suffix.lower()
    if suffix in DOCUMENT_EXTENSIONS:
        candidates.add(Path(q).stem)
    for candidate in tuple(candidates):
        if candidate:
            variants.add(normalize(candidate).strip(" ."))
            variants.add(canonicalize_number_words(candidate).strip(" ."))
            russian = latin_name_as_russian(candidate).strip(" .")
            if russian:
                variants.add(russian)
    return {item for item in variants if item}


def _document_names_from_title(title: str) -> list[str]:
    """Return filename stems that are explicitly visible in a window caption."""
    names: list[str] = []
    for component in _title_components(title):
        cleaned = component.strip(" *[](){}'\"")
        suffix = Path(cleaned).suffix.lower()
        if suffix in DOCUMENT_EXTENSIONS:
            filename = Path(cleaned).name
            names.extend([filename, Path(filename).stem])
            continue
        # Sometimes captions wrap the filename in brackets or add a short prefix.
        # Recognize conventional, no-space filename tokens without interpreting
        # arbitrary title words as documents.
        for match in re.finditer(
            r"(?i)([\w().-]+\.(?:pdf|dwg|dxf|rvt|rfa|docx?|odt|xlsx?|ods|pptx?|txt|rtf|csv|png|jpe?g|webp|gif|bmp|tiff?|psd|ai|eps|svg|zip|rar|7z|mp3|mp4|wav|blend|unity|uproject|html|css|js|py|cs|json|xml|ya?ml|md))\b",
            component,
        ):
            filename = match.group(1).strip(" *[](){}'\"")
            names.extend([filename, Path(filename).stem])
    cleaned_names: list[str] = []
    for name in names:
        value = normalize(name).strip(" .")
        if value:
            cleaned_names.append(value)
    return list(dict.fromkeys(cleaned_names))


def _target_matches_document_window(target: str, title: str) -> bool:
    """Match a requested file only against document-like names in the window title."""
    query_variants = {_compact_for_match(value) for value in _target_variants(target)}
    query_variants.discard("")
    if not query_variants:
        return False
    document_names = _document_names_from_title(title)
    for name in document_names:
        name_variants = {
            _compact_for_match(name),
            _compact_for_match(canonicalize_number_words(name)),
            _compact_for_match(latin_name_as_russian(name)),
        }
        name_variants.discard("")
        if query_variants & name_variants:
            return True

    # Some programs omit the extension from the visible title. Accept an exact
    # standalone title component too, including a numeric filename such as "2".
    # Only numeric queries may match a bare numeric component, so "закрой файл 2"
    # can find a document whose extension is hidden while "закрой файл дом" cannot
    # accidentally match an unrelated number in a window title. Titles like
    # "Telegram (2)" and "Профиль 2" remain whole text components, not just "2".
    query_is_numeric = any(value.isdigit() for value in query_variants)
    for component in _title_components(title):
        compact_component = _compact_for_match(component)
        if compact_component.isdigit() and not query_is_numeric:
            continue
        component_variants = {
            compact_component,
            _compact_for_match(canonicalize_number_words(component)),
            _compact_for_match(latin_name_as_russian(component)),
        }
        component_variants.discard("")
        if query_variants & component_variants:
            return True
    return False


def _target_matches_window(target: str, title: str) -> bool:
    """Match a visible window title without treating incidental digits as a name."""
    variants = _target_variants(target)
    if not variants:
        return False
    components = _title_components(title)
    for component in components:
        c_variants = {component, canonicalize_number_words(component), latin_name_as_russian(component)}
        for qv in variants:
            for cv in c_variants:
                compact_qv = _compact_for_match(qv)
                compact_cv = _compact_for_match(cv)
                if compact_qv and compact_qv == compact_cv:
                    return True
                # Never match a bare number against e.g. "Telegram (1)" or "Profile 1".
                # Numeric document names are handled by _target_matches_document_window.
                if compact_qv.isdigit():
                    continue
                if len(compact_qv) >= 4 and re.search(rf"(?<!\w){re.escape(qv)}(?!\w)", cv):
                    return True
                if min(len(compact_qv), len(compact_cv)) >= 5:
                    if _basic_filename_match_score(qv, cv) >= 0.96:
                        return True
    return False


def _configured_app_for_close(target: str, applications: dict[str, Any]) -> str | None:
    q = normalize(target)
    if not q:
        return None
    aliases = {normalize(str(alias)): str(alias) for alias in applications}
    if q in aliases:
        return aliases[q]
    # Only strong and unambiguous fuzzy matches, to avoid closing the wrong program.
    scored = sorted(
        ((difflib.SequenceMatcher(None, q, alias).ratio(), original) for alias, original in aliases.items() if len(alias) >= 4),
        reverse=True,
    )
    if scored and scored[0][0] >= 0.92 and (len(scored) == 1 or scored[0][0] - scored[1][0] >= 0.10):
        return scored[0][1]
    return None


def _known_close_app_for_target(target: str) -> str | None:
    """Resolve common spoken application names, including frequent ASR variants."""
    variants = _target_variants(target)
    compact_variants = {_compact_for_match(item) for item in variants}
    for key, profile in CLOSE_APP_PROFILES.items():
        for alias in profile["aliases"]:
            alias_variants = _target_variants(alias)
            if variants & alias_variants or compact_variants & {_compact_for_match(item) for item in alias_variants}:
                return key
    return None


# These two apps intentionally use process termination instead of WM_CLOSE:
# both may hide in the notification area when their window is closed.
# This is a fixed allowlist; voice text is never passed to taskkill as a process name.
FORCE_TERMINATE_APP_IMAGES = {
    "discord": ("Discord.exe", "Discord"),
    "telegram": ("Telegram.exe", "Telegram"),
}


def terminate_application_processes(app_key: str) -> bool:
    """Force-stop only the allowlisted Discord or Telegram process tree."""
    profile = FORCE_TERMINATE_APP_IMAGES.get(app_key)
    if profile is None:
        print(f"[Завершение] Приложение не разрешено для завершения процесса: {app_key!r}")
        helper_response("Не удалось закрыть, сэр", sound_file="close_failed")
        return False

    image_name, display_name = profile
    no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        # Check first so an already-stopped app gets a sensible response. Parse the
        # CSV executable-name field rather than relying on localized tasklist text.
        check = subprocess.run(
            ["tasklist.exe", "/FO", "CSV", "/NH", "/FI", f"IMAGENAME eq {image_name}"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            check=False,
            creationflags=no_window,
        )
        found = False
        if check.returncode == 0:
            for line in check.stdout.splitlines():
                match = re.match(r'^\s*"([^"]+)"', line)
                if match and match.group(1).casefold() == image_name.casefold():
                    found = True
                    break
            if not found:
                print(f"[Завершение] {display_name} уже не запущен: процесс {image_name} не найден.")
                helper_response(f"{display_name} уже выключен.", sound_file="close_success", speech_text="Уже выключено.")
                return True

        # /T includes renderer/helper children; /F avoids the app's tray-only close
        # handler. The image name is a hard-coded allowlist value above.
        result = subprocess.run(
            ["taskkill.exe", "/F", "/T", "/IM", image_name],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
            creationflags=no_window,
        )
        details = (result.stdout or result.stderr or "").strip()
        if result.returncode == 0:
            print(f"[Завершение] Принудительно завершён процесс {image_name}. {details}".rstrip())
            helper_response(f"Полностью закрыл {display_name}.", sound_file="open", speech_text="Как пожелаете, сэр.")
            return True

        print(f"[Завершение] Не удалось завершить {image_name} (код {result.returncode}). {details}".rstrip())
        helper_response("Не удалось закрыть", sound_file="error")
        return False
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"[Завершение] Ошибка завершения {image_name}: {exc}")
        helper_response("Не удалось закрыть", sound_file="error")
        return False


def force_close_app_by_voice_name(target: str) -> bool:
    """Force-close Discord/Telegram if the target unambiguously names either app."""
    app_key = _known_close_app_for_target(target)
    if app_key not in FORCE_TERMINATE_APP_IMAGES:
        return False
    terminate_application_processes(app_key)
    return True


def close_application_windows(alias: str, configured_path: str | None, windows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    alias_norm = normalize(alias)
    profile_key = normalize(configured_path.split(":", 1)[1]) if configured_path and configured_path.startswith("app:") else alias_norm
    expected_name = Path(expand_path(configured_path)).name.casefold() if configured_path and not configured_path.startswith("app:") else ""
    profile = CLOSE_APP_PROFILES.get(profile_key) or CLOSE_APP_PROFILES.get(alias_norm)
    matches = []
    for window in windows:
        title_norm = normalize(window["title"])
        image_name = Path(window["image_path"]).name.casefold() if window["image_path"] else ""
        if profile:
            exe_hit = image_name in {name.casefold() for name in profile["executables"]}
            title_hit = any(
                marker and re.search(rf"(?<!\w){re.escape(normalize(marker))}(?!\w)", title_norm)
                for marker in profile["titles"]
            )
        else:
            title_hit = bool(alias_norm and re.search(rf"(?<!\w){re.escape(alias_norm)}(?!\w)", title_norm))
            exe_hit = bool(expected_name and image_name == expected_name)
        # The process path is a reliable match for ordinary EXE apps. Titles are
        # also checked for applications whose visible name differs from the EXE.
        if title_hit or exe_hit:
            matches.append(window)
    return matches


def _send_window_shortcut(hwnd: Any, key: int) -> bool:
    """Send a shortcut only after confirming the intended window has focus."""
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow.restype = wintypes.BOOL
    user32.GetForegroundWindow.argtypes = []
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.keybd_event.argtypes = [wintypes.BYTE, wintypes.BYTE, wintypes.DWORD, ctypes.c_size_t]
    user32.keybd_event.restype = None

    user32.SetForegroundWindow(hwnd)
    time.sleep(0.12)
    foreground = user32.GetForegroundWindow()
    if not foreground or int(foreground) != int(hwnd):
        return False

    VK_CONTROL = 0x11
    KEYEVENTF_KEYUP = 0x0002
    user32.keybd_event(VK_CONTROL, 0, 0, 0)
    user32.keybd_event(key, 0, 0, 0)
    user32.keybd_event(key, 0, KEYEVENTF_KEYUP, 0)
    user32.keybd_event(VK_CONTROL, 0, KEYEVENTF_KEYUP, 0)
    return True


def _get_window_rect(hwnd: Any) -> tuple[int, int, int, int]:
    """Return the outer window rectangle as (left, top, width, height)."""
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    rect = wintypes.RECT()
    user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    user32.GetWindowRect.restype = wintypes.BOOL
    if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
        raise OSError(ctypes.get_last_error(), "Не удалось получить границы окна.")
    width = int(rect.right - rect.left)
    height = int(rect.bottom - rect.top)
    if width < 300 or height < 250:
        raise RuntimeError("Окно Telegram слишком маленькое или свёрнуто. Открой его и повтори команду.")
    return int(rect.left), int(rect.top), width, height


def _find_telegram_window() -> dict[str, Any] | None:
    """Find the visible Telegram Desktop top-level window by process path or title."""
    windows = enumerate_visible_windows()
    # Prefer the real desktop executable; a browser tab titled Telegram is only a fallback.
    for window in windows:
        image_name = Path(str(window.get("image_path", ""))).name.casefold()
        if image_name == "telegram.exe":
            return window
    browser_processes = {"chrome.exe", "msedge.exe", "opera.exe", "opera_gx.exe", "firefox.exe", "brave.exe"}
    for window in windows:
        image_name = Path(str(window.get("image_path", ""))).name.casefold()
        if image_name in browser_processes:
            continue
        title = normalize(str(window.get("title", "")))
        if "telegram" in title or "телеграм" in title:
            return window
    return None


def _telegram_window_is_maximized(window: dict[str, Any] | None) -> bool:
    """Return whether a Telegram window is maximized, without changing its state."""
    if window is None:
        return False
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.IsZoomed.argtypes = [wintypes.HWND]
    user32.IsZoomed.restype = wintypes.BOOL
    return bool(user32.IsZoomed(window["hwnd"]))


def _preserve_telegram_maximized_state(was_maximized: bool) -> None:
    """If opening a Telegram deep link unmaximized the existing window, maximize it again."""
    if not was_maximized:
        return
    # Give Telegram Desktop time to process the tg:// link before checking its window state.
    time.sleep(0.50)
    window = _find_telegram_window()
    if window is None:
        return
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.IsZoomed.argtypes = [wintypes.HWND]
    user32.IsZoomed.restype = wintypes.BOOL
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wintypes.BOOL
    if not user32.IsZoomed(window["hwnd"]):
        user32.ShowWindow(window["hwnd"], 3)  # SW_MAXIMIZE; only if it was maximized before the link.
        print("[Telegram] Восстановлено исходное развёрнутое состояние окна.")


def _launch_telegram_without_extra_response(config: dict[str, Any]) -> bool:
    """Launch Telegram only from a path explicitly configured in config.json, without a duplicate reply."""
    apps = config.get("applications", {})
    raw_candidates: list[str] = []
    if isinstance(apps, dict):
        for alias, raw_path in apps.items():
            if normalize(str(alias)) in {"telegram", "telegram desktop", "телеграм", "телеграмм", "телега"}:
                if isinstance(raw_path, str) and raw_path.strip() and not raw_path.strip().startswith("app:"):
                    raw_candidates.append(raw_path.strip())

    checked: set[str] = set()
    for raw_path in raw_candidates:
        try:
            target = expand_path(raw_path)
            target_key = str(target).casefold()
            if target_key in checked:
                continue
            checked.add(target_key)
            if not target.exists():
                continue
            if target.suffix.casefold() in {".lnk", ".url"}:
                os.startfile(str(target))  # type: ignore[attr-defined]
            elif target.suffix.casefold() == ".exe":
                subprocess.Popen([str(target)], shell=False, cwd=str(target.parent))
            else:
                continue
            print(f"[Telegram] Запускаю клиент по data\\helper\\applications.json: {target}")
            return True
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            print(f"[Telegram] Не удалось запустить путь из data\\helper\\applications.json {raw_path!r}: {exc}")
    return False


def handle_telegram_saved_messages_command(command: str, config: dict[str, Any]) -> bool:
    """Open Telegram Saved Messages using its desktop shortcut (Ctrl+0), without a mouse calibration."""
    aliases = {
        "открой избранное", "избранное в тг", "избранное в телеграме", "открой избранное в тг", "открой избранное в телеграме",
        "открой избранное в телеграм", "открой избранное в телеграмме", "открой избранное в телеге",
        "открой избранное telegram", "открой телеграм избранное", "открой тг избранное",
        "открой сохраненные сообщения", "открой сохраненные сообщения в телеграме",
        "открой сохраненные сообщения в телеграмме", "открой сохраненные сообщения в тг", "открой сохраненное в телеграме",
        "открой сохраненное в тг", "открой сохраненное",
    }
    if command not in aliases:
        return False

    window = _find_telegram_window()
    if window is None:
        if not _launch_telegram_without_extra_response(config):
            helper_response(
                "Не удалось найти Telegram Desktop. Проверь путь приложения в файлах data\\helper.",
                sound_file="error",
            )
            return True
        timeout = max(2.0, min(30.0, float(config.get("telegram_open_timeout_seconds", 12))))
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            time.sleep(0.4)
            window = _find_telegram_window()
            if window is not None:
                break

    if window is None:
        helper_response("Telegram запущен, но видимое окно клиента не найдено.", sound_file="error")
        return True

    # SW_RESTORE also unmaximizes a maximized window. Call it only when Telegram is minimized.
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wintypes.BOOL
    user32.IsIconic.argtypes = [wintypes.HWND]
    user32.IsIconic.restype = wintypes.BOOL
    if user32.IsIconic(window["hwnd"]):
        user32.ShowWindow(window["hwnd"], 9)  # SW_RESTORE only if minimized.
    time.sleep(0.12)
    # Telegram Desktop's Ctrl+0 shortcut opens Saved Messages on supported builds.
    if not _send_window_shortcut(window["hwnd"], 0x30):  # VK_0
        helper_response(
            "Не удалось переключиться в Telegram. Открой окно Telegram и повтори команду.",
            sound_file="error",
        )
        return True

    time.sleep(0.25)
    print("[Telegram] Отправлен Ctrl+0 для открытия «Избранного».")
    helper_response("Открываю Избранное Telegram.", sound_file="open")
    return True


def _telegram_desktop_link(raw_url: str) -> str:
    """Convert common t.me public-group/invite URLs to Telegram Desktop tg:// links."""
    raw_url = str(raw_url or "").strip()
    parsed = urllib.parse.urlparse(raw_url)
    if parsed.scheme.casefold() == "tg":
        return raw_url
    if parsed.scheme.casefold() not in {"http", "https"} or (parsed.hostname or "").casefold() not in {
        "t.me", "www.t.me", "telegram.me", "www.telegram.me"
    }:
        raise ValueError("Укажи ссылку Telegram вида https://t.me/… или tg://… в поле music_group_url.")

    segments = [urllib.parse.unquote(part) for part in parsed.path.split("/") if part]
    if not segments:
        raise ValueError("Ссылка music_group_url не содержит имени группы или приглашения.")

    first = segments[0]
    if first.startswith("+"):
        invite = first[1:]
        if not invite:
            raise ValueError("В ссылке Telegram отсутствует код приглашения.")
        return "tg://join?invite=" + urllib.parse.quote(invite, safe="")
    if first.casefold() == "joinchat" and len(segments) >= 2:
        return "tg://join?invite=" + urllib.parse.quote(segments[1], safe="")
    if first.casefold() == "c" and len(segments) >= 3 and segments[1].isdigit() and segments[2].isdigit():
        query = urllib.parse.urlencode({"channel": segments[1], "post": segments[2]})
        return "tg://privatepost?" + query
    if not re.fullmatch(r"[A-Za-z0-9_]{5,32}", first):
        # For Telegram-supported link formats not handled above, keep the original URL.
        return raw_url
    query: dict[str, str] = {"domain": first}
    if len(segments) >= 2 and segments[1].isdigit():
        query["post"] = segments[1]
    return "tg://resolve?" + urllib.parse.urlencode(query)


def _load_music_calibration(required_point: str = "track_play_button") -> dict[str, Any]:
    """Load a calibrated Telegram UI point, with an action-specific error when missing."""
    calibration_path = DATA_DIR / "calibrations" / "music_ui_calibration.json"
    try:
        data = json.loads(calibration_path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise RuntimeError(
            r"Не выполнена калибровка Telegram. Открой Telegram и запусти modules\helper\calibrations\music_gui_calibrate.py."
        ) from exc
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Не удалось прочитать калибровку Telegram: {exc}") from exc
    point = data.get(required_point) if isinstance(data, dict) else None
    if not isinstance(point, dict) or not isinstance(point.get("x_ratio"), (int, float)) or not isinstance(point.get("y_ratio"), (int, float)):
        raise RuntimeError(
            f"Не откалибрована точка «{required_point}». Запусти modules\\helper\\calibrations\\music_gui_calibrate.py и запиши все пять точек."
        )
    return data


def _foreground_telegram_window() -> dict[str, Any] | None:
    """Return Telegram Desktop only if its own visible main window is currently foreground."""
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.GetForegroundWindow.argtypes = []
    user32.GetForegroundWindow.restype = wintypes.HWND
    foreground = user32.GetForegroundWindow()
    if not foreground:
        return None
    foreground_value = int(foreground)
    for window in enumerate_visible_windows():
        try:
            same_window = int(window.get("hwnd", 0)) == foreground_value
        except (TypeError, ValueError):
            same_window = False
        if not same_window:
            continue
        image_name = Path(str(window.get("image_path", ""))).name.casefold()
        if image_name == "telegram.exe":
            return window
    return None


def _calibrated_point_for_foreground_telegram(
    calibration: dict[str, Any], point_name: str
) -> tuple[dict[str, Any], int, int, int, int, int, int]:
    """Resolve a saved normalized point without activating, restoring, or moving a window."""
    window = _foreground_telegram_window()
    if window is None:
        raise RuntimeError("Окно Telegram сейчас не активно. Переключись в Telegram вручную и повтори команду; Джарвис не переключает окна сам.")

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.GetSystemMetrics.argtypes = [ctypes.c_int]
    user32.GetSystemMetrics.restype = ctypes.c_int
    screen_now = (int(user32.GetSystemMetrics(0)), int(user32.GetSystemMetrics(1)))
    screen_saved = tuple(int(v) for v in calibration.get("screen_size", []))
    if len(screen_saved) != 2 or screen_now != screen_saved:
        raise RuntimeError(f"Разрешение экрана изменилось: калибровка {screen_saved}, сейчас {screen_now}. Повтори калибровку Telegram.")

    left, top, width, height = _get_window_rect(window["hwnd"])
    window_saved = tuple(int(v) for v in calibration.get("window_size", []))
    if len(window_saved) != 2 or (width, height) != window_saved:
        raise RuntimeError(f"Размер окна Telegram изменился: калибровка {window_saved}, сейчас {(width, height)}. Верни прежний размер или повтори калибровку.")

    point = calibration.get(point_name)
    if not isinstance(point, dict) or not isinstance(point.get("x_ratio"), (int, float)) or not isinstance(point.get("y_ratio"), (int, float)):
        raise RuntimeError(f"Нет координат «{point_name}». Запусти modules\\helper\\calibrations\\music_gui_calibrate.py и откалибруй эту точку.")
    x = left + round(width * float(point["x_ratio"]))
    y = top + round(height * float(point["y_ratio"]))
    if not (left <= x < left + width and top <= y < top + height):
        raise RuntimeError(f"Калиброванная точка «{point_name}» находится за границами окна Telegram.")
    return window, x, y, left, top, width, height


def handle_music_transport_command(command: str, config: dict[str, Any]) -> bool:
    """Route previous/next into the same Telegram-window workflow as other music actions."""
    aliases = {
        "предыдущий трек", "включи предыдущий трек", "перейди на предыдущий трек",
        "следующий трек", "включи следующий трек", "перейди на следующий трек",
    }
    if command not in aliases:
        return False
    return handle_music_command(command, config)


def handle_telegram_voice_record_command(command: str, config: dict[str, Any]) -> bool:
    """Start/lock a Telegram voice recording with one calibrated press-and-drag gesture."""
    aliases = {
        "записать голосовое", "запиши голосовое", "записать голосовое сообщение",
        "запиши голосовое сообщение", "начни записывать голосовое", "начни запись голосового",
    }
    if command not in aliases:
        return False

    try:
        calibration = _load_music_calibration("voice_record_button")
        import pyautogui
        pyautogui.FAILSAFE = True
        drag_pixels = int(config.get("voice_message_drag_up_pixels", 120))
        drag_pixels = max(60, min(300, drag_pixels))
        old_pause = pyautogui.PAUSE
        pyautogui.PAUSE = 0
        pressed = False
        try:
            window, x, y, left, top, width, height = _calibrated_point_for_foreground_telegram(calibration, "voice_record_button")
            end_y = y - drag_pixels
            if end_y <= top + 35:
                raise RuntimeError("Точка записи слишком близко к верху окна для безопасного жеста вверх. Откалибруй микрофон внизу панели ввода.")
            # No Telegram launch, activation, keyboard input, or window resizing here.
            # This is only the requested press -> hold-drag upwards -> release gesture.
            pyautogui.moveTo(x, y, duration=0)
            time.sleep(0.04)
            pyautogui.mouseDown(button="left")
            pressed = True
            pyautogui.moveTo(x, end_y, duration=0.4)
            time.sleep(0.06)
        finally:
            if pressed:
                try:
                    pyautogui.mouseUp(button="left")
                except Exception:
                    pass
            pyautogui.PAUSE = old_pause
        print(
            f"[Голосовое] Выполнен жест удержания и перемещения вверх: "
            f"({x}, {y}) -> ({x}, {end_y}); окно «{window['title']}», размер {width}x{height}. "
            "Telegram должен продолжить/зафиксировать запись; отправку сообщения Джарвис не нажимает."
        )
        # Intentionally no spoken/audio response: it could be captured into the voice message.
    except Exception as exc:
        detail = str(exc).strip() or exc.__class__.__name__
        print(f"[Голосовое] {detail}")
        helper_response("Не получилось начать запись голосового. Открой чат Telegram, проверь калибровку и повтори команду.", sound_file="error")
    return True


def handle_music_command(command: str, config: dict[str, Any]) -> bool:
    """Handle Telegram music controls.

    Only the play command navigates to the configured music group. Stop/pause and
    previous/next operate on the Telegram window's current view immediately.
    """
    actions = {
        "включи музыку": ("track_play_button", "Включаю музыку."),
        "выключи музыку": ("stop_music_button", "Выключаю музыку."),
        "останови музыку": ("stop_music_button", "Выключаю музыку."),
        "поставь музыку на паузу": ("stop_music_button", "Ставлю музыку на паузу."),
        "пауза музыка": ("stop_music_button", "Ставлю музыку на паузу."),
        "предыдущий трек": ("previous_track_button", "Переключаю на предыдущий трек."),
        "включи предыдущий трек": ("previous_track_button", "Переключаю на предыдущий трек."),
        "перейди на предыдущий трек": ("previous_track_button", "Переключаю на предыдущий трек."),
        "следующий трек": ("next_track_button", "Переключаю на следующий трек."),
        "включи следующий трек": ("next_track_button", "Переключаю на следующий трек."),
        "перейди на следующий трек": ("next_track_button", "Переключаю на следующий трек."),
    }
    action = actions.get(command)
    if action is None:
        return False
    point_name, response = action
    needs_group_navigation = command == "включи музыку"

    try:
        window = _find_telegram_window()

        if needs_group_navigation:
            music_config = config.get("music", {})
            raw_url = config.get("music_group_url", "")
            if not raw_url and isinstance(music_config, dict):
                raw_url = music_config.get("group_url", "")
            if not isinstance(raw_url, str) or not raw_url.strip():
                helper_response(
                    "В data\\helper\\telegram.json не указана ссылка на группу музыки. Добавь music_group_url и повтори команду.",
                    sound_file="error",
                )
                print('[Настройки] Пример: "music_group_url": "https://t.me/ссылка_на_группу"')
                return True

            desktop_link = _telegram_desktop_link(raw_url)
            if os.name == "nt" and hasattr(os, "startfile"):
                try:
                    os.startfile(desktop_link)  # type: ignore[attr-defined]
                except OSError:
                    if not webbrowser.open(raw_url):
                        raise OSError("Windows не смог открыть ссылку группы Telegram.")
            elif not webbrowser.open(raw_url):
                raise OSError("Не удалось открыть ссылку группы Telegram.")
            print("[Музыка] Открываю настроенную группу Telegram…")

            if window is None:
                print("[Музыка] Видимого окна Telegram пока нет. Проверяю каждую секунду; скажи «отмена», чтобы прервать ожидание.")
                while window is None:
                    wait_or_cancel(1.0)
                    window = _find_telegram_window()
                print(f"[Музыка] Окно Telegram появилось: «{window['title']}».")

            # The deep link is asynchronous; wait only on the play path that navigates.
            try:
                navigation_wait = float(config.get("music_group_navigation_wait_seconds", 4.0))
            except (TypeError, ValueError):
                navigation_wait = 4.0
            navigation_wait = max(1.0, min(15.0, navigation_wait))
            print(f"[Музыка] Жду перехода в музыкальную группу {navigation_wait:.1f} с перед нажатием кнопки…")
            wait_or_cancel(navigation_wait)
            window = _find_telegram_window() or window
        else:
            # Stop/pause and track navigation do not need a group deep-link or delay.
            # They act on the current Telegram view, using the existing calibration.
            if window is None:
                raise RuntimeError("Не найдено открытое окно Telegram. Запусти Telegram и открой музыкальный плеер.")
            print(f"[Музыка] Команда без перехода в группу: работаю в текущем окне Telegram «{window['title']}».")

        if window is None:
            raise RuntimeError("Окно Telegram исчезло до нажатия музыкальной кнопки.")

        calibration = _load_music_calibration(point_name)
        import pyautogui
        pyautogui.FAILSAFE = True
        old_pause = pyautogui.PAUSE
        pyautogui.PAUSE = 0
        try:
            screen_now = (int(pyautogui.size().width), int(pyautogui.size().height))
            screen_saved = tuple(int(v) for v in calibration.get("screen_size", []))
            if len(screen_saved) != 2 or screen_now != screen_saved:
                raise RuntimeError(f"Разрешение экрана изменилось: калибровка {screen_saved}, сейчас {screen_now}. Выполни калибровку музыки заново.")

            # Activate Telegram without changing its size or position.
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            user32.SetForegroundWindow.argtypes = [wintypes.HWND]
            user32.SetForegroundWindow.restype = wintypes.BOOL
            user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
            user32.ShowWindow.restype = wintypes.BOOL
            user32.IsIconic.argtypes = [wintypes.HWND]
            user32.IsIconic.restype = wintypes.BOOL
            user32.GetForegroundWindow.argtypes = []
            user32.GetForegroundWindow.restype = wintypes.HWND
            if user32.IsIconic(window["hwnd"]):
                user32.ShowWindow(window["hwnd"], 9)  # restore only if minimized
            user32.SetForegroundWindow(window["hwnd"])
            foreground = user32.GetForegroundWindow()
            if not foreground or int(foreground) != int(window["hwnd"]):
                raise RuntimeError("Не удалось активировать окно Telegram. Переключись на него вручную и повтори команду.")

            left, top, width, height = _get_window_rect(window["hwnd"])
            window_saved = tuple(int(v) for v in calibration.get("window_size", []))
            if len(window_saved) != 2 or (width, height) != window_saved:
                raise RuntimeError(f"Размер окна Telegram изменился: калибровка {window_saved}, сейчас {(width, height)}. Верни прежний размер или повтори калибровку.")
            point = calibration.get(point_name)
            if not isinstance(point, dict) or not isinstance(point.get("x_ratio"), (int, float)) or not isinstance(point.get("y_ratio"), (int, float)):
                raise RuntimeError(f"Не откалибрована точка {point_name}. Запусти modules\\helper\\calibrations\\music_gui_calibrate.py и запиши все пять точек.")
            x = left + round(width * float(point["x_ratio"]))
            y = top + round(height * float(point["y_ratio"]))
            if not (left <= x < left + width and top <= y < top + height):
                raise RuntimeError(f"Точка {point_name} находится за границами окна Telegram.")
            pyautogui.click(x, y)
        finally:
            pyautogui.PAUSE = old_pause

        print(f"[Музыка] Нажата точка {point_name}: ({x}, {y}); окно «{window['title']}», размер {width}x{height}.")
        helper_response(response, sound_file="open")
    except OperationCancelled:
        clear_audio_queue()
        print("[Музыка] Ожидание отменено голосовой командой.")
        helper_response("Ожидание отменено.", sound_file="cancelled")
    except Exception as exc:
        detail = str(exc).strip() or exc.__class__.__name__
        print(f"[Музыка] {detail}")
        helper_response("Не получилось выполнить музыкальную команду. Проверь калибровку и окно Telegram.", sound_file="error")
    return True

def _window_has_document_extension(window: dict[str, Any], extension: str) -> bool:
    """Return True only when a document extension is explicitly visible in the title."""
    return any(Path(name).suffix.lower() == extension for name in _document_names_from_title(str(window.get("title", ""))))


def _file_close_shortcut(window: dict[str, Any], close_mode: str = "file") -> int | None:
    """Choose a close shortcut only when the app and requested document type agree."""
    image_name = Path(window["image_path"]).name.casefold() if window.get("image_path") else ""
    cad_apps = {"acad.exe", "acadlt.exe", "ncad.exe", "nanocad.exe", "nanocad26.exe"}
    browser_apps = {"msedge.exe", "chrome.exe", "firefox.exe", "opera.exe", "opera_gx.exe"}
    word_apps = {"winword.exe", "soffice.exe", "soffice.bin", "wps.exe"}

    # A tab is a browser-only operation and must never close the browser window.
    if close_mode == "tab":
        return 0x57 if image_name in browser_apps else None  # Ctrl+W

    # A document means .docx in a document editor; a drawing means .dwg in CAD.
    if close_mode in {"document", "file"} and image_name in word_apps and _window_has_document_extension(window, ".docx"):
        return 0x73  # Ctrl+F4
    if close_mode in {"drawing", "file"} and image_name in cad_apps and _window_has_document_extension(window, ".dwg"):
        return 0x73  # Ctrl+F4
    return None


def _close_specific_window(window: dict[str, Any], close_mode: str = "window") -> None:
    """Close a matching document/tab with a typed shortcut, or close the whole window."""
    try:
        current_windows = enumerate_visible_windows()
    except Exception as exc:
        helper_response(f"Не удалось перепроверить окно перед закрытием: {exc}", sound_file="error")
        return
    hwnd_value = int(window["hwnd"])
    current = next((item for item in current_windows if int(item["hwnd"]) == hwnd_value), None)
    if current is None:
        helper_response("Это окно уже исчезло. Повтори команду, если нужно закрыть другое окно.", sound_file="error")
        return

    if close_mode in {"file", "document", "drawing", "tab"}:
        shortcut = _file_close_shortcut(current, close_mode)
        if shortcut is None:
            if close_mode == "document":
                reason = "Не подтверждён открытый DOCX в поддерживаемом редакторе; окно оставлено открытым."
            elif close_mode == "drawing":
                reason = "Не подтверждён открытый DWG в AutoCAD/nanoCAD; окно оставлено открытым."
            elif close_mode == "tab":
                reason = "Активная вкладка не принадлежит поддерживаемому браузеру; окно оставлено открытым."
            else:
                reason = "Не удалось безопасно определить DOCX или DWG; окно оставлено открытым."
            print(f"[Закрытие] {reason} Заголовок: {current['title']!r}; процесс: {current.get('image_path', '')}")
            helper_response("Не удалось закрыть, сэр", sound_file="close_failed")
            return
        if _send_window_shortcut(current["hwnd"], shortcut):
            if close_mode == "tab":
                action = "закрыть вкладку браузера"
            elif close_mode == "drawing" or (
                close_mode == "file"
                and Path(current.get("image_path", "")).name.casefold() in {"acad.exe", "acadlt.exe", "ncad.exe", "nanocad.exe", "nanocad26.exe"}
            ):
                action = "закрыть чертёж DWG"
            else:
                action = "закрыть документ DOCX"
            helper_response(
                f"Отправил в окно «{current['title']}» команду {action}.",
                sound_file="open",
                speech_text="Как пожелаете, сэр.",
            )
        else:
            helper_response(
                "Не удалось безопасно активировать найденное окно. Закрытие не выполнено.",
                sound_file="error",
            )
        return

    # Explicit application/window closure always closes the entire window normally.
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.PostMessageW.restype = wintypes.BOOL
    if user32.PostMessageW(current["hwnd"], WM_CLOSE, 0, 0):
        helper_response(
            f"Попросил закрыть окно «{current['title']}». Если есть несохранённые изменения, приложение может спросить о сохранении.",
            sound_file="open",
            speech_text="Как пожелаете, сэр.",
        )
    else:
        helper_response("Не получилось отправить запрос на закрытие окна. Попробуй закрыть его вручную.", sound_file="error")


def close_active_document(close_mode: str = "document") -> None:
    """Close only an explicitly typed active DOCX, DWG, or browser tab."""
    try:
        windows = enumerate_visible_windows()
    except Exception as exc:
        helper_response(f"Не удалось получить список окон: {exc}", sound_file="error")
        return

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.GetForegroundWindow.argtypes = []
    user32.GetForegroundWindow.restype = wintypes.HWND
    foreground = user32.GetForegroundWindow()
    active = next((item for item in windows if int(item["hwnd"]) == int(foreground or 0)), None)
    if active is None:
        helper_response("Не вижу активного окна. Переключись в нужную программу и повтори команду.", sound_file="error")
        return

    shortcut = _file_close_shortcut(active, close_mode)
    if shortcut is None:
        if close_mode == "document":
            detail = "Текущим окном не подтверждён DOCX в Word/совместимом редакторе; ничего не закрыто."
        elif close_mode == "drawing":
            detail = "Текущим окном не подтверждён DWG в AutoCAD/nanoCAD; ничего не закрыто."
        else:
            detail = "Текущее окно не принадлежит поддерживаемому браузеру (Edge, Chrome, Firefox или Opera GX); вкладка не закрыта."
        print(f"[Закрытие] {detail} Заголовок: {active['title']!r}; процесс: {active.get('image_path', '')}")
        helper_response("Не удалось закрыть, сэр", sound_file="close_failed")
        return

    _close_specific_window(active, close_mode=close_mode)


def clear_pending_window_choices() -> None:
    global PENDING_WINDOW_CHOICES, PENDING_WINDOW_CLOSE_MODE
    PENDING_WINDOW_CHOICES = []
    PENDING_WINDOW_CLOSE_MODE = "window"
    emit_control_event("choices_clear")


def close_open_window(target: str, kind: str | None = None, app_alias: str | None = None, app_path: str | None = None) -> None:
    """Close one matching typed item or ask Windows to close an entire app window."""
    global PENDING_WINDOW_CHOICES, PENDING_WINDOW_CLOSE_MODE
    clear_pending_window_choices()
    clear_pending_minimize_choices()
    try:
        windows = enumerate_visible_windows()
    except Exception as exc:
        helper_response(f"Не удалось получить список окон: {exc}", sound_file="error")
        return

    if app_alias is not None:
        matches = close_application_windows(app_alias, app_path, windows)
        close_mode = "window"
    elif kind in {"document", "drawing", "file"}:
        if kind == "document":
            allowed_extensions = {".docx"}
        elif kind == "drawing":
            allowed_extensions = {".dwg"}
        else:
            allowed_extensions = {".docx", ".dwg"}
        matches = [
            window for window in windows
            if any(_window_has_document_extension(window, ext) for ext in allowed_extensions)
            and _target_matches_document_window(target, window["title"])
        ]
        close_mode = kind
    elif kind == "tab":
        browser_apps = {"msedge.exe", "chrome.exe", "firefox.exe", "opera.exe", "opera_gx.exe"}
        matches = [
            window for window in windows
            if Path(window.get("image_path", "")).name.casefold() in browser_apps
            and _target_matches_window(target, window["title"])
        ]
        close_mode = "tab"
    elif kind == "folder":
        matches = [window for window in windows if _target_matches_window(target, window["title"])]
        close_mode = "window"
    else:
        # An untyped name is only treated as an application/window, never as a
        # document or browser tab. Use explicit «документ», «чертёж» or «вкладка».
        matches = [window for window in windows if _target_matches_window(target, window["title"])]
        close_mode = "window"

    # Deduplicate handles in case multiple matching rules identified the same window.
    unique = {int(window["hwnd"]): window for window in matches}
    matches = list(unique.values())
    if not matches:
        if kind in {"file", "document", "drawing"}:
            cad_executables = {"ncad.exe", "nanocad.exe", "nanocad26.exe", "acad.exe", "acadlt.exe"}
            cad_windows = [
                window for window in windows
                if Path(window.get("image_path", "")).name.casefold() in cad_executables
            ]
            if kind == "drawing" and cad_windows:
                for window in cad_windows[:4]:
                    child_titles = [str(value) for value in window.get("child_titles", []) if str(value).strip()]
                    suffix = f"; дочерние подписи: {child_titles[:12]}" if child_titles else ""
                    print(f"[Окна] CAD-заголовок: {window['title']}{suffix}")
        print(f"[Закрытие] Не найдено совпадение для типа {kind!r}: {target!r}")
        helper_response("Не удалось закрыть, сэр", sound_file="close_failed")
        return
    if len(matches) > 1:
        PENDING_WINDOW_CHOICES = matches[:8]
        PENDING_WINDOW_CLOSE_MODE = close_mode
        emit_control_event("choices", title="Найдено несколько окон", kind="window", items=[{"title": str(w.get("title", "Окно")), "detail": Path(str(w.get("image_path", ""))).name or "Приложение"} for w in PENDING_WINDOW_CHOICES])
        print("[Окна] Нашёл несколько подходящих открытых окон:")
        for index, window in enumerate(PENDING_WINDOW_CHOICES, 1):
            process_name = Path(window["image_path"]).name or "неизвестен"
            print(f"  {index}. {window['title']} (процесс: {process_name})")
        helper_response(
            f"Найдено {len(PENDING_WINDOW_CHOICES)} окон. Ничего не закрыто.", sound_file="found_variants",
            speech_text=str(len(PENDING_WINDOW_CHOICES)), sound_prefix=True, pipeline_status="pending",
        )
        return

    _close_specific_window(matches[0], close_mode=close_mode)

def handle_close_command(command: str, applications: dict[str, Any]) -> bool:
    """Handle close commands; return True if the phrase was a close request."""
    explicit_prefixes = (
        ("закрой мне приложение ", "app"), ("закрой приложение ", "app"),
        ("закрой программу ", "app"), ("закрой мне программу ", "app"),
        ("закрой мне чертеж ", "drawing"), ("закрой чертеж ", "drawing"),
        ("закрой мне документ ", "document"), ("закрой документ ", "document"),
        ("закрой мне вкладку ", "tab"), ("закрой вкладку ", "tab"),
        ("закрой папку ", "folder"), ("закрой мне папку ", "folder"),
        ("закрой файл ", "file"), ("закрой мне файл ", "file"),
        ("закрой окно ", "window"), ("закрой мне окно ", "window"),
    )
    for prefix, kind in explicit_prefixes:
        if command.startswith(prefix):
            target = command[len(prefix):].strip()
            if not target:
                helper_response("Скажи, какое окно, файл, папку или приложение закрыть.", sound_file="error")
                return True
            if kind == "app":
                # Discord and Telegram minimize to tray on WM_CLOSE, so their
                # explicit app-close command shuts down their processes instead.
                if force_close_app_by_voice_name(target):
                    return True
                alias = _configured_app_for_close(target, applications)
                if alias is not None:
                    close_open_window(alias, app_alias=alias, app_path=str(applications[alias]))
                else:
                    known_alias = _known_close_app_for_target(target)
                    if known_alias:
                        close_open_window(known_alias, app_alias=known_alias)
                    else:
                        helper_response(f"«{target}» нет в списке разрешённых приложений. Добавь его в data\\helper\\applications.json, если хочешь управлять им голосом.", sound_file="error")
            elif kind == "window":
                app_alias = _known_close_app_for_target(target)
                configured_alias = _configured_app_for_close(target, applications)
                if configured_alias:
                    close_open_window(configured_alias, app_alias=configured_alias, app_path=str(applications[configured_alias]))
                elif app_alias:
                    close_open_window(app_alias, app_alias=app_alias)
                else:
                    close_open_window(target, kind=kind)
            else:
                close_open_window(target, kind=kind)
            return True

    for prefix in ("закрой мне ", "закрой "):
        if command.startswith(prefix):
            target = command[len(prefix):].strip()
            if not target:
                helper_response("Скажи, что закрыть.", sound_file="error")
                return True
            if force_close_app_by_voice_name(target):
                return True
            alias = _configured_app_for_close(target, applications)
            if alias is not None:
                close_open_window(alias, app_alias=alias, app_path=str(applications[alias]))
            else:
                known_alias = _known_close_app_for_target(target)
                if known_alias:
                    close_open_window(known_alias, app_alias=known_alias)
                else:
                    close_open_window(target)
            return True
    return False

def clear_pending_choices() -> None:
    """Forget the last ambiguous search results."""
    global PENDING_CHOICES, PENDING_KIND
    PENDING_CHOICES = []
    PENDING_KIND = None
    emit_control_event("choices_clear")


def choice_index_from_command(command: str) -> int | None:
    """Parse spoken follow-up such as 'второй вариант' or 'открой номер три'."""
    text = normalize(command).strip(" .")
    if not text:
        return None

    # Remove common natural-language wrappers, but only accept a single remaining
    # choice token so ordinary commands like 'открой папку 3 курс' aren't mistaken.
    fillers = {
        "выбери", "выбрать", "открой", "закрой", "закрыть", "мне", "нужен", "нужна", "нужно",
        "номер", "вариант", "варианта", "варианту", "пункт", "пункта", "окно", "окна", "окон",
        "результат", "результата", "папку", "папка", "файл", "документ",
        "пожалуйста", "это", "опцию", "опция",
    }
    tokens = [token for token in text.split() if token not in fillers]
    if len(tokens) != 1:
        return None

    options = {
        1: {"1", "первый", "первая", "первое", "первую", "первого", "один", "одна", "одно", "одну"},
        2: {"2", "второй", "вторая", "второе", "вторую", "второго", "два", "две", "двух"},
        3: {"3", "третий", "третья", "третье", "третью", "третьего", "три", "трех", "трёх"},
        4: {"4", "четвертый", "четвертая", "четвертое", "четвертую", "четвертого", "четыре"},
        5: {"5", "пятый", "пятая", "пятое", "пятую", "пятого", "пять"},
        6: {"6", "шестой", "шестая", "шестое", "шестую", "шестого", "шесть"},
        7: {"7", "седьмой", "седьмая", "седьмое", "седьмую", "седьмого", "семь"},
        8: {"8", "восьмой", "восьмая", "восьмое", "восьмую", "восьмого", "восемь"},
    }
    token = tokens[0].strip(" .")
    for index, words in options.items():
        if token in words:
            return index
    return None


def search_and_open(
    query: str,
    kind: str,
    roots: list[dict[str, Any]],
    allowed_extensions: set[str] | None = None,
    report_failure: bool = True,
) -> bool:
    """Search approved roots, open a unique match, or create a numbered choice list.

    Return False only when there were no matches (or no query). This lets generic
    «Открой <название>» try a file first and then a folder without speaking twice.
    """
    global PENDING_CHOICES, PENDING_KIND
    clear_pending_choices()
    clear_pending_window_choices()
    clear_pending_minimize_choices()
    query, scoped_roots = get_scope_and_query(query, roots)
    if not query:
        print("[Поиск] Команда открытия не содержит названия.")
        if report_failure:
            helper_response("Не удалось открыть, сэр", sound_file="open_failed")
        return False
    if scoped_roots and len(scoped_roots) < len(roots):
        print(f"[Поиск] Выбрана область «{scoped_roots[0]['name']}»: {scoped_roots[0]['path']}")
    elif len(roots) > 1:
        print("[Поиск] Область не указана — проверяю все разрешённые каталоги. Чтобы ускорить поиск, скажи «в документах», «на флешке» или название другой папки.")
    search_started = time.perf_counter()
    try:
        with _cancellable_search():
            matches = search_items(query, kind, scoped_roots, allowed_extensions=allowed_extensions)
    except SearchCancelled:
        clear_pending_choices()
        print(f"[Поиск] Отменён голосовой командой за {time.perf_counter() - search_started:.2f} с")
        helper_response("Поиск отменён.", sound_file="cancelled")
        return True
    print(f"[Поиск] Завершено за {time.perf_counter() - search_started:.2f} с")
    if not matches:
        extensions_note = f"; допустимые расширения: {sorted(allowed_extensions)}" if allowed_extensions else ""
        print(f"[Поиск] Ничего не найдено по запросу {query!r}{extensions_note}.")
        if report_failure:
            helper_response("Не удалось открыть, сэр", sound_file="open_failed")
        return False

    normalized_query = normalize(query)
    exact = [p for p in matches if _filename_match_score(normalized_query, p.stem if kind == "file" else p.name) >= 0.995]
    if len(exact) == 1:
        open_path(exact[0], kind)
        return True
    if len(exact) > 1:
        matches = exact
    if len(matches) == 1:
        open_path(matches[0], kind)
        return True

    PENDING_CHOICES = matches[:5]
    PENDING_KIND = kind
    emit_control_event("choices", title="Найдено несколько вариантов", kind=kind, items=[{"title": path.name, "detail": str(path.parent)} for path in PENDING_CHOICES])
    print("[Джарвис] Нашёл несколько вариантов. Пока ничего не открываю:")
    for index, path in enumerate(PENDING_CHOICES, start=1):
        print(f"  {index}. {path.name} — {path.parent}")
    helper_response(
        f"Найдено {len(PENDING_CHOICES)} вариантов.", sound_file="found_variants",
        speech_text=str(len(PENDING_CHOICES)), sound_prefix=True, pipeline_status="pending",
    )
    return True


def _is_valorant_name(phrase: str) -> bool:
    """Accept common Vosk misrecognitions of the Russian pronunciation of VALORANT."""
    candidate = normalize_command(phrase)
    candidate = re.sub(r"\b(?:в|во)\b", " ", candidate)
    compact = re.sub(r"[^a-zа-я0-9]", "", candidate, flags=re.IGNORECASE)
    aliases = {
        "валорант", "valorant", "валоран", "валоранда", "валурант", "валуранд",
        "валуран", "влорант", "влоран", "лоран", "валик", "валикранд",
        "валу ранд".replace(" ", ""), "валерант", "валорантт", "валарант",
    }
    if compact in aliases:
        return True
    # Only used after a fixed protocol prefix, so fuzzy acceptance cannot launch apps on its own.
    from difflib import SequenceMatcher
    targets = ("валорант", "valorant", "валуранд", "валурант", "валоран")
    best = max((SequenceMatcher(None, compact, target).ratio() for target in targets), default=0.0)
    return best >= (0.58 if len(compact) <= 5 else 0.68)


def _valorant_command_kind(command: str) -> str | None:
    """Return 'start' or 'continue' for exact and likely speech-to-text aliases."""
    text = normalize_command(command)
    start_prefixes = ("запусти протокол ", "запустить протокол ", "включи протокол ", "протокол ")
    for prefix in start_prefixes:
        if text.startswith(prefix):
            tail = text[len(prefix):].strip()
            if _is_valorant_name(tail):
                return "start"
    continue_prefixes = (
        "продолжай протокол ", "продолжи протокол ", "продолжить протокол ",
        "продолжай ", "продолжи ", "продолжить ", "продолжайте ",
    )
    for prefix in continue_prefixes:
        if text.startswith(prefix):
            tail = text[len(prefix):].strip()
            if tail in {"протокол", "валорант", "valorant"}:
                return "continue"
            if tail.startswith("протокол ") and _is_valorant_name(tail[len("протокол "):]):
                return "continue"
            if _is_valorant_name(tail):
                return "continue"
    return None


def _volume_number_from_phrase(value: str) -> int | None:
    """Parse a spoken or numeric percentage after Russian number canonicalization."""
    canonical = canonicalize_number_words(value)
    match = re.search(r"(?<!\w)(\d{1,3})(?!\w)", canonical)
    if not match:
        return None
    number = int(match.group(1))
    return number if 0 <= number <= 100 else None


def _pycaw_audio_utilities():
    """Import pycaw lazily so Helper can still start if volume support isn't installed."""
    try:
        from pycaw.pycaw import AudioUtilities
        return AudioUtilities, None
    except ImportError:
        return None, (
            "Для управления громкостью установи библиотеки в активное окружение Helper: "
            r".venv\Scripts\python.exe -m pip install pycaw comtypes"
        )


def _get_window_titles_by_pid() -> dict[int, list[str]]:
    """Collect visible Windows window titles grouped by process ID."""
    titles: dict[int, list[str]] = {}
    if os.name != "nt":
        return titles
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    enum_windows = user32.EnumWindows
    enum_windows.argtypes = [ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM), wintypes.LPARAM]
    enum_windows.restype = ctypes.c_bool
    is_visible = user32.IsWindowVisible
    is_visible.argtypes = [wintypes.HWND]
    is_visible.restype = ctypes.c_bool
    get_text_length = user32.GetWindowTextLengthW
    get_text_length.argtypes = [wintypes.HWND]
    get_text_length.restype = ctypes.c_int
    get_text = user32.GetWindowTextW
    get_text.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    get_text.restype = ctypes.c_int
    get_pid = user32.GetWindowThreadProcessId
    get_pid.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    get_pid.restype = wintypes.DWORD

    callback_type = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
    def callback(hwnd, _lparam):
        if not is_visible(hwnd):
            return True
        length = get_text_length(hwnd)
        if length <= 0:
            return True
        buffer = ctypes.create_unicode_buffer(min(length + 1, 2048))
        get_text(hwnd, buffer, len(buffer))
        title = buffer.value.strip()
        if not title:
            return True
        pid = wintypes.DWORD()
        get_pid(hwnd, ctypes.byref(pid))
        if pid.value:
            titles.setdefault(int(pid.value), []).append(title)
        return True
    enum_windows(callback_type(callback), 0)
    return titles


def _audio_sessions(AudioUtilities):
    try:
        return list(AudioUtilities.GetAllSessions())
    except Exception as exc:
        raise RuntimeError(f"Не удалось получить список аудиосессий Windows: {exc}") from exc


def _session_process_name(session) -> str:
    try:
        process = session.Process
        return process.name() if process else ""
    except Exception:
        return ""


def _session_volume(session) -> float:
    return float(session.SimpleAudioVolume.GetMasterVolume())


def _set_session_volume(session, value: float) -> None:
    session.SimpleAudioVolume.SetMasterVolume(max(0.0, min(1.0, value)), None)


def _get_endpoint_volume(AudioUtilities, microphone: bool = False):
    if microphone:
        getter = getattr(AudioUtilities, "GetMicrophone", None)
        if getter is None:
            raise RuntimeError(
                "Текущая версия pycaw не предоставляет доступ к устройству записи. "
                "Обнови библиотеки: .venv\\Scripts\\python.exe -m pip install --upgrade pycaw comtypes"
            )
        device = getter()
    else:
        device = AudioUtilities.GetSpeakers()
    if device is None:
        raise RuntimeError("Не удалось найти устройство звука Windows.")
    endpoint = getattr(device, "EndpointVolume", None)
    if endpoint is None:
        # Some pycaw versions return a raw IUnknown pointer from Activate. Cast it
        # explicitly below; otherwise mic queries fail with missing-method errors.
        try:
            from pycaw.pycaw import IAudioEndpointVolume
            from comtypes import CLSCTX_ALL
            endpoint = device.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None)
        except Exception as exc:
            raise RuntimeError(f"Не удалось получить доступ к устройству звука: {exc}") from exc
    return _endpoint_volume_interface(endpoint)


def _set_endpoint_scalar(endpoint, value: float) -> None:
    endpoint.SetMasterVolumeLevelScalar(max(0.0, min(1.0, value)), None)


def _get_endpoint_scalar(endpoint) -> float:
    return float(endpoint.GetMasterVolumeLevelScalar())


# Stable voice aliases -> process name stems. Display/window titles are checked too,
# but these aliases keep volume control working when Telegram changes its chat title.
AUDIO_APP_PROCESS_ALIASES: dict[str, set[str]] = {
    "telegram": {"telegram", "telegram desktop", "телеграм", "телеграмм", "телега", "телеграмма", "телеграму"},
    "opera": {"opera", "опера", "opera gx", "опера gx", "опера гх", "опера джи икс", "опера г икс", "опера гикс", "опера гэ икс"},
    "opera_gx": {"opera gx", "опера gx", "опера гх", "опера джи икс", "опера г икс", "опера гикс", "опера гэ икс"},
    "discord": {"discord", "дискорд", "дискорда", "дискорду", "дис"},
    "chrome": {"chrome", "хром", "гугл хром", "google chrome"},
    "firefox": {"firefox", "фаерфокс", "файрфокс", "мозилла", "мозилла фаерфокс"},
    "ncad": {"nanocad", "nano cad", "нано кад", "нанокад", "нанокан", "нано кэд"},
    "steam": {"steam", "стим"},
    "spotify": {"spotify", "спотифай", "споти фай"},
}


def _audio_process_stems_for_target(target: str) -> set[str]:
    target_norm = normalize(target)
    compact = re.sub(r"\s+", "", target_norm)
    for stem, aliases in AUDIO_APP_PROCESS_ALIASES.items():
        for alias in aliases:
            alias_norm = normalize(alias)
            if target_norm == alias_norm or compact == re.sub(r"\s+", "", alias_norm):
                if stem in {"opera", "opera_gx"} and any(token in alias_norm for token in ("gx", "гх", "джи икс", "г икс", "гикс", "гэ икс")):
                    return {"opera", "opera_gx"}
                if stem == "opera_gx":
                    return {"opera", "opera_gx"}
                return {stem}
    return set()


def _endpoint_volume_interface(endpoint):
    """Cast pycaw's raw IUnknown pointer to IAudioEndpointVolume across pycaw versions."""
    if hasattr(endpoint, "GetMasterVolumeLevelScalar") and hasattr(endpoint, "SetMasterVolumeLevelScalar"):
        return endpoint
    try:
        from pycaw.pycaw import IAudioEndpointVolume
        return ctypes.cast(endpoint, ctypes.POINTER(IAudioEndpointVolume))
    except Exception as exc:
        raise RuntimeError(f"Не удалось преобразовать COM-интерфейс устройства в IAudioEndpointVolume: {exc}") from exc


def handle_volume_command(command: str) -> bool:
    """Handle master/app-session/microphone volume commands; values are percentages 0..100."""
    text = normalize_command(command)
    # Normalize number words only for the command's numeric portion. This does not
    # affect the user's configured file names or any other intent routing.
    numeric_text = canonicalize_number_words(text)

    mic_query = text in {
        "какая громкость у микрофона", "какая громкость микрофона",
        "какая громкостью микрофона", "какая громкость микрофону",
        "громкость у микрофона", "громкость микрофона", "громкость микрофона какая",
        "сколько громкость микрофона", "узнай громкость микрофона",
        "какой уровень микрофона", "уровень микрофона", "узнай уровень микрофона",
    }
    mic_max = text in {
        "микрофон на максимум", "микрофон на максимальную громкость",
        "установи микрофон на максимум", "поставь микрофон на максимум",
        "громкость микрофона на максимум", "увеличь громкость микрофона на максимум",
    }
    master_query = text in {"какая общая громкость", "какая громкость общая", "какая громкость на компьютере", "громкость компьютера"}

    target_kind: str | None = None
    target_name = ""
    operation = "set"
    value: int | None = None

    if mic_query:
        target_kind = "mic_query"
    elif mic_max:
        target_kind, operation, value = "mic", "set", 100
    elif master_query:
        target_kind = "master_query"
    else:
        # Master device: «громкость общую на 50», «громкость общую уменьшить на 10».
        match = re.fullmatch(r"громкость\s+(?:общую|общая|компьютера)\s+(?:(увеличить|уменьшить)\s+на\s+|на\s+)?(\d{1,3})", numeric_text)
        if match:
            operation = "increase" if match.group(1) == "увеличить" else "decrease" if match.group(1) == "уменьшить" else "set"
            value = int(match.group(2))
            target_kind = "master"
        else:
            # Accept stable app aliases («громкость телеграмм на 30») as well as
            # changing window titles («громкость окна избранное уменьшить на 10»).
            match = re.fullmatch(
                r"громкость\s+(?:(?:окна|приложения)\s+)?(.+?)\s+"
                r"(?:(увеличить|уменьшить)\s+на\s+|на\s+)(\d{1,3})",
                numeric_text,
            )
            if match:
                target_kind = "app"
                target_name = match.group(1).strip()
                operation = "increase" if match.group(2) == "увеличить" else "decrease" if match.group(2) == "уменьшить" else "set"
                value = int(match.group(3))

    if target_kind is None:
        return False

    AudioUtilities, dependency_error = _pycaw_audio_utilities()
    if dependency_error:
        helper_response(dependency_error, sound_file="error", speech_text="Не установлены библиотеки управления звуком.")
        return True

    try:
        if target_kind in {"mic_query", "mic"}:
            endpoint = _get_endpoint_volume(AudioUtilities, microphone=True)
            current = _get_endpoint_scalar(endpoint)
            if target_kind == "mic_query":
                percent = round(current * 100)
                message = f"Громкость микрофона сейчас {percent} процентов."
                print(f"[Громкость микрофона] {percent}%")
                helper_response(message, sound_file="mic_volume_query", speech_text=f"{percent} процентов", sound_prefix=True)
                return True
            assert value is not None
            _set_endpoint_scalar(endpoint, 1.0)
            message = "Громкость микрофона установлена на максимум, 100 процентов."
            print("[Громкость микрофона] Установлено 100%")
            helper_response(message, sound_file="open", speech_text="Громкость микрофона на максимуме.")
            return True

        if target_kind in {"master_query", "master"}:
            endpoint = _get_endpoint_volume(AudioUtilities, microphone=False)
            current = _get_endpoint_scalar(endpoint)
            if target_kind == "master_query":
                percent = round(current * 100)
                message = f"Общая громкость компьютера сейчас {percent} процентов."
                print(f"[Громкость] Общая громкость: {percent}%")
                helper_response(message, sound_file="master_volume_query", speech_text=f"{percent} процентов", sound_prefix=True)
                return True
            assert value is not None
            if not 0 <= value <= 100:
                helper_response("Укажи громкость числом от 0 до 100.", sound_file="error")
                return True
            new_value = value / 100 if operation == "set" else max(0.0, current + (value / 100 if operation == "increase" else -value / 100))
            _set_endpoint_scalar(endpoint, new_value)
            percent = round(new_value * 100)
            message = f"Общая громкость установлена на {percent} процентов." if operation == "set" else f"Общая громкость изменена на {percent} процентов."
            print(f"[Громкость] Общая громкость: {percent}%")
            helper_response(message, sound_file="open", speech_text=message)
            return True

        assert target_kind == "app" and value is not None
        if not 0 <= value <= 100:
            helper_response("Укажи громкость числом от 0 до 100.", sound_file="error")
            return True
        sessions = _audio_sessions(AudioUtilities)
        titles_by_pid = _get_window_titles_by_pid()
        target_normalized = normalize(target_name)
        target_process_stems = _audio_process_stems_for_target(target_name)
        matches = []
        seen = set()
        for session in sessions:
            if not getattr(session, "ProcessId", 0) or not getattr(session, "SimpleAudioVolume", None):
                continue
            process_name = _session_process_name(session)
            pid = int(session.ProcessId)
            session_title = str(getattr(session, "DisplayName", "") or "")
            process_stem = normalize(Path(process_name).stem) if process_name else ""
            candidates = [process_name, process_stem, session_title, *titles_by_pid.get(pid, [])]
            candidates = [normalize(candidate) for candidate in candidates if candidate]
            title_or_name_match = any(
                target_normalized and (target_normalized == candidate or target_normalized in candidate or candidate in target_normalized)
                for candidate in candidates
            )
            process_alias_match = bool(target_process_stems and process_stem in target_process_stems)
            if not title_or_name_match and not process_alias_match:
                continue
            identity = (pid, id(session))
            if identity not in seen:
                matches.append(session)
                seen.add(identity)
        if not matches:
            message = (
                f"Не нашёл активную аудиосессию приложения «{target_name}». "
                "Запусти в нём звук и повтори команду: Windows создаёт сессию громкости приложения "
                "обычно после начала воспроизведения. Название окна при этом не обязательно."
            )
            print(f"[Громкость окна] {message}")
            helper_response(message, sound_file="error")
            return True
        new_values = []
        for session in matches:
            current = _session_volume(session)
            new_value = value / 100 if operation == "set" else max(0.0, min(1.0, current + (value / 100 if operation == "increase" else -value / 100)))
            _set_session_volume(session, new_value)
            new_values.append(round(new_value * 100))
        # Use the stable app label when an executable alias matched, otherwise keep the
        # actual window-title wording for targets such as «Избранное».
        target_label = "приложения" if target_process_stems else "окна"
        if len(new_values) == 1:
            message = f"Громкость {target_label} «{target_name}» установлена на {new_values[0]} процентов." if operation == "set" else f"Громкость {target_label} «{target_name}» изменена; теперь {new_values[0]} процентов."
        else:
            message = f"Изменил громкость для {len(new_values)} аудиосессий {target_label} «{target_name}». Уровни: {', '.join(map(str, new_values))} процентов."
        print(f"[Громкость окна] {message}")
        helper_response(message, sound_file="open", speech_text=message)
        return True
    except Exception as exc:
        message = f"Не удалось изменить громкость: {exc}"
        print(f"[Громкость] {message}")
        helper_response(message, sound_file="error", speech_text="Не удалось изменить громкость.")
        return True


SEQUENCE_COMMAND_STARTERS = (
    "открой", "запусти", "включи", "закрой", "выключи", "отключи", "заверши",
    "полностью закрой", "сверни", "свернуть", "минимизируй", "напомни", "вычисли",
    "громкость", "микрофон", "какая", "какой", "сколько", "что на улице", "погода",
    "предыдущий трек", "следующий трек", "записать голосовое", "запиши голосовое",
    "протокол", "продолжай протокол", "верни", "восстанови", "обнови индекс", "обнови поиск", "отмена",
)


def _looks_like_command_start(part: str) -> bool:
    part = normalize_command(part)
    return any(part == starter or part.startswith(starter + " ") for starter in SEQUENCE_COMMAND_STARTERS)


def split_command_sequence(command: str) -> list[str] | None:
    """Split only when each side of Russian 'и' starts with a recognizable command intent."""
    parts = [part.strip() for part in re.split(r"\s+и\s+", normalize_command(command)) if part.strip()]
    if len(parts) < 2 or not all(_looks_like_command_start(part) for part in parts):
        return None
    return parts


def _execute_command_sequence(parts: list[str], config: dict[str, Any], roots: list[dict[str, Any]]) -> bool:
    """Execute at most three independent voice commands in order, stopping for choices or shutdown."""
    if len(parts) > 3:
        helper_response(
            "За один запрос можно выполнить максимум три команды. Раздели запрос на три действия или меньше.",
            sound_file="error",
        )
        print(f"[Последовательность] Отклонено: распознано {len(parts)} команд; ничего не запускал.")
        return False

    print(f"[Последовательность] Выполняю {len(parts)} команды по порядку.")
    for index, part in enumerate(parts, start=1):
        print(f"[Последовательность] Команда {index}/{len(parts)}: {part}")
        if handle_command(part, config, roots):
            return True
        if PENDING_CHOICES or PENDING_WINDOW_CHOICES or PENDING_MINIMIZE_CHOICES or PENDING_CODEWORD_FLOW:
            if index < len(parts):
                print(f"[Последовательность] Приостановлена после команды {index}: требуется выбор/дополнительный шаг. Остальные команды не выполнялись.")
            break
    return False


def _get_folder_manager_for_voice():
    """Load the exact Folders service belonging to this Helper project.

    Another installed package named ``folders`` must not shadow the project's
    modules/folders package, otherwise the voice flow can read a different store
    (or fail before it ever reaches code_words.json).
    """
    import importlib

    modules_root = (PROJECT_ROOT / "modules").resolve()
    service_file = (modules_root / "folders" / "service.py").resolve()
    if not service_file.is_file():
        raise RuntimeError(f"Не найден сервис Folders: {service_file}")

    modules_root_text = str(modules_root)
    while modules_root_text in sys.path:
        sys.path.remove(modules_root_text)
    sys.path.insert(0, modules_root_text)

    # If a different third-party/local `folders` package was imported earlier,
    # evict only that mismatched module so Python resolves the project package.
    existing_service = sys.modules.get("folders.service")
    existing_package = sys.modules.get("folders")
    existing_file = getattr(existing_service, "__file__", None)
    package_paths = list(getattr(existing_package, "__path__", []) or [])
    wrong_service = bool(existing_file and Path(existing_file).resolve() != service_file)
    wrong_package = bool(package_paths and Path(package_paths[0]).resolve() != service_file.parent)
    if wrong_service or wrong_package:
        sys.modules.pop("folders.service", None)
        sys.modules.pop("folders", None)

    service_module = importlib.import_module("folders.service")
    loaded_file = Path(getattr(service_module, "__file__", "")).resolve()
    if loaded_file != service_file:
        raise RuntimeError(
            "Загружен посторонний модуль folders.service: "
            f"{loaded_file}; ожидался {service_file}"
        )
    return service_module.FolderManager(PROJECT_ROOT / "data" / "folders")


def _clear_pending_codeword_flow() -> None:
    global PENDING_CODEWORD_FLOW
    PENDING_CODEWORD_FLOW = None
    emit_control_event("choices_clear")


def _start_codeword_folder_flow(action: str) -> None:
    global PENDING_CODEWORD_FLOW
    label = "разблокировки" if action == "unlock" else "блокировки"
    try:
        manager = _get_folder_manager_for_voice()
        entries = manager.list_codeword_folders(action)[:8]
        if not entries:
            all_entries = manager.get_codeword_entries()
            existing = [item for item in all_entries if item.get("exists")]
            missing = [item for item in all_entries if not item.get("exists")]
            if not all_entries:
                detail = "В хранилище пока нет привязанных папок. Добавь папку и кодовое слово в Folders → Настройки → Кодовые слова."
            elif not existing:
                detail = "Привязки найдены, но сами папки недоступны. Проверь пути в настройках кодовых слов."
            elif action == "lock" and all(item.get("locked") for item in existing):
                detail = "Все найденные папки с кодовыми словами уже зашифрованы. Для повторной блокировки сначала расшифруй одну из них."
            elif action == "unlock" and not any(item.get("locked") for item in existing):
                detail = "Все найденные папки с кодовыми словами уже расшифрованы. Сейчас нечего разблокировать."
            else:
                detail = "Нет доступных папок для этого действия. Проверь состояние привязанных папок в настройках."
            if missing:
                detail += f" Не найдено путей: {len(missing)}."
            print(
                f"[Кодовые слова] Хранилище: {manager.codeword_vault_file}. "
                f"Привязано: {len(all_entries)}, доступно: {len(entries)}, "
                f"найдено папок: {len(existing)}, отсутствует: {len(missing)}."
            )
            helper_response(detail, sound_file="error")
            return
    except Exception as exc:
        expected_store = PROJECT_ROOT / "data" / "folders" / "code_words.json"
        print(f"[Кодовые слова] Не удалось прочитать список. Ожидаемое хранилище: {expected_store}")
        print(f"[Кодовые слова] Причина: {type(exc).__name__}: {exc}")
        helper_response(
            "Не удалось прочитать список кодовых слов. Подробная причина записана в консоли Helper.",
            sound_file="error",
        )
        return
    clear_pending_choices()
    clear_pending_window_choices()
    clear_pending_minimize_choices()

    # Remove any click signal left by a previous/crashed Control Center session.
    # The per-list token below is the authoritative guard; removing the file is an
    # additional cleanup and must never be treated as a selection.
    stale_choice_signal = CONFIG_PATH.parent / ".helper_panel_choice.json"
    try:
        stale_choice_signal.unlink(missing_ok=True)
    except OSError as exc:
        print(f"[Кодовые слова] Не удалось удалить старый сигнал выбора: {exc}")

    choice_id = uuid.uuid4().hex
    PENDING_CODEWORD_FLOW = {
        "action": action,
        "stage": "select",
        "entries": entries,
        "attempts": 0,
        "choice_id": choice_id,
        "created_at": time.time(),
    }
    title = "Выбери папку для расшифровки" if action == "unlock" else "Выбери папку для шифрования"
    emit_control_event(
        "choices",
        title=title,
        kind="folder",
        choice_id=choice_id,
        items=[{"title": item.get("name", "Папка"), "detail": item.get("path", "")} for item in entries],
    )
    print(f"[Кодовые слова] Найдено папок для {label}: {len(entries)}. Операция не начнётся до явного выбора пункта.")
    if len(entries) == 1:
        prompt = "Нашёл одну папку. Выбери её в окне или скажи «один». Без выбора ничего не произойдёт."
    else:
        prompt = f"Найдено вариантов: {len(entries)}. Выбери номер в окне или назови его голосом."
    helper_response(prompt, sound_file="folder_select", pipeline_status="pending")


def _handle_pending_codeword_flow(command: str) -> None:
    """Consume a pending folder selection or spoken code word; never log the secret."""
    global PENDING_CODEWORD_FLOW
    flow = PENDING_CODEWORD_FLOW or {}
    if command in {"отмена", "отмени", "джарвис отмена", "ева отмена"}:
        _clear_pending_codeword_flow()
        helper_response("Хорошо, операцию с папкой отменил.", sound_file="cancelled")
        return

    stage = str(flow.get("stage", ""))
    action = str(flow.get("action", ""))
    if stage == "select":
        selected_index = choice_index_from_command(command)
        entries = flow.get("entries", [])
        if selected_index is None:
            helper_response("Ожидается номер папки или команда «отмена».", speak=False, pipeline_status="pending")
            return
        if selected_index < 1 or selected_index > len(entries):
            helper_response(f"В списке только {len(entries)} папок. Скажи номер от 1 до {len(entries)} или «отмена».", sound_file="error")
            return
        selected = dict(entries[selected_index - 1])
        emit_control_event("choices_clear")
        if action == "unlock":
            flow["stage"] = "codeword"
            flow["selected"] = selected
            flow["attempts"] = 0
            # Sound event 'choose' is a fixed recording saying "Выберите номер
            # варианта". Reusing it here caused Helper to repeat the wrong prompt
            # after the user had already selected a folder. Use dynamic local TTS.
            folder_name = str(selected.get("name", "Папка"))
            prompt = f"Назови кодовое слово для папки «{folder_name}»."
            helper_response(
                prompt, sound_file="folder_codeword_prompt", speech_text=f"{folder_name}.", sound_prefix=True,
            )
            print("[Кодовые слова] Папка выбрана. Ожидаю кодовое слово; новые команды не выполняются до завершения операции.", flush=True)
            return
        if action == "lock":
            flow["stage"] = "processing"
            _set_codeword_operation_active(True)
            try:
                helper_response("Начинаю шифрование выбранной папки. Это может занять некоторое время.", sound_file="folder_encrypt_start", pipeline_status="pending")
                print(f"[Кодовые слова] Начато шифрование папки «{selected.get('name', 'Папка')}».", flush=True)
                manager = _get_folder_manager_for_voice()
                # Revalidate state immediately before touching files. A stale or
                # duplicated selection must never encrypt an already locked folder.
                still_available = manager.list_codeword_folders("lock")
                selected_path = str(selected.get("path", ""))
                if not any(str(item.get("path", "")).casefold() == selected_path.casefold() for item in still_available):
                    raise RuntimeError("Эта папка больше не доступна для блокировки. Обнови список и попробуй снова.")
                result = manager.lock_folder_by_codeword(selected_path, progress_callback=make_folder_operation_progress("lock", str(selected.get("name", "Папка"))))
                _clear_pending_codeword_flow()
                message = f"Папка «{selected.get('name', 'Папка')}» заблокирована. Процесс завершён. Зашифровано файлов: {result.get('encrypted_count', 0)}."
                if result.get("warning"):
                    message += " " + str(result["warning"])
                print(f"[Кодовые слова] Завершено шифрование выбранной папки; файлов: {result.get('encrypted_count', 0)}.")
                helper_response(message, sound_file="open", speech_text=message)
            except Exception as exc:
                _clear_pending_codeword_flow()
                print(f"[Кодовые слова] Не удалось заблокировать выбранную папку: {exc}")
                helper_response(f"Не удалось заблокировать папку «{selected.get('name', 'Папка')}». {exc}", sound_file="error")
            finally:
                emit_folder_operation_progress({"active": False, "operation": "lock", "phase": "finished", "percent": 100})
                _set_codeword_operation_active(False)
            return
        _clear_pending_codeword_flow()
        helper_response("Не удалось определить действие с папкой.", sound_file="error")
        return

    if stage == "codeword" and action == "unlock":
        selected = dict(flow.get("selected", {}))
        code_word = normalize_command(command)
        if not code_word:
            helper_response("Не расслышал кодовое слово. Повтори его или скажи «отмена».", sound_file="error")
            return
        flow["stage"] = "processing"
        _set_codeword_operation_active(True)
        try:
            manager = _get_folder_manager_for_voice()
            selected_path = str(selected.get("path", ""))
            still_available = manager.list_codeword_folders("unlock")
            if not any(str(item.get("path", "")).casefold() == selected_path.casefold() for item in still_available):
                raise RuntimeError("Эта папка больше не доступна для расшифровки. Обнови список и попробуй снова.")
            helper_response("Начинаю расшифровку выбранной папки. Это может занять некоторое время.", sound_file="folder_decrypt_start", pipeline_status="pending")
            print(f"[Кодовые слова] Начата расшифровка папки «{selected.get('name', 'Папка')}». На время операции распознавание команд отключено.", flush=True)
            result = manager.unlock_folder_by_codeword(selected_path, code_word, progress_callback=make_folder_operation_progress("unlock", str(selected.get("name", "Папка"))))
            _clear_pending_codeword_flow()
            message = f"Папка «{selected.get('name', 'Папка')}» расшифрована. Процесс завершён. Восстановлено файлов: {result.get('decrypted_count', 0)}."
            if result.get("warning"):
                message += " " + str(result["warning"])
            print(f"[Кодовые слова] Завершена расшифровка выбранной папки; восстановлено файлов: {result.get('decrypted_count', 0)}.")
            helper_response(message, sound_file="open", speech_text=message)
        except Exception as exc:
            if "Кодовое слово не подходит" not in str(exc):
                _clear_pending_codeword_flow()
                print(f"[Кодовые слова] Не удалось завершить расшифровку выбранной папки: {exc}")
                helper_response("Не удалось завершить расшифровку выбранной папки. Проверь, что папка доступна, а сохранённый пароль действителен.", sound_file="error")
                return
            flow["stage"] = "codeword"
            flow["attempts"] = int(flow.get("attempts", 0)) + 1
            # Only a generic result is surfaced. Neither the spoken phrase nor its hash
            # is written into the diagnostic pipeline or console.
            if flow["attempts"] >= 3:
                _clear_pending_codeword_flow()
                helper_response("Не удалось подтвердить кодовое слово. Число попыток исчерпано, операция отменена.", sound_file="error")
            else:
                helper_response("Кодовое слово не подошло. Попробуй ещё раз или скажи «отмена».", sound_file="error")
        finally:
            emit_folder_operation_progress({"active": False, "operation": "unlock", "phase": "finished", "percent": 100})
            _set_codeword_operation_active(False)
        return

    _clear_pending_codeword_flow()
    helper_response("Ожидающий запрос к кодовым словам сброшен.", sound_file="error")


def _handle_command_impl(
    raw_command: str,
    config: dict[str, Any],
    roots: list[dict[str, Any]],
) -> bool:
    """Handle one recognized command. Return True when shutdown was requested."""
    global ACTIVE_VOICE_PACK, ACTIVE_WAKE_WORDS, CURRENT_ROOTS, PENDING_CODEWORD_FLOW
    command = strip_active_wake_prefix(raw_command)
    command = re.sub(r"^(?:пожалуйста)[\s,.-]+", "", command).strip()
    pending_code_command = normalize_command(command)
    if CODEWORD_OPERATION_ACTIVE.is_set():
        print("[Кодовые слова] Команда проигнорирована: выполняется операция с папкой.", flush=True)
        return False
    if PENDING_CODEWORD_FLOW is not None:
        _handle_pending_codeword_flow(pending_code_command)
        return False
    command = apply_saved_command_aliases(command)
    # Removable/mapped drives may appear after helper_Start runs at Windows login.
    roots = configured_folders(config, report_unavailable=False)
    # Keep the global safety allowlist synchronized with the latest roots. This matters
    # when helper_Start runs before a removable/external drive is mounted at Windows login.
    CURRENT_ROOTS = roots
    if not command:
        helper_response("Команда не распознана. Попробуй сказать её ещё раз.", sound_file="error")
        return False

    print(f"\n[Команда] {command}")

    # Voice shutdown: "Джарвис, выключись". Checked before everything else so a pending choice
    # list cannot swallow it. Returning True makes main() leave its loop and exit with code 0.
    if is_shutdown_command(command):
        print("[Остановка] Получена голосовая команда выключения Helper.", flush=True)
        helper_response(voice_phrase("shutdown") or "Выключаюсь. До встречи.", sound_file="shutdown")
        clear_audio_queue()
        return True

    if command in {"расшифруй папку", "разблокируй папку", "открой зашифрованную папку"} or command.startswith(("расшифруй папку ", "разблокируй папку ")):
        _start_codeword_folder_flow("unlock")
        return False
    if command in {"заблокируй папку", "зашифруй папку"} or command.startswith(("заблокируй папку ", "зашифруй папку ")):
        _start_codeword_folder_flow("lock")
        return False

    # VALORANT, display restoration, and XAMPP are ordinary user-built protocols now.
    # All user scenarios run through the same generic step executor.
    custom_protocol = match_custom_protocol(command, config)
    if custom_protocol is not None:
        custom_id = str(custom_protocol.get("id", ""))
        if not protocol_is_enabled(config, f"custom:{custom_id}"):
            protocol_disabled_reply(str(custom_protocol.get("name", "пользовательский")))
            return False
        clear_pending_choices()
        clear_pending_window_choices()
        clear_pending_minimize_choices()
        try:
            custom_ok, custom_message = run_custom_protocol(custom_protocol, config)
        except OperationCancelled:
            clear_audio_queue()
            custom_ok = False
            custom_message = f"Протокол «{custom_protocol.get('name', 'пользовательский')}» отменён голосовой командой."
        print(f"[Пользовательский протокол] {custom_message}")
        helper_response(custom_message, sound_file="open" if custom_ok else "error", speech_text=custom_message)
        return False

    # YouTube player controls are routed before pending result lists, so they cannot
    # accidentally become a file search or a numbered-choice response.
    if handle_youtube_player_command(command, config):
        return False

    # Follow-up choices for files/folders/windows must be spoken directly without a new wake word.
    # Ignore stale microphone audio produced by the previous TTS/MP3 prompt; main() also clears
    # the queue after command dispatch so only the user's next utterance is considered.
    if not (PENDING_CHOICES or PENDING_WINDOW_CHOICES or PENDING_MINIMIZE_CHOICES or PENDING_CODEWORD_FLOW):
        sequence_parts = split_command_sequence(command)
        if sequence_parts:
            return _execute_command_sequence(sequence_parts, config, roots)

    # Weather actions are sent to the Control Center process that owns the native Weather engine.
    if handle_weather_effect_command(command):
        return False

    # Fixed-city weather lookup. No speech audio is sent to the network.
    if handle_weather_command(command, config):
        return False

    # A voice message gesture only works when Telegram is already the foreground window.
    if handle_telegram_voice_record_command(command, config):
        return False

    # Previous/next controls are calibrated in Telegram and never open or activate the app.
    if handle_music_transport_command(command, config):
        return False

    # Telegram Saved Messages uses the Telegram Desktop shortcut Ctrl+0 (no link or coordinate calibration).
    if handle_telegram_saved_messages_command(command, config):
        return False

    # Music opens the configured Telegram group and clicks the calibrated play button of the bottom track.
    if handle_music_command(command, config):
        return False

    # Telegram contacts are mapped locally in config.json; only a public username link is opened.
    if handle_telegram_chat_command(command, config):
        return False

    # Windows master volume, per-application audio sessions, and microphone level.
    if handle_volume_command(command):
        return False

    # Handle process-stop phrases before pending-choice handlers, so a previous
    # ambiguous file/window search cannot swallow a request to exit Discord/Telegram.
    special_close_prefixes = (
        "закрой мне приложение ", "закрой приложение ", "закрой мне программу ",
        "закрой программу ", "закрой мне ", "закрой ", "выключи ",
        "отключи ", "заверши ", "полностью закрой ", "закрой полностью ",
        "заверши процесс ",
    )
    for prefix in special_close_prefixes:
        if command.startswith(prefix):
            target = command[len(prefix):].strip()
            if force_close_app_by_voice_name(target):
                return False

    if command in {"обнови индекс", "обнови поиск", "переиндексируй файлы", "переиндексируй папки", "обнови индекс поиска"}:
        SEARCH_INDEX_CACHE.clear()
        helper_response(
            "Индекс поиска очищен. Следующий поиск обновит список файлов и папок.",
            sound_file="search_index_cleared",
            speech_text="Следующий поиск обновит список файлов и папок.",
            sound_prefix=True,
        )
        return False

    if command == "отмена":
        had_pending = bool(PENDING_CHOICES or PENDING_WINDOW_CHOICES or PENDING_MINIMIZE_CHOICES or PENDING_CODEWORD_FLOW)
        clear_pending_choices()
        clear_pending_window_choices()
        clear_pending_minimize_choices()
        if had_pending:
            helper_response("Хорошо, отменил текущий выбор или этап протокола.", sound_file="cancelled")
        else:
            helper_response("Хорошо.")
        return False

    # Relative reminders are local and persist in reminders.json across restarts.
    if command.startswith(("напомни ", "напомни мне ")):
        clear_pending_choices()
        clear_pending_window_choices()
        clear_pending_minimize_choices()
        parsed_reminder = parse_reminder_command(command)
        if parsed_reminder is None:
            helper_response("Не понял напоминание. Скажи, например: «напомни через 20 минут повесить вещи сушиться».", sound_file="error")
        else:
            seconds, reminder_text, duration_label = parsed_reminder
            add_reminder(seconds, reminder_text, duration_label)
        return False

    # Basic arithmetic: addition, subtraction, multiplication, division, powers, roots and percentages.
    # Calculator commands always begin with «вычисли».
    is_calculation = command == "вычисли" or command.startswith("вычисли ")
    if is_calculation:
        clear_pending_choices()
        clear_pending_window_choices()
        clear_pending_minimize_choices()
        try:
            parsed_calculation = parse_calculation_command(command)
            if parsed_calculation is None:
                helper_response(
                    "Не удалось разобрать пример. Например: «вычисли 12 умножить на 3» или «вычисли корень из 81».",
                    sound_file="error",
                )
            else:
                expression_label, result = parsed_calculation
                result_text = format_calculation_result(result)
                if result.adjusted() > 30:
                    raise ValueError("Получилось слишком большое число для голосового ответа.")
                print(f"[Вычисление] {expression_label} = {result_text}")
                helper_response(f"{expression_label} = {result_text}.", speech_text=result_text)
        except ZeroDivisionError:
            helper_response("На ноль делить нельзя.", sound_file="division_by_zero")
        except (ValueError, InvalidOperation, ArithmeticError) as exc:
            detail = str(exc).strip() or "Не удалось вычислить выражение."
            helper_response(detail, speech_text=detail)
        return False

    # Minimize all open windows. We intentionally do not close processes; the console
    # can also be minimized, but the assistant keeps listening in the background.
    if command in {"сверни все", "сверни все окна", "свернуть все окна", "свернуть все", "минимизируй все окна"}:
        clear_pending_choices()
        clear_pending_window_choices()
        clear_pending_minimize_choices()
        helper_response("Сворачиваю все окна.", sound_file="open", speech_text="Как пожелаете, сэр.")
        count = minimize_all_windows()
        print(f"[Сворачивание] Свёрнуто окон: {count}")
        return False

    # Follow-up selection for an ambiguous minimize command.
    if PENDING_MINIMIZE_CHOICES:
        selected_minimize_index = choice_index_from_command(command)
        if selected_minimize_index is not None:
            if 1 <= selected_minimize_index <= len(PENDING_MINIMIZE_CHOICES):
                selected_window = PENDING_MINIMIZE_CHOICES[selected_minimize_index - 1]
                clear_pending_minimize_choices()
                print(f"[Выбор окна] Вариант {selected_minimize_index}: {selected_window['title']}")
                if minimize_window(selected_window):
                    helper_response(f"Свернул окно «{selected_window['title']}».", sound_file="open", speech_text="Как пожелаете, сэр.")
                else:
                    helper_response("Не удалось свернуть выбранное окно. Возможно, оно уже закрыто.", sound_file="error")
            else:
                helper_response(f"В списке только {len(PENDING_MINIMIZE_CHOICES)} окон. Скажи номер или «отмена».", sound_file="error")
            return False
        if command.startswith(("сверни ", "свернуть ", "закрой ", "закрой мне ", "открой ", "открой мне ", "напомни ", "напомни мне ", "вычисли ")) or command == "вычисли":
            clear_pending_minimize_choices()
        else:
            helper_response("Ожидается номер окна или команда «отмена».", speak=False, pipeline_status="pending")
            return False

    # Bare form asks for a target in the next command; do not treat it as a filename.
    if command in {"сверни окно", "свернуть окно"}:
        helper_response("Скажи, какое окно свернуть. Например: «сверни окно калькулятор».", sound_file="minimize_target")
        return False

    # Minimize a single window by title or app name.
    minimize_prefixes = ("сверни окно ", "свернуть окно ", "сверни ", "свернуть ")
    for prefix in minimize_prefixes:
        if command.startswith(prefix):
            target = command[len(prefix):].strip()
            if target in {"все", "все окна"}:
                helper_response("Сворачиваю все окна.", sound_file="open", speech_text="Как пожелаете, сэр.")
                count = minimize_all_windows()
                print(f"[Сворачивание] Свёрнуто окон: {count}")
            else:
                clear_pending_choices()
                clear_pending_window_choices()
                minimize_window_by_target(target, config["applications"])
            return False

    # If closing produced a numbered window list, a spoken choice refers to that
    # exact snapshot. Re-check the HWND immediately before sending WM_CLOSE.
    if PENDING_WINDOW_CHOICES:
        selected_window_index = choice_index_from_command(command)
        if selected_window_index is not None:
            if 1 <= selected_window_index <= len(PENDING_WINDOW_CHOICES):
                selected_window = PENDING_WINDOW_CHOICES[selected_window_index - 1]
                selected_close_mode = PENDING_WINDOW_CLOSE_MODE
                clear_pending_window_choices()
                if selected_close_mode in {"browser_tab", "site_tab"}:
                    print(
                        f"[Выбор вкладки сайта] Вариант {selected_window_index}: "
                        f"{selected_window.get('tab_name', selected_window['title'])} — "
                        f"{selected_window.get('browser_label', 'браузер')}"
                    )
                    if activate_browser_tab_choice(selected_window):
                        helper_response("Переключилась на выбранную вкладку сайта.", sound_file="open")
                    else:
                        helper_response("Не удалось активировать выбранную вкладку сайта. Возможно, она уже закрыта.", sound_file="error")
                elif selected_close_mode == "activate":
                    print(f"[Выбор окна для открытия] Вариант {selected_window_index}: {selected_window['title']}")
                    if activate_existing_window(selected_window):
                        helper_response(f"Переключился на уже открытое окно «{selected_window['title']}».", sound_file="open")
                    else:
                        helper_response("Не удалось переключиться на выбранное окно. Возможно, оно уже закрыто.", sound_file="error")
                else:
                    print(f"[Выбор окна] Вариант {selected_window_index}: {selected_window['title']}")
                    _close_specific_window(selected_window, close_mode=selected_close_mode)
            else:
                helper_response(f"В списке только {len(PENDING_WINDOW_CHOICES)} окон. Скажи номер от 1 до {len(PENDING_WINDOW_CHOICES)} или «отмена».", sound_file="error")
            return False
        # A fresh command should replace the old list instead of getting stuck in it.
        if command.startswith(("закрой ", "закрой мне ", "открой ", "открой мне ", "запусти ", "включи ")):
            clear_pending_window_choices()
        else:
            helper_response("Ожидается номер окна или команда «отмена».", speak=False, pipeline_status="pending")
            return False

    # Explicitly reject the removed «активный/активную» aliases so they cannot be
    # reinterpreted as a generic window title by the later «закрой <name>» handler.
    if re.match(r"^закрой(?: мне)?\s+активн\w*\b", command):
        helper_response("Используй формулировку «закрой текущий документ», «закрой текущий файл» или «закрой текущую вкладку».", sound_file="error")
        return False

    # These current-item commands close the foreground document/drawing/browser tab.
    current_close_commands = {
        "document": {
            "закрой текущий документ", "закрой текущий файл",
        },
        "drawing": {
            "закрой текущий чертеж",
        },
        # normalize_command canonicalizes «текущую» to «текущий» before routing.
        "tab": {
            "закрой текущий вкладку", "закрой текущий страницу",
        },
    }
    for close_mode, phrases in current_close_commands.items():
        if command in phrases:
            close_active_document(close_mode)
            return False

    # Close commands are handled before pending-search choice routing, so the user can
    # close a window even after a previous ambiguous result list.
    if handle_close_command(command, config["applications"]):
        return False

    # «Открой приложение X» is an explicit app-only command; never fall through to file search.
    explicit_app_prefixes = (
        "открой мне приложение ", "открой приложение ", "запусти приложение ",
        "открой мне программу ", "открой программу ", "запусти программу ",
    )
    if command in {"открой приложение", "открой программу", "запусти приложение", "запусти программу"}:
        helper_response("Скажи название приложения из data\\helper\\applications.json.", sound_file="choose")
        return False
    for app_prefix in explicit_app_prefixes:
        if command.startswith(app_prefix):
            clear_pending_choices()
            clear_pending_window_choices()
            clear_pending_minimize_choices()
            matched_app, app_ambiguous = find_application_match(command, config["applications"])
            if app_ambiguous:
                helper_response("Не уверен, какое приложение ты назвал. Повтори название приложения точнее.", sound_file="error")
            elif matched_app is not None:
                open_application(matched_app, str(config["applications"][matched_app] or ""))
            else:
                target = command[len(app_prefix):].strip()
                print(f"[Приложения] Не найдено приложение {target!r} среди приложений в data\\helper\\applications.json.")
                helper_response(f"Не нашёл приложение «{target}» в data\\helper\\applications.json. Поиск файлов не выполняю.", sound_file="error")
            return False

    # All saved websites, including YouTube, use the generic Sites catalogue.
    if handle_custom_site_open_command(command, config):
        return False

    # If the last search was ambiguous, allow a follow-up by index. A new explicit
    # action starts a fresh request; unknown phrases keep the list pending.
    if PENDING_CHOICES:
        selected_index = choice_index_from_command(command)
        if selected_index is not None:
            if 1 <= selected_index <= len(PENDING_CHOICES):
                selected_path = PENDING_CHOICES[selected_index - 1]
                selected_kind = PENDING_KIND or ("folder" if selected_path.is_dir() else "file")
                clear_pending_choices()
                print(f"[Выбор] Вариант {selected_index}: {selected_path}")
                open_path(selected_path, selected_kind)
            else:
                helper_response(f"В списке только {len(PENDING_CHOICES)} вариантов. Скажи номер от 1 до {len(PENDING_CHOICES)} или «отмена».", sound_file="error")
            return False

        new_search_prefixes = ("открой ", "открой мне ", "запусти ", "включи ")
        app_match, _ = find_application_match(command, config["applications"])
        if command.startswith(new_search_prefixes) or app_match is not None:
            clear_pending_choices()
        else:
            helper_response("Ожидается номер результата или команда «отмена».", speak=False, pipeline_status="pending")
            return False

    # Explicit file categories are configured in the Control Center's «Файлы» tab.
    # This supports custom spoken types and extension filters without editing Python.
    if command in {"открой файл", "открой мне файл"}:
        helper_response("Назови файл, который нужно открыть.", sound_file="choose")
        return False
    if command in {"открой папку", "открой мне папку"}:
        helper_response("Назови папку, которую нужно открыть.", sound_file="choose")
        return False

    configured_type = match_configured_file_type(command, config)
    if configured_type is not None:
        file_query, file_extensions = configured_type
        if not file_query:
            helper_response("Назови файл после типа. Например: «Открой чертёж план».", sound_file="choose")
        else:
            search_and_open(file_query, "file", roots, allowed_extensions=file_extensions)
        return False

    file_prefixes = (
        "открой мне файл ", "открой файл ",
    )
    for prefix in file_prefixes:
        if command.startswith(prefix):
            search_and_open(command[len(prefix):], "file", roots)
            return False

    folder_prefixes = (
        "открой мне папку ", "открой папку ",
    )
    for prefix in folder_prefixes:
        if command.startswith(prefix):
            target = command[len(prefix):].strip()
            if _open_configured_root_if_match(target, roots, config.get("folders", [])):
                return False
            search_and_open(target, "folder", roots)
            return False

    # Explicitly activate an already-open window. Unlike «открой Telegram» or
    # «открой Word», this command never starts an EXE or opens a new document.
    existing_window_prefixes = ("открой мне окно ", "открой окно ")
    for prefix in existing_window_prefixes:
        if command.startswith(prefix):
            target = command[len(prefix):].strip()
            open_existing_window_by_target(target)
            return False
    if command in {"открой окно", "открой мне окно"}:
        helper_response("Скажи, какое уже открытое окно показать. Например: «открой окно Telegram».", sound_file="choose")
        return False

    # Apps are strictly restricted to config.json. Test them after explicit file/folder intents
    # so a filename cannot launch an app. Exact configured app aliases take priority over roots.
    matched_app, app_ambiguous = find_application_match(command, config["applications"])
    if app_ambiguous:
        helper_response("Не уверен, какое приложение ты назвал. Повтори команду с точным названием.", sound_file="error")
        return False
    if matched_app is not None:
        open_application(matched_app, str(config["applications"][matched_app] or ""))
        return False

    # Directly open an available configured folder root by its name or aliases:
    # e.g. «открой третий курс» -> folders[].path, not a recursive search.
    root_open_prefixes = ("открой мне ", "открой ")
    for root_prefix in root_open_prefixes:
        if command.startswith(root_prefix):
            target = command[len(root_prefix):].strip()
            if target and not target.startswith(("папку ", "файл ", "файлы ", "документ ", "чертеж ", "окно ", "приложение ", "программу ")):
                if _open_configured_root_if_match(target, roots, config.get("folders", [])):
                    return False
            break

    # Generic «Открой <название>» means a general file search first. If no file
    # matches, keep the familiar direct folder-opening behaviour as a fallback.
    generic_open_prefixes = ("открой мне ", "открой ")
    for prefix in generic_open_prefixes:
        if command.startswith(prefix):
            target = command[len(prefix):].strip()
            if target and target != "файлы" and not target.startswith(("папку ", "файл ", "файлы ", "окно ", "приложение ", "программу ")):
                if search_and_open(target, "file", roots, report_failure=False):
                    return False
                search_and_open(target, "folder", roots)
                return False

    helper_response("Пока не знаю эту команду. Можно открыть разрешённое приложение, файл или папку.", sound_file="error")
    return False


_ACTIVE_PANEL_PIPELINE: dict[str, Any] | None = None



SHUTDOWN_COMMANDS = {
    "выключись", "выключайся", "отключись", "отключайся",
    "заверши работу", "завершить работу", "закончи работу", "заверши свою работу",
    "выключи себя", "отключи себя",
    "выключи хелпер", "выключи helper", "выключи помощника", "выключи ассистента",
    "останови хелпер", "останови helper", "останови помощника", "останови ассистента",
}


def is_shutdown_command(command: str) -> bool:
    """True for an exact voice request to stop Helper (the wake word is already stripped)."""
    text = normalize_command(command)
    if not text:
        return False
    if text in SHUTDOWN_COMMANDS:
        return True
    for word in ACTIVE_WAKE_WORDS:
        name = normalize_command(str(word))
        if name and text in {f"выключи {name}", f"отключи {name}", f"останови {name}"}:
            return True
    return False

def handle_command(raw_command: str, config: dict[str, Any], roots: list[dict[str, Any]]) -> bool:
    """Instrument one command, then delegate to the original command handler."""
    global _ACTIVE_PANEL_PIPELINE
    raw = str(raw_command or "").strip()
    command_text = strip_active_wake_prefix(raw)
    command_text = re.sub(r"^(?:пожалуйста)[\s,.-]+", "", command_text).strip()
    sensitive_codeword = bool(PENDING_CODEWORD_FLOW and PENDING_CODEWORD_FLOW.get("stage") == "codeword" and normalize_command(command_text) != "отмена")
    canonical = "[кодовое слово скрыто]" if sensitive_codeword else apply_saved_command_aliases(command_text)
    safe_raw = "[кодовое слово скрыто]" if sensitive_codeword else raw
    pipeline_id = f"{time.time_ns()}"
    _ACTIVE_PANEL_PIPELINE = {"id": pipeline_id, "heard": safe_raw, "command": canonical, "result": None}
    emit_control_event("heard", id=pipeline_id, text=safe_raw)
    emit_control_event("understood", id=pipeline_id, heard=safe_raw, text=canonical, alias_applied=(canonical != command_text) if not sensitive_codeword else False)
    try:
        should_exit = _handle_command_impl(raw, config, roots)
        context = _ACTIVE_PANEL_PIPELINE or {}
        result = context.get("result") or {}
        status = result.get("status", "completed")
        emit_control_event("completed", id=pipeline_id, heard=safe_raw, command=canonical, status=status,
                           reason=result.get("reason", "Обработчик команды завершил работу."),
                           group_id=result.get("group_id", ""), title=result.get("title", canonical))
        return should_exit
    except Exception as exc:
        emit_control_event("result", id=pipeline_id, status="failed", reason=f"Исключение: {exc}")
        emit_control_event("completed", id=pipeline_id, heard=safe_raw, command=canonical, status="failed", reason=str(exc))
        raise
    finally:
        _ACTIVE_PANEL_PIPELINE = None


def partial_text(recognizer: KaldiRecognizer) -> str:
    """Return Vosk's current partial transcript, if any."""
    try:
        return partial_result_text(recognizer.PartialResult())
    except Exception:
        return ""


def final_command_text(recognizer: KaldiRecognizer, last_partial: str) -> str:
    """Force-finalize a command if Vosk did not emit an endpoint result in time."""
    try:
        finalized = result_text(recognizer.FinalResult())
    except Exception:
        finalized = ""
    return finalized or normalize(last_partial)


def merge_ptt_transcripts(recognized: str, partial: str, tail: str) -> str:
    """Merge Vosk final segments and the last partial without duplicating overlap."""
    merged = normalize(recognized)
    for candidate in (partial, tail):
        candidate = normalize(candidate)
        if not candidate:
            continue
        if not merged:
            merged = candidate
            continue
        if candidate == merged or candidate.startswith(merged + " "):
            merged = candidate
            continue
        if merged.startswith(candidate + " "):
            continue
        left = merged.split()
        right = candidate.split()
        overlap = 0
        for size in range(1, min(len(left), len(right)) + 1):
            if left[-size:] == right[:size]:
                overlap = size
        merged = " ".join(left + right[overlap:])
    return normalize(merged)


def main() -> int:
    if os.name != "nt":
        print("Этот стартовый вариант рассчитан на Windows 10/11.")
        return 1

    try:
        config = load_config()
    except RuntimeError as exc:
        print(f"Ошибка настроек: {exc}")
        return 1

    model_path = expand_path(config.get("model_path", "models/vosk-model-small-ru-0.22"))
    if not model_path.is_absolute():
        candidates = [CONFIG_PATH.parent / model_path, MODULE_DIR / model_path, BASE_DIR / model_path]
        model_path = next((candidate for candidate in candidates if (candidate / "am").is_dir()), candidates[0])
    if not (model_path / "am").exists():
        print("Не найдена русская модель Vosk.")
        print(f"Ожидаемый путь: {model_path}")
        print("Скачай vosk-model-small-ru-0.22.zip с официальной страницы моделей Vosk и распакуй его в папку models.")
        return 1

    global CURRENT_ROOTS, SEARCH_INDEX_TTL_SECONDS, SOUND_PHRASES, MICROPHONE_CAPTURE_ENABLED
    CURRENT_ROOTS = configured_folders(config)
    roots = CURRENT_ROOTS
    load_saved_reminders()
    try:
        SEARCH_INDEX_TTL_SECONDS = max(5.0, float(config.get("search_index_ttl_seconds", 300.0)))
    except (TypeError, ValueError):
        SEARCH_INDEX_TTL_SECONDS = 300.0
    custom_phrases = config.get("sound_phrases", {})
    if isinstance(custom_phrases, dict):
        SOUND_PHRASES.update({str(key): str(value) for key, value in custom_phrases.items()})
    if not roots:
        print("Внимание: в data\\helper\\search.json пока нет ни одной доступной папки для поиска.")
        print("Добавь хотя бы одну существующую папку в список 'folders'.")
    else:
        print(f"[Папки] При старте доступны {len(roots)} разрешённых корней:")
        for root in roots:
            print(f"  - {root['name']}: {root['path']}")

    print(f"[Пути] Каталог проекта: {BASE_DIR}")
    print(f"[Пути] Настройки: {CONFIG_PATH}")
    print(f"[Пути] Каталог модели: {model_path if model_path.is_absolute() else BASE_DIR / model_path}")
    SetLogLevel(-1)
    print("Загружаю локальную модель распознавания речи…")
    try:
        model = Model(ascii_model_path(model_path))
    except Exception as exc:
        print(f"Не удалось загрузить модель Vosk: {exc}")
        return 1

    global SPEAKER, ACTIVE_VOICE_PACK, ACTIVE_WAKE_WORDS, VOICE_PROFILE_CONFIG, CANCEL_VOICE_MODEL
    CANCEL_VOICE_MODEL = model
    set_cancel_waiter(_wait_for_voice_cancel)
    set_confirmation_waiter(_wait_for_voice_confirmation)
    configured_pack = str(config.get("voice_pack", "Jarvis"))
    VOICE_PROFILE_CONFIG = build_voice_profile_config(config)
    ACTIVE_VOICE_PACK = canonical_voice_pack(configured_pack)
    if ACTIVE_VOICE_PACK not in VOICE_PROFILE_CONFIG:
        ACTIVE_VOICE_PACK = next(iter(VOICE_PROFILE_CONFIG), "Jarvis")
        print(f"[Голос] Профиль {configured_pack!r} не найден; использую {ACTIVE_VOICE_PACK}.")
    ACTIVE_WAKE_WORDS = active_wake_words(ACTIVE_VOICE_PACK)
    SPEAKER, speaker_note = create_local_speaker(config)

    print("\nHelper — локальный голосовой ассистент")
    print(f"Микрофон и распознавание работают локально; фразы загружаются из sounds/{ACTIVE_VOICE_PACK}/, остальные ответы синтезируются локально.")
    print(f"[Голосовые фразы] Активный профиль: {ACTIVE_VOICE_PACK}; фиксированные фразы: 1–7 (7 — подтверждение); скорость MP3 не изменяется.")
    if SPEAKER is not None:
        print(f"[Озвучка] Включён локальный русский голос: {SPEAKER.voice_name}")
    else:
        print(f"[Озвучка] {speaker_note}")
    active_words_text = " / ".join(sorted(ACTIVE_WAKE_WORDS))
    initial_runtime = read_runtime_control_state()
    if initial_runtime.get("push_to_talk_enabled"):
        print("[Голос] Push-to-talk включён: удерживай назначенную клавишу в Control Center, чтобы произнести команду.")
    else:
        print(f"Скажи слово активации «{active_words_text}», затем команду. Примеры: 'открой окно Telegram', 'открой окно Блокнот', 'открой файл проект', 'чат с другом', 'открой приложение калькулятор', 'открой папку документы', 'открой избранное в тг', 'открой сайт ютуб', 'всплывающее окно', 'следующее видео', 'пауза', 'пуск', 'на полный экран', 'включи музыку', 'выключи музыку', 'отмена', 'открой мой сайт', 'предыдущий трек', 'следующий трек', 'записать голосовое', 'какая погода', 'протокол Валорант', 'напомни через 20 минут повесить вещи сушиться', 'вычисли 1000 плюс 7569', 'вычисли 20 процентов от 150', 'сверни всё', 'громкость общую на 50', 'громкость общую уменьшить на 10', 'громкость окна Discord на 30', 'громкость окна Discord уменьшить на 10', 'какая громкость у микрофона', 'микрофон на максимум'. Для остановки скажи «выключись», нажми кнопку «Остановка» в Control Center или Ctrl+C.\n")

    recognizer = make_recognizer(model)
    mode = "wake"
    command_deadline = 0.0
    command_silence_seconds = max(0.8, float(config.get("command_silence_timeout_seconds", 2.2)))
    last_partial = ""
    last_partial_change = 0.0
    orb_active = False
    ptt_mode = False
    ptt_session = False
    ptt_release_pending = False
    ptt_release_deadline = 0.0
    ptt_recognized_text = ""
    ptt_audio_blocks = 0
    ptt_peak_sample = 0
    microphone_was_enabled = True

    def set_orb_activity(active: bool) -> None:
        nonlocal orb_active
        active = bool(active)
        if active == orb_active:
            return
        orb_active = active
        print(f"[CC_ORB_ACTIVITY] {'START' if active else 'END'}", flush=True)

    def finish_command(
        text: str,
        timeout_without_text: bool = False,
        deadline_reached: bool = False,
    ) -> bool:
        """Handle a normal helper command or a pending choice."""
        nonlocal recognizer, mode, command_deadline, last_partial, last_partial_change
        # Keep the orb active from the wake word through the command handler. It is
        # released only after the requested action has completed (or failed).
        normalized = normalize(text)

        if normalized:
            try:
                should_exit = handle_command(normalized, config, roots)
            finally:
                set_orb_activity(False)
            if should_exit:
                return True
            # Remove queued audio captured while Helper/Eva was speaking so a prompt
            # such as "choose a variant" is not mistaken for the user's answer.
            clear_audio_queue()
            recognizer = make_recognizer(model)
            last_partial = ""
            last_partial_change = time.monotonic()
            if PENDING_CHOICES or PENDING_WINDOW_CHOICES or PENDING_MINIMIZE_CHOICES or PENDING_CODEWORD_FLOW:
                # A choice has no timeout: keep listening until the user selects an
                # item or explicitly says «Джарвис, отмена». The overlay may appear
                # asynchronously, so never let its creation delay expire the choice.
                mode = "command"
                command_deadline = 0.0
                last_partial = ""
                last_partial_change = time.monotonic()
                print("Ожидаю выбор варианта или команду «Джарвис, отмена»…")
            else:
                mode = "ptt_wait" if ptt_mode else "wake"
                command_deadline = 0.0
                last_partial_change = 0.0
                if ptt_mode:
                    print("[Push-to-talk] Ожидаю следующего нажатия клавиши.", flush=True)
                else:
                    print("\nОжидаю слово активации…")
            return False

        set_orb_activity(False)
        if timeout_without_text:
            if ptt_mode:
                helper_response(
                    "Не расслышал команду. Удерживай клавишу Push-to-talk, произнеси команду и отпусти её.",
                    sound_file="error",
                )
            else:
                helper_response("Не расслышал команду. Снова жду слово активации.", sound_file="error")
        recognizer = make_recognizer(model)
        mode = "ptt_wait" if ptt_mode else "wake"
        command_deadline = 0.0
        last_partial = ""
        last_partial_change = 0.0
        if ptt_mode:
            print("[Push-to-talk] Ожидаю следующего нажатия клавиши.", flush=True)
        else:
            print("\nОжидаю слово активации…")
        return False

    # Microphone chosen in Atroba (wizard or Atroba settings -> Helper).
    # An empty name means "follow the Windows default input device". If the saved
    # device is unplugged, say so loudly and fall back to the default instead of
    # refusing to start; the choice itself is never rewritten here.
    input_device = None
    saved_input_name = str(config.get("input_device_name") or "").strip()
    if saved_input_name:
        try:
            from audio_devices import resolve_input_device
            input_device, input_note = resolve_input_device(
                sd, saved_input_name, str(config.get("input_device_host_api") or ""))
            if input_note:
                print(f"[Голос] {input_note}", flush=True)
            print(f"[Голос] Микрофон: {saved_input_name}", flush=True)
        except Exception as exc:
            input_device = None
            print(f"[Голос] {exc} Использую микрофон Windows по умолчанию.", flush=True)
    else:
        print("[Голос] Микрофон: системный по умолчанию", flush=True)

    try:
        from audio_devices import open_input_stream
        raw_input_stream, input_open_note = open_input_stream(
            sd, input_device, samplerate=SAMPLE_RATE, blocksize=BLOCK_SIZE, callback=audio_callback)
        if input_open_note:
            print(f"[Голос] {input_open_note}", flush=True)
        with raw_input_stream as audio_stream:
            startup_control = read_runtime_control_state()
            startup_microphone_enabled = bool(startup_control.get("microphone_enabled", True))
            MICROPHONE_CAPTURE_ENABLED = startup_microphone_enabled
            microphone_was_enabled = startup_microphone_enabled
            microphone_stream_active = startup_microphone_enabled
            if not startup_microphone_enabled:
                # Stop the PortAudio stream itself, not just speech recognition.
                # It is restarted when the user turns the microphone back on.
                audio_stream.stop()
                microphone_stream_active = False
                print("[Голос] Микрофон отключён через Control Center.", flush=True)
            elif startup_control.get("push_to_talk_enabled"):
                print("[Push-to-talk] Ожидаю нажатия глобальной клавиши.", flush=True)
            else:
                print("Ожидаю слово активации…")
            # On every fresh start, use the exact same greeting as a wake word without a command.
            helper_response(voice_phrase("wake") or "К вашим услугам, сэр.", sound_file="wake")
            clear_audio_queue()
            while True:
                runtime_state = read_runtime_control_state()
                requested_ptt = bool(runtime_state.get("push_to_talk_enabled", False))
                microphone_enabled = bool(runtime_state.get("microphone_enabled", True))
                MICROPHONE_CAPTURE_ENABLED = microphone_enabled
                hotkey_down = bool(runtime_state.get("hotkey_down", False))
                emit_mic_levels(microphone_enabled)

                if not microphone_enabled:
                    if microphone_stream_active:
                        # Stop hardware capture as soon as the user mutes the mic.
                        audio_stream.stop()
                        microphone_stream_active = False
                    if microphone_was_enabled or ptt_session or orb_active:
                        set_orb_activity(False)
                        clear_audio_queue()
                        recognizer = make_recognizer(model)
                        mode = "sleep"
                        command_deadline = 0.0
                        last_partial = ""
                        last_partial_change = 0.0
                        ptt_session = False
                        ptt_release_pending = False
                        ptt_recognized_text = ""
                    microphone_was_enabled = False
                else:
                    if not microphone_was_enabled:
                        clear_audio_queue()
                        audio_stream.start()
                        microphone_stream_active = True
                        microphone_was_enabled = True
                        recognizer = make_recognizer(model)
                        mode = "ptt_wait" if requested_ptt else "wake"
                        command_deadline = 0.0
                        last_partial = ""
                        last_partial_change = 0.0
                    if requested_ptt != ptt_mode:
                        ptt_mode = requested_ptt
                        ptt_session = False
                        ptt_release_pending = False
                        ptt_recognized_text = ""
                        set_orb_activity(False)
                        clear_audio_queue()
                        recognizer = make_recognizer(model)
                        mode = "ptt_wait" if ptt_mode else "wake"
                        command_deadline = 0.0
                        last_partial = ""
                        last_partial_change = 0.0
                    if ptt_mode:
                        if hotkey_down and not ptt_session:
                            ptt_session = True
                            ptt_release_pending = False
                            ptt_recognized_text = ""
                            ptt_audio_blocks = 0
                            ptt_peak_sample = 0
                            clear_audio_queue()
                            recognizer = make_recognizer(model)
                            mode = "command"
                            command_deadline = 0.0
                            last_partial = ""
                            last_partial_change = time.monotonic()
                            set_orb_activity(True)
                            print("[Push-to-talk] Слушаю. Отпусти клавишу, чтобы выполнить команду.", flush=True)
                        elif hotkey_down and ptt_session and ptt_release_pending:
                            # A quick re-press extends the same capture session.
                            ptt_release_pending = False
                        elif not hotkey_down and ptt_session and not ptt_release_pending:
                            ptt_release_pending = True
                            # Leave a short tail for Vosk's endpoint detection after key release.
                            ptt_release_deadline = time.monotonic() + 0.45
                        elif not hotkey_down and not ptt_session:
                            mode = "ptt_wait"
                            set_orb_activity(False)
                    elif ptt_session:
                        ptt_session = False
                        ptt_release_pending = False
                        ptt_recognized_text = ""

                # A click in the non-activating desktop choice overlay is converted
                # into the same numbered follow-up that Vosk would have received.
                panel_choice_signal = CONFIG_PATH.parent / ".helper_panel_choice.json"
                if panel_choice_signal.is_file():
                    try:
                        choice_payload = json.loads(panel_choice_signal.read_text(encoding="utf-8-sig"))
                        panel_choice_signal.unlink(missing_ok=True)
                        choice_index = int(choice_payload.get("index", 0)) if isinstance(choice_payload, dict) else 0
                        pending_codeword = PENDING_CODEWORD_FLOW
                        if pending_codeword is not None:
                            expected_choice_id = str(pending_codeword.get("choice_id", ""))
                            received_choice_id = str(choice_payload.get("choice_id", "")) if isinstance(choice_payload, dict) else ""
                            # Never let a click from an older chooser select a folder in
                            # a new codeword operation (especially a one-item list).
                            if not expected_choice_id or received_choice_id != expected_choice_id:
                                print("[Окно вариантов] Отклонён устаревший сигнал выбора: он не относится к текущему списку кодовых слов.")
                                choice_index = 0
                        if choice_index > 0 and (PENDING_CHOICES or PENDING_WINDOW_CHOICES or PENDING_MINIMIZE_CHOICES or PENDING_CODEWORD_FLOW):
                            emit_control_event("choices_clear")
                            if handle_command(str(choice_index), config, roots):
                                return 0
                            clear_audio_queue()
                            recognizer = make_recognizer(model)
                            if PENDING_CODEWORD_FLOW is not None:
                                mode = "command"
                                command_deadline = 0.0
                                print("Ожидаю кодовое слово или команду «отмена»…")
                            else:
                                mode = "wake"
                                command_deadline = 0.0
                                print("\nОжидаю слово активации…")
                            last_partial = ""
                            last_partial_change = time.monotonic() if PENDING_CODEWORD_FLOW is not None else 0.0
                    except Exception as exc:
                        print(f"[Окно вариантов] Не удалось применить выбор: {exc}")
                        try: panel_choice_signal.unlink(missing_ok=True)
                        except OSError: pass

                # "Run now" from the Control Center protocol card: execute the protocol's
                # voice phrase through the normal command pipeline (enabled flag, stats,
                # journal and spoken replies all behave exactly like a voice command).
                panel_run_signal = CONFIG_PATH.parent / ".helper_panel_run.json"
                if panel_run_signal.is_file():
                    run_payload: dict[str, Any] = {}
                    try:
                        run_payload = json.loads(panel_run_signal.read_text(encoding="utf-8-sig"))
                    except Exception as exc:
                        print(f"[Панель] Не удалось прочитать запрос запуска протокола: {exc}")
                    try: panel_run_signal.unlink(missing_ok=True)
                    except OSError: pass
                    run_phrase = str(run_payload.get("phrase", "")).strip() if isinstance(run_payload, dict) else ""
                    fresh = time.time() - float(run_payload.get("created_at", 0) or 0) <= 60 if isinstance(run_payload, dict) else False
                    if run_phrase and fresh:
                        set_orb_activity(True)
                        try:
                            run_config = load_config()
                            if handle_command(run_phrase, run_config, configured_folders(run_config, report_unavailable=False)):
                                return 0
                        except Exception as exc:
                            print(f"[Панель] Не удалось запустить протокол: {exc}")
                        finally:
                            set_orb_activity(False)
                        clear_audio_queue()
                        recognizer = make_recognizer(model)
                        mode = "wake"
                        command_deadline = 0.0
                        last_partial = ""
                        last_partial_change = 0.0
                        print("\nОжидаю слово активации…")
                        continue

                if stop_requested():
                    set_orb_activity(False)
                    print("[Остановка] Получен запрос штатного завершения Helper.", flush=True)
                    for signal_path in (PANEL_STOP_SIGNAL, *LEGACY_PANEL_STOP_SIGNALS):
                        try: signal_path.unlink(missing_ok=True)
                        except OSError: pass
                    helper_response(voice_phrase("shutdown") or "Выключаюсь. До встречи.", sound_file="shutdown")
                    clear_audio_queue()
                    return 0

                # Reminders are independent of microphone capture and Push-to-talk.
                # Check them before the idle PTT/microphone branches so a due reminder
                # can be spoken even when the user is not holding the hotkey.
                reminder_check_allowed = (mode == "wake" or (ptt_mode and not ptt_session)) and not (
                    PENDING_CHOICES or PENDING_WINDOW_CHOICES or PENDING_MINIMIZE_CHOICES or PENDING_CODEWORD_FLOW
                )
                if reminder_check_allowed and process_due_reminders():
                    set_orb_activity(False)
                    # Discard microphone audio captured during the reminder and start
                    # a clean input cycle so the TTS does not become a command.
                    clear_audio_queue()
                    recognizer = make_recognizer(model)
                    mode = "ptt_wait" if ptt_mode else "wake"
                    command_deadline = 0.0
                    last_partial = ""
                    last_partial_change = 0.0
                    if not ptt_mode:
                        print("\nОжидаю слово активации…")
                    continue

                if not microphone_enabled:
                    try:
                        AUDIO_QUEUE.get(timeout=0.2)
                    except queue.Empty:
                        pass
                    continue

                if ptt_mode and not ptt_session:
                    try:
                        AUDIO_QUEUE.get(timeout=0.2)
                    except queue.Empty:
                        pass
                    continue

                now = time.monotonic()
                if ptt_mode and ptt_session and ptt_release_pending and now >= ptt_release_deadline:
                    tail = final_command_text(recognizer, "")
                    command_text = merge_ptt_transcripts(ptt_recognized_text, last_partial, tail)
                    audio_blocks = ptt_audio_blocks
                    peak_sample = ptt_peak_sample
                    sensitive = bool(
                        PENDING_CODEWORD_FLOW
                        and PENDING_CODEWORD_FLOW.get("stage") == "codeword"
                        and normalize_command(command_text) != "отмена"
                    )
                    safe_text = "[кодовое слово скрыто]" if sensitive and command_text else command_text
                    if command_text:
                        print(
                            f"[Push-to-talk] Распознано: {safe_text} · аудиоблоков: {audio_blocks} · пик сигнала: {peak_sample / 32768 * 100:.0f}%",
                            flush=True,
                        )
                    else:
                        print(
                            f"[Push-to-talk] Речь не распознана · аудиоблоков: {audio_blocks} · пик сигнала: {peak_sample / 32768 * 100:.0f}%",
                            flush=True,
                        )
                    ptt_session = False
                    ptt_release_pending = False
                    ptt_recognized_text = ""
                    ptt_audio_blocks = 0
                    ptt_peak_sample = 0
                    clear_audio_queue()
                    if finish_command(command_text, timeout_without_text=not bool(command_text)):
                        return 0
                    continue

                try:
                    audio_data = AUDIO_QUEUE.get(timeout=0.2)
                except queue.Empty:
                    if mode == "command" and not ptt_mode and not (PENDING_CHOICES or PENDING_WINDOW_CHOICES or PENDING_MINIMIZE_CHOICES or PENDING_CODEWORD_FLOW) and command_deadline > 0 and now >= command_deadline:
                        command_text = final_command_text(recognizer, last_partial)
                        if finish_command(
                            command_text,
                            timeout_without_text=not bool(command_text),
                            deadline_reached=True,
                        ):
                            return 0
                    continue

                now = time.monotonic()
                if ptt_mode and ptt_session:
                    ptt_audio_blocks += 1
                    try:
                        samples = memoryview(audio_data).cast("h")
                        if samples:
                            block_peak = max(abs(int(sample)) for sample in samples)
                            if block_peak > ptt_peak_sample:
                                ptt_peak_sample = block_peak
                    except (TypeError, ValueError):
                        pass
                if mode == "wake":
                    if recognizer.AcceptWaveform(audio_data):
                        recognized = result_text(recognizer.Result())
                        wake_index = find_wake_word(recognized, ACTIVE_WAKE_WORDS)
                        if wake_index is not None:
                            emit_control_event("wake_detected", text=recognized)
                            # Final result confirms the wake word; keep the orb active
                            # until the command handler is about to start.
                            set_orb_activity(True)
                            tokens = recognized.split()
                            rest = " ".join(tokens[wake_index + 1 :]).strip()
                            print()
                            recognizer = make_recognizer(model)
                            if rest:
                                # Keep the orb active while this one-sentence command runs.
                                try:
                                    if handle_command(rest, config, roots):
                                        return 0
                                finally:
                                    set_orb_activity(False)
                                clear_audio_queue()
                                recognizer = make_recognizer(model)
                                if PENDING_CHOICES or PENDING_WINDOW_CHOICES or PENDING_MINIMIZE_CHOICES or PENDING_CODEWORD_FLOW:
                                    # Do not expire a pending choice while the desktop
                                    # overlay is still being created or awaiting input.
                                    mode = "command"
                                    command_deadline = 0.0
                                    last_partial = ""
                                    last_partial_change = time.monotonic()
                                    print("Ожидаю выбор варианта или команду «Джарвис, отмена»…")
                                else:
                                    mode = "wake"
                                    print("\nОжидаю слово активации…")
                            else:
                                # Keep activation while listening for the user's command.
                                helper_response(voice_phrase("wake") or "К вашим услугам, сэр.", sound_file="wake")
                                mode = "command"
                                command_deadline = time.monotonic() + max(3.0, float(config.get("command_timeout_seconds", 10)))
                                last_partial = ""
                                last_partial_change = time.monotonic()
                                print("Скажи команду в течение нескольких секунд…")
                        else:
                            # A partial phrase may briefly resemble a wake word; release
                            # it if the final utterance does not actually contain one.
                            set_orb_activity(False)
                    else:
                        # Vosk partials let the orb react while the user is still speaking
                        # the wake word and the command, instead of after the endpoint.
                        partial_heard = partial_text(recognizer)
                        if find_wake_word(partial_heard, ACTIVE_WAKE_WORDS) is not None:
                            set_orb_activity(True)
                else:  # mode == "command"
                    # A hard deadline applies even if the microphone queue never empties.
                    if not (PENDING_CHOICES or PENDING_WINDOW_CHOICES or PENDING_MINIMIZE_CHOICES or PENDING_CODEWORD_FLOW) and command_deadline > 0 and now >= command_deadline:
                        command_text = final_command_text(recognizer, last_partial)
                        if finish_command(
                            command_text,
                            timeout_without_text=not bool(command_text),
                            deadline_reached=True,
                        ):
                            return 0
                        continue

                    if recognizer.AcceptWaveform(audio_data):
                        recognized = result_text(recognizer.Result())
                        if ptt_mode and ptt_session:
                            if recognized:
                                ptt_recognized_text = " ".join(x for x in (ptt_recognized_text, recognized) if x).strip()
                                last_partial = ptt_recognized_text
                                last_partial_change = now
                            recognizer = make_recognizer(model)
                        elif recognized:
                            if finish_command(recognized):
                                return 0
                        else:
                            # Ignore a noise-only endpoint but keep listening until the deadline.
                            last_partial = ""
                            last_partial_change = now
                    else:
                        current_partial = partial_text(recognizer)
                        if current_partial and current_partial != last_partial:
                            if ptt_mode and ptt_session and ptt_recognized_text:
                                last_partial = " ".join(x for x in (ptt_recognized_text, current_partial) if x).strip()
                            else:
                                last_partial = current_partial
                            last_partial_change = now
                        # Some microphones/background noise prevent Vosk from emitting a
                        # normal endpoint. PTT finalizes on key release; wake-word mode
                        # retains the existing silence safeguard.
                        if last_partial and not ptt_mode and not (PENDING_CHOICES or PENDING_WINDOW_CHOICES or PENDING_MINIMIZE_CHOICES or PENDING_CODEWORD_FLOW) and now - last_partial_change >= command_silence_seconds:
                            command_text = final_command_text(recognizer, last_partial)
                            if finish_command(command_text):
                                return 0

    except KeyboardInterrupt:
        set_orb_activity(False)
        print("\nДжарвис остановлен пользователем.")
        return 0
    except Exception as exc:
        set_orb_activity(False)
        print(f"\nОшибка микрофона или аудиопотока: {exc}")
        print("Проверь выбранный микрофон и выполни: .venv\\Scripts\\python.exe -m sounddevice")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
