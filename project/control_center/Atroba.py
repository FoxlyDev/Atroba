from __future__ import annotations

import ctypes
import json
import os
import queue
import re
import subprocess
import sys
import shutil
import threading
import time
import uuid
from collections import deque
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit
from typing import Any

# Locate the helper project root in both source runs and frozen builds.
# PyInstaller bundles the required modules package explicitly (see build_exe.ps1),
# while source runs add the real project root to sys.path.
def _find_project_source_root() -> Path | None:
    candidates: list[Path] = []
    configured_root = os.environ.get("ATROBA_ROOT", "").strip()
    if configured_root:
        candidates.append(Path(configured_root).expanduser())

    for anchor in (Path(__file__).resolve(), Path(sys.executable).resolve()):
        candidates.extend(anchor.parents)

    seen: set[str] = set()
    for candidate in candidates:
        try:
            resolved = candidate.resolve()
            key = os.path.normcase(str(resolved))
            if key in seen:
                continue
            seen.add(key)
            if (resolved / "modules" / "__init__.py").is_file() and (resolved / "modules" / "folders" / "__init__.py").is_file():
                return resolved
        except (OSError, RuntimeError):
            continue
    return None


_PROJECT_SOURCE_ROOT = _find_project_source_root()
if _PROJECT_SOURCE_ROOT is not None:
    project_path = str(_PROJECT_SOURCE_ROOT)
    if project_path not in sys.path:
        sys.path.insert(0, project_path)
elif not getattr(sys, "frozen", False):
    raise SystemExit(
        "Не удалось найти папку modules проекта Atroba. Запусти панель из "
        "<папка Atroba>\\control_center или задай переменную ATROBA_ROOT."
    )

try:
    import webview
except ImportError as exc:  # pragma: no cover - Windows runtime dependency
    raise SystemExit(
        "Не найден pywebview. Установи зависимости командой: "
        "python -m pip install pywebview pyinstaller"
    ) from exc

from modules.folders import FolderManager, FolderManagerError
from modules.pins import PinsError, PinsService
from modules import updater as updater_mod
from modules.helper.config_store import ensure_data_layout as _ensure_helper_data_layout, load_config as _load_split_helper_config, save_config as _save_split_helper_config


APP_DIR = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent
RESOURCE_DIR = Path(getattr(sys, "_MEIPASS", APP_DIR))
UI_FILE = RESOURCE_DIR / "ui" / "index.html"
TRAY_PANEL_FILE = RESOURCE_DIR / "ui" / "tray_panel.html"
BUNDLED_REFERENCE = RESOURCE_DIR / "data" / "voice_commands_reference.json"
APP_ICON_FILE = RESOURCE_DIR / "assets" / "center.ico"
APP_DATA_DIR = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "Atroba"
APP_LEGACY_SETTINGS_FILE = APP_DATA_DIR / "settings.json"  # read once during migration
APP_PROJECT_POINTER_FILE = APP_DATA_DIR / "project.json"  # only the selected project path lives outside project Data
LEGACY_APP_DATA_DIR = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "JarvisControlCenter"  # pre-Atroba name
AUTOSTART_VALUE_NAME = "Atroba"
LEGACY_AUTOSTART_VALUE_NAME = "ControlCenter"

APP_VERSION = "1.2"
APP_CHANNEL = "Релиз"
# The only external addresses the UI may open in the default browser.
ABOUT_ALLOWED_LINKS = frozenset({
    "https://t.me/foxlydev",
    "https://discord.gg/bDAnuB8nDq",
    "https://luxify-assistant.com",
    "https://aleksandrkrasnikov97-dot.github.io/podokonnik",
    "https://github.com/FoxlyDev",
    "https://foxlydev.github.io/Atroba/",
})


def _migrate_legacy_app_data() -> None:
    """Fill missing Atroba bootstrap files from the pre-rename folder, never overwriting newer files."""
    try:
        if not LEGACY_APP_DATA_DIR.is_dir():
            return
        APP_DATA_DIR.mkdir(parents=True, exist_ok=True)
        for source in LEGACY_APP_DATA_DIR.rglob("*"):
            if not source.is_file():
                continue
            relative = source.relative_to(LEGACY_APP_DATA_DIR)
            target = APP_DATA_DIR / relative
            if target.exists():
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
    except OSError:
        # The old folder is intentionally retained for manual recovery.
        pass


_migrate_legacy_app_data()

# ---- Startup diagnostics -------------------------------------------------------
# Writes timings to %LOCALAPPDATA%\Atroba\startup.log and, if the main
# page has not finished loading within STARTUP_WATCHDOG_SECONDS, dumps the stack of
# every Python thread there. Use this file to see exactly where a hang happens.
STARTUP_LOG_FILE = APP_DATA_DIR / "startup.log"
STARTUP_WATCHDOG_SECONDS = 20
_STARTUP_T0 = time.monotonic()
_STARTUP_LOG_HANDLE = None


def _startup_log(message: str) -> None:
    global _STARTUP_LOG_HANDLE
    try:
        if _STARTUP_LOG_HANDLE is None:
            APP_DATA_DIR.mkdir(parents=True, exist_ok=True)
            try:
                if STARTUP_LOG_FILE.is_file() and STARTUP_LOG_FILE.stat().st_size > 256 * 1024:
                    STARTUP_LOG_FILE.replace(STARTUP_LOG_FILE.with_name("startup.previous.log"))
            except OSError:
                pass
            _STARTUP_LOG_HANDLE = open(STARTUP_LOG_FILE, "a", encoding="utf-8", buffering=1)
            _STARTUP_LOG_HANDLE.write(f"\n===== start pid={os.getpid()} {datetime.now().isoformat(timespec='seconds')} frozen={getattr(sys, 'frozen', False)} =====\n")
        _STARTUP_LOG_HANDLE.write(f"[{time.monotonic() - _STARTUP_T0:7.2f}s] {message}\n")
    except Exception:
        pass


def _start_startup_watchdog() -> None:
    try:
        import faulthandler
        _startup_log("watchdog armed")
        if _STARTUP_LOG_HANDLE is not None:
            faulthandler.dump_traceback_later(STARTUP_WATCHDOG_SECONDS, repeat=False, file=_STARTUP_LOG_HANDLE)
    except Exception:
        pass


def _stop_startup_watchdog() -> None:
    try:
        import faulthandler
        faulthandler.cancel_dump_traceback_later()
    except Exception:
        pass

LEGACY_PROTOCOL_COMMAND_IDS = {"open_my_site", "close_my_site", "valorant_protocol", "continue_valorant", "restore_colors"}

# No code-backed protocols are exposed in the catalogue. Protocols are user-authored
# sequences persisted in config.json; legacy special handlers remain only for migration
# compatibility and are not presented as separate built-in scenarios.
PROTOCOL_DEFINITIONS: list[dict[str, Any]] = []


DEFAULT_FILE_TYPES: list[dict[str, Any]] = [
    {"name": "Чертёж", "phrases": ["чертёж", "чертеж"], "extensions": [".dwg"]},
    {"name": "Документ", "phrases": ["документ"], "extensions": [".docx"]},
]


EVA_VOICE_PHRASES: dict[str, str] = {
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
}


def _voice_phrase_for_ui(profile_name: str, event_id: str, default_phrase: str, configured: Any = None) -> str:
    """Return the same profile phrase used at runtime, for display in the Voice UI."""
    if isinstance(configured, str) and configured.strip():
        return configured.strip()
    if str(profile_name).strip().casefold() in {"eva", "ева"}:
        return EVA_VOICE_PHRASES.get(event_id, default_phrase)
    return default_phrase


VOICE_SOUND_EVENTS: list[dict[str, Any]] = [
    {"id": "wake", "label": "Обращение / приветствие", "legacy": "1.mp3", "spoken": "К вашим услугам, сэр."},
    {"id": "open", "label": "Обычный успешный ответ", "legacy": "2.mp3", "spoken": "Как пожелаете, сэр."},
    {"id": "shutdown", "label": "Завершение работы", "legacy": "3.mp3", "spoken": "Выключаюсь. До встречи."},
    {"id": "opened_file", "label": "Открытие файла", "legacy": "4.mp3", "spoken": "Открыл файл."},
    {"id": "error", "label": "Ошибка выполнения", "legacy": "5.mp3", "spoken": "Не удалось выполнить команду, сэр."},
    {"id": "choose", "label": "Выбор варианта", "legacy": "6.mp3", "spoken": "Выбери номер варианта."},
    {"id": "confirmation", "label": "Ожидание подтверждения", "legacy": "7.mp3", "spoken": "Жду подтверждения."},
    {"id": "reminder_set", "label": "Создание напоминания · вступление", "legacy": "reminder_set.mp3", "spoken": "Напомню вам через", "mode": "prefix", "after": "Затем выбранный голос произнесёт срок; число берётся из числовых записей, если они назначены."},
    {"id": "reminder_due", "label": "Сработало напоминание · вступление", "legacy": "reminder_due.mp3", "spoken": "Вы просили напомнить:", "mode": "prefix", "after": "После записи выбранный голос произнесёт сохранённый текст напоминания."},
    {"id": "open_failed", "label": "Не удалось открыть", "legacy": "open_failed.mp3", "spoken": "Не удалось открыть, сэр."},
    {"id": "opened_folder", "label": "Открытие папки", "legacy": "opened_folder.mp3", "spoken": "Открыл папку, сэр."},
    {"id": "found_variants", "label": "Найдено несколько вариантов · вступление", "legacy": "found_variants.mp3", "spoken": "Нашёл вариантов:", "mode": "prefix", "after": "После записи выбранный голос произнесёт количество; числовые MP3 используются при наличии."},
    {"id": "close_failed", "label": "Не удалось закрыть", "legacy": "close_failed.mp3", "spoken": "Не удалось закрыть, сэр."},
    {"id": "cancelled", "label": "Отмена действия", "legacy": "cancelled.mp3", "spoken": "Отменяю команду, сэр."},
    {"id": "mic_volume_query", "label": "Запрос громкости микрофона · вступление", "legacy": "mic_volume_query.mp3", "spoken": "Громкость микрофона сейчас", "mode": "prefix", "after": "После записи выбранный голос произнесёт процентное значение."},
    {"id": "master_volume_query", "label": "Запрос общей громкости · вступление", "legacy": "master_volume_query.mp3", "spoken": "Общая громкость компьютера сейчас", "mode": "prefix", "after": "После записи выбранный голос произнесёт процентное значение."},
    {"id": "division_by_zero", "label": "Деление на ноль", "legacy": "division_by_zero.mp3", "spoken": "На ноль делить нельзя."},
    {"id": "minimize_target", "label": "Уточнение окна для сворачивания", "legacy": "minimize_target.mp3", "spoken": "Скажи, какое окно свернуть. Например: «сверни окно калькулятор»."},
    {"id": "found_site_tabs", "label": "Выбор вкладки сайта · вступление", "legacy": "found_site_tabs.mp3", "spoken": "Нашёл несколько вкладок сайта", "mode": "prefix", "after": "Затем выбранный голос произнесёт название сайта, количество вкладок и просьбу назвать номер."},
    {"id": "search_index_cleared", "label": "Индекс поиска очищен · вступление", "legacy": "search_index_cleared.mp3", "spoken": "Индекс поиска очищен.", "mode": "prefix", "after": "Затем выбранный голос произнесёт: «Следующий поиск обновит список файлов и папок»."},
    # These private events are exposed only inside the password-protected Folders panel.
    {"id": "folder_select", "label": "Выбор папки для операции", "legacy": "folder_select.mp3", "spoken": "Выберите папку, сэр.", "private": True},
    {"id": "folder_codeword_prompt", "label": "Запрос кодового слова", "legacy": "folder_codeword_prompt.mp3", "spoken": "Назовите кодовое слово для папки", "mode": "prefix", "after": "Затем голос произнесёт название выбранной папки.", "private": True},
    {"id": "folder_encrypt_start", "label": "Начало шифрования", "legacy": "folder_encrypt_start.mp3", "spoken": "Начинаю шифрование, сэр.", "private": True},
    {"id": "folder_decrypt_start", "label": "Начало расшифровки", "legacy": "folder_decrypt_start.mp3", "spoken": "Начинаю расшифровку, сэр.", "private": True},
]

# Numeric recordings are MP3-only; the UI exposes only the required number components.
NUMBER_SOUND_CLIPS: list[dict[str, str]] = (
    [{"file": "minus.mp3", "label": "Минус"}]
    + [{"file": f"{n}.mp3", "label": str(n)} for n in range(10)]
    + [
        {"file": "1_f.mp3", "label": "Одна (женский род)"},
        {"file": "2_f.mp3", "label": "Две (женский род)"},
    ]
    + [{"file": f"{n}.mp3", "label": str(n)} for n in range(10, 20)]
    + [{"file": f"{n}.mp3", "label": str(n)} for n in range(20, 100, 10)]
    + [{"file": f"{n}.mp3", "label": str(n)} for n in range(100, 1000, 100)]
    + [
        {"file": "1000.mp3", "label": "Тысяча"},
        {"file": "1000_2_4.mp3", "label": "Тысячи (2–4)"},
        {"file": "1000_5_0.mp3", "label": "Тысяч (5–0)"},
        {"file": "1000000.mp3", "label": "Миллион"},
        {"file": "1000000_2_4.mp3", "label": "Миллиона (2–4)"},
        {"file": "1000000_5_0.mp3", "label": "Миллионов (5–0)"},
    ]
)
NUMBER_SOUND_CLIP_BY_FILE = {item["file"]: item for item in NUMBER_SOUND_CLIPS}

PTT_VIRTUAL_KEYS: dict[str, int] = {
    **{f"F{i}": 0x70 + i - 1 for i in range(1, 13)},
    **{str(i): 0x30 + i for i in range(10)},
    **{chr(i): i for i in range(ord("A"), ord("Z") + 1)},
    "SPACE": 0x20, "PAUSE": 0x13, "INSERT": 0x2D,
    "DELETE": 0x2E, "HOME": 0x24, "END": 0x23,
    "PAGE_UP": 0x21, "PAGE_DOWN": 0x22, "SCROLL_LOCK": 0x91,
}


BUILTIN_PROTOCOL_STEPS: dict[str, list[dict[str, Any]]] = {
    "valorant_protocol": [
        {"title": "Запуск панели NVIDIA", "description": "Если панель уже открыта, используется существующее окно; иначе запускается NVIDIA Control Panel.", "kind": "launch", "calibration": None},
        {"title": "Ожидание подтверждения", "description": "Helper ждёт голосовую команду «Продолжай» после полной загрузки панели.", "kind": "confirm", "calibration": None},
        {"title": "Настройка цвета NVIDIA", "description": "Сначала переход к настройке цвета; для каждого ползунка Home, затем клавиатурные шаги. В конце нажимается «Применить».", "kind": "nvidia", "calibration": "nvidia", "actions": [{"title": "Яркость — 65", "detail": "26 нажатий клавиши →"}, {"title": "Контрастность — 55", "detail": "22 нажатия клавиши →"}, {"title": "Гамма — 1,12", "detail": "82 нажатия клавиши → (от Home = 0,30)"}, {"title": "Цифровая интенсивность — 100", "detail": "клавиша End (максимум)"}, {"title": "Применение профиля", "detail": "один клик по калиброванной кнопке Apply"}]},
        {"title": "Запуск Riot Client", "description": "Запускается Riot Client через настроенный путь/службу; существующий клиент учитывается.", "kind": "launch", "calibration": None},
        {"title": "Ожидание подтверждения", "description": "Helper ждёт «Продолжай», когда Riot Client полностью загрузится.", "kind": "confirm", "calibration": None},
        {"title": "Клики в Riot Client", "description": "Два действия по сохранённым координатам относительно окна Riot. Между ними ожидание загрузки страницы VALORANT (обычно 6 секунд).", "kind": "riot", "calibration": "riot", "actions": [{"title": "Плитка VALORANT", "detail": "один клик по откалиброванной точке"}, {"title": "Загрузка страницы", "detail": "ожидание 2–20 секунд (по умолчанию 6)"}, {"title": "Кнопка «Играть»", "detail": "один клик по откалиброванной точке"}]},
    ],
    "restore_colors": [
        {"title": "Закрытие VALORANT", "description": "Завершает процессы игры до изменения цветового профиля.", "kind": "process", "calibration": None},
        {"title": "Открытие панели NVIDIA", "description": "Активирует существующую панель или запускает её, затем ожидает подтверждения пользователя.", "kind": "launch", "calibration": None},
        {"title": "Ожидание подтверждения", "description": "Helper ждёт голосовую команду «Продолжай».", "kind": "confirm", "calibration": None},
        {"title": "Возврат стандартных цветов", "description": "Стандартный профиль панели NVIDIA; после изменения значений нажимается «Применить».", "kind": "nvidia_desktop", "calibration": "nvidia", "actions": [{"title": "Яркость — 50", "detail": "20 нажатий клавиши →"}, {"title": "Контрастность — 50", "detail": "20 нажатий клавиши →"}, {"title": "Гамма — 1,00", "detail": "70 нажатий клавиши →"}, {"title": "Цифровая интенсивность — 50", "detail": "50 нажатий клавиши →"}, {"title": "Применение профиля", "detail": "один клик по калиброванной кнопке Apply"}]},
        {"title": "Закрытие Riot Client", "description": "Завершает процессы Riot Client после применения стандартного профиля.", "kind": "process", "calibration": None},
    ],
    "site_protocol": [
        {"title": "Запуск / поиск XAMPP Control Panel", "description": "Если панель не запущена — открывает её и ждёт появления окна; если уже открыта — использует её.", "kind": "launch", "calibration": None},
        {"title": "Запуск Apache", "description": "Активирует окно XAMPP, нажимает откалиброванную кнопку Apache Start и проверяет процесс httpd.exe.", "kind": "click", "calibration": "xampp"},
        {"title": "Запуск MySQL", "description": "Нажимает откалиброванную кнопку MySQL Start и проверяет процесс mysqld.exe / mariadbd.exe.", "kind": "click", "calibration": "xampp"},
        {"title": "Ожидание готовности сайта", "description": "Ждёт настроенное время, затем открывает my_site_url в Edge или браузере по умолчанию.", "kind": "delay", "calibration": None},
    ],
}



def _is_split_helper_config_path(path: Path) -> bool:
    candidate = Path(path)
    return candidate.name.casefold() == "config.json" and candidate.parent.name.casefold() == "helper" and candidate.parent.parent.name.casefold() == "data"


def _safe_read_json(path: Path, fallback: Any) -> Any:
    try:
        candidate = Path(path)
        if _is_split_helper_config_path(candidate):
            return _load_split_helper_config(candidate.parents[2])
        with candidate.open("r", encoding="utf-8-sig") as stream:
            return json.load(stream)
    except (OSError, json.JSONDecodeError, TypeError, ValueError, TimeoutError):
        return fallback


def _atomic_json_write(path: Path, payload: Any) -> None:
    path = Path(path)
    if _is_split_helper_config_path(path):
        _save_split_helper_config(path.parents[2], payload)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    # Include the thread id so concurrent UI/hotkey updates never share a temp file.
    tmp = path.with_name(path.name + f".{os.getpid()}.{threading.get_ident()}.tmp")
    with tmp.open("w", encoding="utf-8", newline="\n") as stream:
        json.dump(payload, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
    for attempt in range(6):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            # The helper may be reading the target at this exact moment (Windows).
            if attempt == 5:
                try: tmp.unlink(missing_ok=True)
                except OSError: pass
                raise
            time.sleep(0.02 * (attempt + 1))


# Atroba preferences are separated by responsibility in project Data.
_CC_SETTINGS_PARTITIONS: dict[str, tuple[str, ...]] = {
    "modules.json": ("enabled_modules", "visible_modules"),
    "appearance.json": ("ui_prefs",),
    "voice.json": ("push_to_talk_enabled", "push_to_talk_hotkey", "microphone_enabled"),
}
_CC_SETTINGS_LOCK = threading.RLock()


def _control_center_settings_dir(root: Path) -> Path:
    return Path(root).resolve() / "data" / "control_center"


def _split_control_center_settings(config: dict[str, Any]) -> dict[str, dict[str, Any]]:
    assigned: set[str] = set()
    result: dict[str, dict[str, Any]] = {}
    for filename, keys in _CC_SETTINGS_PARTITIONS.items():
        result[filename] = {key: config[key] for key in keys if key in config}
        assigned.update(keys)
    result["extra.json"] = {key: value for key, value in config.items() if key not in assigned and key != "project_root"}
    return result


def _save_control_center_settings_unlocked(directory: Path, config: dict[str, Any]) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    for filename, payload in _split_control_center_settings(config).items():
        _atomic_json_write(directory / filename, payload)
    _atomic_json_write(directory / "settings.json", {
        "schema_version": 1,
        "storage": "split-json",
        "files": {name: name for name in (*_CC_SETTINGS_PARTITIONS.keys(), "extra.json")},
    })


def _load_control_center_settings(root: Path) -> dict[str, Any]:
    """Load or migrate Atroba preferences from one file into small Data partitions."""
    directory = _control_center_settings_dir(root)
    directory.mkdir(parents=True, exist_ok=True)
    manifest_path = directory / "settings.json"
    with _CC_SETTINGS_LOCK:
        manifest = _safe_read_json(manifest_path, None)
        merged: dict[str, Any] = {}
        for filename in (*_CC_SETTINGS_PARTITIONS.keys(), "extra.json"):
            value = _safe_read_json(directory / filename, {})
            if isinstance(value, dict):
                merged.update(value)
        if not isinstance(manifest, dict) or manifest.get("storage") != "split-json":
            legacy = manifest if isinstance(manifest, dict) else {}
            # Existing partitions win when recovering from a partially completed migration.
            legacy.update(merged)
            merged = legacy
            merged.pop("project_root", None)
            expected = (*_CC_SETTINGS_PARTITIONS.keys(), "extra.json")
            invalid = [
                filename for filename in expected
                if not isinstance(_safe_read_json(directory / filename, None), dict)
            ]
            if invalid:
                backup_dir = directory / "backups"
                sources = sorted(backup_dir.glob("settings_before_split_*.json"), reverse=True) if backup_dir.is_dir() else []
                appdata_backup = backup_dir / "appdata_settings_before_migration.json"
                if appdata_backup.is_file():
                    sources.insert(0, appdata_backup)
                for source in sources:
                    value = _safe_read_json(source, None)
                    if isinstance(value, dict):
                        for key, item in value.items():
                            merged.setdefault(key, item)
                for filename in invalid:
                    broken = directory / filename
                    if broken.is_file():
                        try:
                            backup_dir.mkdir(parents=True, exist_ok=True)
                            stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
                            shutil.copy2(broken, backup_dir / f"corrupt_{filename}_{stamp}.bak")
                        except OSError:
                            pass
            if manifest_path.is_file():
                backup_dir = directory / "backups"
                backup_dir.mkdir(parents=True, exist_ok=True)
                stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
                backup = backup_dir / f"settings_before_split_{stamp}.json"
                shutil.copy2(manifest_path, backup)
            _save_control_center_settings_unlocked(directory, merged)
        else:
            expected = (*_CC_SETTINGS_PARTITIONS.keys(), "extra.json")
            invalid = [
                filename for filename in expected
                if not isinstance(_safe_read_json(directory / filename, None), dict)
            ]
            if invalid:
                backup_dir = directory / "backups"
                recovery_sources = list(backup_dir.glob("settings_before_split_*.json")) if backup_dir.is_dir() else []
                appdata_backup = backup_dir / "appdata_settings_before_migration.json"
                if appdata_backup.is_file():
                    recovery_sources.append(appdata_backup)
                recovery_sources.sort(key=lambda path: path.stat().st_mtime_ns, reverse=True)
                recovered: dict[str, Any] = {}
                for source in recovery_sources:
                    value = _safe_read_json(source, None)
                    if isinstance(value, dict):
                        for key, item in value.items():
                            recovered.setdefault(key, item)
                for key, value in recovered.items():
                    merged.setdefault(key, value)
                for filename in invalid:
                    broken = directory / filename
                    if broken.is_file():
                        try:
                            backup_dir.mkdir(parents=True, exist_ok=True)
                            stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
                            shutil.copy2(broken, backup_dir / f"corrupt_{filename}_{stamp}.bak")
                        except OSError:
                            pass
                _save_control_center_settings_unlocked(directory, merged)
        migrated_module_ids = False
        for collection_name in ("enabled_modules", "visible_modules"):
            collection = merged.get(collection_name)
            if isinstance(collection, dict) and "jarvis" in collection:
                collection.setdefault("helper", collection["jarvis"])
                collection.pop("jarvis", None)
                migrated_module_ids = True
        ui_prefs = merged.get("ui_prefs")
        if isinstance(ui_prefs, dict):
            icon_colors = ui_prefs.get("module_icon_colors")
            if isinstance(icon_colors, dict) and "jarvis" in icon_colors:
                icon_colors.setdefault("helper", icon_colors["jarvis"])
                icon_colors.pop("jarvis", None)
                migrated_module_ids = True
        if migrated_module_ids:
            _save_control_center_settings_unlocked(directory, merged)
        merged.pop("project_root", None)
        return merged


def _save_control_center_settings(root: Path, config: dict[str, Any]) -> None:
    directory = _control_center_settings_dir(root)
    with _CC_SETTINGS_LOCK:
        _save_control_center_settings_unlocked(directory, config)


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "").strip().lower().replace("ё", "е"))


def _default_project_candidates() -> list[Path]:
    candidates = [APP_DIR, APP_DIR.parent, APP_DIR.parent.parent, Path.cwd(), Path.cwd().parent]
    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        candidates.extend([exe_dir / "Atroba", exe_dir.parent, exe_dir.parent.parent, Path.home() / "Atroba"])
    seen: set[str] = set()
    result: list[Path] = []
    for item in candidates:
        try:
            item = item.resolve()
        except OSError:
            continue
        key = str(item).casefold()
        if key not in seen:
            seen.add(key)
            result.append(item)
    return result


def _helper_module_dir(root: Path) -> Path:
    return Path(root) / "modules" / "helper"


def _helper_config_path(root: Path) -> Path:
    """Logical merged config entry; actual settings live in data/helper/*.json."""
    return Path(root) / "data" / "helper" / "config.json"


def _helper_data_path(root: Path, filename: str) -> Path:
    """Resolve helper-owned mutable data under Data/helper and migrate legacy copies."""
    root = Path(root).resolve()
    try:
        _ensure_helper_data_layout(root)
    except Exception:
        pass
    return root / "data" / "helper" / filename


def _helper_reference_path(root: Path) -> Path:
    candidates = (
        _helper_module_dir(root) / "references" / "voice_commands_reference.json",
        _helper_module_dir(root) / "voice_commands_reference.json",
        Path(root) / "voice_commands_reference.json",
    )
    return next((path for path in candidates if path.is_file()), candidates[0])


def _directory_has_files(path: Path) -> bool:
    try:
        return path.is_dir() and any(item.is_file() for item in path.rglob("*"))
    except OSError:
        return False


def _helper_asset_dir(root: Path, name: str) -> Path:
    """Resolve user-managed assets from Data first, with legacy fallbacks."""
    try:
        _ensure_helper_data_layout(root)
    except Exception:
        pass
    data_path = Path(root) / "data" / "helper" / name
    module_path = _helper_module_dir(root) / name
    legacy_path = Path(root) / name
    if _directory_has_files(data_path):
        return data_path
    if _directory_has_files(module_path):
        return module_path
    if _directory_has_files(legacy_path):
        return legacy_path
    return data_path


def _helper_model_path(root: Path, config: dict[str, Any]) -> Path:
    raw = os.path.expandvars(str(config.get("model_path", "models/vosk-model-small-ru-0.22"))).strip()
    model = Path(raw).expanduser()
    if model.is_absolute():
        return model
    candidates = (
        _helper_config_path(root).parent / model,
        _helper_module_dir(root) / model,
        Path(root) / model,
    )
    return next((candidate for candidate in candidates if (candidate / "am").is_dir()), candidates[0])


def _helper_stop_signal(root: Path) -> Path:
    return _helper_config_path(root).parent / ".helper_panel_stop"


def _helper_python(root: Path, windowed: bool = False) -> Path | None:
    """Python for Helper: the runtime bundled by the installer first, then the developer .venv."""
    root = Path(root)
    names = ("pythonw.exe", "python.exe") if windowed else ("python.exe",)
    for base in (root / "runtime", root / ".venv" / "Scripts"):
        for name in names:
            candidate = base / name
            if candidate.is_file():
                return candidate
    return None


def _spawn_outside_job(command_line: str, cwd: str) -> bool:
    """Start a process that survives Atroba exiting (created by WMI, not as our child)."""
    if os.name != "nt":
        return False
    script = (
        "$r = Invoke-CimMethod -ClassName Win32_Process -MethodName Create "
        "-Arguments @{CommandLine=$env:ATROBA_SPAWN_CMD; CurrentDirectory=$env:ATROBA_SPAWN_DIR}; "
        "if ($r -and $r.ReturnValue -eq 0) { exit 0 } else { exit 1 }"
    )
    env = dict(os.environ)
    env["ATROBA_SPAWN_CMD"] = command_line
    env["ATROBA_SPAWN_DIR"] = cwd
    try:
        done = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", script],
            env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), timeout=30,
        )
        return done.returncode == 0
    except Exception:
        return False


TELEGRAM_APP_ALIASES = {"telegram", "telegram desktop", "телеграм", "телеграмм", "телега"}


def _telegram_candidate_paths() -> list[Path]:
    """Usual install locations of Telegram Desktop (checked, not guessed: only existing files are returned)."""
    bases = [os.environ.get("APPDATA"), os.environ.get("LOCALAPPDATA"), os.environ.get("ProgramFiles"),
             os.environ.get("ProgramFiles(x86)"), os.environ.get("ProgramW6432")]
    found: list[Path] = []
    for base in bases:
        if not base:
            continue
        for sub in ("Telegram Desktop", "Programs\\Telegram Desktop"):
            candidate = Path(base) / sub / "Telegram.exe"
            try:
                if candidate.is_file() and candidate not in found:
                    found.append(candidate)
            except OSError:
                pass
    return found


def _telegram_bound_entries(config: dict[str, Any]) -> list[tuple[str, str]]:
    apps = config.get("applications", {})
    result: list[tuple[str, str]] = []
    if isinstance(apps, dict):
        for alias, raw_path in apps.items():
            key = str(alias).strip().casefold().replace("ё", "е")
            if key in TELEGRAM_APP_ALIASES and isinstance(raw_path, str) and raw_path.strip() and not raw_path.strip().startswith("app:"):
                result.append((str(alias), raw_path.strip()))
    return result


def _telegram_client_info(config: dict[str, Any]) -> dict[str, Any]:
    path_text, exists = "", False
    for _alias, raw in _telegram_bound_entries(config):
        try:
            target = Path(os.path.expandvars(os.path.expanduser(raw)))
            ok = target.is_file() and target.suffix.casefold() in {".exe", ".lnk"}
        except OSError:
            ok = False
        if not path_text or ok:
            path_text, exists = raw, ok
        if ok:
            break
    return {
        "bound": bool(path_text and exists),
        "path": path_text,
        "missing": bool(path_text and not exists),
        "candidates": [str(x) for x in _telegram_candidate_paths()],
    }


def _is_helper_root(path: Path) -> bool:
    root = Path(path)
    has_entry = (root / "main.py").is_file() or (_helper_module_dir(root) / "helper.py").is_file()
    has_config = any(item.is_file() for item in (
        _helper_config_path(root), _helper_module_dir(root) / "config.json", root / "config.json"
    ))
    return has_entry and has_config


def _application_storage_key(path: str) -> str:
    return path if path else "__builtin_admin_console__"


def _nice_application_name(path: str, fallback: str = "Приложение") -> str:
    if not path:
        return fallback
    parts = [part for part in path.replace("\\", "/").split("/") if part]
    leaf = parts[-1] if parts else ""
    stem = re.sub(r"(?i)\.(exe|lnk|url)$", "", leaf).strip()
    generic = {"application", "applications", "system32", "bin", "programs", "program files", "program files (x86)", "windows"}
    stem_key = _norm(stem)
    known = {"calc": "Calculator", "notepad": "Notepad", "control": "Control Panel", "explorer": "File Explorer", "msedge": "Microsoft Edge", "chrome": "Google Chrome", "code": "Visual Studio Code", "telegram": "Telegram", "telegram desktop": "Telegram"}
    if stem_key in known:
        return known[stem_key]
    # Prefer a product folder when the executable is a generic launcher name.
    chosen = stem
    if (stem_key in {"elyprismlauncher", "opera", "sai2", "steam", "discord", "telegram"}
            or stem_key in {"xampp-control", "xampp_start"}) and len(parts) >= 2:
        parent = parts[-2]
        if _norm(parent) in generic and len(parts) >= 3:
            parent = parts[-3]
        if _norm(parent) not in generic:
            chosen = parent
    # Expand PascalCase folder and executable names into readable labels.
    chosen = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", chosen)
    chosen = re.sub(r"(?<=[A-Z])(?=[A-Z][a-z])", " ", chosen)
    return chosen.strip() or fallback


BUILTIN_PROTOCOL_ALTERNATE_FLOWS: dict[str, list[dict[str, Any]]] = {
    "site_protocol": [{
        "title": "Закрытие локального сайта",
        "steps": [
            {"title": "Завершение Edge", "description": "Закрывает процессы msedge.exe, включая открытые окна Edge.", "kind": "process"},
            {"title": "Проверка Apache и MySQL", "description": "Определяет, какие сервисы действительно запущены; не нажимает Stop для уже остановленных служб.", "kind": "process"},
            {"title": "Остановка Apache", "description": "Если httpd.exe работает — активирует XAMPP и нажимает ту же откалиброванную кнопку строки Apache (теперь Stop), затем проверяет остановку процесса.", "kind": "click", "calibration": "xampp"},
            {"title": "Остановка MySQL", "description": "Если mysqld.exe / mariadbd.exe работает — нажимает кнопку Stop строки MySQL и проверяет остановку процесса.", "kind": "click", "calibration": "xampp"},
            {"title": "Закрытие XAMPP Control Panel", "description": "Закрывает панель только после подтверждения, что оба сервиса остановлены.", "kind": "process"},
        ],
    }],
}


class WindowsTrayIcon:
    """Minimal native Windows tray icon with a context menu; no third-party tray package."""

    WM_USER = 0x0400
    WM_TRAY = WM_USER + 41
    WM_REFRESH = WM_USER + 42
    WM_DESTROY = 0x0002
    WM_CLOSE = 0x0010
    WM_COMMAND = 0x0111
    WM_RBUTTONUP = 0x0205
    WM_LBUTTONUP = 0x0202
    WM_LBUTTONDBLCLK = 0x0203
    NIM_ADD = 0x00000000
    NIM_MODIFY = 0x00000001
    NIM_DELETE = 0x00000002
    NIF_MESSAGE = 0x00000001
    NIF_ICON = 0x00000002
    NIF_TIP = 0x00000004
    MF_STRING = 0x00000000
    TPM_RIGHTBUTTON = 0x0002
    TPM_RETURNCMD = 0x0100
    ID_WINDOW = 1001
    ID_helper = 1002
    ID_EFFECTS = 1003
    ID_PTT = 1004
    ID_EXIT = 1005

    def __init__(self, owner: "HelperPanelApi") -> None:
        self.owner = owner
        self.thread: threading.Thread | None = None
        self.ready = threading.Event()
        self.stop_requested = threading.Event()
        self.hwnd = 0
        self.icon_added = False
        self.user32 = None
        self.shell32 = None
        self.kernel32 = None
        self._wndproc = None
        self._app_icon = None
        self._owns_app_icon = False
        self._class_name = f"AtrobaTray_{os.getpid()}"
        self._taskbar_created_message = 0
        self._ignore_left_up_until = 0.0
        self._panel_action_lock = threading.Lock()
        self._panel_action_thread: threading.Thread | None = None
        self._panel_cancel_event: threading.Event | None = None

    def start(self) -> None:
        if os.name != "nt" or (self.thread and self.thread.is_alive()):
            return
        self.thread = threading.Thread(target=self._run, name="AtrobaTray", daemon=True)
        self.thread.start()
        self.ready.wait(2.0)

    def update(self) -> None:
        if self.hwnd and self.user32:
            try:
                self.user32.PostMessageW(self.hwnd, self.WM_REFRESH, 0, 0)
            except Exception:
                pass

    def cancel_pending_panel_action(self) -> None:
        with self._panel_action_lock:
            if self._panel_cancel_event is not None:
                self._panel_cancel_event.set()

    def stop(self) -> None:
        self.cancel_pending_panel_action()
        self.stop_requested.set()
        if self.hwnd and self.user32:
            try:
                self.user32.PostMessageW(self.hwnd, self.WM_CLOSE, 0, 0)
            except Exception:
                pass
        if self.thread and self.thread.is_alive():
            self.thread.join(timeout=1.5)

    def _make_notify_data(self):
        from ctypes import wintypes

        class GUID(ctypes.Structure):
            _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD), ("Data3", wintypes.WORD), ("Data4", ctypes.c_ubyte * 8)]

        class NOTIFYICONDATAW(ctypes.Structure):
            _fields_ = [
                ("cbSize", wintypes.DWORD), ("hWnd", wintypes.HWND), ("uID", wintypes.UINT),
                ("uFlags", wintypes.UINT), ("uCallbackMessage", wintypes.UINT), ("hIcon", wintypes.HICON),
                ("szTip", wintypes.WCHAR * 128), ("dwState", wintypes.DWORD), ("dwStateMask", wintypes.DWORD),
                ("szInfo", wintypes.WCHAR * 256), ("uTimeoutOrVersion", wintypes.UINT),
                ("szInfoTitle", wintypes.WCHAR * 64), ("dwInfoFlags", wintypes.DWORD),
                ("guidItem", GUID), ("hBalloonIcon", wintypes.HICON),
            ]
        return NOTIFYICONDATAW

    def _run(self) -> None:
        try:
            self._run_windows()
        except Exception as exc:
            self.hwnd = 0
            self.icon_added = False
            self.ready.set()
            try:
                self.owner._add_event("error", title="Системный трей", detail=f"Не удалось запустить значок в трее: {exc}")
            except Exception:
                pass

    def _run_windows(self) -> None:
        import ctypes
        from ctypes import wintypes

        self.user32 = ctypes.WinDLL("user32", use_last_error=True)
        self.shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        self.kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self.user32.RegisterWindowMessageW.argtypes = [wintypes.LPCWSTR]
        self.user32.RegisterWindowMessageW.restype = wintypes.UINT
        self._taskbar_created_message = int(self.user32.RegisterWindowMessageW("TaskbarCreated"))
        WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)

        class WNDCLASSEXW(ctypes.Structure):
            _fields_ = [
                ("cbSize", wintypes.UINT), ("style", wintypes.UINT), ("lpfnWndProc", WNDPROC),
                ("cbClsExtra", ctypes.c_int), ("cbWndExtra", ctypes.c_int), ("hInstance", wintypes.HINSTANCE),
                ("hIcon", wintypes.HICON), ("hCursor", ctypes.c_void_p), ("hbrBackground", wintypes.HBRUSH),
                ("lpszMenuName", wintypes.LPCWSTR), ("lpszClassName", wintypes.LPCWSTR), ("hIconSm", wintypes.HICON),
            ]

        # Reuse ctypes.wintypes.POINT everywhere, including the tray menu handler,
        # so the GetCursorPos pointer type matches exactly.
        POINT = wintypes.POINT

        class MSG(ctypes.Structure):
            _fields_ = [
                ("hwnd", wintypes.HWND), ("message", wintypes.UINT), ("wParam", wintypes.WPARAM),
                ("lParam", wintypes.LPARAM), ("time", wintypes.DWORD), ("pt", POINT),
            ]

        NOTIFYICONDATAW = self._make_notify_data()
        self._nid_type = NOTIFYICONDATAW
        self._nid = None
        self._wndproc = WNDPROC(self._window_proc)

        # Declare Win32 signatures explicitly. Without argtypes, ctypes may pass
        # HWND/HMENU/HINSTANCE as 32-bit integers and truncate handles on x64.
        self.kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
        self.kernel32.GetModuleHandleW.restype = wintypes.HINSTANCE
        self.user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
        self.user32.RegisterClassExW.restype = wintypes.ATOM
        self.user32.CreateWindowExW.argtypes = [
            wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
            ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            wintypes.HWND, ctypes.c_void_p, wintypes.HINSTANCE, wintypes.LPVOID,
        ]
        self.user32.CreateWindowExW.restype = wintypes.HWND
        self.user32.GetMessageW.argtypes = [ctypes.POINTER(MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
        self.user32.GetMessageW.restype = ctypes.c_int
        self.user32.TranslateMessage.argtypes = [ctypes.POINTER(MSG)]
        self.user32.TranslateMessage.restype = wintypes.BOOL
        self.user32.DispatchMessageW.argtypes = [ctypes.POINTER(MSG)]
        self.user32.DispatchMessageW.restype = ctypes.c_ssize_t
        self.user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        self.user32.DefWindowProcW.restype = ctypes.c_ssize_t
        self.user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        self.user32.PostMessageW.restype = wintypes.BOOL
        self.user32.DestroyWindow.argtypes = [wintypes.HWND]
        self.user32.DestroyWindow.restype = wintypes.BOOL
        self.user32.PostQuitMessage.argtypes = [ctypes.c_int]
        self.user32.LoadIconW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR]
        self.user32.LoadIconW.restype = wintypes.HICON
        self.user32.LoadImageW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR, wintypes.UINT, ctypes.c_int, ctypes.c_int, wintypes.UINT]
        self.user32.LoadImageW.restype = wintypes.HANDLE
        self.user32.DestroyIcon.argtypes = [wintypes.HICON]
        self.user32.DestroyIcon.restype = wintypes.BOOL
        self.user32.CreatePopupMenu.argtypes = []
        self.user32.CreatePopupMenu.restype = ctypes.c_void_p
        self.user32.AppendMenuW.argtypes = [ctypes.c_void_p, wintypes.UINT, ctypes.c_size_t, wintypes.LPCWSTR]
        self.user32.AppendMenuW.restype = wintypes.BOOL
        self.user32.GetCursorPos.argtypes = [ctypes.POINTER(POINT)]
        self.user32.GetCursorPos.restype = wintypes.BOOL
        self.user32.SetForegroundWindow.argtypes = [wintypes.HWND]
        self.user32.SetForegroundWindow.restype = wintypes.BOOL
        self.user32.TrackPopupMenu.argtypes = [ctypes.c_void_p, wintypes.UINT, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.HWND, ctypes.c_void_p]
        self.user32.TrackPopupMenu.restype = wintypes.UINT
        self.user32.DestroyMenu.argtypes = [ctypes.c_void_p]
        self.user32.DestroyMenu.restype = wintypes.BOOL
        self.shell32.Shell_NotifyIconW.argtypes = [wintypes.DWORD, ctypes.POINTER(NOTIFYICONDATAW)]
        self.shell32.Shell_NotifyIconW.restype = wintypes.BOOL

        hinstance = self.kernel32.GetModuleHandleW(None)
        # Load the same static Center icon used by the EXE; do not change it by microphone state.
        loaded_icon = self.user32.LoadImageW(None, str(APP_ICON_FILE), 1, 0, 0, 0x0010 | 0x0040)
        if loaded_icon:
            self._app_icon = ctypes.cast(loaded_icon, wintypes.HICON)
            self._owns_app_icon = True
        else:
            self._app_icon = self.user32.LoadIconW(None, ctypes.cast(ctypes.c_void_p(32512), wintypes.LPCWSTR))
        wc = WNDCLASSEXW()
        wc.hIcon = self._app_icon
        wc.hIconSm = self._app_icon
        wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
        wc.lpfnWndProc = self._wndproc
        wc.hInstance = hinstance
        wc.lpszClassName = self._class_name
        atom = self.user32.RegisterClassExW(ctypes.byref(wc))
        if not atom and ctypes.get_last_error() not in (1410,):  # class already exists
            self.ready.set()
            return
        hwnd = self.user32.CreateWindowExW(0, self._class_name, "Atroba tray", 0, 0, 0, 0, 0, None, None, hinstance, None)
        if not hwnd:
            self.ready.set()
            return
        self.hwnd = hwnd
        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd = hwnd
        nid.uID = 1
        nid.uFlags = self.NIF_MESSAGE | self.NIF_ICON | self.NIF_TIP
        nid.uCallbackMessage = self.WM_TRAY
        self._nid = nid
        self._apply_icon()
        self.icon_added = bool(self.shell32.Shell_NotifyIconW(self.NIM_ADD, ctypes.byref(nid)))
        if not self.icon_added:
            error_code = ctypes.get_last_error()
            self.owner._add_event("error", title="Системный трей", detail=f"Windows не добавила значок Atroba в трей (код {error_code}). Окно останется доступным и не будет скрываться крестиком.")
            self.ready.set()
            self.user32.DestroyWindow(hwnd)
            self.hwnd = 0
            return
        self.ready.set()
        msg = MSG()
        while not self.stop_requested.is_set():
            result = self.user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
            if result <= 0:
                break
            self.user32.TranslateMessage(ctypes.byref(msg))
            self.user32.DispatchMessageW(ctypes.byref(msg))
        try:
            self.shell32.Shell_NotifyIconW(self.NIM_DELETE, ctypes.byref(nid))
        except Exception:
            pass
        if self._owns_app_icon and self._app_icon:
            try:
                self.user32.DestroyIcon(self._app_icon)
            except Exception:
                pass
            self._app_icon = None
            self._owns_app_icon = False
        self.hwnd = 0
        self.icon_added = False

    def _apply_icon(self) -> None:
        import ctypes
        if not self._nid or not self.user32 or not self._app_icon:
            return
        # The tray always uses the same Atroba icon. Only its tooltip changes.
        status = self.owner._tray_status()
        self._nid.hIcon = self._app_icon
        self._nid.szTip = str(status["tooltip"])[:127]
        if self.shell32:
            self.shell32.Shell_NotifyIconW(self.NIM_MODIFY, ctypes.byref(self._nid))

    def _show_panel(self) -> None:
        """Schedule the themed HTML popup without blocking the Win32 tray loop."""
        import ctypes
        from ctypes import wintypes
        point = wintypes.POINT()
        if not self.user32.GetCursorPos(ctypes.byref(point)):
            point.x, point.y = 0, 0
        with self._panel_action_lock:
            if self._panel_action_thread is not None and self._panel_action_thread.is_alive():
                return
            cancel_event = threading.Event()
            self._panel_cancel_event = cancel_event
            worker = threading.Thread(
                target=self.owner.show_tray_panel,
                args=(int(point.x), int(point.y), cancel_event),
                name="AtrobaTrayAction", daemon=True,
            )
            self._panel_action_thread = worker
            worker.start()

    def _window_proc(self, hwnd, message, wparam, lparam):
        if self._taskbar_created_message and message == self._taskbar_created_message:
            # Explorer may restart and discard all notification icons. Re-register
            # this one so closing the main window never strands the app invisibly.
            try:
                if self._nid and self.shell32:
                    self.icon_added = bool(self.shell32.Shell_NotifyIconW(self.NIM_ADD, ctypes.byref(self._nid)))
                    if self.icon_added:
                        self._apply_icon()
                    else:
                        self.owner._add_event("error", title="Системный трей", detail="Windows перезапустила оболочку, но значок Atroba не удалось восстановить.")
            except Exception as exc:
                self.icon_added = False
                self.owner._add_event("error", title="Системный трей", detail=f"Не удалось восстановить значок после перезапуска Проводника: {exc}")
            return 0
        if message == self.WM_CLOSE:
            self.user32.DestroyWindow(hwnd)
            return 0
        if message == self.WM_TRAY:
            event = int(lparam) & 0xFFFF
            if event == self.WM_LBUTTONDBLCLK:
                # Windows sends a trailing WM_LBUTTONUP after WM_LBUTTONDBLCLK.
                # Suppress that release so it cannot reopen the popup right after
                # the user asked to open the full Atroba.
                self._ignore_left_up_until = time.monotonic() + 0.65
                # Cancel an in-flight single-click popup request before restoring the
                # main window, so a late WebView-ready event cannot cover it again.
                with self._panel_action_lock:
                    if self._panel_cancel_event is not None:
                        self._panel_cancel_event.set()
                threading.Thread(
                    target=self.owner.show_main_window,
                    name="AtrobaShowMainWindow", daemon=True,
                ).start()
            elif event == self.WM_LBUTTONUP:
                if time.monotonic() >= self._ignore_left_up_until:
                    self._show_panel()
            elif event == self.WM_RBUTTONUP:
                self._show_panel()
            return 0
        if message == self.WM_REFRESH:
            self._apply_icon()
            return 0
        if message == self.WM_DESTROY:
            if self.user32:
                self.user32.PostQuitMessage(0)
            self.stop_requested.set()
            return 0
        return self.user32.DefWindowProcW(hwnd, message, wparam, lparam)


def _js_api_public_names(cls: type) -> list[str]:
    """Names pywebview should expose: public methods only, never instance attributes."""
    return [name for name in dir(cls) if not name.startswith("_") and callable(getattr(cls, name, None))]


class TrayPanelApi:
    """Small, dedicated API exposed only to the trusted local tray HTML page."""

    def __dir__(self) -> list[str]:
        # pywebview walks dir(js_api) recursively. Without this it descends into
        # `owner` -> main_window -> the native .NET form, which stalls page load.
        return _js_api_public_names(type(self))

    def __init__(self, owner: "HelperPanelApi") -> None:
        self.owner = owner

    def get_state(self) -> dict[str, Any]:
        return self.owner.get_tray_panel_state()

    def _with_state(self, result: dict[str, Any]) -> dict[str, Any]:
        payload = dict(result or {})
        payload["state"] = self.owner.get_tray_panel_state()
        return payload

    def toggle_helper(self) -> dict[str, Any]:
        return self._with_state(self.owner.toggle_helper_from_tray())

    def toggle_effects(self) -> dict[str, Any]:
        return self._with_state(self.owner.toggle_weather_effects_from_tray())

    def toggle_ptt(self) -> dict[str, Any]:
        return self._with_state(self.owner.toggle_ptt_from_tray())

    def open_control_center(self) -> dict[str, Any]:
        self.owner.close_tray_panel()
        self.owner.show_main_window()
        return {"ok": True}

    def close_panel(self) -> dict[str, Any]:
        self.owner.close_tray_panel()
        return {"ok": True}

    def exit_app(self) -> dict[str, Any]:
        if self.owner._folder_operation_active:
            return {"ok": False, "error": "Дождись завершения операции с папкой."}
        self.owner.close_tray_panel()
        self.owner.exit_from_tray()
        return {"ok": True}


class HelperPanelApi:
    def __dir__(self) -> list[str]:
        # See TrayPanelApi.__dir__: keep pywebview from walking main_window, process,
        # threads and locks when it builds the JavaScript bridge.
        return _js_api_public_names(type(self))

    def __init__(self) -> None:
        self.project_root: Path | None = self._restore_project_root()
        self.process: subprocess.Popen[str] | None = None
        self.process_lock = threading.RLock()
        self.events: deque[dict[str, Any]] = deque(maxlen=1000)
        self.event_id = 0
        self.event_lock = threading.RLock()
        self.reader_thread: threading.Thread | None = None
        self._process_output_tail: deque[str] = deque(maxlen=100)
        self._traceback_buffer: list[str] = []
        self._traceback_active = False
        self.calibration_jobs: dict[str, dict[str, Any]] = {}
        self._weather_engine = None
        self._weather_engine_root: Path | None = None
        self._weather_lock = threading.RLock()
        self._weather_last_city = None
        self._voice_test_lock = threading.RLock()
        self._voice_test_job: dict[str, Any] | None = None
        self._sound_preview_lock = threading.RLock()
        self._sound_preview_stop_event: threading.Event | None = None
        self._sound_preview_thread: threading.Thread | None = None
        # The chooser is a small native Tk window, not a second pywebview.
        # pywebview's WebView2 child-window JS bridge proved unreliable when a
        # choice event arrives from the helper stdout-reader thread.
        self._choice_overlay_lock = threading.RLock()
        self._choice_overlay_queue: queue.Queue[tuple[str, Any]] = queue.Queue()
        self._choice_overlay_thread: threading.Thread | None = None
        self._choice_payload: dict[str, Any] | None = None
        self._pipeline_last_seen: dict[str, Any] = {}
        self._pending_choice_stats: dict[str, Any] | None = None
        self._folder_operation_active = False
        self._folder_operation_progress: dict[str, Any] = {"active": False}
        self._codeword_settings_unlocked = False
        self._codeword_settings_lock = threading.RLock()
        self.main_window = None
        self._main_window_hidden = False
        self._allow_window_exit = False
        self._webview_loop_ready = threading.Event()
        self._tray_panel_window = None
        self._tray_panel_api = None
        self._tray_panel_lock = threading.RLock()
        self._tray_panel_visible = False
        self._tray_panel_showing = False
        self._allow_tray_panel_destroy = False
        self._tray_panel_init_error = ""
        self._fullscreen = False
        self._microphone_enabled = True
        self._push_to_talk_enabled = False
        self._push_to_talk_hotkey = "F9"
        self._hotkey_down = False
        self._orb_active = False
        self._helper_ready = False
        self._helper_stopping = False
        self._mic_levels: list[int] = [0, 0, 0, 0]
        self._mic_seq = 0
        self._mic_levels_ts = 0.0
        self._hotkey_stop = threading.Event()
        self._hotkey_thread: threading.Thread | None = None
        self._note_hotkey_thread: threading.Thread | None = None
        self._note_hotkey_cfg: dict[str, Any] = {"enabled": False, "key": "N", "ctrl": True, "alt": True, "shift": False}
        self._note_popup_proc: subprocess.Popen | None = None
        self._pins: PinsService | None = None
        self._update_lock = threading.Lock()
        self._update_status_lock = threading.Lock()
        self._update_status: dict[str, Any] = {"state": "idle", "progress": 0, "message": ""}
        self._update_thread: threading.Thread | None = None
        self._pins_root: Path | None = None
        self._tray = WindowsTrayIcon(self)
        local = self._load_local_settings()
        self._push_to_talk_enabled = bool(local.get("push_to_talk_enabled", False))
        self._push_to_talk_hotkey = self._normalize_hotkey(str(local.get("push_to_talk_hotkey", "F9")))
        self._microphone_enabled = local.get("microphone_enabled", True) is not False

    def _autostart_command(self) -> str:
        if getattr(sys, "frozen", False):
            return subprocess.list2cmdline([str(Path(sys.executable).resolve())])
        pythonw = Path(sys.executable).with_name("pythonw.exe")
        if not pythonw.is_file():
            pythonw = Path(sys.executable)
        return subprocess.list2cmdline([str(pythonw.resolve()), str(Path(__file__).resolve())])

    def _migrate_legacy_autostart(self, winreg: Any, key_path: str) -> None:
        """Move an autostart entry created under the old "ControlCenter" name to Atroba."""
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path, 0, winreg.KEY_READ | winreg.KEY_SET_VALUE) as key:
                try:
                    winreg.QueryValueEx(key, LEGACY_AUTOSTART_VALUE_NAME)
                except FileNotFoundError:
                    return
                try:
                    winreg.QueryValueEx(key, AUTOSTART_VALUE_NAME)
                except FileNotFoundError:
                    winreg.SetValueEx(key, AUTOSTART_VALUE_NAME, 0, winreg.REG_SZ, self._autostart_command())
                winreg.DeleteValue(key, LEGACY_AUTOSTART_VALUE_NAME)
        except OSError:
            pass

    def get_autostart_state(self) -> dict[str, Any]:
        if os.name != "nt":
            return {"ok": False, "enabled": False, "error": "Автозапуск через реестр доступен только в Windows."}
        try:
            import winreg
            key_path = r"Software\Microsoft\Windows\CurrentVersion\Run"
            self._migrate_legacy_autostart(winreg, key_path)
            try:
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path, 0, winreg.KEY_READ) as key:
                    command, _ = winreg.QueryValueEx(key, AUTOSTART_VALUE_NAME)
            except FileNotFoundError:
                command = ""
            return {"ok": True, "enabled": bool(command), "command": str(command or "")}
        except Exception as exc:
            return {"ok": False, "enabled": False, "error": str(exc)}

    def set_autostart(self, enabled: bool) -> dict[str, Any]:
        if os.name != "nt":
            return {"ok": False, "enabled": False, "error": "Автозапуск доступен только в Windows."}
        try:
            import winreg
            key_path = r"Software\Microsoft\Windows\CurrentVersion\Run"
            with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, key_path, 0, winreg.KEY_SET_VALUE | winreg.KEY_QUERY_VALUE) as key:
                if enabled:
                    winreg.SetValueEx(key, AUTOSTART_VALUE_NAME, 0, winreg.REG_SZ, self._autostart_command())
                else:
                    try:
                        winreg.DeleteValue(key, AUTOSTART_VALUE_NAME)
                    except FileNotFoundError:
                        pass
            self._add_event("system", text=f"Автозапуск Atroba {'включён' if enabled else 'отключён'}.")
            return self.get_autostart_state()
        except Exception as exc:
            return {"ok": False, "enabled": False, "error": str(exc)}

    @staticmethod
    def _normalize_hotkey(value: str) -> str:
        key = str(value or "F9").strip().upper().replace(" ", "_")
        return key if key in PTT_VIRTUAL_KEYS else "F9"

    def _runtime_control_path(self, root: Path | None = None) -> Path:
        project = root or self._require_project()
        return _helper_config_path(project).parent / ".helper_runtime_control.json"

    def _write_runtime_control(self) -> None:
        try:
            path = self._runtime_control_path()
            _atomic_json_write(path, {
                "schema_version": 1,
                "push_to_talk_enabled": bool(self._push_to_talk_enabled),
                "hotkey": self._push_to_talk_hotkey,
                "hotkey_down": bool(self._hotkey_down and self._microphone_enabled and self._push_to_talk_enabled),
                "microphone_enabled": bool(self._microphone_enabled),
                "updated_at": datetime.now().isoformat(timespec="seconds"),
            })
        except Exception as exc:
            self._add_event("error", title="Голосовое управление", detail=f"Не удалось обновить управляющий файл Helper: {exc}")

    def _tray_status(self) -> dict[str, Any]:
        running = self.process is not None and self.process.poll() is None
        if not self._microphone_enabled:
            return {"state": "off", "tooltip": "Atroba · Микрофон отключён", "microphone_enabled": False}
        if self._push_to_talk_enabled:
            if self._hotkey_down:
                return {"state": "listening", "tooltip": f"Atroba · Слушает ({self._push_to_talk_hotkey})", "microphone_enabled": True}
            return {"state": "sleep", "tooltip": f"Atroba · Спит · удерживай {self._push_to_talk_hotkey}", "microphone_enabled": True}
        if running and self._orb_active:
            return {"state": "listening", "tooltip": "Atroba · Слушает команду", "microphone_enabled": True}
        if running:
            return {"state": "listening", "tooltip": "Atroba · Слушает слово активации", "microphone_enabled": True}
        return {"state": "sleep", "tooltip": "Atroba · Helper не запущен", "microphone_enabled": True}

    def _refresh_tray(self) -> None:
        if hasattr(self, "_tray") and self._tray:
            self._tray.update()

    def _hotkey_monitor_loop(self) -> None:
        if os.name != "nt":
            return
        try:
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
            user32.GetAsyncKeyState.restype = ctypes.c_short
        except Exception as exc:
            self._add_event("error", title="Глобальная клавиша", detail=str(exc))
            return
        previous = False
        ticks = 0
        while not self._hotkey_stop.wait(0.025):
            ticks += 1
            if ticks % 40 == 0:
                # Heartbeat: if anything removed the control file, restore the current state.
                try:
                    if not self._runtime_control_path().exists():
                        self._write_runtime_control()
                except Exception:
                    pass
            enabled = self._push_to_talk_enabled and self._microphone_enabled
            vk = PTT_VIRTUAL_KEYS.get(self._push_to_talk_hotkey, PTT_VIRTUAL_KEYS["F9"])
            pressed = bool(enabled and (user32.GetAsyncKeyState(vk) & 0x8000))
            if pressed != previous:
                previous = pressed
                self._hotkey_down = pressed
                self._write_runtime_control()
                self._refresh_tray()

    def start_desktop_services(self, window=None) -> None:
        self.main_window = window
        self._hotkey_stop.clear()
        self._write_runtime_control()
        if self._hotkey_thread is None or not self._hotkey_thread.is_alive():
            self._hotkey_thread = threading.Thread(target=self._hotkey_monitor_loop, name="helperGlobalHotkey", daemon=True)
            self._hotkey_thread.start()
        if self._update_thread is None or not self._update_thread.is_alive():
            self._update_thread = threading.Thread(target=self._update_loop, name="updateChecker", daemon=True)
            self._update_thread.start()
        if os.name == "nt" and (self._note_hotkey_thread is None or not self._note_hotkey_thread.is_alive()):
            self._note_hotkey_thread = threading.Thread(target=self._note_hotkey_loop, name="folderNoteHotkey", daemon=True)
            self._note_hotkey_thread.start()
        self._tray.start()
        self._refresh_tray()

    def stop_desktop_services(self) -> None:
        self.destroy_tray_panel()
        self.destroy_choice_overlay()
        self.stop_voice_sound_preview()
        self._hotkey_stop.set()
        self._hotkey_down = False
        try:
            self._write_runtime_control()
        except Exception:
            pass
        self._tray.stop()
        if self._hotkey_thread and self._hotkey_thread.is_alive():
            self._hotkey_thread.join(timeout=1.0)

    # ------------------------------------------------------------------
    # Folder note hotkey: select a folder in Explorer, press the hotkey, see its note
    # ------------------------------------------------------------------
    def _refresh_note_hotkey_cfg(self) -> None:
        try:
            prefs = self._sanitize_ui_prefs(self._load_local_settings().get("ui_prefs"))
            cfg = {"enabled": False, "key": "N", "ctrl": True, "alt": True, "shift": False}
            cfg.update(prefs.get("folder_note_hotkey") or {})
            self._note_hotkey_cfg = cfg
        except Exception:
            pass

    def _note_hotkey_loop(self) -> None:
        try:
            user32 = ctypes.windll.user32  # type: ignore[attr-defined]
            user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
            user32.GetAsyncKeyState.restype = ctypes.c_short
        except Exception:
            return
        was_down = False
        last_fire = 0.0
        last_refresh = 0.0
        while not self._hotkey_stop.wait(0.04):
            now = time.monotonic()
            if now - last_refresh > 3.0:
                last_refresh = now
                self._refresh_note_hotkey_cfg()
            cfg = self._note_hotkey_cfg
            vk = PTT_VIRTUAL_KEYS.get(str(cfg.get("key", "N")))
            if not cfg.get("enabled") or not vk:
                was_down = False
                continue
            def down(code: int) -> bool:
                return bool(user32.GetAsyncKeyState(code) & 0x8000)
            pressed = (down(vk) and down(0x11) == bool(cfg.get("ctrl")) and down(0x12) == bool(cfg.get("alt"))
                       and down(0x10) == bool(cfg.get("shift")))
            if pressed and not was_down and now - last_fire > 0.8:
                last_fire = now
                threading.Thread(target=self._handle_note_hotkey, name="folderNoteLookup", daemon=True).start()
            was_down = pressed

    def _explorer_selection(self, hwnd: int) -> tuple[list[str], str]:
        """Selected items and the open folder of the Explorer window with this handle."""
        script = (
            "$ErrorActionPreference='SilentlyContinue'\n"
            "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8\n"
            "$target=[int64]$env:ATROBA_FG_HWND\n"
            "$sh=New-Object -ComObject Shell.Application\n"
            "foreach($w in $sh.Windows()){\n"
            " try{ if([int64]$w.HWND -ne $target){continue}\n"
            "  foreach($i in @($w.Document.SelectedItems())){ [Console]::Out.WriteLine('S|'+$i.Path) }\n"
            "  $c=$w.Document.Folder.Self.Path; if($c){ [Console]::Out.WriteLine('C|'+$c) }\n"
            " }catch{}\n"
            "}\n"
        )
        env = dict(os.environ)
        env["ATROBA_FG_HWND"] = str(int(hwnd))
        done = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", script],
            env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        selected: list[str] = []
        current = ""
        for line in done.stdout.decode("utf-8", errors="replace").splitlines():
            kind, _, value = line.partition("|")
            value = value.strip()
            if not value:
                continue
            if kind == "S":
                selected.append(value)
            elif kind == "C" and not current:
                current = value
        return selected, current

    def _handle_note_hotkey(self) -> None:
        try:
            if self._note_popup_proc is not None and self._note_popup_proc.poll() is None:
                return
            user32 = ctypes.windll.user32  # type: ignore[attr-defined]
            user32.GetForegroundWindow.restype = ctypes.c_void_p
            hwnd = user32.GetForegroundWindow()
            if not hwnd:
                return
            buffer = ctypes.create_unicode_buffer(256)
            user32.GetClassNameW(ctypes.c_void_p(hwnd), buffer, 256)
            if buffer.value not in ("CabinetWClass", "ExploreWClass"):
                return  # the hotkey works only while an Explorer window is active
            selected, current = self._explorer_selection(int(hwnd))

            def norm(value: str) -> str:
                return os.path.normcase(os.path.normpath(os.path.expandvars(value)))

            notes = self._folder_manager().get_state().get("notes", [])
            by_path = {norm(str(n.get("path", ""))): n for n in notes}
            target_path = ""
            note: dict[str, Any] | None = None
            for item in selected:
                if norm(item) in by_path:
                    target_path, note = item, by_path[norm(item)]
                    break
            if note is None:
                for item in selected:
                    if Path(item).is_dir():
                        target_path = item
                        break
            if not target_path and current:
                if norm(current) in by_path:
                    target_path, note = current, by_path[norm(current)]
                elif Path(current).is_dir():
                    target_path = current
            if not target_path:
                return
            self._show_note_popup(target_path, note)
        except Exception as exc:
            self._add_event("error", title="Заметка из Проводника", detail=str(exc))

    def _show_note_popup(self, folder_path: str, note: dict[str, Any] | None) -> None:
        import tempfile
        root = Path(self.project_root) if self.project_root else None
        python = _helper_python(root, True) if root else None
        if python is None and not getattr(sys, "frozen", False):
            python = Path(sys.executable)
        script = (root / "modules" / "folders" / "note_popup.py") if root else None
        if python is None or script is None or not script.is_file():
            self._add_event("error", title="Заметка из Проводника", detail="Не найден встроенный Python или modules/folders/note_popup.py.")
            return
        prefs = self._sanitize_ui_prefs(self._load_local_settings().get("ui_prefs"))
        accent = prefs.get("accent") or "#7ac7ff"  # same accent colour as the main Atroba window
        note_path = str(note.get("path", folder_path)) if note else folder_path
        payload = {
            "name": (note.get("name") if note else Path(folder_path).name) or folder_path,
            "path": note_path,
            "text": note.get("description", "") if note else "",
            "exists": bool(note.get("exists", True)) if note else True,
            "has_note": note is not None,
            "created": note.get("created", "") if note else "",
            "modified": note.get("modified", "") if note else "",
            "accent": accent,
        }
        handle, temp_name = tempfile.mkstemp(prefix="atroba_note_", suffix=".json")
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False)
        proc = subprocess.Popen(
            [str(python), str(script), temp_name], cwd=str(root), close_fds=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        self._note_popup_proc = proc
        code = proc.wait()
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        if code == 10:
            self._open_note_in_atroba(note_path)

    def _open_note_in_atroba(self, path: str) -> None:
        try:
            self.show_main_window()
            window = self.main_window
            if window is None:
                return
            time.sleep(0.4)
            window.evaluate_js("typeof ccOpenNoteFromHotkey==='function'&&ccOpenNoteFromHotkey(" + json.dumps({"path": path}) + ")")
        except Exception as exc:
            self._add_event("error", title="Заметка из Проводника", detail=f"Не удалось открыть заметку в Atroba: {exc}")

    def get_voice_control_state(self) -> dict[str, Any]:
        status = self._tray_status()
        return {
            "ok": True,
            "push_to_talk_enabled": self._push_to_talk_enabled,
            "hotkey": self._push_to_talk_hotkey,
            "hotkey_down": self._hotkey_down,
            "microphone_enabled": self._microphone_enabled,
            "status": status["tooltip"],
            "tray_state": status["state"],
        }

    # ------------------------------------------------------------------
    # Uninstall (uses the uninstaller that Inno Setup placed next to Atroba.exe)
    # ------------------------------------------------------------------
    def _find_uninstaller(self) -> Path | None:
        if os.name != "nt" or not getattr(sys, "frozen", False):
            return None
        try:
            for candidate in sorted(APP_DIR.glob("unins*.exe")):
                if candidate.is_file():
                    return candidate
        except OSError:
            pass
        return None

    def get_uninstall_info(self) -> dict[str, Any]:
        uninstaller = self._find_uninstaller()
        data_dir = (Path(self.project_root) / "data") if self.project_root else APP_DIR / "data"
        return {
            "ok": True,
            "available": uninstaller is not None,
            "install_dir": str(APP_DIR),
            "data_dir": str(data_dir),
            "app_data_dir": str(APP_DATA_DIR),
            "version": APP_VERSION,
        }

    def uninstall_application(self, remove_data: bool = False) -> dict[str, Any]:
        """Close Atroba and run the Inno Setup uninstaller (unins000.exe) silently.

        PyInstaller's one-file launcher may keep every child process in a job object that is
        killed when Atroba exits, so the uninstaller is started through WMI (outside that job).
        """
        try:
            if self._folder_operation_active:
                return {"ok": False, "error": "Сейчас выполняется шифрование или расшифровка папки. Дождись окончания операции."}
            uninstaller = self._find_uninstaller()
            if uninstaller is None:
                return {"ok": False, "error": "Программа запущена не из установщика, поэтому удалять нечего: файл unins000.exe не найден."}
            flag = "/REMOVEDATA=1" if remove_data else "/REMOVEDATA=0"
            # The pause lets Atroba finish closing before the uninstaller checks that it is not running.
            command = f'cmd.exe /c ping -n 6 127.0.0.1 >nul & "{uninstaller}" /SILENT {flag}'
            started = _spawn_outside_job(command, str(uninstaller.parent))
            if not started:
                try:
                    base_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                    subprocess.Popen(
                        command, cwd=str(uninstaller.parent), close_fds=True,
                        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                        creationflags=base_flags | getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0x01000000),
                    )
                    started = True
                except OSError:
                    started = False
            if not started:
                return {"ok": False, "error": "Не удалось запустить программу удаления. Удали Atroba через «Параметры Windows → Приложения»."}
            self._add_event("system", text="Запущено удаление Atroba. Приложение закрывается.")
            threading.Timer(0.8, self.exit_from_tray).start()
            return {"ok": True}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    # ------------------------------------------------------------------
    # Updates: manifest on GitHub Pages + installer in GitHub Releases
    # ------------------------------------------------------------------
    def _update_state_path(self) -> Path:
        return APP_DATA_DIR / "update_state.json"

    def _update_can_install_here(self) -> bool:
        return self._find_uninstaller() is not None   # only a copy installed by Setup can be updated in place

    def _update_cached_manifest(self) -> dict[str, Any] | None:
        raw = updater_mod.load_state(self._update_state_path()).get("manifest")
        try:
            return updater_mod.parse_manifest(raw) if raw else None
        except updater_mod.UpdateError:
            return None

    def _update_payload(self, manifest: dict[str, Any] | None, offline: bool = False) -> dict[str, Any]:
        state = updater_mod.load_state(self._update_state_path())
        return updater_mod.build_payload(
            manifest, current=APP_VERSION, dismissed=str(state.get("dismissed", "")),
            can_install_here=self._update_can_install_here(), offline=offline,
            checked_at=float(state.get("last_check", 0) or 0),
        )

    def _update_auto_enabled(self) -> bool:
        try:
            prefs = self._sanitize_ui_prefs(self._load_local_settings().get("ui_prefs"))
            return prefs.get("update_check", True) is not False
        except Exception:
            return True

    def _update_loop(self) -> None:
        if self._hotkey_stop.wait(8.0):
            return
        while True:
            try:
                if self._update_auto_enabled():
                    self.check_for_updates()
            except Exception:
                pass
            if self._hotkey_stop.wait(6 * 3600):
                return

    def check_for_updates(self, force: bool = False) -> dict[str, Any]:
        """Ask the manifest on GitHub Pages whether a newer version exists (the app keeps working offline)."""
        try:
            with self._update_lock:
                try:
                    manifest = updater_mod.fetch_manifest(user_agent=f"Atroba/{APP_VERSION}")
                except updater_mod.UpdateError as exc:
                    result = self._update_payload(self._update_cached_manifest(), offline=True)
                    result["error"] = str(exc)
                    return result
                state = updater_mod.load_state(self._update_state_path())
                state["manifest"] = manifest
                state["last_check"] = time.time()
                updater_mod.save_state(self._update_state_path(), state)
                return self._update_payload(manifest)
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def get_update_info(self) -> dict[str, Any]:
        """The last known update state without touching the network."""
        try:
            return self._update_payload(self._update_cached_manifest())
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def dismiss_update(self, version: str = "") -> dict[str, Any]:
        """Hide the update banner until a version newer than this one is published."""
        try:
            state = updater_mod.load_state(self._update_state_path())
            known = str(state.get("dismissed", ""))
            candidate = str(version or "").strip()
            if candidate and (not known or updater_mod.is_newer(candidate, known)):
                state["dismissed"] = candidate
                updater_mod.save_state(self._update_state_path(), state)
            return self.get_update_info()
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def get_update_status(self) -> dict[str, Any]:
        with self._update_status_lock:
            return dict(self._update_status)

    def _update_set(self, **values: Any) -> None:
        with self._update_status_lock:
            self._update_status.update(values)

    def install_update(self) -> dict[str, Any]:
        """Download the installer from the release, verify it, then close Atroba and run it silently."""
        try:
            if self._folder_operation_active:
                return {"ok": False, "error": "Сейчас выполняется шифрование или расшифровка папки. Дождись окончания операции."}
            if not self._update_can_install_here():
                return {"ok": False, "error": "Эта копия Atroba запущена не из установщика, поэтому автоматически её обновить нельзя. Скачай новую версию со страницы релиза."}
            manifest = self._update_cached_manifest()
            if not manifest or not updater_mod.is_newer(manifest["latest"], APP_VERSION):
                return {"ok": False, "error": "Нет доступного обновления."}
            if not manifest.get("installer"):
                return {"ok": False, "error": "Для этой версии нет файла установщика. Скачай её со страницы релиза."}
            with self._update_status_lock:
                if self._update_status.get("state") in {"downloading", "installing"}:
                    return {"ok": True, "already": True}
                self._update_status = {"state": "downloading", "progress": 0, "message": "Скачиваю обновление…"}
            threading.Thread(target=self._update_install_worker, args=(manifest,), name="updateInstall", daemon=True).start()
            return {"ok": True}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def _update_install_worker(self, manifest: dict[str, Any]) -> None:
        import tempfile
        try:
            installer = manifest["installer"]
            destination = Path(tempfile.gettempdir()) / "Atroba-update" / f"Atroba-setup-{manifest['latest']}.exe"

            def progress(done: int, total: int) -> None:
                self._update_set(progress=round(done * 100 / total, 1) if total else 0, done=done, total=total)

            updater_mod.download_installer(
                installer["url"], destination, installer["sha256"], installer["size"],
                user_agent=f"Atroba/{APP_VERSION}", progress=progress,
            )
            self._update_set(state="installing", progress=100, message="Устанавливаю обновление. Atroba закроется и запустится снова.")
            # Same trick as for uninstalling: start the installer outside Atroba's process tree, after a short pause.
            command = (f'cmd.exe /c ping -n 6 127.0.0.1 >nul & "{destination}" /SILENT /SUPPRESSMSGBOXES /NORESTART '
                       f'/RESTARTAPP=1 /DIR="{APP_DIR}"')
            started = _spawn_outside_job(command, str(destination.parent))
            if not started:
                try:
                    subprocess.Popen(
                        command, cwd=str(destination.parent), close_fds=True,
                        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0x01000000),
                    )
                    started = True
                except OSError:
                    started = False
            if not started:
                raise updater_mod.UpdateError("Не удалось запустить установку обновления.")
            self._add_event("system", text=f"Установка обновления {manifest['latest']}: Atroba закрывается.")
            threading.Timer(1.0, self.exit_from_tray).start()
        except updater_mod.UpdateError as exc:
            self._update_set(state="error", message=str(exc))
        except Exception as exc:
            self._update_set(state="error", message=f"Ошибка обновления: {exc}")

    def open_update_link(self, url: str = "") -> dict[str, Any]:
        """Open a release/news link. Only the project's own GitHub addresses are allowed."""
        try:
            import webbrowser
            target = updater_mod.safe_link(url, updater_mod.RELEASES_URL)
            webbrowser.open(target, new=2)
            return {"ok": True, "url": target}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def get_about_info(self) -> dict[str, Any]:
        return {"ok": True, "version": APP_VERSION, "channel": APP_CHANNEL}

    def open_external(self, url: str) -> dict[str, Any]:
        """Open one of the fixed project links in the user's default browser."""
        candidate = str(url or "").strip().rstrip("/")
        if candidate not in {link.rstrip("/") for link in ABOUT_ALLOWED_LINKS}:
            return {"ok": False, "error": "Эта ссылка недоступна."}
        try:
            import webbrowser
            if not webbrowser.open(candidate, new=2):
                if os.name == "nt":
                    os.startfile(candidate)  # type: ignore[attr-defined]
                else:
                    return {"ok": False, "error": "Не удалось открыть браузер."}
            return {"ok": True}
        except Exception as exc:
            return {"ok": False, "error": f"Не удалось открыть ссылку: {exc}"}

    def set_voice_controls(self, push_to_talk_enabled: bool | None = None, hotkey: str | None = None) -> dict[str, Any]:
        try:
            if hotkey is not None:
                candidate = str(hotkey).strip().upper().replace(" ", "_")
                if candidate not in PTT_VIRTUAL_KEYS:
                    return {"ok": False, "error": "Эта клавиша не поддерживается. Выбери F1–F12, букву, цифру или одну из служебных клавиш."}
                self._push_to_talk_hotkey = candidate
            if push_to_talk_enabled is not None:
                self._push_to_talk_enabled = bool(push_to_talk_enabled)
                if not self._push_to_talk_enabled:
                    self._hotkey_down = False
            self._save_local_settings({
                "push_to_talk_enabled": self._push_to_talk_enabled,
                "push_to_talk_hotkey": self._push_to_talk_hotkey,
            })
            self._write_runtime_control()
            self._add_event("system", text=(f"Push-to-talk {'включён' if self._push_to_talk_enabled else 'отключён'}; клавиша {self._push_to_talk_hotkey}."))
            self._refresh_tray()
            return self.get_voice_control_state()
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def set_microphone_enabled(self, enabled: bool) -> dict[str, Any]:
        try:
            if self._folder_operation_active:
                return {"ok": False, "error": "Настройки микрофона временно заблокированы до завершения операции с папкой."}
            self._microphone_enabled = bool(enabled)
            if not self._microphone_enabled:
                self._hotkey_down = False
            self._save_local_settings({"microphone_enabled": self._microphone_enabled})
            self._write_runtime_control()
            self._add_event("system", text="Микрофон включён." if self._microphone_enabled else "Микрофон отключён.")
            self._refresh_tray()
            return self.get_voice_control_state()
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def toggle_fullscreen(self) -> dict[str, Any]:
        try:
            windows = getattr(webview, "windows", [])
            window = self.main_window or (windows[0] if windows else None)
            if window is None:
                return {"ok": False, "error": "Окно Atroba ещё не создано."}
            toggle = getattr(window, "toggle_fullscreen", None)
            if not callable(toggle):
                return {"ok": False, "error": "Эта версия pywebview не поддерживает переключение полноэкранного режима."}
            toggle()
            self._fullscreen = not self._fullscreen
            return {"ok": True, "fullscreen": self._fullscreen}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def show_main_window(self) -> None:
        try:
            self.close_tray_panel()
            window = self.main_window or (webview.windows[0] if getattr(webview, "windows", []) else None)
            if window is not None:
                window.show()
                window.restore()
                self._main_window_hidden = False
                self._refresh_tray()
        except Exception as exc:
            self._add_event("error", title="Системный трей", detail=f"Не удалось открыть окно Atroba: {exc}")

    def hide_main_window(self) -> None:
        try:
            self.close_tray_panel()
            window = self.main_window or (webview.windows[0] if getattr(webview, "windows", []) else None)
            if window is not None:
                window.hide()
                self._main_window_hidden = True
                self._refresh_tray()
        except Exception as exc:
            self._add_event("error", title="Системный трей", detail=f"Не удалось скрыть окно Atroba: {exc}")

    def toggle_main_window(self) -> None:
        if self._main_window_hidden:
            self.show_main_window()
        else:
            self.hide_main_window()

    def _helper_is_running(self) -> bool:
        return self.process is not None and self.process.poll() is None

    def get_tray_menu_state(self) -> dict[str, Any]:
        project_connected = bool(self.project_root and _is_helper_root(self.project_root))
        weather_module_enabled = False
        effects_configured = False
        weather_running = False
        if project_connected:
            try:
                weather_module_enabled = bool(self._weather_enabled())
                effects_configured = bool(self._weather_settings().get("effects", True))
                # Poll only an already-created engine. Opening the tray must never
                # load the native DLL or start Weather as a side effect.
                engine = self._weather_engine
                if engine is not None:
                    try:
                        weather_running = engine.status() == 2
                    except Exception:
                        weather_running = False
            except Exception:
                weather_module_enabled = False
                effects_configured = False
                weather_running = False
        effects_active = bool(weather_module_enabled and weather_running and effects_configured)
        return {
            "project_connected": project_connected,
            "helper_running": self._helper_is_running(),
            # The switch reflects active native effects. A saved `true` value is
            # not shown as active while the native engine has not started yet.
            "effects_enabled": effects_active,
            "effects_configured_enabled": effects_configured,
            "weather_module_enabled": weather_module_enabled,
            "weather_engine_running": weather_running,
            "effects_toggle_available": bool(project_connected and weather_module_enabled and not self._folder_operation_active),
            "push_to_talk_enabled": bool(self._push_to_talk_enabled),
            "window_hidden": bool(self._main_window_hidden),
            "folder_operation_active": bool(self._folder_operation_active),
            "helper_toggle_available": bool(project_connected and not self._folder_operation_active),
            "ptt_toggle_available": not self._folder_operation_active,
        }

    def get_tray_panel_state(self) -> dict[str, Any]:
        """Return current module state and the user's current accent for the tray HTML."""
        state = self.get_tray_menu_state()
        status = self._tray_status()
        prefs_result = self.get_ui_prefs()
        prefs = prefs_result.get("prefs", {}) if isinstance(prefs_result, dict) else {}
        accent = str(prefs.get("accent", "#7ac7ff")) if isinstance(prefs, dict) else "#7ac7ff"
        if not re.fullmatch(r"#[0-9a-fA-F]{6}", accent):
            accent = "#7ac7ff"
        state.update({
            "accent": accent.lower(),
            "helper_status": "Работает" if state.get("helper_running") else "Остановлен",
            "helper_detail": str(status.get("tooltip", "")),
            "helper_state": str(status.get("state", "sleep")),
            "ptt_hotkey": self._push_to_talk_hotkey,
            "microphone_enabled": bool(self._microphone_enabled),
            "folder_operation_active": bool(self._folder_operation_active),
        })
        return state

    def _tray_panel_position(self, cursor_x: int, cursor_y: int, width: int = 356, height: int = 480) -> tuple[int, int]:
        """Place the popup above the clicked tray icon, respecting the current monitor work area."""
        left, top, right, bottom = 0, 0, 1920, 1080
        try:
            screens = list(webview.screens)
            target = next((screen for screen in screens
                           if int(screen.x) <= cursor_x < int(screen.x) + int(screen.width)
                           and int(screen.y) <= cursor_y < int(screen.y) + int(screen.height)),
                          screens[0] if screens else None)
            if target is not None:
                left, top = int(target.x), int(target.y)
                right, bottom = left + int(target.width), top + int(target.height)
        except Exception:
            try:
                user32 = ctypes.WinDLL("user32", use_last_error=True)
                # Virtual desktop metrics also handle secondary monitors placed left/up.
                left = int(user32.GetSystemMetrics(76))
                top = int(user32.GetSystemMetrics(77))
                right = left + int(user32.GetSystemMetrics(78))
                bottom = top + int(user32.GetSystemMetrics(79))
            except Exception:
                pass
        x = max(left + 8, min(cursor_x - width + 18, right - width - 8))
        y = cursor_y - height - 12
        if y < top + 8:
            y = cursor_y + 14
        y = max(top + 8, min(y, bottom - height - 8))
        return x, y

    def show_tray_panel(
        self,
        cursor_x: int = 0,
        cursor_y: int = 0,
        cancel_event: threading.Event | None = None,
    ) -> None:
        """Show the hidden HTML popup on a worker; never hold up the shell icon loop."""
        if os.name != "nt":
            self.show_main_window()
            return
        with self._tray_panel_lock:
            if self._tray_panel_showing:
                return
            self._tray_panel_showing = True

        def wait_ready(event: threading.Event, timeout: float) -> bool:
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                if cancel_event is not None and cancel_event.is_set():
                    return False
                if event.wait(min(0.1, max(0.0, deadline - time.monotonic()))):
                    return True
            return event.is_set() and not (cancel_event is not None and cancel_event.is_set())

        try:
            # This function is called by WindowsTrayIcon's background action worker.
            # A slow WebView startup therefore cannot stall tray clicks or state updates.
            if not wait_ready(self._webview_loop_ready, 15.0):
                if cancel_event is not None and cancel_event.is_set():
                    return
                self._add_event(
                    "error", title="Системный трей",
                    detail="Atroba ещё запускает WebView. Повтори нажатие на значок трея через несколько секунд.",
                )
                return

            with self._tray_panel_lock:
                panel = self._tray_panel_window
            if panel is None:
                detail = self._tray_panel_init_error or "HTML-окно трея не было создано при запуске."
                self._add_event("error", title="Системный трей", detail=detail)
                return

            try:
                if not wait_ready(panel.events.loaded, 15.0):
                    if cancel_event is not None and cancel_event.is_set():
                        return
                    raise RuntimeError("HTML-панель трея не завершила загрузку WebView.")
                if cancel_event is not None and cancel_event.is_set():
                    return
                width, height = 356, 480
                x, y = self._tray_panel_position(int(cursor_x), int(cursor_y), width, height)
                # Serialize show/hide with the same lock. A double-click on the tray
                # icon can cancel a popup while it is opening; without this critical
                # section, hide() could run just before show(), leaving the popup on
                # top of the restored main window.
                with self._tray_panel_lock:
                    if cancel_event is not None and cancel_event.is_set():
                        return
                    panel.move(x, y)
                    panel.show()
                    if cancel_event is not None and cancel_event.is_set():
                        try:
                            panel.hide()
                        except Exception:
                            pass
                        self._tray_panel_visible = False
                        return
                    self._tray_panel_visible = True
                # The HTML context survives hide/show. Resume its API polling and
                # clear the previous close state every time the popup is reopened.
                try:
                    panel.evaluate_js("if (window.trayPanelResume) window.trayPanelResume();")
                except Exception:
                    pass
            except Exception as exc:
                with self._tray_panel_lock:
                    self._tray_panel_visible = False
                self._add_event(
                    "error", title="Системный трей",
                    detail=f"Не удалось показать HTML-панель: {type(exc).__name__}: {exc}. Основное окно не изменялось.",
                )
        finally:
            with self._tray_panel_lock:
                self._tray_panel_showing = False

    def register_tray_panel(self, panel: Any, panel_api: TrayPanelApi) -> None:
        """Retain the hidden child WebView and keep user close actions non-destructive."""
        self._tray_panel_window = panel
        self._tray_panel_api = panel_api
        panel.events.closing += self._on_tray_panel_closing
        panel.events.closed += lambda *args, _panel=panel: self._on_tray_panel_closed(_panel)

    def _on_tray_panel_closing(self, *_args) -> bool:
        """Treat Alt+F4 as hide; explicit application exit may destroy this child window."""
        if self._allow_tray_panel_destroy:
            return True
        self.close_tray_panel()
        return False

    def _on_tray_panel_closed(self, panel: Any) -> None:
        with self._tray_panel_lock:
            if self._tray_panel_window is panel:
                self._tray_panel_window = None
                self._tray_panel_api = None
                self._tray_panel_visible = False

    def close_tray_panel(self) -> None:
        """Hide the HTML tray popup. The main Atroba window is never resized."""
        with self._tray_panel_lock:
            panel = self._tray_panel_window
            was_visible = self._tray_panel_visible
            self._tray_panel_visible = False
            # Hide even when the visible flag is false: a concurrent show request
            # may be between native show() and publishing its state. The same lock
            # makes this operation wait until that transition is complete.
            if panel is not None:
                try:
                    panel.hide()
                except Exception as exc:
                    if was_visible:
                        self._add_event("error", title="Системный трей", detail=f"Не удалось скрыть панель трея: {exc}")

    def destroy_tray_panel(self) -> None:
        """Destroy the hidden companion WebView only during full application shutdown."""
        tray = getattr(self, "_tray", None)
        if tray is not None:
            try:
                tray.cancel_pending_panel_action()
            except Exception:
                pass
        with self._tray_panel_lock:
            panel = self._tray_panel_window
            self._tray_panel_visible = False
            self._allow_tray_panel_destroy = True
        if panel is not None:
            try:
                panel.destroy()
            except Exception as exc:
                self._add_event("error", title="Системный трей", detail=f"Не удалось закрыть вспомогательную панель: {exc}")
            finally:
                with self._tray_panel_lock:
                    if self._tray_panel_window is panel:
                        self._tray_panel_window = None
                        self._tray_panel_api = None
        # Do not reset this flag: destroy_tray_panel is used only while the whole
        # application is shutting down, and the closing event may be delivered
        # asynchronously by the GUI backend.

    def _on_webview_loop_started(self, *_args) -> None:
        self._webview_loop_ready.set()
        self._refresh_tray()

    def toggle_helper_from_tray(self) -> dict[str, Any]:
        if self._folder_operation_active:
            return {"ok": False, "error": "Управление Helper временно заблокировано до завершения операции с папкой."}
        result = self.stop_helper() if self._helper_is_running() else self.start_helper()
        if not result.get("ok"):
            self._add_event("error", title="Системный трей · Helper", detail=str(result.get("error", "Не удалось изменить состояние Helper.")))
        self._refresh_tray()
        return result

    def toggle_ptt_from_tray(self) -> dict[str, Any]:
        if self._folder_operation_active:
            return {"ok": False, "error": "Push-to-talk нельзя менять до завершения операции с папкой."}
        result = self.set_voice_controls(push_to_talk_enabled=not self._push_to_talk_enabled)
        if not result.get("ok"):
            self._add_event("error", title="Системный трей · Push-to-talk", detail=str(result.get("error", "Не удалось изменить режим Push-to-talk.")))
        self._refresh_tray()
        return result

    def set_weather_effects_enabled(self, enabled: bool) -> dict[str, Any]:
        """Apply the effects switch; enabling also starts Weather when its engine is absent."""
        try:
            if self._folder_operation_active:
                raise RuntimeError("Эффекты Weather нельзя переключать до завершения операции с папкой.")
            self._require_project()
            with self._weather_lock:
                self._require_weather_enabled()
                settings = self._weather_settings()
                previous = bool(settings.get("effects", True))
                target = bool(enabled)
                path, _ = self._weather_paths()
                engine = self._weather_engine
                engine_running = False
                if engine is not None:
                    try:
                        engine_running = engine.status() == 2
                    except Exception:
                        engine_running = False

                if target:
                    # Even when the JSON already says true, the engine may not have
                    # been started yet (e.g. the Weather module was never opened).
                    if previous == target and engine_running:
                        return {"ok": True, "effects": True, "running": True, "unchanged": True}
                    settings["effects"] = True
                    _atomic_json_write(path, settings)

                    if not engine_running:
                        started = self.weather_start()
                        if not started.get("ok") or not started.get("running"):
                            # Keep a previously requested state if it was already true;
                            # otherwise roll the failed toggle back to off.
                            if not previous:
                                settings["effects"] = False
                                _atomic_json_write(path, settings)
                            reason = started.get("error") or "Движок Weather не подтвердил запуск."
                            raise RuntimeError(reason)
                        engine = self._weather_engine
                        try:
                            engine_running = bool(engine is not None and engine.status() == 2)
                        except Exception:
                            engine_running = False
                        if not engine_running:
                            if not previous:
                                settings["effects"] = False
                                _atomic_json_write(path, settings)
                            raise RuntimeError("Движок Weather не подтвердил состояние «Работает» после запуска.")
                    else:
                        native_settings = dict(settings)
                        native_settings["weatherCity"] = self._weather_city_from_config()
                        if not engine.apply(native_settings):
                            settings["effects"] = previous
                            _atomic_json_write(path, settings)
                            rollback = dict(settings)
                            rollback["weatherCity"] = self._weather_city_from_config()
                            try:
                                engine.apply(rollback)
                            except Exception:
                                pass
                            raise RuntimeError(engine.last_error() or "Движок Weather не принял включение эффектов.")
                else:
                    if previous is False and not engine_running:
                        return {"ok": True, "effects": False, "running": False, "unchanged": True}
                    settings["effects"] = False
                    _atomic_json_write(path, settings)
                    # Turning effects off does not need to launch a dormant engine.
                    if engine_running and engine is not None:
                        native_settings = dict(settings)
                        native_settings["weatherCity"] = self._weather_city_from_config()
                        if not engine.apply(native_settings):
                            settings["effects"] = previous
                            _atomic_json_write(path, settings)
                            rollback = dict(settings)
                            rollback["weatherCity"] = self._weather_city_from_config()
                            try:
                                engine.apply(rollback)
                            except Exception:
                                pass
                            raise RuntimeError(engine.last_error() or "Движок Weather не принял выключение эффектов.")

            self._add_event("system", text=f"Эффекты Weather {'включены' if target else 'выключены'} через системный трей.")
            self._refresh_tray()
            return {"ok": True, "effects": target, "running": engine_running}
        except Exception as exc:
            self._refresh_tray()
            return {"ok": False, "error": str(exc)}

    def toggle_weather_effects_from_tray(self) -> dict[str, Any]:
        try:
            # Toggle the effective state (settings AND a running native engine),
            # not just the saved JSON flag. This lets the first click start Weather.
            current = bool(self.get_tray_menu_state().get("effects_enabled", False))
            result = self.set_weather_effects_enabled(not current)
            if not result.get("ok"):
                self._add_event("error", title="Системный трей · Weather", detail=str(result.get("error", "Не удалось изменить эффекты Weather.")))
            return result
        except Exception as exc:
            self._add_event("error", title="Системный трей · Weather", detail=str(exc))
            return {"ok": False, "error": str(exc)}

    def exit_from_tray(self) -> None:
        if self._folder_operation_active:
            self._add_event("system", text="Выход из трея недоступен: дождись завершения шифрования или расшифровки папки.")
            self.show_main_window()
            return
        self.close_tray_panel()
        # Explicit tray exit is the only path that destroys the main window. Kill the
        # helper child now; normal stop from the UI continues to use graceful shutdown.
        with self.process_lock:
            process = self.process
            if process is not None and process.poll() is None:
                try:
                    process.kill()
                    process.wait(timeout=5.0)
                    if process.poll() is None:
                        raise RuntimeError("процесс Helper всё ещё работает после принудительного завершения")
                except Exception as exc:
                    self._add_event("error", title="Завершение Helper", detail=f"Atroba оставлен открытым, потому что не удалось гарантированно завершить процесс Helper: {exc}")
                    self.show_main_window()
                    self._refresh_tray()
                    return
            self.process = None
        # The hidden tray WebView is destroyed only after helper was stopped
        # successfully. If process termination fails, the popup remains usable.
        self.destroy_tray_panel()
        self._helper_ready = False
        self._helper_stopping = False
        self._allow_window_exit = True
        try:
            window = self.main_window or (webview.windows[0] if getattr(webview, "windows", []) else None)
            if window is not None:
                window.destroy()
            else:
                self.stop_desktop_services()
        except Exception:
            self.stop_desktop_services()

    def _restore_project_root(self) -> Path | None:
        # AppData is retained only as a tiny bootstrap pointer so the project-local
        # Data folder can be found before the first project window is created.
        pointer = _safe_read_json(APP_PROJECT_POINTER_FILE, {})
        saved = pointer.get("project_root") if isinstance(pointer, dict) else None
        if not saved:
            # The previous release kept this pointer in JarvisControlCenter/settings.json.
            # Read that source directly too, because an existing Atroba AppData folder
            # may already contain a newer settings.json without the old project pointer.
            for settings_path in (APP_LEGACY_SETTINGS_FILE, LEGACY_APP_DATA_DIR / "settings.json"):
                legacy_settings = _safe_read_json(settings_path, {})
                saved = legacy_settings.get("project_root") if isinstance(legacy_settings, dict) else None
                if saved:
                    break
        if saved:
            path = Path(str(saved)).expanduser()
            if _is_helper_root(path):
                return path.resolve()
            # The project folder itself was renamed from Jarvis to Atroba.
            # Reuse the saved pointer automatically when the sibling new path exists.
            if path.name.casefold() == "jarvis":
                renamed = path.with_name("Atroba")
                if _is_helper_root(renamed):
                    self.project_root = renamed.resolve()
                    self._write_project_pointer()
                    return self.project_root
        for candidate in _default_project_candidates():
            if _is_helper_root(candidate):
                return candidate
        return None

    def _project_settings_path(self, root: Path | None = None) -> Path | None:
        project = root or self.project_root
        return (Path(project) / "data" / "control_center" / "settings.json") if project else None

    def _write_project_pointer(self) -> None:
        if self.project_root:
            _atomic_json_write(APP_PROJECT_POINTER_FILE, {"project_root": str(self.project_root)})

    def _load_local_settings(self) -> dict[str, Any]:
        legacy = _safe_read_json(APP_LEGACY_SETTINGS_FILE, {})
        legacy = legacy if isinstance(legacy, dict) else {}
        # Merge any preferences that were not copied during the folder rename.
        # Current Atroba values always win; the old JarvisControlCenter folder is retained.
        prior = _safe_read_json(LEGACY_APP_DATA_DIR / "settings.json", {})
        if isinstance(prior, dict):
            for key, value in prior.items():
                legacy.setdefault(key, value)
        if self.project_root is None:
            # Before a project is connected there is no project Data folder yet.
            return {key: value for key, value in legacy.items() if key != "project_root"}

        current = _load_control_center_settings(self.project_root)
        changed = False
        for key, value in legacy.items():
            if key != "project_root" and key not in current:
                current[key] = value
                changed = True
        if changed:
            _save_control_center_settings(self.project_root, current)
        self._write_project_pointer()

        # All preferences now live in project Data. Keep only the root pointer in
        # the small AppData bootstrap file; if an older settings file exists, back
        # it up in Data and remove the duplicate after a successful copy.
        if APP_LEGACY_SETTINGS_FILE.is_file():
            try:
                backup_dir = _control_center_settings_dir(self.project_root) / "backups"
                backup_dir.mkdir(parents=True, exist_ok=True)
                backup = backup_dir / "appdata_settings_before_migration.json"
                if backup.exists():
                    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
                    backup = backup_dir / f"appdata_settings_before_migration_{stamp}.json"
                # Back up even an unreadable legacy file before retiring it; the
                # raw bytes may still be useful for manual recovery.
                shutil.copy2(APP_LEGACY_SETTINGS_FILE, backup)
                APP_LEGACY_SETTINGS_FILE.unlink(missing_ok=True)
            except OSError:
                # Leave the old file intact if backup/removal cannot be completed.
                pass
        return current

    def _save_local_settings(self, updates: dict[str, Any]) -> None:
        settings = self._load_local_settings()
        settings.update({key: value for key, value in updates.items() if key != "project_root"})
        if self.project_root is not None:
            _save_control_center_settings(self.project_root, settings)
            self._write_project_pointer()
        else:
            # A temporary bootstrap copy is only needed until a project is selected.
            _atomic_json_write(APP_LEGACY_SETTINGS_FILE, settings)

    def _save_project_root_setting(self) -> None:
        if self.project_root:
            self._save_local_settings({"project_root": str(self.project_root)})

    def _modules_enabled(self) -> dict[str, bool]:
        raw = self._load_local_settings().get("enabled_modules", {})
        if not isinstance(raw, dict):
            raw = {}
        return {
            "helper": raw.get("helper", raw.get("jarvis", True)) is not False,
            "folders": raw.get("folders", True) is not False,
            "weather": raw.get("weather", raw.get("podokonnik", True)) is not False,
            "pins": raw.get("pins", True) is not False,
        }

    def _modules_visible(self) -> dict[str, bool]:
        raw = self._load_local_settings().get("visible_modules", {})
        if not isinstance(raw, dict):
            raw = {}
        return {
            "helper": raw.get("helper", raw.get("jarvis", True)) is not False,
            "folders": raw.get("folders", True) is not False,
            "weather": raw.get("weather", raw.get("podokonnik", True)) is not False,
            "pins": raw.get("pins", True) is not False,
        }

    def set_module_visibility(self, module_id: str, visible: bool) -> dict[str, Any]:
        """Show or hide a module on the launcher; hiding also disables it."""
        if module_id not in {"helper", "folders", "weather", "pins"}:
            return {"ok": False, "error": "Неизвестный модуль."}

        previous_visible = self._modules_visible()
        previous_enabled = self._modules_enabled()
        next_visible = dict(previous_visible)
        next_visible[module_id] = bool(visible)

        # A hidden module must not remain enabled. Reuse the normal module
        # disable path so Weather is stopped with the same safeguards as its
        # regular enable switch. Showing it again does not silently re-enable it.
        if not visible and previous_enabled[module_id]:
            disabled = self.set_module_enabled(module_id, False)
            if not disabled.get("ok"):
                return {
                    "ok": False,
                    "error": disabled.get("error", "Не удалось отключить модуль."),
                    "visible_modules": previous_visible,
                    "enabled_modules": previous_enabled,
                }

        try:
            self._save_local_settings({"visible_modules": next_visible})
            title = {"helper": "Helper", "folders": "Folders", "weather": "Weather", "pins": "Pins"}[module_id]
            self._add_event(
                "system",
                text=(f"Модуль «{title}» {'показан на главной' if visible else 'скрыт с главной и отключён'}."),
            )
            return {
                "ok": True,
                "visible_modules": next_visible,
                "enabled_modules": self._modules_enabled(),
            }
        except Exception as exc:
            # Restore the module availability flag if the visibility preference
            # could not be persisted. Weather will remain stopped until opened,
            # which is its normal lazy-start behaviour.
            if not visible and previous_enabled[module_id]:
                try:
                    self.set_module_enabled(module_id, True)
                except Exception:
                    pass
            return {
                "ok": False,
                "error": str(exc),
                "visible_modules": previous_visible,
                "enabled_modules": self._modules_enabled(),
            }

    def set_module_enabled(self, module_id: str, enabled: bool) -> dict[str, Any]:
        if module_id not in {"helper", "folders", "weather", "pins"}:
            return {"ok": False, "error": "Неизвестный модуль."}
        previous = self._modules_enabled()
        modules = dict(previous)
        modules[module_id] = bool(enabled)
        try:
            # Persist the disabled state before stopping Weather so no new start request
            # can pass _require_weather_enabled while the native engine is shutting down.
            self._save_local_settings({"enabled_modules": modules})
            if module_id == "weather" and not enabled:
                stopped = self.stop_weather()
                if not stopped.get("ok"):
                    # Roll back the switch if the native engine could not be stopped.
                    self._save_local_settings({"enabled_modules": previous})
                    return {
                        "ok": False,
                        "error": stopped.get("error", "Не удалось остановить Weather."),
                        "enabled_modules": previous,
                    }
            title = {"helper": "Helper", "folders": "Folders", "weather": "Weather", "pins": "Pins"}[module_id]
            self._add_event("system", text=f"Модуль «{title}» {'включён' if enabled else 'отключён'}.")
            self._refresh_tray()
            return {"ok": True, "enabled_modules": modules}
        except Exception as exc:
            try:
                self._save_local_settings({"enabled_modules": previous})
            except Exception:
                pass
            return {"ok": False, "error": str(exc), "enabled_modules": previous}

    # ------------------------------------------------------------------
    # Pins: saved links (optionally encrypted with the shared Folders password)
    # ------------------------------------------------------------------
    def _pins_service(self) -> PinsService:
        root = self._require_project()
        if self._pins is None or self._pins_root != root:
            self._pins = PinsService(root / "data" / "pins", lambda: FolderManager(root / "data" / "folders"))
            self._pins_root = root
        return self._pins

    def _pins_call(self, action) -> dict[str, Any]:
        try:
            service = self._pins_service()
            action(service)
            return service.get_state()
        except (PinsError, FolderManagerError) as exc:
            return {"ok": False, "error": str(exc)}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def pins_get_state(self) -> dict[str, Any]:
        return self._pins_call(lambda s: None)

    def pins_unlock(self, password: str) -> dict[str, Any]:
        return self._pins_call(lambda s: s.unlock(password))

    def pins_lock(self) -> dict[str, Any]:
        return self._pins_call(lambda s: s.lock())

    def pins_enable_password(self, password: str = "", repeat: str = "") -> dict[str, Any]:
        return self._pins_call(lambda s: s.enable_password(password, repeat))

    def pins_disable_password(self, password: str) -> dict[str, Any]:
        return self._pins_call(lambda s: s.disable_password(password))

    def pins_reset(self) -> dict[str, Any]:
        return self._pins_call(lambda s: s.reset())

    def pins_save_item(self, item: dict[str, Any]) -> dict[str, Any]:
        return self._pins_call(lambda s: s.save_item(item))

    def pins_delete_item(self, item_id: str) -> dict[str, Any]:
        return self._pins_call(lambda s: s.delete_item(item_id))

    def pins_save_group(self, group: dict[str, Any]) -> dict[str, Any]:
        return self._pins_call(lambda s: s.save_group(group))

    def pins_delete_group(self, group_id: str) -> dict[str, Any]:
        return self._pins_call(lambda s: s.delete_group(group_id))

    def pins_move_item(self, item_id: str, group_id: str = "", before_id: str = "") -> dict[str, Any]:
        return self._pins_call(lambda s: s.move_item(item_id, group_id, before_id))

    def pins_move_group(self, group_id: str, direction: int) -> dict[str, Any]:
        return self._pins_call(lambda s: s.move_group(group_id, direction))

    def pins_open(self, item_id: str) -> dict[str, Any]:
        """Open a saved link in the default browser chosen in Helper settings (Windows default if empty)."""
        try:
            url = self._pins_service().get_url(item_id)
            exe = ""
            try:
                config = _safe_read_json(_helper_config_path(self._require_project()), None)
                if isinstance(config, dict):
                    exe = str(config.get("default_browser_exe", "") or "").strip().strip('"')
            except Exception:
                exe = ""
            if exe:
                path = Path(os.path.expandvars(os.path.expanduser(exe)))
                if path.is_file() and path.suffix.casefold() == ".exe":
                    for flags in (getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0x01000000), 0):
                        try:
                            subprocess.Popen([str(path), url], cwd=str(path.parent), shell=False, close_fds=True, creationflags=flags)
                            return {"ok": True, "browser": path.stem}
                        except OSError:
                            continue
            import webbrowser
            if webbrowser.open(url, new=2, autoraise=True):
                return {"ok": True, "browser": "Windows"}
            if os.name == "nt":
                os.startfile(url)  # type: ignore[attr-defined]
                return {"ok": True, "browser": "Windows"}
            return {"ok": False, "error": "Не удалось открыть браузер."}
        except (PinsError, FolderManagerError) as exc:
            return {"ok": False, "error": str(exc)}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def _folder_manager(self) -> FolderManager:
        return FolderManager(self._require_project() / "data" / "folders")

    def get_folder_manager_state(self) -> dict[str, Any]:
        try:
            return {"ok": True, **self._folder_manager().get_state()}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def browse_managed_folder(self) -> dict[str, Any]:
        try:
            result = webview.windows[0].create_file_dialog(webview.FOLDER_DIALOG, allow_multiple=False)
            if not result:
                return {"ok": False, "cancelled": True}
            return {"ok": True, "path": str(Path(result[0]).resolve())}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def get_codeword_vault_status(self) -> dict[str, Any]:
        try:
            return {"ok": True, **self._folder_manager().get_codeword_vault_status()}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def unlock_codeword_settings(self, password: str, confirmation: str = "") -> dict[str, Any]:
        """Set the first master password or authenticate this Atroba session."""
        try:
            manager = self._folder_manager()
            status = manager.get_codeword_vault_status()
            if status.get("configured"):
                if not manager.verify_codeword_master_password(password):
                    return {"ok": False, "error": "Неверный пароль доступа."}
            else:
                if str(password or "") != str(confirmation or ""):
                    return {"ok": False, "error": "Пароли не совпадают."}
                manager.setup_codeword_master_password(password)
            with self._codeword_settings_lock:
                self._codeword_settings_unlocked = True
            return {"ok": True, "entries": manager.get_codeword_entries()}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def lock_codeword_settings(self) -> dict[str, Any]:
        with self._codeword_settings_lock:
            self._codeword_settings_unlocked = False
        return {"ok": True}

    def _require_codeword_settings_unlocked(self) -> None:
        with self._codeword_settings_lock:
            if not self._codeword_settings_unlocked:
                raise RuntimeError("Сначала введи пароль доступа к настройкам кодовых слов.")

    def get_codeword_voice_sounds(self) -> dict[str, Any]:
        """Return private Folders sound slots only after vault authentication."""
        try:
            self._require_codeword_settings_unlocked()
            root = self._require_project()
            config = self._get_config()
            raw_profiles = config.get("voice_profiles", {}) if isinstance(config, dict) else {}
            if not isinstance(raw_profiles, dict):
                raw_profiles = {}
            deleted = config.get("deleted_voice_profiles", []) if isinstance(config, dict) else []
            deleted_keys = {_norm(x) for x in deleted if _norm(x)} if isinstance(deleted, list) else set()
            names = [name for name in ("Jarvis", "Eva") if _norm(name) not in deleted_keys]
            names.extend(str(name).strip() for name in raw_profiles if str(name).strip())
            profiles_out = []
            seen = set()
            private_events = [event for event in VOICE_SOUND_EVENTS if event.get("private")]
            sound_root = _helper_asset_dir(root, "sounds")
            for name in names:
                key = _norm(name)
                if not key or key in seen:
                    continue
                seen.add(key)
                profile_config = next((value for raw_name, value in raw_profiles.items()
                                       if _norm(raw_name) == key and isinstance(value, dict)), {})
                configured = profile_config.get("sounds", {}) if isinstance(profile_config, dict) else {}
                if not isinstance(configured, dict):
                    configured = {}
                configured_phrases = profile_config.get("phrases", {}) if isinstance(profile_config, dict) else {}
                if not isinstance(configured_phrases, dict):
                    configured_phrases = {}
                sound_dir = sound_root / name
                rows = []
                for event in private_events:
                    configured_name = str(configured.get(event["id"], "") or "").strip()
                    assigned = configured_name or event["legacy"]
                    safe_name = Path(assigned).name
                    candidate = sound_dir / safe_name
                    exists = safe_name == assigned and candidate.is_file() and candidate.suffix.lower() in {".mp3", ".wav"}
                    rows.append({
                        "event": event["id"], "label": event["label"],
                        "spoken": _voice_phrase_for_ui(name, event["id"], event.get("spoken", ""), configured_phrases.get(event["id"])),
                        "file": safe_name, "exists": bool(exists), "configured": bool(configured_name),
                    })
                profiles_out.append({"name": name, "sound_dir": str(sound_dir), "sound_files": rows})
            return {"ok": True, "profiles": profiles_out}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def get_codeword_entries(self) -> dict[str, Any]:
        try:
            self._require_codeword_settings_unlocked()
            return {"ok": True, "entries": self._folder_manager().get_codeword_entries()}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def browse_codeword_folder(self) -> dict[str, Any]:
        try:
            self._require_codeword_settings_unlocked()
            result = webview.windows[0].create_file_dialog(webview.FOLDER_DIALOG, allow_multiple=False)
            if not result:
                return {"ok": False, "cancelled": True}
            return {"ok": True, "path": str(Path(result[0]).resolve())}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def save_codeword_entry(self, path: str, code_word: str, folder_password: str) -> dict[str, Any]:
        try:
            self._require_codeword_settings_unlocked()
            result = self._folder_manager().add_codeword_entry(path, code_word, folder_password)
            self._add_event("system", text=f"Обновлена привязка кодового слова к папке: {path}")
            return {**result, "entries": self._folder_manager().get_codeword_entries()}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def delete_codeword_entry(self, entry_id: str) -> dict[str, Any]:
        try:
            self._require_codeword_settings_unlocked()
            self._folder_manager().remove_codeword_entry(entry_id)
            return {"ok": True, "entries": self._folder_manager().get_codeword_entries()}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def reassign_folder_note(self, old_path: str, new_path: str) -> dict[str, Any]:
        try:
            result = self._folder_manager().reassign_note(old_path, new_path)
            self._add_event("system", text=f"Заметке назначен новый путь: {old_path} -> {result.get('path', new_path)}")
            return result
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def save_folder_note(self, path: str, description: str, allow_missing: bool = False) -> dict[str, Any]:
        try:
            result = self._folder_manager().save_note(path, description, bool(allow_missing))
            self._add_event("system", text=f"Заметка о папке сохранена: {path}")
            return result
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def delete_folder_note(self, path: str) -> dict[str, Any]:
        try:
            self._folder_manager().delete_note(path)
            self._add_event("system", text=f"Заметка удалена: {path}")
            return {"ok": True}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def open_managed_folder(self, path: str, open_parent: bool = False) -> dict[str, Any]:
        try:
            self._folder_manager().open_folder(path, parent=bool(open_parent))
            return {"ok": True}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def lock_managed_folder(self, path: str, password: str) -> dict[str, Any]:
        try:
            result = self._folder_manager().lock_folder(path, password)
            self._add_event("system", text=f"Папка заблокирована: {path}; файлов: {result['encrypted_count']}.")
            return result
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def unlock_managed_folder(self, path: str, password: str) -> dict[str, Any]:
        try:
            result = self._folder_manager().unlock_folder(path, password)
            self._add_event("system", text=f"Папка разблокирована: {path}; файлов: {result['decrypted_count']}.")
            return result
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def remove_folder_history(self, path: str) -> dict[str, Any]:
        try:
            self._folder_manager().remove_history(path)
            return {"ok": True}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def _add_event(self, kind: str, **payload: Any) -> None:
        with self.event_lock:
            self.event_id += 1
            self.events.append({"id": self.event_id, "kind": kind, "time": datetime.now().strftime("%H:%M:%S"), **payload})

    def _require_project(self) -> Path:
        if not self.project_root or not _is_helper_root(self.project_root):
            raise RuntimeError("Сначала подключи папку проекта Atroba, где находятся main.py и папка data\\helper (либо старые настройки для автоматической миграции).")
        return self.project_root

    def choose_project_folder(self) -> dict[str, Any]:
        try:
            window = webview.windows[0]
            result = window.create_file_dialog(webview.FOLDER_DIALOG, allow_multiple=False)
            if not result:
                return {"ok": False, "cancelled": True}
            selected = Path(result[0]).resolve()
            if not _is_helper_root(selected):
                return {"ok": False, "error": "В выбранной папке не найдены main.py и настройки проекта Atroba. Выбери корневую папку проекта."}
            if self.project_root is None or self.project_root.resolve() != selected:
                self.lock_codeword_settings()
            self.project_root = selected
            self._save_project_root_setting()
            self._add_event("system", text=f"Подключён проект: {selected}")
            return {"ok": True, "state": self.get_state()}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def _load_reference(self) -> dict[str, Any]:
        root = self._require_project()
        candidate = _helper_reference_path(root)
        if candidate.is_file():
            reference = _safe_read_json(candidate, {})
            if isinstance(reference, dict) and isinstance(reference.get("command_groups"), list):
                return reference
        reference = _safe_read_json(BUNDLED_REFERENCE, {})
        if isinstance(reference, dict):
            return reference
        return {"command_groups": []}

    def _get_config(self) -> dict[str, Any]:
        root = self._require_project()
        value = _safe_read_json(_helper_config_path(root), {})
        return value if isinstance(value, dict) else {}

    def _get_alias_payload(self) -> dict[str, Any]:
        root = self._require_project()
        value = _safe_read_json(_helper_data_path(root, "command_aliases.json"), {"schema_version": 1, "aliases": []})
        if not isinstance(value, dict) or not isinstance(value.get("aliases"), list):
            return {"schema_version": 1, "aliases": []}
        return value

    def get_state(self) -> dict[str, Any]:
        _t0 = time.monotonic()
        _startup_log("get_state begin")
        try:
            return self._get_state_impl()
        finally:
            _startup_log(f"get_state end ({time.monotonic() - _t0:.2f}s)")

    def _get_state_impl(self) -> dict[str, Any]:
        try:
            root = self._require_project()
            config = self._get_config()
            if "custom_sites" not in config:
                config["custom_sites"] = [{
                    "id": "youtube",
                    "name": "YouTube",
                    "url": "https://www.youtube.com/",
                    "aliases": ["ютуб", "ютуба", "ютюб", "ютьюб", "youtube com"],
                }]
                _atomic_json_write(_helper_config_path(root), config)
            # One-time conversion: VALORANT and XAMPP become ordinary user protocols
            # composed from the same generic steps available to everyone.
            helper_module_dir = root / "modules" / "helper"
            if str(helper_module_dir) not in sys.path:
                sys.path.insert(0, str(helper_module_dir))
            try:
                from protocols.custom import migrate_legacy_protocols
                if migrate_legacy_protocols(config, helper_module_dir):
                    _atomic_json_write(_helper_config_path(root), config)
            except Exception as migration_error:
                self._add_event("error", title="Миграция протоколов", detail=str(migration_error))
            reference = self._load_reference()
            alias_payload = self._get_alias_payload()
            groups = [
                g for g in reference.get("command_groups", [])
                if isinstance(g, dict) and str(g.get("id", "")) not in LEGACY_PROTOCOL_COMMAND_IDS
            ]
            by_id = {str(g.get("id", "")): g for g in groups}
            all_aliases = [a for a in alias_payload.get("aliases", []) if isinstance(a, dict)]

            # Cross-cutting mechanics are shown on the Features page, not as command cards.
            # Codeword commands are deliberately excluded from every public command payload;
            # their details and aliases are available only through the authenticated Folders vault.
            feature_ids = {"wake_only", "wake_plus_command", "choose_followup", "command_sequence", "open_file_scope", "cancel"}
            protected_ids = {"folder_codewords"}
            hidden_ids = feature_ids | protected_ids | {"change_voice", "shutdown"}
            feature_overrides = {
                "wake_only": {
                    "description": "Helper реагирует на отдельное слово активации, произносит приветствие активного голосового профиля и переходит в ожидание следующей команды.",
                    "notes": "Слово активации задаётся в активном голосовом профиле на вкладке «Голоса». Если произнести только его, Helper отвечает и слушает следующую фразу.",
                },
                "wake_plus_command": {
                    "description": "Можно произнести слово активации и команду одной фразой. Helper сразу выполняет команду, не произнося отдельное приветствие.",
                    "notes": "Пример: «Джарвис, открой калькулятор». Отдельно ждать приветствия и повторять команду не требуется.",
                },
                "choose_followup": {
                    "description": "Когда найдено несколько файлов, папок или окон, Helper показывает список и принимает номер выбранного варианта.",
                    "notes": "Повторять слово активации не нужно. Ожидание выбора не имеет тайм-аута: Helper продолжает ждать номер, пока пользователь не выберет вариант, не отменит запрос или не начнёт новую явную команду.",
                },
                "command_sequence": {
                    "description": "Одна фраза может содержать от двух до трёх поддерживаемых команд, которые Helper выполняет по порядку.",
                    "notes": "Команды разделяются союзом «и». Если первая команда требует отдельного выбора результата или подтверждения продолжения протокола, следующие команды не запускаются автоматически.",
                },
                "open_file_scope": {
                    "description": "Поиск файла или папки можно ограничить одной из настроенных областей поиска, не просматривая остальные расположения.",
                    "notes": "Области поиска задаются в разделе «Области поиска». Примеры: «открой чертёж план на флешке», «открой папку проекты в документах».",
                },
                "cancel": {
                    "description": "Голосовая команда «отмена» сбрасывает ожидающий выбор и прерывает текущий этап поддерживаемого протокола, который ждёт голосового подтверждения или продолжения.",
                    "notes": "Во время протокольного ожидания можно сказать «Джарвис, отмена» или «Ева, отмена». Доступность отмены зависит от этапа: она не может безопасно прервать уже выполняющуюся атомарную файловую операцию.",
                },
            }
            features: list[dict[str, Any]] = []
            raw_commands: dict[str, dict[str, Any]] = {}
            for group in groups:
                group_id = str(group.get("id", ""))
                patterns = [str(x) for x in group.get("patterns", []) if str(x).strip()]
                phrases = [str(x) for x in group.get("phrases", []) if str(x).strip()]
                if group_id in feature_ids:
                    override = feature_overrides.get(group_id, {})
                    features.append({
                        "id": group_id,
                        "category": str(group.get("category", "other")),
                        "title": str(group.get("title", group_id or "Возможность")),
                        "description": str(override.get("description", group.get("does", ""))),
                        "notes": str(override.get("notes", group.get("notes", ""))),
                        "phrases": [] if group_id == "wake_only" else phrases,
                        "patterns": patterns,
                    })
                    continue
                if group_id in hidden_ids:
                    continue
                targets: list[str] = []
                for pattern in patterns:
                    prefix = pattern.split("{", 1)[0].strip()
                    if prefix and prefix not in targets:
                        targets.append(prefix)
                for phrase in phrases:
                    if phrase not in targets:
                        targets.append(phrase)
                raw_commands[group_id] = {
                    "id": group_id,
                    "category": str(group.get("category", "other")),
                    "title": str(group.get("title", group_id or "Команда")),
                    "description": str(group.get("does", "")),
                    "notes": str(group.get("notes", "")),
                    "phrases": phrases,
                    "patterns": patterns,
                    "targets": targets or [str(group.get("title", "Команда")).lower()],
                    "aliases": [a for a in all_aliases if a.get("group_id") == group_id],
                }

            # Protocol checkpoints and persistent reminders are capabilities rather than
            # individual commands, so they are added here instead of exposing implementation routes.
            features.extend([
                {
                    "id": "protocol_confirmation", "category": "interaction",
                    "title": "Подтверждение шага и отмена протокола",
                    "description": "На контрольной точке Helper приостанавливает протокол и ждёт голосового решения, прежде чем перейти к следующему шагу.",
                    "notes": "«Продолжай» или «дальше» подтверждает выполнение следующего шага; «отмена» прекращает текущий сценарий. Ожидание не ограничено таймером, повторять слово активации не требуется.",
                    "phrases": [], "patterns": [],
                },
                {
                    "id": "persistent_reminders", "category": "utilities",
                    "title": "Локальные напоминания с сохранением после перезапуска",
                    "description": "Напоминания сохраняются локально и восстанавливаются при следующем запуске Helper, поэтому перезапуск не удаляет запланированные сообщения.",
                    "notes": "Когда наступает срок, Helper вызывает отдельный голосовой ответ и произносит текст напоминания. Срок проверяется и в обычном режиме ожидания, и когда Push-to-talk включён, но клавиша не удерживается, а также при временно выключенном захвате микрофона. Чтобы не перебивать выбор папки/файла или активный протокольный этап, напоминание ожидает завершения такого шага. Если срок наступил, пока Helper был остановлен, оно остаётся сохранённым и будет произнесено после следующего запуска. Поддерживаются секунды, минуты, часы и дни; максимальный срок — 365 дней.",
                    "phrases": [], "patterns": [],
                },
            ])

            # Keep raw, individually editable actions for the redesigned command catalogue.
            # The aggregated `commands` array remains for compatibility with older UI areas.
            command_actions = list(raw_commands.values())

            # Collapse implementation-level routes into the single visible actions
            # requested for the command catalogue. The underlying handlers remain intact.
            commands: list[dict[str, Any]] = []
            consumed: set[str] = set()

            def aggregate_command(
                ids: list[str], command_id: str, title: str, category: str,
                description: str, notes: str, default_target: str,
            ) -> dict[str, Any] | None:
                present = [raw_commands[i] for i in ids if i in raw_commands]
                if not present:
                    return None
                consumed.update(x["id"] for x in present)
                patterns = list(dict.fromkeys(p for x in present for p in x["patterns"]))
                phrases = list(dict.fromkeys(p for x in present for p in x["phrases"]))
                targets = [default_target]
                for item in present:
                    for target in item["targets"]:
                        if target not in targets:
                            targets.append(target)
                alias_group_ids = [x["id"] for x in present]
                return {
                    "id": command_id,
                    "alias_group_id": command_id,
                    "alias_group_ids": alias_group_ids,
                    "category": category,
                    "title": title,
                    "description": description,
                    "notes": notes,
                    "phrases": phrases,
                    "patterns": patterns,
                    "targets": targets,
                    "aliases": [a for a in all_aliases if a.get("group_id") in alias_group_ids],
                }

            open_group = aggregate_command(
                ["open_app", "open_folder", "open_file", "open_docx", "open_dwg"],
                "open_file", "Открой", "files",
                "Открывает разрешённые приложения, настроенные папки и файлы по названию. Для файлов можно указать тип перед названием.",
                "Формат: «Открой (тип файла) (название)» — доступные типы и расширения на вкладке «Файлы». Если нужного типа нет в списке или тип не указан, скажи просто «Открой (название файла)» — Helper выполнит общий поиск файла. Разрешённые приложения настраиваются во вкладке «Приложения», папки — во вкладке «Папки».",
                "открой",
            )
            if open_group:
                open_group["navigation_link"] = "files"
                open_group["phrases"] = []
                open_group["patterns"] = [
                    "открой {тип файла} {название}",
                    "открой {название файла}",
                    "открой {название приложения}",
                    "открой {название папки}",
                ]
                open_group["targets"] = list(dict.fromkeys(["открой", *open_group["targets"]]))
                commands.append(open_group)

            close_group = aggregate_command(
                ["close_app", "close_document_named", "close_drawing_named", "close_file_named", "close_tab_named", "close_folder_named", "close_current_docx", "close_current_dwg", "close_current_tab"],
                "close_app", "Закрой", "windows",
                "Закрывает приложения, отдельные документы и чертежи, окна папок, а также текущую или названную вкладку браузера.",
                "«Закрой (название приложения)» закрывает окно программы; «Закрой (название файла)» — найденный документ; «Закрой текущий документ/чертёж» — активный документ; «Закрой текущую вкладку» или «Закрой вкладку (название)» — вкладку Edge, Chrome, Firefox или Opera GX через Ctrl+W. Команды закрытия не удаляют файлы.",
                "закрой",
            )
            if close_group:
                close_group["phrases"] = []
                close_group["patterns"] = [
                    "закрой {название приложения или окна}",
                    "закрой {название файла, документа или чертежа}",
                    "закрой {название вкладки браузера}",
                    "закрой текущий документ, чертёж или вкладку",
                ]
                close_group["targets"] = list(dict.fromkeys(["закрой", *close_group["targets"]]))
                commands.append(close_group)

            for command in raw_commands.values():
                if command["id"] in consumed:
                    continue
                commands.append({
                    **command,
                    "alias_group_id": command["id"],
                    "alias_group_ids": [command["id"]],
                })

            # Keep «Протоколы» at the bottom of the command catalogue.
            category_order = {"system": 0, "interaction": 1, "applications": 2, "windows": 3, "files": 4, "website": 5, "productivity": 6, "utilities": 7, "weather": 8, "voice": 9, "telegram": 10, "audio": 11, "other": 12, "protocols": 99}
            commands.sort(key=lambda x: (category_order.get(x["category"], 50), x["title"].casefold()))

            toggles = config.get("protocols_enabled", {})
            if not isinstance(toggles, dict):
                toggles = {}
            protocols = []
            for item in PROTOCOL_DEFINITIONS:
                enabled = bool(toggles.get(item["id"], True)) if item["available"] else False
                protocols.append({**item, "enabled": enabled, "steps": BUILTIN_PROTOCOL_STEPS.get(item["id"], []), "alternate_flows": BUILTIN_PROTOCOL_ALTERNATE_FLOWS.get(item["id"], [])})

            custom_protocols = config.get("custom_protocols", [])
            if not isinstance(custom_protocols, list):
                custom_protocols = []
            for custom in custom_protocols:
                if not isinstance(custom, dict):
                    continue
                custom_id = str(custom.get("id", "")).strip()
                if not custom_id:
                    continue
                protocol_id = f"custom:{custom_id}"
                custom_enabled = bool(toggles.get(protocol_id, custom.get("enabled", True)))
                protocols.append({
                    "id": protocol_id, "custom_id": custom_id,
                    "title": str(custom.get("name", "Новый протокол")),
                    "description": str(custom.get("description", "Сценарий, собранный из блоков.")),
                    "module": "Собран в Atroba", "available": True,
                    "enabled": custom_enabled, "custom": True,
                    "trigger": str(custom.get("trigger", "")),
                    "aliases": [str(x) for x in custom.get("aliases", []) if str(x).strip()] if isinstance(custom.get("aliases"), list) else [],
                    "steps": custom.get("steps", []) if isinstance(custom.get("steps"), list) else [],
                })

            raw_apps = config.get("applications", {}) if isinstance(config.get("applications"), dict) else {}
            display_names = config.get("application_display_names", {}) if isinstance(config.get("application_display_names"), dict) else {}
            app_groups: dict[str, dict[str, Any]] = {}
            for alias, raw_path in raw_apps.items():
                path = str(raw_path or "")
                key = path.casefold().strip() or "__builtin_admin_console__"
                special_console = {"консоль администратора", "консоль админа"}
                display_name = str(display_names.get(_application_storage_key(path), "") or "").strip()
                group = app_groups.setdefault(key, {
                    "id": _application_storage_key(path),
                    "name": display_name or (str(alias) if _norm(alias) in special_console else _nice_application_name(path, str(alias))),
                    "path": path, "aliases": [],
                })
                if display_name:
                    group["name"] = display_name
                elif _norm(alias) in special_console and not display_name:
                    group["name"] = str(alias)
                if str(alias) not in group["aliases"]:
                    group["aliases"].append(str(alias))
            # XAMPP already has a dedicated path setting in this project. Surface it
            # as a selectable application for no-code protocols even before the user
            # manually adds it to the legacy applications alias map.
            xampp_path = str(config.get("xampp_control_panel_path", "") or "").strip()
            if xampp_path:
                xampp_key = xampp_path.casefold().strip()
                existing_xampp = app_groups.get(xampp_key)
                if existing_xampp is None:
                    existing_xampp = {
                        "id": _application_storage_key(xampp_path),
                        "name": "XAMPP Control Panel",
                        "path": xampp_path,
                        "aliases": [],
                        "system_entry": True,
                    }
                    app_groups[xampp_key] = existing_xampp
                else:
                    existing_xampp["name"] = "XAMPP Control Panel"
                    existing_xampp["system_entry"] = not any(_norm(alias) in {_norm("xampp"), _norm("панель xampp")} for alias, app_path in raw_apps.items() if str(app_path or "").casefold().strip() == xampp_key)
                for xampp_alias in ("xampp", "панель xampp"):
                    if not any(_norm(x) == _norm(xampp_alias) for x in existing_xampp["aliases"]):
                        existing_xampp["aliases"].append(xampp_alias)
            applications = sorted(app_groups.values(), key=lambda x: x["name"].casefold())
            # Path checks are deliberately deferred until the user opens diagnostics
            # or presses the explicit check button. Disconnected drives and UNC paths
            # must never block the Atroba startup sequence.

            # Flatten both legacy Telegram contact formats into editable cards.
            # Keep the config key as the visible contact name; spoken aliases remain
            # aliases instead of unexpectedly replacing names like "Anna" with "Friend".
            raw_contacts = config.get("telegram_contacts", {})
            telegram_contacts: list[dict[str, Any]] = []
            if isinstance(raw_contacts, dict):
                for contact_name, contact_value in raw_contacts.items():
                    if isinstance(contact_value, str):
                        username, contact_aliases = contact_value, []
                    elif isinstance(contact_value, dict):
                        username = str(contact_value.get("username", ""))
                        contact_aliases = contact_value.get("aliases", [])
                        if not isinstance(contact_aliases, list): contact_aliases = []
                    else:
                        continue
                    label = str(contact_name).strip()
                    spoken = [str(x).strip() for x in contact_aliases if str(x).strip()]
                    aliases = list(dict.fromkeys(x for x in spoken if _norm(x) != _norm(label)))
                    if label:
                        telegram_contacts.append({"name": label, "username": str(username).strip().lstrip("@"), "aliases": aliases})
            telegram_open_timeout = config.get("telegram_open_timeout_seconds", 12)
            try:
                telegram_open_timeout = max(2, min(30, int(float(telegram_open_timeout))))
            except (TypeError, ValueError):
                telegram_open_timeout = 12
            music_group_url = str(config.get("music_group_url", "") or "").strip()
            music_navigation_wait = config.get("music_group_navigation_wait_seconds", 4.0)
            try:
                music_navigation_wait = max(1.0, min(15.0, float(music_navigation_wait)))
            except (TypeError, ValueError):
                music_navigation_wait = 4.0

            music_calibration_path = _helper_data_path(root, "calibrations/music_ui_calibration.json")
            music_calibration_data = _safe_read_json(music_calibration_path, {})
            if not isinstance(music_calibration_data, dict):
                music_calibration_data = {}
            music_calibration_labels = {
                "track_play_button": "Кнопка Play у трека",
                "previous_track_button": "Предыдущий трек",
                "next_track_button": "Следующий трек",
                "voice_record_button": "Кнопка записи голосового",
                "stop_music_button": "Пауза / остановка музыки",
            }
            music_calibration_points = []
            for point_id, point_label in music_calibration_labels.items():
                point = music_calibration_data.get(point_id)
                ready = isinstance(point, dict) and isinstance(point.get("x_ratio"), (int, float)) and isinstance(point.get("y_ratio"), (int, float))
                music_calibration_points.append({"id": point_id, "label": point_label, "ready": bool(ready)})

            button_calibrations = config.get("button_calibrations", {})
            if not isinstance(button_calibrations, dict): button_calibrations = {}
            calibrations = [{"id": str(k), "label": str(v.get("label", k)), "window_title": str(v.get("window_title", "")), "process_path": str(v.get("process_path", ""))} for k, v in button_calibrations.items() if isinstance(v, dict)]

            raw_folders = config.get("folders", []) if isinstance(config.get("folders"), list) else []
            folders = []
            for index, item in enumerate(raw_folders):
                if isinstance(item, dict):
                    aliases = item.get("aliases", [])
                    folder_path = str(item.get("path", ""))
                    folders.append({
                        "id": str(index),
                        "name": str(item.get("name", "")),
                        "path": folder_path,
                        "aliases": [str(x) for x in aliases if str(x).strip()] if isinstance(aliases, list) else [],
                    })

            raw_file_types = config.get("file_types", DEFAULT_FILE_TYPES)
            if not isinstance(raw_file_types, list):
                raw_file_types = DEFAULT_FILE_TYPES
            file_types = []
            for index, item in enumerate(raw_file_types):
                if not isinstance(item, dict):
                    continue
                phrases = item.get("phrases", [])
                extensions = item.get("extensions", [])
                if not isinstance(phrases, list): phrases = []
                if not isinstance(extensions, list): extensions = []
                clean_phrases = list(dict.fromkeys(_norm(x) for x in phrases if _norm(x)))
                clean_extensions = list(dict.fromkeys((str(x).strip().lower() if str(x).strip().startswith(".") else "." + str(x).strip().lower()) for x in extensions if str(x).strip()))
                if clean_phrases:
                    file_types.append({"id": str(index), "name": str(item.get("name", "Тип файла")), "phrases": clean_phrases, "extensions": clean_extensions})
            if "file_types" not in config:
                file_types = [{"id": str(i), **item} for i, item in enumerate(DEFAULT_FILE_TYPES)]

            voice_profiles_raw = config.get("voice_profiles", {})
            if not isinstance(voice_profiles_raw, dict):
                voice_profiles_raw = {}
            voice_profiles: list[dict[str, Any]] = []
            sound_root = _helper_asset_dir(root, "sounds")
            profile_names: list[str] = []
            seen_profile_names: set[str] = set()
            deleted_voice_profiles = config.get("deleted_voice_profiles", [])
            if not isinstance(deleted_voice_profiles, list):
                deleted_voice_profiles = []
            deleted_voice_keys = {_norm(x) for x in deleted_voice_profiles if _norm(x)}
            # helper and Eva remain available by default for legacy configurations.
            # A user deletion is recorded explicitly so a built-in does not silently
            # reappear on the next launch; custom profiles are listed from config.json.
            profile_candidates = [name for name in ("Jarvis", "Eva") if _norm(name) not in deleted_voice_keys]
            profile_candidates.extend(str(x).strip() for x in voice_profiles_raw if str(x).strip())
            if not profile_candidates:
                profile_candidates = [str(config.get("voice_pack", "Jarvis") or "Jarvis").strip() or "Jarvis"]
            for candidate_name in profile_candidates:
                normalized_name = _norm(candidate_name)
                if normalized_name and normalized_name not in seen_profile_names:
                    seen_profile_names.add(normalized_name)
                    profile_names.append(candidate_name)
            for profile_name in profile_names:
                profile = next((value for key, value in voice_profiles_raw.items()
                                if _norm(key) == _norm(profile_name) and isinstance(value, dict)), {})
                if not isinstance(profile, dict): profile = {}
                wake_words = profile.get("wake_words", [])
                if not isinstance(wake_words, list) or not wake_words:
                    if _norm(profile_name) == "jarvis":
                        configured_default = config.get("wake_words", ["джарвис", "жарвис", "джарвес"])
                        wake_words = configured_default if isinstance(configured_default, list) else ["джарвис", "жарвис", "джарвес"]
                    elif _norm(profile_name) == "eva":
                        wake_words = ["ева"]
                    else:
                        wake_words = []
                sound_dir = sound_root / profile_name
                configured_sounds = profile.get("sounds", {})
                if not isinstance(configured_sounds, dict): configured_sounds = {}
                configured_phrases = profile.get("phrases", {})
                if not isinstance(configured_phrases, dict): configured_phrases = {}
                legacy_names = {str(item["id"]): str(item["legacy"]) for item in VOICE_SOUND_EVENTS}
                sound_files = []
                for event in VOICE_SOUND_EVENTS:
                    if event.get("private"):
                        continue
                    configured_name = str(configured_sounds.get(event["id"], "") or "").strip()
                    assigned = configured_name or legacy_names[event["id"]]
                    safe_name = Path(assigned).name
                    exists = safe_name == assigned and (sound_dir / safe_name).is_file() and (sound_dir / safe_name).suffix.lower() in {".mp3", ".wav"}
                    flat_helper_legacy = bool(
                        not exists and _norm(profile_name) == "jarvis" and not configured_name
                        and safe_name == assigned and (sound_root / safe_name).is_file()
                        and (sound_root / safe_name).suffix.lower() in {".mp3", ".wav"}
                    )
                    if flat_helper_legacy:
                        exists = True
                    inherited_legacy = bool(not configured_name and exists)
                    sound_files.append({
                        "event": event["id"], "label": event["label"],
                        "spoken": _voice_phrase_for_ui(profile_name, event["id"], event.get("spoken", ""), configured_phrases.get(event["id"])),
                        "after": event.get("after", ""), "mode": event.get("mode", "full"),
                        "file": safe_name if exists else assigned,
                        "exists": bool(exists), "assigned": bool(configured_name or inherited_legacy),
                        "configured": bool(configured_name), "legacy": inherited_legacy,
                        "legacy_flat": flat_helper_legacy,
                        "missing": not bool(exists),
                    })
                gender = str(profile.get("gender", "") or "").strip().casefold()
                if gender not in {"male", "female", "unknown"}:
                    gender = "male" if _norm(profile_name) == "jarvis" else ("female" if _norm(profile_name) == "eva" else "unknown")
                number_dir = sound_dir / "numbers"
                number_files = [
                    {"file": item["file"], "label": item["label"],
                     "exists": (number_dir / item["file"]).is_file()}
                    for item in NUMBER_SOUND_CLIPS
                ]
                voice_profiles.append({"name": profile_name, "wake_words": [str(x) for x in wake_words if str(x).strip()],
                                       "gender": gender,
                                       "sound_dir": str(sound_dir), "sound_files": sound_files,
                                       "number_files": number_files,
                                       "phrases": dict(profile.get("phrases", {})) if isinstance(profile.get("phrases"), dict) else {}})

            main_text = (_helper_module_dir(root) / "helper.py").read_text(encoding="utf-8", errors="replace")
            integration = {
                "aliases": "apply_saved_command_aliases" in main_text,
                "protocol_toggles": "protocol_is_enabled" in main_text,
                "panel_stop": "PANEL_STOP_SIGNAL" in main_text,
                "configurable_file_types": "configured_file_search_types" in main_text,
            }
            running = self.process is not None and self.process.poll() is None
            available_protocols = [x for x in protocols if x["available"]]
            active_protocol_count = sum(1 for x in available_protocols if x["enabled"])
            configured_active_voice = str(config.get("voice_pack", "Jarvis"))
            active_voice = next((name for name in profile_names if _norm(name) == _norm(configured_active_voice)), (profile_names[0] if profile_names else "Jarvis"))
            try:
                folder_manager_state = self._folder_manager().get_state()
            except Exception as folder_error:
                # A damaged/unavailable folder database must not take down the helper module.
                folder_manager_state = {"notes": [], "history": [], "locked_count": 0, "note_count": 0, "error": str(folder_error)}
            return {
                "ok": True, "project_root": str(root), "helper_running": running,
                "voice_pack": active_voice,
                "weather_city": str((config.get("weather") or {}).get("city", "")) if isinstance(config.get("weather"), dict) else "",
                "command_count": len(command_actions), "protocol_count": len(available_protocols),
                "active_protocol_count": active_protocol_count,
                "commands": commands, "command_actions": command_actions, "features": features, "protocols": protocols,
                "applications": applications, "telegram_contacts": telegram_contacts,
                "telegram_client": _telegram_client_info(config),
                "telegram_settings": {
                    "open_timeout_seconds": telegram_open_timeout,
                    "music_group_url": music_group_url,
                    "music_navigation_wait_seconds": music_navigation_wait,
                },
                "music_calibration": {
                    "path": str(music_calibration_path),
                    "points": music_calibration_points,
                    "ready_count": sum(1 for x in music_calibration_points if x["ready"]),
                    "total_count": len(music_calibration_points),
                },
                "custom_protocols": [dict(x) for x in custom_protocols if isinstance(x, dict)],
                "button_calibrations": calibrations,
                "browser_settings": {
                    "default_browser_exe": str(config.get("default_browser_exe", "") or ""),
                    "profiles": [dict(x) for x in config.get("browser_profiles", []) if isinstance(x, dict)] if isinstance(config.get("browser_profiles", []), list) else [],
                },
                "folders": folders, "file_types": file_types,
                "voice_profiles": voice_profiles,
                "custom_sites": [
                    {"id": str(item.get("id", "")), "name": str(item.get("name", "")),
                     "url": str(item.get("url", "")),
                     "aliases": [str(x) for x in item.get("aliases", []) if str(x).strip()] if isinstance(item.get("aliases", []), list) else []}
                    for item in config.get("custom_sites", [])
                    if isinstance(item, dict) and str(item.get("name", "")).strip()
                ] if isinstance(config.get("custom_sites", []), list) else [],
                "integration": integration,
                "voice_controls": self.get_voice_control_state(),
                "command_stats": self.get_command_stats().get("items", []),
                "reference_title": reference.get("title", "Helper — голосовые команды"),
                "enabled_modules": self._modules_enabled(),
                "visible_modules": self._modules_visible(),
                "folder_manager": folder_manager_state,
            }
        except Exception as exc:
            return {
                "ok": False, "error": str(exc),
                "project_root": str(self.project_root) if self.project_root else None,
                "enabled_modules": self._modules_enabled(),
                "visible_modules": self._modules_visible(),
            }

    def get_codeword_command_aliases(self) -> dict[str, Any]:
        """Return codeword voice aliases only after the Folders vault is unlocked."""
        try:
            self._require_codeword_settings_unlocked()
            payload = self._get_alias_payload()
            aliases = [
                item for item in payload.get("aliases", [])
                if isinstance(item, dict) and str(item.get("group_id", "")) == "folder_codewords"
            ]
            return {"ok": True, "aliases": aliases}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def save_codeword_command_aliases(self, aliases: list[dict[str, Any]]) -> dict[str, Any]:
        """Save protected codeword aliases; this API is gated by the same vault password."""
        try:
            self._require_codeword_settings_unlocked()
            if not isinstance(aliases, list):
                return {"ok": False, "error": "Список вариантов имеет неверный формат."}
            reference = self._load_reference()
            group = next((g for g in reference.get("command_groups", []) if isinstance(g, dict) and str(g.get("id")) == "folder_codewords"), None)
            if not group:
                return {"ok": False, "error": "Не удалось загрузить защищённые команды Folders."}
            allowed_targets = {_norm(x) for x in group.get("phrases", []) if _norm(x)}
            current = self._get_alias_payload()
            public_aliases = [x for x in current.get("aliases", []) if isinstance(x, dict) and str(x.get("group_id", "")) != "folder_codewords"]
            public_phrases = {_norm(x.get("phrase", "")) for x in public_aliases}
            cleaned: list[dict[str, Any]] = []
            seen: set[str] = set()
            for item in aliases:
                if not isinstance(item, dict):
                    continue
                phrase = _norm(item.get("phrase", ""))
                target = _norm(item.get("target", ""))
                mode = str(item.get("mode", "prefix"))
                if not phrase or len(phrase) > 100 or target not in allowed_targets or mode not in {"prefix", "exact"}:
                    continue
                if phrase in seen or phrase in public_phrases:
                    return {"ok": False, "error": f"Фраза «{phrase}» уже используется другой командой."}
                seen.add(phrase)
                cleaned.append({
                    "id": str(item.get("id") or f"folder_codewords:{phrase}"),
                    "group_id": "folder_codewords", "phrase": phrase, "target": target,
                    "mode": mode, "enabled": item.get("enabled", True) is not False,
                })
            _atomic_json_write(_helper_data_path(self._require_project(), "command_aliases.json"), {
                "schema_version": 1, "aliases": [*public_aliases, *cleaned],
            })
            self._add_event("system", text=f"Обновлены защищённые варианты команд Folders: {len(cleaned)}.")
            return {"ok": True, "count": len(cleaned)}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def save_aliases(self, aliases: list[dict[str, Any]]) -> dict[str, Any]:
        try:
            root = self._require_project()
            reference = self._load_reference()
            hidden_groups = {"wake_only", "wake_plus_command", "choose_followup", "command_sequence", "open_file_scope", "cancel", "folder_codewords", "change_voice", "shutdown"}
            known_groups = {str(g.get("id")) for g in reference.get("command_groups", []) if isinstance(g, dict) and str(g.get("id", "")) not in hidden_groups}
            existing_payload = self._get_alias_payload()
            # Preserve protected aliases byte-for-byte through ordinary public saves.
            protected_aliases = [x for x in existing_payload.get("aliases", []) if isinstance(x, dict) and str(x.get("group_id", "")) == "folder_codewords"]
            protected_phrases = {_norm(x.get("phrase", "")) for x in protected_aliases}
            cleaned: list[dict[str, Any]] = []
            seen: set[tuple[str, str]] = set()
            seen_phrases: set[str] = set(protected_phrases)
            for item in aliases:
                if not isinstance(item, dict):
                    continue
                group_id = str(item.get("group_id", "")).strip()
                phrase = _norm(item.get("phrase", ""))
                target = _norm(item.get("target", ""))
                mode = str(item.get("mode", "prefix"))
                if group_id not in known_groups:
                    continue
                if not phrase or not target or len(phrase) > 100 or len(target) > 100 or mode not in {"prefix", "exact"}:
                    continue
                key = (group_id, phrase)
                if key in seen or phrase in seen_phrases:
                    continue
                seen.add(key)
                seen_phrases.add(phrase)
                cleaned.append({
                    "id": str(item.get("id") or f"{group_id}:{phrase}"),
                    "group_id": group_id,
                    "phrase": phrase,
                    "target": target,
                    "mode": mode,
                    "enabled": item.get("enabled", True) is not False,
                })
            payload = {"schema_version": 1, "aliases": [*cleaned, *protected_aliases]}
            _atomic_json_write(_helper_data_path(root, "command_aliases.json"), payload)
            self._add_event("system", text=f"Сохранено вариантов команд: {len(cleaned)}.")
            return {"ok": True, "count": len(cleaned)}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def set_protocol_enabled(self, protocol_id: str, enabled: bool) -> dict[str, Any]:
        try:
            root = self._require_project()
            definition = next((p for p in PROTOCOL_DEFINITIONS if p["id"] == protocol_id), None)
            custom_id = protocol_id.split(":", 1)[1] if protocol_id.startswith("custom:") else ""
            if (not definition or not definition["available"]) and not custom_id:
                return {"ok": False, "error": "Этот протокол пока не подключён."}
            config_path = _helper_config_path(root)
            config = _safe_read_json(config_path, None)
            if not isinstance(config, dict):
                return {"ok": False, "error": "Не удалось прочитать настройки Helper из папки data\\helper."}
            toggles = config.get("protocols_enabled", {})
            if not isinstance(toggles, dict):
                toggles = {}
            toggles[protocol_id] = bool(enabled)
            config["protocols_enabled"] = toggles
            _atomic_json_write(config_path, config)
            title = definition["title"] if definition else "пользовательский протокол"
            if custom_id:
                custom_items = config.get("custom_protocols", [])
                custom_item = next((x for x in custom_items if isinstance(x, dict) and str(x.get("id")) == custom_id), None) if isinstance(custom_items, list) else None
                title = str(custom_item.get("name", title)) if custom_item else title
            state = "включён" if enabled else "выключен"
            self._add_event("system", text=f"Протокол «{title}» {state}.")
            return {"ok": True, "enabled": bool(enabled)}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def browse_folder_path(self) -> dict[str, Any]:
        """Open a native folder picker for a search root."""
        try:
            result = webview.windows[0].create_file_dialog(webview.FOLDER_DIALOG, allow_multiple=False)
            if not result:
                return {"ok": False, "cancelled": True}
            return {"ok": True, "path": str(Path(result[0]).resolve())}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def save_folders(self, folders: list[dict[str, Any]]) -> dict[str, Any]:
        """Replace only config.json['folders']; all other helper settings are preserved."""
        try:
            root = self._require_project()
            config_path = _helper_config_path(root)
            config = _safe_read_json(config_path, None)
            if not isinstance(config, dict):
                return {"ok": False, "error": "Не удалось прочитать настройки Helper из папки data\\helper."}
            if not isinstance(folders, list):
                return {"ok": False, "error": "Список папок имеет неверный формат."}
            cleaned: list[dict[str, Any]] = []
            seen: set[tuple[str, str]] = set()
            for item in folders:
                if not isinstance(item, dict):
                    continue
                name = str(item.get("name", "")).strip()
                path = str(item.get("path", "")).strip().strip('"')
                aliases_raw = item.get("aliases", [])
                if not name or not path:
                    continue
                if len(name) > 100 or len(path) > 1024:
                    return {"ok": False, "error": f"Слишком длинное название или путь папки «{name[:60]}»."}
                if isinstance(aliases_raw, str):
                    aliases_raw = re.split(r"[\n,;]+", aliases_raw)
                if not isinstance(aliases_raw, list):
                    aliases_raw = []
                aliases: list[str] = []
                alias_seen: set[str] = set()
                for raw_alias in aliases_raw:
                    alias = _norm(str(raw_alias))
                    if not alias or len(alias) > 100 or alias in alias_seen:
                        continue
                    alias_seen.add(alias)
                    aliases.append(alias)
                key = (name.casefold(), path.casefold())
                if key in seen:
                    continue
                seen.add(key)
                cleaned.append({"name": name, "path": path, "aliases": aliases})
            config["folders"] = cleaned
            _atomic_json_write(config_path, config)
            self._add_event("system", text=f"Сохранены разрешённые папки поиска: {len(cleaned)}.")
            running = self.process is not None and self.process.poll() is None
            return {"ok": True, "count": len(cleaned), "restart_required": running}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def browse_application_path(self) -> dict[str, Any]:
        """Choose an allowed application executable or shortcut."""
        try:
            result = webview.windows[0].create_file_dialog(
                webview.OPEN_DIALOG, allow_multiple=False,
                file_types=("Приложения (*.exe;*.lnk;*.url)", "Все файлы (*.*)"),
            )
            if not result:
                return {"ok": False, "cancelled": True}
            return {"ok": True, "path": str(Path(result[0]).resolve())}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def save_custom_sites(self, sites: list[dict[str, Any]]) -> dict[str, Any]:
        """Persist user-defined websites and the phrases used to open them by voice."""
        try:
            root = self._require_project()
            config_path = _helper_config_path(root)
            config = _safe_read_json(config_path, None)
            if not isinstance(config, dict):
                return {"ok": False, "error": "Не удалось прочитать настройки Helper из папки data\\helper."}
            if not isinstance(sites, list):
                return {"ok": False, "error": "Список сайтов имеет неверный формат."}
            if len(sites) > 100:
                return {"ok": False, "error": "Можно сохранить не более 100 сайтов."}

            cleaned: list[dict[str, Any]] = []
            used_phrases: dict[str, str] = {}
            used_ids: set[str] = set()
            for item in sites:
                if not isinstance(item, dict):
                    continue
                name = str(item.get("name", "")).strip()
                url = str(item.get("url", "")).strip()
                if not name or not url:
                    return {"ok": False, "error": "Для каждого сайта укажи название и адрес."}
                if len(name) > 80 or len(url) > 2048:
                    return {"ok": False, "error": f"Название или адрес сайта «{name[:50]}» слишком длинный."}
                parsed = urlsplit(url)
                try:
                    parsed.port  # Force validation of malformed port numbers.
                except ValueError:
                    return {"ok": False, "error": f"В адресе сайта «{name}» указан некорректный порт."}
                if parsed.scheme.casefold() not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
                    return {"ok": False, "error": f"Адрес сайта «{name}» должен быть обычной ссылкой http:// или https://."}

                site_id = str(item.get("id", "") or uuid.uuid4().hex[:12]).strip()
                if not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", site_id) or site_id in used_ids:
                    site_id = uuid.uuid4().hex[:12]
                used_ids.add(site_id)
                aliases_raw = item.get("aliases", [])
                if isinstance(aliases_raw, str):
                    aliases_raw = re.split(r"[\n,;]+", aliases_raw)
                if not isinstance(aliases_raw, list):
                    aliases_raw = []
                aliases: list[str] = []
                local_seen: set[str] = set()
                for raw_alias in aliases_raw:
                    alias = str(raw_alias).strip()
                    key = _norm(alias)
                    if not key or key in local_seen:
                        continue
                    if len(alias) > 80:
                        return {"ok": False, "error": f"Слишком длинное голосовое обращение для сайта «{name}»."}
                    local_seen.add(key)
                    aliases.append(alias)

                # The visible site name is also recognized automatically.
                for phrase in [name, *aliases]:
                    key = _norm(phrase)
                    owner = used_phrases.get(key)
                    if owner and owner != site_id:
                        return {"ok": False, "error": f"Фраза «{phrase}» одновременно назначена нескольким сайтам. Используй разные голосовые обращения."}
                    used_phrases[key] = site_id

                cleaned.append({"id": site_id, "name": name, "url": url, "aliases": aliases})

            config["custom_sites"] = cleaned
            _atomic_json_write(config_path, config)
            self._add_event("system", text=f"Сохранены пользовательские сайты: {len(cleaned)}.")
            # Helper reloads this small list from config.json for each site command.
            return {"ok": True, "count": len(cleaned), "restart_required": False}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def browse_browser_executable(self) -> dict[str, Any]:
        """Choose a browser executable for the default browser or a saved browser profile."""
        try:
            result = webview.windows[0].create_file_dialog(
                webview.OPEN_DIALOG, allow_multiple=False,
                file_types=("Исполняемые файлы (*.exe)",),
            )
            if not result:
                return {"ok": False, "cancelled": True}
            selected = Path(result[0]).resolve()
            if selected.suffix.casefold() != ".exe" or not selected.is_file():
                return {"ok": False, "error": "Выбери существующий файл браузера с расширением .exe."}
            return {"ok": True, "path": str(selected)}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def test_browser_launch(self, executable: str = "") -> dict[str, Any]:
        """Open about:blank in the selected executable, or Windows default when blank."""
        try:
            path_text = str(executable or "").strip().strip('"')
            if path_text:
                path = Path(os.path.expandvars(os.path.expanduser(path_text))).resolve()
                if path.suffix.casefold() != ".exe" or not path.is_file():
                    return {"ok": False, "error": "Указанный EXE браузера не найден."}
                subprocess.Popen([str(path), "about:blank"], cwd=str(path.parent), shell=False)
                return {"ok": True, "message": f"Команда запуска отправлена: {path.name}."}
            import webbrowser
            opened = webbrowser.open("about:blank", new=2, autoraise=True)
            if not opened and os.name == "nt":
                os.startfile("about:blank")  # type: ignore[attr-defined]
                opened = True
            if not opened:
                return {"ok": False, "error": "Windows не смог открыть браузер по умолчанию."}
            return {"ok": True, "message": "Команда запуска отправлена браузеру Windows по умолчанию."}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def save_browser_settings(self, default_exe: str = "", profiles: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        """Save the default browser and named browser choices used by protocol URL steps."""
        try:
            root = self._require_project()
            path = _helper_config_path(root)
            config = _safe_read_json(path, None)
            if not isinstance(config, dict):
                return {"ok": False, "error": "Не удалось прочитать настройки Helper из папки data\\helper."}
            default_path = str(default_exe or "").strip().strip('"')
            if default_path:
                resolved = Path(os.path.expandvars(os.path.expanduser(default_path))).resolve()
                if resolved.suffix.casefold() != ".exe" or not resolved.is_file():
                    return {"ok": False, "error": "Путь браузера по умолчанию должен вести к существующему .exe."}
                default_path = str(resolved)
            if profiles is None:
                profiles = []
            if not isinstance(profiles, list) or len(profiles) > 20:
                return {"ok": False, "error": "Список браузеров должен содержать не более 20 записей."}
            current_profiles = config.get("browser_profiles", [])
            current_ids = {str(x.get("id", "")) for x in current_profiles if isinstance(x, dict)} if isinstance(current_profiles, list) else set()
            requested_ids = {str(x.get("id", "")) for x in profiles if isinstance(x, dict) and str(x.get("id", "")).strip()}
            used_profile_ids: set[str] = set()
            custom_items = config.get("custom_protocols", [])
            if isinstance(custom_items, list):
                for protocol in custom_items:
                    if not isinstance(protocol, dict):
                        continue
                    for step in protocol.get("steps", []) if isinstance(protocol.get("steps", []), list) else []:
                        if isinstance(step, dict) and step.get("type") == "open_url":
                            used = str(step.get("browser_id", "default") or "default")
                            if used != "default":
                                used_profile_ids.add(used)
            removed_in_use = current_ids - requested_ids
            blocked = removed_in_use & used_profile_ids
            if blocked:
                labels = [str(x.get("name", ident)) for x in current_profiles if isinstance(x, dict) and (ident := str(x.get("id", ""))) in blocked]
                return {"ok": False, "error": "Нельзя удалить браузер, пока он используется в протоколах: " + ", ".join(labels) + ". Сначала измени эти шаги на другой браузер."}
            cleaned: list[dict[str, str]] = []
            seen_ids: set[str] = set()
            seen_names: set[str] = set()
            for index, item in enumerate(profiles, 1):
                if not isinstance(item, dict):
                    continue
                name = str(item.get("name", "")).strip()
                profile_id = str(item.get("id", "")).strip() or f"browser_{uuid.uuid4().hex[:12]}"
                raw = str(item.get("path", "")).strip().strip('"')
                if not name or len(name) > 40 or not raw:
                    return {"ok": False, "error": f"В строке браузера №{index} укажи короткое название и путь к EXE."}
                if not re.fullmatch(r"[A-Za-z0-9_-]{3,64}", profile_id):
                    return {"ok": False, "error": f"Некорректный ID браузера в строке №{index}."}
                name_key = _norm(name)
                if profile_id in seen_ids or name_key in seen_names:
                    return {"ok": False, "error": f"Повторяется ID или название браузера «{name}»."}
                resolved = Path(os.path.expandvars(os.path.expanduser(raw))).resolve()
                if resolved.suffix.casefold() != ".exe" or not resolved.is_file():
                    return {"ok": False, "error": f"Не найден EXE браузера «{name}»: {raw}"}
                seen_ids.add(profile_id)
                seen_names.add(name_key)
                cleaned.append({"id": profile_id, "name": name, "path": str(resolved)})
            config["default_browser_exe"] = default_path
            config["browser_profiles"] = cleaned
            _atomic_json_write(path, config)
            running = self.process is not None and self.process.poll() is None
            self._add_event("system", text=f"Сохранены настройки браузеров: {len(cleaned)} профилей.")
            return {"ok": True, "count": len(cleaned), "restart_required": running}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def save_applications(self, applications: list[dict[str, Any]]) -> dict[str, Any]:
        """Save display names separately while keeping main.py's legacy alias->path map."""
        try:
            root = self._require_project()
            config_path = _helper_config_path(root)
            config = _safe_read_json(config_path, None)
            if not isinstance(config, dict):
                return {"ok": False, "error": "Не удалось прочитать настройки Helper из папки data\\helper."}
            if not isinstance(applications, list):
                return {"ok": False, "error": "Список приложений имеет неверный формат."}
            cleaned: dict[str, str] = {}
            display_names: dict[str, str] = {}
            seen: set[str] = set()
            for item in applications:
                if not isinstance(item, dict):
                    continue
                name = str(item.get("name", "")).strip()
                path = str(item.get("path", "")).strip().strip('"')
                aliases_raw = item.get("aliases", [])
                if isinstance(aliases_raw, str): aliases_raw = re.split(r"[\n,;]+", aliases_raw)
                if not isinstance(aliases_raw, list): aliases_raw = []
                if not name:
                    continue
                aliases_clean = [str(x).strip() for x in aliases_raw if str(x).strip()]
                aliases_normalized = {_norm(x) for x in aliases_clean}
                normalized_name = _norm(name)
                if not path and normalized_name not in {"консоль администратора", "консоль админа"} and not (aliases_normalized & {"консоль администратора", "консоль админа"}):
                    return {"ok": False, "error": f"Для приложения «{name}» необходимо указать путь к EXE или ярлыку."}
                if len(path) > 1024:
                    return {"ok": False, "error": f"Путь приложения «{name}» слишком длинный."}
                aliases_to_save: list[str] = []
                local_seen: set[str] = set()
                # The display label is not an automatic speech alias. Keep it only
                # when it is itself a spoken phrase supplied in aliases by the UI.
                for alias in aliases_clean:
                    normalized_alias = _norm(alias)
                    if normalized_alias and normalized_alias not in local_seen:
                        aliases_to_save.append(alias)
                        local_seen.add(normalized_alias)
                if not aliases_to_save and not path:
                    aliases_to_save = [name]
                for alias in aliases_to_save:
                    if len(alias) > 100:
                        return {"ok": False, "error": f"Слишком длинное обращение к приложению «{name}»."}
                    key = _norm(alias)
                    if key in seen:
                        return {"ok": False, "error": f"Обращение «{alias}» используется более одного раза."}
                    seen.add(key)
                    cleaned[alias] = path
                display_names[_application_storage_key(path)] = name
            # Do not let an application edit silently break a saved protocol launch step.
            available_aliases = {_norm(alias) for alias in cleaned}
            if str(config.get("xampp_control_panel_path", "") or "").strip():
                available_aliases.update({_norm("xampp"), _norm("панель xampp")})
            custom_protocols = config.get("custom_protocols", [])
            if isinstance(custom_protocols, list):
                for protocol in custom_protocols:
                    if not isinstance(protocol, dict):
                        continue
                    for step in protocol.get("steps", []) if isinstance(protocol.get("steps"), list) else []:
                        if not isinstance(step, dict) or step.get("type") != "launch_app":
                            continue
                        used_alias = str(step.get("app_alias", ""))
                        if _norm(used_alias) and _norm(used_alias) not in available_aliases:
                            return {"ok": False, "error": f"Нельзя удалить обращение «{used_alias}»: оно используется в блоке запуска протокола «{protocol.get('name', 'без названия')}». Сначала измени этот протокол."}
            config["applications"] = cleaned
            config["application_display_names"] = display_names
            _atomic_json_write(config_path, config)
            self._add_event("system", text=f"Сохранены приложения: {len(display_names)}; речевых обращений: {len(cleaned)}.")
            running = self.process is not None and self.process.poll() is None
            return {"ok": True, "count": len(display_names), "restart_required": running}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def save_telegram_contacts(self, contacts: list[dict[str, Any]]) -> dict[str, Any]:
        """Save Telegram public-username shortcuts; never reads or sends chat messages."""
        try:
            root = self._require_project()
            path = _helper_config_path(root)
            config = _safe_read_json(path, None)
            if not isinstance(config, dict) or not isinstance(contacts, list):
                return {"ok": False, "error": "Не удалось прочитать настройки Telegram или список контактов."}
            cleaned: dict[str, Any] = {}
            seen_names: set[str] = set()
            seen_phrases: set[str] = set()
            for item in contacts:
                if not isinstance(item, dict):
                    continue
                name = str(item.get("name", "")).strip()
                username = str(item.get("username", "")).strip().lstrip("@")
                aliases = item.get("aliases", [])
                if isinstance(aliases, str): aliases = re.split(r"[\n,;]+", aliases)
                if not isinstance(aliases, list): aliases = []
                aliases_clean = list(dict.fromkeys(str(x).strip() for x in aliases if str(x).strip()))
                if not name or not re.fullmatch(r"[A-Za-z0-9_]{5,32}", username):
                    return {"ok": False, "error": f"Проверь имя и публичный username контакта «{name or 'без имени'}». Username должен содержать 5–32 латинских символа, цифры или _."}
                name_key = _norm(name)
                if name_key in seen_names:
                    return {"ok": False, "error": f"Контакт «{name}» указан дважды."}
                seen_names.add(name_key)
                phrases = [name, *aliases_clean]
                for phrase in phrases:
                    phrase_key = _norm(phrase).lstrip("@")
                    if not phrase_key or len(phrase_key) > 80:
                        return {"ok": False, "error": f"Некорректное речевое обращение у контакта «{name}»."}
                    if phrase_key in seen_phrases:
                        return {"ok": False, "error": f"Речевое обращение «{phrase}» используется у нескольких контактов."}
                    seen_phrases.add(phrase_key)
                cleaned[name] = {"username": username, "aliases": aliases_clean}
            config["telegram_contacts"] = cleaned
            _atomic_json_write(path, config)
            running = self.process is not None and self.process.poll() is None
            self._add_event("system", text=f"Сохранены Telegram-ярлыки чатов: {len(cleaned)}.")
            return {"ok": True, "count": len(cleaned), "restart_required": running}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def browse_telegram_executable(self) -> dict[str, Any]:
        """Choose Telegram.exe (the desktop client) to link it with Helper."""
        try:
            result = webview.windows[0].create_file_dialog(
                webview.OPEN_DIALOG, allow_multiple=False,
                file_types=("Telegram (Telegram.exe)", "Программы (*.exe)", "Все файлы (*.*)"),
            )
            if not result:
                return {"ok": False, "cancelled": True}
            return {"ok": True, "path": str(Path(result[0]).resolve())}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def save_telegram_executable(self, path: str = "") -> dict[str, Any]:
        """Link Telegram Desktop: store it as the application «telegram», which Helper's Telegram commands use."""
        try:
            root = self._require_project()
            config_path = _helper_config_path(root)
            config = _safe_read_json(config_path, None)
            if not isinstance(config, dict):
                return {"ok": False, "error": "Не удалось прочитать настройки Helper из папки data\\helper."}
            raw = str(path or "").strip().strip('"')
            if not raw:
                return {"ok": False, "error": "Выбери файл Telegram.exe."}
            resolved = Path(os.path.expandvars(os.path.expanduser(raw))).resolve()
            if not resolved.is_file() or resolved.suffix.casefold() != ".exe":
                return {"ok": False, "error": "Нужен существующий файл Telegram.exe."}
            if resolved.name.casefold() != "telegram.exe":
                return {"ok": False, "error": "Выбранный файл называется не Telegram.exe. Укажи приложение Telegram Desktop."}
            apps = config.get("applications")
            if not isinstance(apps, dict):
                apps = {}
            for alias, _raw in _telegram_bound_entries(config):
                apps.pop(alias, None)
            apps["telegram"] = str(resolved)
            apps["телеграм"] = str(resolved)
            config["applications"] = apps
            names = config.get("application_display_names")
            if not isinstance(names, dict):
                names = {}
            names[str(resolved)] = "Telegram"
            config["application_display_names"] = names
            _atomic_json_write(config_path, config)
            running = self.process is not None and self.process.poll() is None
            self._add_event("system", text=f"Telegram привязан к Helper: {resolved}")
            return {"ok": True, "path": str(resolved), "restart_required": running}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def clear_telegram_executable(self) -> dict[str, Any]:
        """Unlink Telegram Desktop (only the «telegram» application entries are removed)."""
        try:
            root = self._require_project()
            config_path = _helper_config_path(root)
            config = _safe_read_json(config_path, None)
            if not isinstance(config, dict):
                return {"ok": False, "error": "Не удалось прочитать настройки Helper из папки data\\helper."}
            apps = config.get("applications")
            removed = 0
            if isinstance(apps, dict):
                for alias, _raw in _telegram_bound_entries(config):
                    apps.pop(alias, None)
                    removed += 1
            _atomic_json_write(config_path, config)
            running = self.process is not None and self.process.poll() is None
            self._add_event("system", text="Привязка Telegram к Helper снята.")
            return {"ok": True, "removed": removed, "restart_required": running}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def save_telegram_settings(
        self,
        open_timeout_seconds: Any,
        music_group_url: str,
        music_navigation_wait_seconds: Any,
    ) -> dict[str, Any]:
        """Save the Telegram chat-open timeout and music group/navigation settings."""
        try:
            root = self._require_project()
            config_path = _helper_config_path(root)
            config = _safe_read_json(config_path, None)
            if not isinstance(config, dict):
                return {"ok": False, "error": "Не удалось прочитать настройки Helper из папки data\\helper."}

            try:
                open_timeout = int(float(open_timeout_seconds))
            except (TypeError, ValueError):
                return {"ok": False, "error": "Время открытия Telegram должно быть числом от 2 до 30 секунд."}
            if not 2 <= open_timeout <= 30:
                return {"ok": False, "error": "Время открытия Telegram должно быть от 2 до 30 секунд."}

            try:
                navigation_wait = float(music_navigation_wait_seconds)
            except (TypeError, ValueError):
                return {"ok": False, "error": "Задержка перехода к музыкальной группе должна быть числом от 1 до 15 секунд."}
            if not 1 <= navigation_wait <= 15:
                return {"ok": False, "error": "Задержка перехода к музыкальной группе должна быть от 1 до 15 секунд."}

            url = str(music_group_url or "").strip()
            if url:
                parsed = urlsplit(url)
                if parsed.scheme.casefold() == "tg":
                    if not parsed.netloc and not parsed.path:
                        return {"ok": False, "error": "Проверь Telegram-ссылку tg://…"}
                elif parsed.scheme.casefold() in {"http", "https"} and (parsed.hostname or "").casefold() in {
                    "t.me", "www.t.me", "telegram.me", "www.telegram.me"
                } and parsed.path.strip("/"):
                    pass
                else:
                    return {"ok": False, "error": "Укажи ссылку Telegram вида https://t.me/… или tg://…"}

            config["telegram_open_timeout_seconds"] = open_timeout
            config["music_group_url"] = url
            config["music_group_navigation_wait_seconds"] = round(navigation_wait, 2)
            _atomic_json_write(config_path, config)
            running = self.process is not None and self.process.poll() is None
            self._add_event("system", text="Сохранены настройки Telegram: ссылка музыкальной группы и время ожидания.")
            return {"ok": True, "restart_required": running}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def delete_custom_protocol(self, protocol_id: str) -> dict[str, Any]:
        """Delete only a user-created protocol; built-in code-backed IDs are protected."""
        try:
            raw_id = str(protocol_id or "").strip()
            custom_id = raw_id.split(":", 1)[1] if raw_id.startswith("custom:") else raw_id
            if not custom_id or any(item.get("id") == custom_id for item in PROTOCOL_DEFINITIONS):
                return {"ok": False, "error": "Встроенные протоколы нельзя удалить. Их можно только отключить."}
            root = self._require_project()
            path = _helper_config_path(root)
            config = _safe_read_json(path, None)
            if not isinstance(config, dict):
                return {"ok": False, "error": "Не удалось прочитать настройки Helper из папки data\\helper."}
            items = config.get("custom_protocols", [])
            if not isinstance(items, list):
                items = []
            retained = [item for item in items if not (isinstance(item, dict) and str(item.get("id", "")) == custom_id)]
            if len(retained) == len(items):
                return {"ok": False, "error": "Пользовательский протокол не найден."}
            config["custom_protocols"] = retained
            toggles = config.get("protocols_enabled", {})
            if isinstance(toggles, dict):
                toggles.pop(f"custom:{custom_id}", None)
                config["protocols_enabled"] = toggles
            _atomic_json_write(path, config)
            running = self.process is not None and self.process.poll() is None
            self._add_event("system", text=f"Удалён пользовательский протокол: {custom_id}.")
            return {"ok": True, "restart_required": running, "count": len(retained)}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def save_custom_protocols(self, protocols: list[dict[str, Any]]) -> dict[str, Any]:
        """Persist user-authored protocols with a small, explicit safe step vocabulary."""
        try:
            root = self._require_project()
            path = _helper_config_path(root)
            config = _safe_read_json(path, None)
            if not isinstance(config, dict) or not isinstance(protocols, list):
                return {"ok": False, "error": "Не удалось прочитать настройки Helper из data\\helper или список протоколов."}
            allowed = {
                "launch_app", "launch_exe", "wait_confirmation", "delay", "click", "click_screen",
                "press_key", "wait_process", "wait_window", "close_window", "close_process",
                "terminate_process", "open_url",
            }
            cleaned: list[dict[str, Any]] = []
            ids: set[str] = set()
            triggers: set[str] = set()
            spoken_phrases: set[str] = set()
            for item in protocols:
                if not isinstance(item, dict):
                    continue
                protocol_id = str(item.get("id", "")).strip()
                name = str(item.get("name", "")).strip()
                trigger = _norm(item.get("trigger", ""))
                aliases = item.get("aliases", [])
                steps = item.get("steps", [])
                if isinstance(aliases, str): aliases = re.split(r"[\n,;]+", aliases)
                if not isinstance(aliases, list): aliases = []
                if not isinstance(steps, list): steps = []
                aliases_clean = list(dict.fromkeys(_norm(x) for x in aliases if _norm(x)))
                if any(len(alias) > 100 for alias in aliases_clean):
                    return {"ok": False, "error": f"В протоколе «{name or 'без названия'}» слишком длинное дополнительное обращение."}
                if not protocol_id or not re.fullmatch(r"[A-Za-z0-9_-]{3,64}", protocol_id):
                    return {"ok": False, "error": "У одного из пользовательских протоколов некорректный идентификатор."}
                if any(definition.get("id") == protocol_id for definition in PROTOCOL_DEFINITIONS):
                    return {"ok": False, "error": "Нельзя использовать ID встроенного протокола для пользовательского сценария."}
                if protocol_id in ids:
                    return {"ok": False, "error": f"Идентификатор протокола «{protocol_id}» повторяется."}
                ids.add(protocol_id)
                if not name or not trigger or len(name) > 80 or len(trigger) > 100:
                    return {"ok": False, "error": "Для каждого протокола нужны короткое название и голосовая команда."}
                phrase_set = {trigger, *aliases_clean}
                duplicates = phrase_set & spoken_phrases
                if duplicates:
                    duplicate = sorted(duplicates)[0]
                    return {"ok": False, "error": f"Голосовое обращение «{duplicate}» используется в нескольких протоколах."}
                spoken_phrases.update(phrase_set)
                triggers.add(trigger)
                if not steps or len(steps) > 40:
                    return {"ok": False, "error": f"Протокол «{name}» должен содержать от 1 до 40 блоков."}
                normalized_steps: list[dict[str, Any]] = []
                for step in steps:
                    if not isinstance(step, dict) or step.get("type") not in allowed:
                        return {"ok": False, "error": f"В протоколе «{name}» найден неизвестный блок."}
                    kind = str(step["type"])
                    clean: dict[str, Any] = {"type": kind}
                    if kind == "launch_app":
                        app_alias = str(step.get("app_alias", "")).strip()
                        app_map = config.get("applications", {})
                        canonical_alias = next((str(key) for key in app_map if _norm(key) == _norm(app_alias)), None) if isinstance(app_map, dict) else None
                        xampp_alias = _norm(app_alias) in {_norm("xampp"), _norm("панель xampp")} and bool(str(config.get("xampp_control_panel_path", "") or "").strip())
                        if not app_alias or (canonical_alias is None and not xampp_alias):
                            return {"ok": False, "error": f"В протоколе «{name}»: приложение блока запуска не найдено в разделе «Приложения»."}
                        clean["app_alias"] = canonical_alias or "xampp"
                    elif kind == "wait_confirmation":
                        clean["prompt"] = str(step.get("prompt", "Когда можно продолжать, скажи «Продолжай»."))[:300]
                    elif kind == "delay":
                        try: seconds = float(step.get("seconds", 1))
                        except (TypeError, ValueError): seconds = -1
                        if not 0 <= seconds <= 300: return {"ok": False, "error": f"В протоколе «{name}»: пауза должна быть от 0 до 300 секунд."}
                        clean["seconds"] = round(seconds, 2)
                    elif kind == "launch_exe":
                        raw_path = str(step.get("path", "")).strip().strip('"')
                        if not raw_path or len(raw_path) > 1024 or Path(raw_path).suffix.casefold() not in {".exe", ".lnk"}:
                            return {"ok": False, "error": f"В протоколе «{name}» укажи путь к EXE или ярлыку .lnk."}
                        clean.update({"path": raw_path, "window_title": str(step.get("window_title", ""))[:120]})
                    elif kind == "click":
                        calibration_id = str(step.get("calibration_id", "")).strip()
                        button_calibrations = config.get("button_calibrations", {})
                        if not calibration_id or not isinstance(button_calibrations, dict) or calibration_id not in button_calibrations:
                            return {"ok": False, "error": f"В протоколе «{name}»: блок нажатия ещё не откалиброван."}
                        try:
                            count = int(step.get("click_count", 1)); interval = int(step.get("click_interval_ms", 120))
                        except (TypeError, ValueError):
                            count, interval = 0, -1
                        if not 1 <= count <= 100 or not 0 <= interval <= 5000:
                            return {"ok": False, "error": "Количество кликов должно быть 1–100, интервал — 0–5000 мс."}
                        clean.update({"calibration_id": calibration_id, "click_count": count, "click_interval_ms": interval, "label": str(step.get("label", "Кнопка"))[:80]})
                        for condition_key in ("only_if_process_absent", "only_if_process_running"):
                            values = step.get(condition_key, [])
                            if isinstance(values, str): values = re.split(r"[,;]+", values)
                            if not isinstance(values, list): values = []
                            cleaned_names = [Path(str(x).strip()).name for x in values if str(x).strip()]
                            if any(not re.fullmatch(r"[A-Za-z0-9_.-]+\.exe", x, re.I) for x in cleaned_names):
                                return {"ok": False, "error": "Условия клика должны содержать имена процессов вида program.exe."}
                            if cleaned_names: clean[condition_key] = cleaned_names
                    elif kind == "click_screen":
                        try:
                            x, y = int(step.get("x")), int(step.get("y"))
                            screen_size = [int(x) for x in step.get("screen_size", [])]
                            count = int(step.get("click_count", 1)); interval = int(step.get("click_interval_ms", 120))
                        except (TypeError, ValueError):
                            return {"ok": False, "error": "Экранный клик содержит некорректные координаты или параметры."}
                        window_title = str(step.get("window_title", "")).strip()
                        if not window_title:
                            return {"ok": False, "error": "Для экранного клика обязательно укажи часть заголовка активного окна."}
                        if len(screen_size) != 2 or not (1 <= screen_size[0] <= 20000 and 1 <= screen_size[1] <= 20000) or not (0 <= x < screen_size[0] and 0 <= y < screen_size[1]):
                            return {"ok": False, "error": "Координата экранного клика должна находиться внутри сохранённого разрешения."}
                        if not 1 <= count <= 100 or not 0 <= interval <= 5000:
                            return {"ok": False, "error": "Количество кликов должно быть 1–100, интервал — 0–5000 мс."}
                        clean.update({"x": x, "y": y, "screen_size": screen_size, "window_title": str(step.get("window_title", ""))[:120], "click_count": count, "click_interval_ms": interval})
                    elif kind == "press_key":
                        raw_key = str(step.get("key", "")).strip().casefold()
                        key_parts = [part.strip().replace(" ", "_").replace("control", "ctrl").replace("windows", "win") for part in raw_key.split("+")]
                        modifiers = {"ctrl", "alt", "shift", "win"}
                        known = {"enter", "return", "esc", "escape", "tab", "space", "backspace", "delete", "insert", "home", "end", "pageup", "pagedown", "up", "down", "left", "right", "shift", "ctrl", "alt", "win", "capslock", "numlock", "scrolllock", "printscreen", "pause", "volumeup", "volumedown", "volumemute"}
                        def supported_key(part: str) -> bool:
                            return bool(part and (part in known or re.fullmatch(r"f([1-9]|1[0-9]|2[0-4])", part) or re.fullmatch(r"[a-z0-9]", part)))
                        valid_combo = (len(key_parts) > 1 and len(key_parts) <= 4 and len(set(key_parts)) == len(key_parts)
                                       and all(part in modifiers for part in key_parts[:-1]) and key_parts[-1] not in modifiers
                                       and all(supported_key(part) for part in key_parts))
                        valid_single = len(key_parts) == 1 and supported_key(key_parts[0])
                        if not (valid_single or valid_combo):
                            return {"ok": False, "error": f"Клавиша или сочетание «{raw_key}» не поддерживается. Используй формат Ctrl+Shift+S."}
                        key = "+".join(key_parts)
                        try: count = int(step.get("count", 1)); interval = int(step.get("interval_ms", 80))
                        except (TypeError, ValueError): count, interval = 0, -1
                        if not 1 <= count <= 1000 or not 0 <= interval <= 2000:
                            return {"ok": False, "error": "Количество нажатий должно быть 1–1000, интервал — 0–2000 мс."}
                        clean.update({"key": key, "count": count, "interval_ms": interval})
                    elif kind in {"wait_process", "close_process", "terminate_process"}:
                        names = step.get("process_names", [])
                        if isinstance(names, str): names = re.split(r"[,;]+", names)
                        if not isinstance(names, list): names = []
                        cleaned_names = [Path(str(x).strip()).name for x in names if str(x).strip()]
                        if not cleaned_names or any(not re.fullmatch(r"[A-Za-z0-9_.-]+\.exe", x, re.I) for x in cleaned_names):
                            return {"ok": False, "error": f"В блоке «{kind}» укажи имена процессов вида program.exe."}
                        try: timeout = float(step.get("timeout", 30))
                        except (TypeError, ValueError): timeout = -1
                        if not 0 <= timeout <= 300:
                            return {"ok": False, "error": "Время ожидания процесса должно быть 0–300 секунд."}
                        clean.update({"process_names": cleaned_names, "timeout": timeout})
                        if kind == "wait_process":
                            process_state = str(step.get("state", "running"))
                            if process_state not in {"running", "stopped"}: process_state = "running"
                            clean["state"] = process_state
                    elif kind in {"wait_window", "close_window"}:
                        title = str(step.get("title", "")).strip()
                        if not title or len(title) > 120:
                            return {"ok": False, "error": f"В блоке «{kind}» укажи часть заголовка окна (до 120 символов)."}
                        clean["title"] = title
                        if kind == "wait_window":
                            try: timeout = float(step.get("timeout", 30))
                            except (TypeError, ValueError): timeout = -1
                            if not 0 <= timeout <= 300:
                                return {"ok": False, "error": "Время ожидания окна должно быть 0–300 секунд."}
                            window_state = str(step.get("state", "open"))
                            clean.update({"state": window_state if window_state in {"open", "closed"} else "open", "timeout": timeout})
                    elif kind == "open_url":
                        url = str(step.get("url", "")).strip()
                        if not re.match(r"^https?://", url, re.I) or len(url) > 2048:
                            return {"ok": False, "error": f"В блоке «Открыть сайт» протокола «{name}» укажи URL http:// или https://."}
                        browser_id = str(step.get("browser_id", "default") or "default")
                        profiles = config.get("browser_profiles", [])
                        profile_ids = {str(x.get("id", "")) for x in profiles if isinstance(x, dict)} if isinstance(profiles, list) else set()
                        if browser_id != "default" and browser_id not in profile_ids:
                            return {"ok": False, "error": "Выбранный браузер отсутствует в настройках Atroba."}
                        clean.update({"url": url, "browser_id": browser_id})
                    normalized_steps.append(clean)
                cleaned.append({"id": protocol_id, "name": name, "description": str(item.get("description", ""))[:250], "trigger": trigger, "aliases": aliases_clean, "steps": normalized_steps, "enabled": item.get("enabled", True) is not False})
            config["custom_protocols"] = cleaned
            _atomic_json_write(path, config)
            running = self.process is not None and self.process.poll() is None
            self._add_event("system", text=f"Сохранены пользовательские протоколы: {len(cleaned)}.")
            return {"ok": True, "count": len(cleaned), "restart_required": running}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def start_button_calibration(self, label: str) -> dict[str, Any]:
        """Start a compact F8 capture dialog for one button inside the chosen application window."""
        try:
            root = self._require_project()
            if os.name != "nt":
                return {"ok": False, "error": "Калибровка кнопок доступна только в Windows."}
            label = str(label).strip()
            if not label or len(label) > 80:
                return {"ok": False, "error": "Укажи название кнопки длиной до 80 символов."}
            calibration_id = uuid.uuid4().hex[:12]
            output = root / "modules" / "helper" / "calibrations" / f".button-{calibration_id}.json"
            script = root / "modules" / "helper" / "calibrations" / "general_button_calibrate.py"
            if not script.is_file():
                return {"ok": False, "error": "Не найден modules/helper/calibrations/general_button_calibrate.py."}
            python = _helper_python(root, True) or Path(sys.executable)
            process = subprocess.Popen([str(python), str(script), label, str(output)], cwd=str(root), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            self.calibration_jobs[calibration_id] = {"process": process, "output": output, "label": label, "created": time.time()}
            self._add_event("system", text=f"Запущена калибровка кнопки «{label}». Переключись в нужное приложение, наведи курсор и нажми F8.")
            return {"ok": True, "calibration_id": calibration_id}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def get_button_calibration_status(self, calibration_id: str) -> dict[str, Any]:
        job = self.calibration_jobs.get(str(calibration_id))
        if not job:
            return {"ok": False, "done": True, "error": "Сеанс калибровки не найден."}
        process = job["process"]
        if process.poll() is None:
            return {"ok": True, "done": False}
        output: Path = job["output"]
        self.calibration_jobs.pop(str(calibration_id), None)
        if not output.is_file():
            return {"ok": False, "done": True, "cancelled": process.returncode != 0, "error": "Калибровка отменена или не удалось получить точку. Нажми «Калибровать» и повтори."}
        try:
            data = _safe_read_json(output, None)
            output.unlink(missing_ok=True)
            if not isinstance(data, dict) or not data.get("point"):
                return {"ok": False, "done": True, "error": "Файл калибровки имеет неверный формат."}
            config_path = _helper_config_path(self._require_project())
            config = _safe_read_json(config_path, None)
            if not isinstance(config, dict): return {"ok": False, "done": True, "error": "Не удалось обновить настройки Helper в data\\helper."}
            calibrations = config.get("button_calibrations", {})
            if not isinstance(calibrations, dict): calibrations = {}
            calibrations[str(calibration_id)] = data
            config["button_calibrations"] = calibrations
            _atomic_json_write(config_path, config)
            self._add_event("system", text=f"Кнопка «{data.get('label', job['label'])}» откалибрована и сохранена.")
            return {"ok": True, "done": True, "calibration": {"id": str(calibration_id), "label": str(data.get("label", job["label"])), "window_title": str(data.get("window_title", ""))}}
        except Exception as exc:
            return {"ok": False, "done": True, "error": str(exc)}

    def delete_button_calibration(self, calibration_id: str) -> dict[str, Any]:
        """Delete an unused generic button calibration without breaking saved protocols."""
        try:
            calibration_id = str(calibration_id).strip()
            if not calibration_id:
                return {"ok": False, "error": "Не указан идентификатор калибровки."}
            root = self._require_project()
            config_path = _helper_config_path(root)
            config = _safe_read_json(config_path, None)
            if not isinstance(config, dict):
                return {"ok": False, "error": "Не удалось прочитать настройки Helper из папки data\\helper."}
            calibrations = config.get("button_calibrations", {})
            if not isinstance(calibrations, dict) or calibration_id not in calibrations:
                return {"ok": False, "error": "Эта калибровка уже удалена или не найдена."}

            used_by: list[str] = []
            protocols = config.get("custom_protocols", [])
            if isinstance(protocols, list):
                for protocol in protocols:
                    if not isinstance(protocol, dict):
                        continue
                    steps = protocol.get("steps", [])
                    if not isinstance(steps, list):
                        continue
                    if any(
                        isinstance(step, dict)
                        and step.get("type") == "click"
                        and str(step.get("calibration_id", "")) == calibration_id
                        for step in steps
                    ):
                        used_by.append(str(protocol.get("name") or protocol.get("trigger") or "Без названия"))
            if used_by:
                names = " и ".join(used_by[:4])
                return {
                    "ok": False,
                    "error": f"Калибровка используется в протоколе: {names}. Сначала замени её или удали соответствующий блок в протоколе."
                }

            del calibrations[calibration_id]
            config["button_calibrations"] = calibrations
            _atomic_json_write(config_path, config)
            self._add_event("system", text=f"Удалена калибровка кнопки: {calibration_id}.")
            return {"ok": True, "deleted": calibration_id}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def run_builtin_calibration(self, kind: str) -> dict[str, Any]:
        """Launch the existing, project-owned calibration workflow in a visible console."""
        try:
            root = self._require_project()
            scripts = {"nvidia": "nvidia_gui_calibrate.py", "riot": "riot_gui_calibrate.py", "xampp": "xampp_gui_calibrate.py", "music": "music_gui_calibrate.py"}
            filename = scripts.get(str(kind))
            if not filename:
                return {"ok": False, "error": "Неизвестный тип калибровки."}
            script = root / "modules" / "helper" / "calibrations" / filename
            if not script.is_file(): return {"ok": False, "error": f"Не найден файл {script.name}."}
            python = _helper_python(root) or Path(sys.executable)
            flags = getattr(subprocess, "CREATE_NEW_CONSOLE", 0)
            subprocess.Popen([str(python), str(script)], cwd=str(root), creationflags=flags)
            self._add_event("system", text=f"Открыта калибровка {kind.upper()} в отдельном окне. Следуй инструкциям в нём.")
            return {"ok": True}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def save_file_types(self, file_types: list[dict[str, Any]]) -> dict[str, Any]:
        """Save spoken file-type prefixes and their extension filters."""
        try:
            root = self._require_project()
            config_path = _helper_config_path(root)
            config = _safe_read_json(config_path, None)
            if not isinstance(config, dict):
                return {"ok": False, "error": "Не удалось прочитать настройки Helper из папки data\\helper."}
            if not isinstance(file_types, list):
                return {"ok": False, "error": "Список типов файлов имеет неверный формат."}
            blocked = {".exe", ".com", ".bat", ".cmd", ".ps1", ".psm1", ".vbs", ".js", ".msi", ".msp", ".scr", ".hta", ".reg", ".lnk"}
            cleaned: list[dict[str, Any]] = []
            seen_phrases: set[str] = set()
            for item in file_types:
                if not isinstance(item, dict):
                    continue
                name = str(item.get("name", "")).strip()
                phrases_raw = item.get("phrases", [])
                extensions_raw = item.get("extensions", [])
                if isinstance(phrases_raw, str): phrases_raw = re.split(r"[\n,;]+", phrases_raw)
                if isinstance(extensions_raw, str): extensions_raw = re.split(r"[\n,;]+", extensions_raw)
                if not isinstance(phrases_raw, list): phrases_raw = []
                if not isinstance(extensions_raw, list): extensions_raw = []
                phrases = list(dict.fromkeys(_norm(x) for x in phrases_raw if _norm(x)))
                extensions: list[str] = []
                for raw_ext in extensions_raw:
                    ext = str(raw_ext).strip().lower()
                    if not ext:
                        continue
                    if not ext.startswith("."):
                        ext = "." + ext
                    if not re.fullmatch(r"\.[a-z0-9]{1,12}", ext):
                        return {"ok": False, "error": f"Некорректное расширение «{ext}». Используй формат .pdf или .dwg."}
                    if ext in blocked:
                        return {"ok": False, "error": f"Расширение {ext} запрещено для голосового открытия."}
                    if ext not in extensions:
                        extensions.append(ext)
                if not name or not phrases:
                    return {"ok": False, "error": "У каждого типа файла должны быть название и хотя бы одна речевая фраза."}
                if len(name) > 100 or any(len(x) > 80 for x in phrases):
                    return {"ok": False, "error": f"Название или речевая фраза типа «{name[:50]}» слишком длинные."}
                for phrase in phrases:
                    if phrase in seen_phrases:
                        return {"ok": False, "error": f"Речевая фраза «{phrase}» повторяется в нескольких типах файлов."}
                    seen_phrases.add(phrase)
                cleaned.append({"name": name, "phrases": phrases, "extensions": extensions})
            config["file_types"] = cleaned
            _atomic_json_write(config_path, config)
            self._add_event("system", text=f"Сохранены типы файлов для голосового поиска: {len(cleaned)}.")
            running = self.process is not None and self.process.poll() is None
            return {"ok": True, "count": len(cleaned), "restart_required": running}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}


    def _weather_paths(self) -> tuple[Path, Path]:
        root = self._require_project()
        weather_dir = root / "data" / "weather"
        legacy_dir = root / "data" / "podokonnik"
        # One-time compatibility migration for projects updated from the old module name.
        if not weather_dir.exists() and legacy_dir.is_dir():
            weather_dir.parent.mkdir(parents=True, exist_ok=True)
            try:
                legacy_dir.rename(weather_dir)
            except OSError:
                shutil.copytree(legacy_dir, weather_dir, dirs_exist_ok=True)
        return weather_dir / "settings.json", weather_dir

    @staticmethod
    def _weather_defaults() -> dict[str, Any]:
        return {
            "effects": True, "seasonMode": 4, "season": 0, "intensity": 50,
            "wind": 50, "windPower": 0, "windAngle": 0, "rain": 1, "interact": True, "caps": True,
            "grass": True, "capsTaskbar": True, "snowmen": True, "dozer": True,
            "dozerEvery": 0, "critters": True, "fireflies": 1,
            "hideFullscreen": True, "hideMaximized": False, "holiday": 1,
            "countdown": True, "lang": 0, "fps": 30, "light": False,
            "battery": 0, "cursorTrail": 0, "cursorSeason": False,
            "cursorSize": 1,
            "customHoliday": {"day": 0, "month": 0, "fx": 0, "text": ""},
        }

    def _weather_settings(self) -> dict[str, Any]:
        path, _ = self._weather_paths()
        settings = _safe_read_json(path, {})
        result = self._weather_defaults()
        if isinstance(settings, dict):
            for key in result:
                if key in settings:
                    result[key] = settings[key]
        if not isinstance(result.get("customHoliday"), dict):
            result["customHoliday"] = self._weather_defaults()["customHoliday"]
        return result

    def _weather_city_from_config(self) -> str:
        root = self._require_project()
        config = _safe_read_json(_helper_config_path(root), {})
        weather = config.get("weather", {}) if isinstance(config, dict) else {}
        return str(weather.get("city", "") or "").strip() if isinstance(weather, dict) else ""

    def _weather_enabled(self) -> bool:
        return self._modules_enabled().get("weather", True)

    def _require_weather_enabled(self) -> None:
        if not self._weather_enabled():
            raise RuntimeError("Модуль Weather отключён в главном меню Atroba.")

    def _weather_get_engine(self):
        self._require_weather_enabled()
        from modules.weather import WeatherNativeEngine
        root = self._require_project()
        with self._weather_lock:
            if self._weather_engine is None or self._weather_engine_root != root:
                if self._weather_engine is not None:
                    try:
                        self._weather_engine.stop()
                    except Exception:
                        pass
                self._weather_engine = WeatherNativeEngine(root, RESOURCE_DIR)
                self._weather_engine_root = root
                self._weather_last_city = None
            return self._weather_engine

    def weather_start(self) -> dict[str, Any]:
        try:
            # Keep the same lock for the whole start sequence. If the user disables
            # Weather concurrently, stop_weather waits and stops the just-started engine.
            with self._weather_lock:
                self._require_weather_enabled()
                _, data_dir = self._weather_paths()
                engine = self._weather_get_engine()
                engine.start(data_dir)
                self._require_weather_enabled()
                settings = self._weather_settings()
                city = self._weather_city_from_config()
                settings["weatherCity"] = city
                if not engine.apply(settings):
                    error = engine.last_error() or "Движок запущен, но не принял настройки."
                    engine.stop()
                    raise RuntimeError(error)
                self._weather_last_city = city
                return {
                    "ok": True, "enabled": True, "running": engine.status() == 2,
                    "status": engine.status(), "city": city,
                    "weatherText": engine.weather_text(),
                    "message": "Weather запущен.",
                }
        except Exception as exc:
            return {"ok": False, "enabled": self._weather_enabled(), "running": False, "status": -1, "error": str(exc)}

    def weather_get_state(self) -> dict[str, Any]:
        try:
            settings = self._weather_settings()
            city = self._weather_city_from_config()
            settings["weatherCity"] = city
            with self._weather_lock:
                if not self._weather_enabled():
                    return {
                        "ok": True, "enabled": False, "running": False, "status": 0,
                        "city": city, "weatherText": "", "lastError": "",
                        "settings": settings,
                    }
                # Do not create/load the native DLL just to poll state. An instance exists
                # only after Weather was explicitly opened by the user.
                engine = self._weather_engine
                if engine is None or self._weather_engine_root != self._require_project():
                    return {
                        "ok": True, "enabled": True, "running": False, "status": 0,
                        "city": city, "weatherText": "", "lastError": "",
                        "settings": settings,
                    }
                status = engine.status()
                if status == 2 and city != self._weather_last_city:
                    live_settings = dict(settings)
                    live_settings["weatherCity"] = city
                    engine.apply(live_settings)
                    self._weather_last_city = city
                return {
                    "ok": True, "enabled": True, "running": status == 2, "status": status,
                    "city": city, "weatherText": engine.weather_text(),
                    "lastError": engine.last_error(), "settings": settings,
                }
        except Exception as exc:
            return {
                "ok": False, "enabled": self._weather_enabled(), "running": False, "status": -1,
                "city": "", "weatherText": "", "error": str(exc),
                "settings": self._weather_defaults(),
            }

    def weather_apply_settings(self, payload: dict[str, Any]) -> dict[str, Any]:
        try:
            with self._weather_lock:
                self._require_weather_enabled()
                if not isinstance(payload, dict):
                    return {"ok": False, "error": "Настройки Weather имеют неверный формат."}
                settings = self._weather_settings()
                defaults = self._weather_defaults()
                for key in defaults:
                    if key in payload:
                        settings[key] = payload[key]
                custom = settings.get("customHoliday")
                if not isinstance(custom, dict):
                    custom = defaults["customHoliday"].copy()
                clean_custom = defaults["customHoliday"].copy()
                for key in clean_custom:
                    if key in custom:
                        clean_custom[key] = custom[key]
                settings["customHoliday"] = clean_custom
                settings["seasonMode"] = max(0, min(4, int(settings.get("seasonMode", 4))))
                settings["season"] = max(0, min(3, int(settings.get("season", 0))))
                settings["intensity"] = max(0, min(100, int(settings.get("intensity", 50))))
                settings["wind"] = max(0, min(100, int(settings.get("wind", 50))))
                settings["windPower"] = max(0, min(100, int(settings.get("windPower", 0))))
                settings["windAngle"] = int(settings.get("windAngle", 0)) % 360
                settings["rain"] = max(0, min(2, int(settings.get("rain", 1))))
                settings["fireflies"] = max(0, min(2, int(settings.get("fireflies", 1))))
                settings["holiday"] = max(0, min(10, int(settings.get("holiday", 1))))
                settings["fps"] = max(0, min(60, int(settings.get("fps", 30))))
                settings["battery"] = max(0, min(2, int(settings.get("battery", 0))))
                settings["cursorTrail"] = max(0, min(4, int(settings.get("cursorTrail", 0))))
                settings["cursorSize"] = max(1, min(15, int(settings.get("cursorSize", 1))))
                path, _ = self._weather_paths()
                _atomic_json_write(path, settings)
                city = self._weather_city_from_config()
                engine = self._weather_engine
                if engine is not None and engine.status() == 2:
                    native_settings = dict(settings)
                    native_settings["weatherCity"] = city
                    if not engine.apply(native_settings):
                        return {"ok": False, "error": engine.last_error() or "Движок не принял настройки."}
                self._weather_last_city = city
                result = {"ok": True, "settings": settings, "city": city}
                if engine is not None:
                    warning = engine.stale_warning()
                    if warning:
                        result["warning"] = warning
                return result
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def weather_action(self, action: str) -> dict[str, Any]:
        try:
            with self._weather_lock:
                self._require_weather_enabled()
                allowed = {"toggle", "nextSeason", "shake", "dozer", "fireworks", "enableEffects", "disableEffects"}
                if action not in allowed:
                    return {"ok": False, "error": "Неизвестное действие Weather."}
                engine = self._weather_engine
                if engine is None or engine.status() != 2:
                    started = self.weather_start()
                    if not started.get("ok"):
                        return {"ok": False, "error": started.get("error") or "Не удалось запустить Weather."}
                    engine = self._weather_engine
                if engine is None or engine.status() != 2:
                    return {"ok": False, "error": "Weather не подтвердил запуск движка."}
                if action in {"enableEffects", "disableEffects"}:
                    settings = self._weather_settings()
                    target_enabled = action == "enableEffects"
                    current_enabled = bool(settings.get("effects", True))
                    if current_enabled == target_enabled:
                        state_text = "включены" if target_enabled else "выключены"
                        return {"ok": True, "message": f"Погодные эффекты уже {state_text}."}
                    settings["effects"] = target_enabled
                    path, _ = self._weather_paths()
                    _atomic_json_write(path, settings)
                    native_settings = dict(settings)
                    native_settings["weatherCity"] = self._weather_city_from_config()
                    if not engine.apply(native_settings):
                        verb = "включить" if target_enabled else "выключить"
                        return {"ok": False, "error": engine.last_error() or f"Не удалось {verb} погодные эффекты."}
                    state_text = "включены" if target_enabled else "выключены"
                    return {"ok": True, "message": f"Погодные эффекты {state_text}."}
                if action == "nextSeason":
                    settings = self._weather_settings()
                    next_season = (engine.season() + 1) % 4
                    settings["seasonMode"] = next_season
                    settings["season"] = next_season
                    path, _ = self._weather_paths()
                    _atomic_json_write(path, settings)
                    native_settings = dict(settings)
                    native_settings["weatherCity"] = self._weather_city_from_config()
                    if not engine.apply(native_settings):
                        return {"ok": False, "error": engine.last_error() or "Не удалось переключить сезон."}
                    return {"ok": True, "season": next_season}
                if not engine.action(action):
                    return {"ok": False, "error": "Движок не принял действие."}
                return {"ok": True}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def stop_weather(self) -> dict[str, Any]:
        try:
            with self._weather_lock:
                engine = self._weather_engine
                if engine is not None:
                    engine.stop()
                    status = engine.status()
                    if status != 0:
                        raise RuntimeError(
                            "Weather не подтвердил полную остановку движка "
                            f"(код состояния {status}). Модуль оставлен включённым для безопасности."
                        )
                self._weather_engine = None
                self._weather_engine_root = None
                self._weather_last_city = None
                # Dropping the last ctypes wrapper reference releases the DLL handle
                # after its native worker/window has been stopped.
                del engine
            return {"ok": True}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def save_weather_city(self, city: str) -> dict[str, Any]:
        """Persist the shared helper/Weather city without creating the native engine."""
        try:
            root = self._require_project()
            value = str(city or "").strip()
            if not value:
                return {"ok": False, "error": "Укажи название города."}
            if len(value) > 120 or any(ord(ch) < 32 for ch in value):
                return {"ok": False, "error": "Название города слишком длинное или содержит недопустимые символы."}
            config_path = _helper_config_path(root)
            config = _safe_read_json(config_path, None)
            if not isinstance(config, dict):
                return {"ok": False, "error": "Не удалось прочитать настройки Helper из папки data\\helper."}
            weather = config.get("weather", {})
            if not isinstance(weather, dict):
                weather = {}
            unchanged = str(weather.get("city", "")).strip() == value
            if not unchanged:
                weather["city"] = value
                config["weather"] = weather
                _atomic_json_write(config_path, config)
                self._add_event("system", text=f"Город для прогноза погоды сохранён: {value}.")
            # Update only an already loaded and running engine. Saving a city must
            # never load the DLL when Weather is disabled or has not been opened.
            with self._weather_lock:
                engine = self._weather_engine if self._weather_enabled() else None
                if engine is not None and engine.status() == 2:
                    settings = self._weather_settings()
                    settings["weatherCity"] = value
                    engine.apply(settings)
                    self._weather_last_city = value
            running = self.process is not None and self.process.poll() is None
            return {"ok": True, "city": value, "restart_required": running, "unchanged": unchanged}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    @staticmethod
    def _voice_test_normalize(value: str) -> str:
        return re.sub(r"\s+", " ", re.sub(r"[^\w\s]+", " ", _norm(value))).strip()

    @classmethod
    def _voice_test_template_matches(cls, template: str, phrase: str) -> bool:
        # Keep {placeholders} intact while normalizing the static text around them.
        # Running the ordinary phrase normalizer first would erase the braces and
        # turn a placeholder such as {название приложения} into literal text.
        normalized_template = str(template or "").lower().replace("ё", "е")
        normalized_template = re.sub(r"[^\w{}\s]+", " ", normalized_template)
        normalized_template = re.sub(r"\s+", " ", normalized_template).strip()
        normalized_phrase = cls._voice_test_normalize(phrase)
        if not normalized_template or not normalized_phrase:
            return False
        pieces = re.split(r"(\{[^{}]+\})", normalized_template)
        pattern = "^" + "".join(
            r".+?" if piece.startswith("{") and piece.endswith("}") else re.escape(piece)
            for piece in pieces
        ) + "$"
        try:
            return re.fullmatch(pattern, normalized_phrase, flags=re.IGNORECASE) is not None
        except re.error:
            return False

    def match_voice_test_phrase(self, phrase: str) -> dict[str, Any]:
        """Compare a Vosk transcript to the current phrase/pattern catalogue without executing it."""
        try:
            raw_phrase = str(phrase or "").strip()
            normalized = self._voice_test_normalize(raw_phrase)
            if not normalized:
                return {"ok": True, "transcript": raw_phrase, "command_text": "", "activation_word": "", "matches": []}
            config = self._get_config()
            voice_pack = str(config.get("voice_pack", "Jarvis"))
            profile = (config.get("voice_profiles") or {}).get(voice_pack, {}) if isinstance(config.get("voice_profiles"), dict) else {}
            wake_words = profile.get("wake_words", []) if isinstance(profile, dict) else []
            if not wake_words:
                wake_words = ["джарвис", "жарвис", "джарвес"] if voice_pack.lower() != "eva" else ["ева"]
            activation_word = ""
            command_text = normalized
            for word in sorted((self._voice_test_normalize(str(x)) for x in wake_words if str(x).strip()), key=len, reverse=True):
                if word and (normalized == word or normalized.startswith(word + " ")):
                    activation_word = word
                    command_text = normalized[len(word):].strip()
                    break

            reference = self._load_reference()
            hidden_test_groups = {"wake_only", "wake_plus_command", "choose_followup", "command_sequence", "open_file_scope", "change_voice", "shutdown"}
            groups = [
                item for item in reference.get("command_groups", [])
                if isinstance(item, dict)
                and str(item.get("id", "")) not in hidden_test_groups
                and str(item.get("id", "")) not in LEGACY_PROTOCOL_COMMAND_IDS
            ]
            alias_payload = self._get_alias_payload()
            aliases = [item for item in alias_payload.get("aliases", []) if isinstance(item, dict) and item.get("enabled", True)]
            app_config = config.get("applications", {})
            app_names = {
                self._voice_test_normalize(str(name))
                for name in (app_config.keys() if isinstance(app_config, dict) else [])
                if str(name).strip()
            }
            folder_names: set[str] = set()
            raw_folders = config.get("folders", [])
            if isinstance(raw_folders, list):
                for folder in raw_folders:
                    if not isinstance(folder, dict):
                        continue
                    for value in [folder.get("name", ""), *(folder.get("aliases", []) if isinstance(folder.get("aliases", []), list) else [])]:
                        normalized_value = self._voice_test_normalize(str(value))
                        if normalized_value:
                            folder_names.add(normalized_value)
            matches: list[dict[str, Any]] = []

            for group in groups:
                group_id = str(group.get("id", ""))
                title = str(group.get("title", group_id or "Команда"))
                category = str(group.get("category", "other"))
                description = str(group.get("does", ""))
                found_by = ""
                matched_template = ""
                for phrase_item in group.get("phrases", []):
                    if self._voice_test_normalize(str(phrase_item)) == command_text:
                        found_by, matched_template = "точная фраза", str(phrase_item)
                        break
                if not found_by:
                    for template in group.get("patterns", []):
                        if self._voice_test_template_matches(str(template), command_text):
                            found_by, matched_template = "шаблон команды", str(template)
                            break
                if not found_by:
                    for alias in aliases:
                        if str(alias.get("group_id", "")) != group_id:
                            continue
                        alias_phrase = self._voice_test_normalize(str(alias.get("phrase", "")))
                        mode = str(alias.get("mode", "prefix"))
                        if alias_phrase and ((mode == "exact" and command_text == alias_phrase) or (mode == "prefix" and (command_text == alias_phrase or command_text.startswith(alias_phrase + " ")))):
                            found_by, matched_template = "пользовательский вариант", str(alias.get("phrase", ""))
                            break
                # These command families contain generic placeholders. Validate the
                # spoken target against helper' actual configured aliases to avoid
                # reporting e.g. an application launch as a folder-open command.
                if found_by and group_id == "open_app":
                    custom_match = found_by == "пользовательский вариант"
                    if not custom_match:
                        matched_app = any(
                            command_text == prefix + name
                            for prefix in ("открой ", "открой мне ", "запусти ", "включи ")
                            for name in app_names
                        )
                        if not matched_app:
                            for alias in aliases:
                                if str(alias.get("group_id", "")) != group_id:
                                    continue
                                alias_phrase = self._voice_test_normalize(str(alias.get("phrase", "")))
                                mode = str(alias.get("mode", "prefix"))
                                if alias_phrase and ((mode == "exact" and command_text == alias_phrase) or (mode == "prefix" and (command_text == alias_phrase or command_text.startswith(alias_phrase + " ")))):
                                    found_by, matched_template = "пользовательский вариант", str(alias.get("phrase", ""))
                                    break
                            else:
                                found_by = ""
                elif found_by and group_id == "open_folder":
                    custom_match = found_by == "пользовательский вариант"
                    if not custom_match:
                        folder_suffix = ""
                        for prefix in ("открой мне папку ", "открой папку ", "открой мне ", "открой "):
                            if command_text.startswith(prefix):
                                folder_suffix = command_text[len(prefix):].strip()
                                break
                        if folder_suffix not in folder_names:
                            for alias in aliases:
                                if str(alias.get("group_id", "")) != group_id:
                                    continue
                                alias_phrase = self._voice_test_normalize(str(alias.get("phrase", "")))
                                mode = str(alias.get("mode", "prefix"))
                                if alias_phrase and ((mode == "exact" and command_text == alias_phrase) or (mode == "prefix" and (command_text == alias_phrase or command_text.startswith(alias_phrase + " ")))):
                                    found_by, matched_template = "пользовательский вариант", str(alias.get("phrase", ""))
                                    break
                            else:
                                found_by = ""
                if found_by:
                    matches.append({
                        "group_id": group_id, "title": title, "category": category,
                        "description": description, "matched_by": found_by,
                        "template": matched_template,
                    })
            # User-authored protocols are the source of truth for custom workflows.
            # Keep the diagnostic voice test in sync with the same exact phrase matching
            # used by Helper at runtime, including the optional "протокол" prefix.
            custom_protocols = config.get("custom_protocols", [])
            if isinstance(custom_protocols, list):
                for protocol in custom_protocols:
                    if not isinstance(protocol, dict):
                        continue
                    protocol_id = str(protocol.get("id", "")).strip()
                    if not protocol_id:
                        continue
                    protocol_phrases = [protocol.get("trigger", ""), *(protocol.get("aliases", []) if isinstance(protocol.get("aliases"), list) else [])]
                    matched_phrase = ""
                    for raw_phrase in protocol_phrases:
                        phrase_key = self._voice_test_normalize(str(raw_phrase))
                        if phrase_key and command_text in {phrase_key, "протокол " + phrase_key}:
                            matched_phrase = str(raw_phrase)
                            break
                    if matched_phrase:
                        matches.append({
                            "group_id": f"custom:{protocol_id}",
                            "title": str(protocol.get("name", "Пользовательский протокол")),
                            "category": "protocols",
                            "description": str(protocol.get("description", "Сценарий, собранный из действий.")),
                            "matched_by": "команда пользовательского протокола",
                            "template": matched_phrase,
                        })

            # Suggest a one-click alias for a likely ASR miss in a configured app name.
            # This is deliberately limited to app-opening prefixes and a conservative
            # similarity score; it never changes the command or executes anything.
            if not matches:
                app_items = []
                if isinstance(app_config, dict):
                    for app_name, app_path in app_config.items():
                        if isinstance(app_path, (str, list, tuple)) and str(app_name).strip():
                            app_items.append((self._voice_test_normalize(str(app_name)), str(app_name)))
                import difflib
                suffix = ""
                for prefix in ("открой приложение ", "открой программу ", "запусти ", "открой ", "включи "):
                    if command_text.startswith(prefix):
                        suffix = command_text[len(prefix):].strip()
                        break
                if suffix and app_items:
                    edge_aliases = {"эш", "эшш", "эдж", "едж", "эйдж", "эджэ", "эдж браузер"}
                    edge_item = next(((norm_name, original) for norm_name, original in app_items
                                      if "edge" in norm_name or "edge" in str(config.get("applications", {}).get(original, "")).casefold()
                                      or "msedge" in str(config.get("applications", {}).get(original, "")).casefold()), None)
                    if suffix in edge_aliases and edge_item:
                        best_norm, best_original, ratio = edge_item[0], edge_item[1], 0.9
                    else:
                        best_norm, best_original, ratio = max(
                        ((norm_name, original, difflib.SequenceMatcher(None, suffix, norm_name).ratio())
                         for norm_name, original in app_items),
                        key=lambda item: item[2],
                        default=("", "", 0.0),
                    )
                    if ratio >= (0.50 if len(suffix) <= 5 else 0.58):
                        open_group = next((g for g in groups if str(g.get("id")) == "open_app"), None)
                        if open_group:
                            matches.append({
                                "group_id": "open_app", "title": str(open_group.get("title", "Открыть приложение")),
                                "category": str(open_group.get("category", "applications")),
                                "description": str(open_group.get("does", "")),
                                "matched_by": f"похожее название приложения ({round(ratio * 100)}%)",
                                "template": "открой {название приложения}",
                                "suggested_target": f"открой {best_original}",
                            })
            return {
                "ok": True, "transcript": raw_phrase, "command_text": command_text,
                "activation_word": activation_word, "matches": matches[:8],
            }
        except Exception as exc:
            return {"ok": False, "error": str(exc), "transcript": str(phrase or ""), "matches": []}

    # ------------------------------------------------------------------
    # Microphone selection (wizard + Atroba settings -> Helper)
    # ------------------------------------------------------------------
    def _helper_python_and_script(self, script_relative: str) -> tuple[Path, Path, Path]:
        root = self._require_project()
        script = root / script_relative
        python = _helper_python(root)
        if not script.is_file():
            raise FileNotFoundError(f"Не найден {script_relative.replace('/', chr(92))}.")
        if python is None:
            raise FileNotFoundError("Не найден встроенный Python для Helper (папка runtime). Переустанови Atroba.")
        return root, python, script

    def list_microphones(self) -> dict[str, Any]:
        """Short list of real microphones plus the one currently saved for Helper."""
        try:
            root, python, script = self._helper_python_and_script("modules/helper/audio_devices.py")
            env = os.environ.copy()
            env["PYTHONIOENCODING"] = "utf-8"
            env["PYTHONUTF8"] = "1"
            completed = subprocess.run(
                [str(python), str(script)], cwd=str(root), capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=20,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), env=env,
            )
            payload: dict[str, Any] | None = None
            for line in reversed((completed.stdout or "").splitlines()):
                try:
                    candidate = json.loads(line.strip())
                    if isinstance(candidate, dict):
                        payload = candidate
                        break
                except json.JSONDecodeError:
                    continue
            if payload is None:
                detail = (completed.stderr or completed.stdout or "Список микрофонов не получен.").strip()
                return {"ok": False, "error": detail[-800:], "devices": [], "other_devices": []}
            if not payload.get("ok"):
                return {"ok": False, "error": str(payload.get("error", "Не удалось получить список микрофонов.")),
                        "devices": [], "other_devices": []}

            config = self._get_config()
            saved_name = str(config.get("input_device_name") or "").strip()
            saved_api = str(config.get("input_device_host_api") or "").strip()
            known = [*payload.get("devices", []), *payload.get("other_devices", [])]
            selected_id = ""
            missing = False
            if saved_name:
                match = next((d for d in known if d.get("name", "").casefold() == saved_name.casefold()
                              and (not saved_api or d.get("host_api", "").casefold() == saved_api.casefold())), None)
                match = match or next((d for d in known if d.get("name", "").casefold() == saved_name.casefold()), None)
                if match:
                    selected_id = str(match.get("id", ""))
                else:
                    missing = True
                    selected_id = f"{saved_api}::{saved_name}"
            payload.update({
                "selected_id": selected_id,
                "selected_name": saved_name,
                "selected_missing": missing,
                "follows_default": not saved_name,
            })
            return payload
        except subprocess.TimeoutExpired:
            return {"ok": False, "error": "Windows слишком долго отвечает на запрос списка микрофонов.", "devices": [], "other_devices": []}
        except Exception as exc:
            return {"ok": False, "error": str(exc), "devices": [], "other_devices": []}

    def set_microphone_device(self, name: str = "", host_api: str = "") -> dict[str, Any]:
        """Save the Helper microphone. An empty name means "Windows default"."""
        try:
            root = self._require_project()
            config_path = _helper_config_path(root)
            config = _safe_read_json(config_path, None)
            if not isinstance(config, dict):
                return {"ok": False, "error": "Не удалось прочитать настройки Helper из папки data\\helper."}
            clean_name = re.sub(r"\s+", " ", str(name or "")).strip()
            clean_api = re.sub(r"\s+", " ", str(host_api or "")).strip() if clean_name else ""
            if len(clean_name) > 300:
                return {"ok": False, "error": "Название микрофона слишком длинное."}
            if (config.get("input_device_name") or "") == clean_name and (config.get("input_device_host_api") or "") == clean_api:
                return {"ok": True, "unchanged": True, "restart_required": False}
            config["input_device_name"] = clean_name
            config["input_device_host_api"] = clean_api
            _atomic_json_write(config_path, config)
            running = self.process is not None and self.process.poll() is None
            self._add_event("system", text=(f"Микрофон Helper: {clean_name}." if clean_name else "Микрофон Helper: системный по умолчанию."))
            return {"ok": True, "restart_required": running}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    # ------------------------------------------------------------------
    # Voice test (wizard step "check your voice" and the Helper page button)
    # ------------------------------------------------------------------
    def start_voice_test(self, duration_seconds: int = 8, mode: str = "speech",
                         device_name: str | None = None, host_api: str | None = None) -> dict[str, Any]:
        """Start a test run.

        mode "level"  - only measure the signal (no speech model, starts at once);
        mode "speech" - also recognise speech and match it against the commands.
        device_name None = use the saved Helper microphone; "" = Windows default;
        anything else = test that device now, before it is saved.
        """
        try:
            mode = "level" if str(mode) == "level" else "speech"
            root, python, script = self._helper_python_and_script("modules/helper/tools/voice_test.py")

            # helper and the diagnostic test share the same microphone.
            # Serialize process starts and test starts to avoid an audio race.
            with self.process_lock:
                if self.process is not None and self.process.poll() is None:
                    return {"ok": False, "helper_running": True, "error": "Сначала останови Helper: проверка использует тот же микрофон."}
                with self._voice_test_lock:
                    previous = self._voice_test_job
                    if previous and previous.get("running"):
                        previous_process = previous.get("process")
                        if previous_process is not None and previous_process.poll() is None:
                            return {"ok": False, "error": "Проверка микрофона уже выполняется."}
                    elif previous:
                        old_process = previous.get("process")
                        if old_process is not None and old_process.poll() is None:
                            try:
                                old_process.terminate()
                                old_process.wait(timeout=2)
                            except Exception:
                                try:
                                    old_process.kill()
                                    old_process.wait(timeout=2)
                                except Exception:
                                    pass

                    duration = max(3, min(12, int(duration_seconds)))
                    command = [str(python), "-u", str(script), "--root", str(root),
                               "--duration", str(duration), "--mode", mode]
                    if device_name is not None:
                        command += ["--device-name", str(device_name), "--device-api", str(host_api or "")]
                    env = os.environ.copy()
                    env["PYTHONIOENCODING"] = "utf-8"
                    env["PYTHONUTF8"] = "1"
                    env["PYTHONUNBUFFERED"] = "1"
                    process = subprocess.Popen(
                        command, cwd=str(root), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                        text=True, encoding="utf-8", errors="replace", bufsize=1,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), env=env,
                    )
                    job_id = uuid.uuid4().hex
                    self._voice_test_job = {
                        "id": job_id, "process": process, "running": True, "mode": mode,
                        "result": None, "duration": duration, "started_at": time.time(),
                        "stage": "loading" if mode == "speech" else "starting",
                        "level": 0, "peak": 0, "partial": "", "listen_started_at": None,
                    }
                    threading.Thread(target=self._collect_voice_test, args=(job_id, process), daemon=True).start()
            return {"ok": True, "started": True, "job_id": job_id, "mode": mode, "duration": duration}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def _voice_test_update(self, job_id: str, **fields: Any) -> None:
        with self._voice_test_lock:
            job = self._voice_test_job
            if job and job.get("id") == job_id and job.get("running"):
                job.update(fields)

    def _collect_voice_test(self, job_id: str, process: subprocess.Popen[str]) -> None:
        stderr_chunks: list[str] = []

        def drain_stderr() -> None:
            try:
                for chunk in process.stderr:  # type: ignore[union-attr]
                    stderr_chunks.append(chunk)
            except Exception:
                pass

        threading.Thread(target=drain_stderr, daemon=True).start()
        payload: dict[str, Any] | None = None
        timed_out = False
        deadline = time.monotonic() + 120
        try:
            assert process.stdout is not None
            for raw in process.stdout:
                if time.monotonic() > deadline:
                    timed_out = True
                    break
                try:
                    message = json.loads(raw.strip())
                except json.JSONDecodeError:
                    continue
                if not isinstance(message, dict):
                    continue
                kind = message.get("event")
                if kind == "level":
                    self._voice_test_update(job_id, level=int(message.get("level", 0) or 0), peak=int(message.get("peak", 0) or 0))
                elif kind == "partial":
                    self._voice_test_update(job_id, partial=str(message.get("text", "")))
                elif kind == "status":
                    fields: dict[str, Any] = {"stage": str(message.get("stage", ""))}
                    if message.get("stage") == "listening":
                        fields["listen_started_at"] = time.time()
                        fields["device"] = str(message.get("device", ""))
                    self._voice_test_update(job_id, **fields)
                elif kind == "result" or "ok" in message:
                    payload = message
            if timed_out:
                raise subprocess.TimeoutExpired(process.args, 120)
            process.wait(timeout=10)
            time.sleep(0.05)
            if payload is None:
                message_text = ("".join(stderr_chunks) or "Тестер микрофона завершился без результата.").strip()
                payload = {"ok": False, "error": message_text[-1600:]}
            payload.pop("event", None)
            if payload.get("ok") and payload.get("transcript"):
                # Everything the panel shows about this run is derived from this one
                # transcript, so the "you said" line and the analysis can never disagree.
                matched = self.match_voice_test_phrase(str(payload["transcript"]))
                payload.update({key: value for key, value in matched.items() if key not in {"ok", "transcript"}})
            if process.returncode not in (0, None) and payload.get("ok", False):
                payload["ok"] = False
                payload["error"] = ("".join(stderr_chunks) or "Ошибка тестирования микрофона.").strip()[-1600:]
        except subprocess.TimeoutExpired:
            try:
                process.kill()
            except Exception:
                pass
            payload = {"ok": False, "error": "Тест микрофона превысил допустимое время ожидания."}
        except Exception as exc:
            payload = {"ok": False, "error": str(exc)}
        with self._voice_test_lock:
            job = self._voice_test_job
            if job and job.get("id") == job_id:
                if job.get("running"):
                    job["running"] = False
                    payload["job_id"] = job_id
                    job["result"] = payload
                job.pop("process", None)

    def get_voice_test_state(self) -> dict[str, Any]:
        with self._voice_test_lock:
            job = self._voice_test_job
            if not job:
                return {"ok": True, "running": False, "result": None, "job_id": None}
            now = time.time()
            listened = job.get("listen_started_at")
            return {
                "ok": True, "running": bool(job.get("running")), "job_id": job.get("id"),
                "mode": job.get("mode"), "stage": job.get("stage"),
                "duration": job.get("duration"), "device": job.get("device", ""),
                "elapsed": round(now - listened, 2) if listened else 0.0,
                "level": int(job.get("level", 0)), "peak": int(job.get("peak", 0)),
                "partial": str(job.get("partial", "")), "result": job.get("result"),
            }

    def cancel_voice_test(self) -> dict[str, Any]:
        with self._voice_test_lock:
            job = self._voice_test_job
            if not job or not job.get("running"):
                return {"ok": True, "cancelled": False}
            process = job.get("process")
            job_id = job.get("id")
            # Publish cancellation first so the collector cannot overwrite it.
            job["running"] = False
            job["result"] = {"ok": False, "cancelled": True, "error": "Проверка отменена.", "job_id": job_id}

        stopped = True
        if process is not None and process.poll() is None:
            try:
                process.terminate()
                process.wait(timeout=3)
            except Exception:
                try:
                    process.kill()
                    process.wait(timeout=3)
                except Exception:
                    stopped = False

        with self._voice_test_lock:
            current = self._voice_test_job
            if current and current.get("id") == job_id:
                if stopped:
                    current.pop("process", None)
                else:
                    current["result"] = {
                        "ok": False, "cancelled": True, "job_id": job_id,
                        "error": "Процесс проверки не завершился. Повторный запуск пока заблокирован.",
                    }
        return {"ok": stopped, "cancelled": True, "error": None if stopped else "Не удалось завершить процесс проверки микрофона."}

    # ------------------------------------------------------------------
    # First-run setup wizard
    # ------------------------------------------------------------------
    def get_setup_state(self) -> dict[str, Any]:
        """Everything the wizard needs to decide whether and how to show itself."""
        try:
            local = self._load_local_settings()
            project_ok = False
            project_root = ""
            if self.project_root is not None:
                try:
                    project_ok = _is_helper_root(self.project_root)
                    project_root = str(self.project_root)
                except OSError:
                    project_ok = False
            python_ok = bool(project_ok and _helper_python(self.project_root) is not None)
            model_ok = False
            if project_ok:
                try:
                    config = _safe_read_json(_helper_config_path(self.project_root), {})
                    model_ok = (_helper_model_path(self.project_root, config if isinstance(config, dict) else {}) / "am").is_dir()
                except Exception:
                    model_ok = False
            return {
                "ok": True,
                "completed": bool(local.get("setup_completed", False)),
                "project_root": project_root, "project_ok": project_ok,
                "python_ok": python_ok, "model_ok": model_ok,
                "hotkey": self._push_to_talk_hotkey,
                "push_to_talk_enabled": self._push_to_talk_enabled,
                "helper_running": bool(self.process is not None and self.process.poll() is None),
            }
        except Exception as exc:
            return {"ok": False, "completed": True, "error": str(exc)}

    def complete_setup(self, skipped: bool = False) -> dict[str, Any]:
        try:
            self._save_local_settings({"setup_completed": True, "setup_skipped": bool(skipped)})
            return {"ok": True}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def reset_setup(self) -> dict[str, Any]:
        """Let the person run the wizard again (Atroba settings -> Main)."""
        try:
            self._save_local_settings({"setup_completed": False, "setup_skipped": False})
            return {"ok": True}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def save_voice_settings(self, active_voice: str, profiles: dict[str, Any]) -> dict[str, Any]:
        """Persist any configured voice profile without dropping custom sound mappings."""
        try:
            root = self._require_project()
            if not isinstance(profiles, dict):
                return {"ok": False, "error": "Настройки голосов имеют неверный формат."}
            config_path = _helper_config_path(root)
            config = _safe_read_json(config_path, None)
            if not isinstance(config, dict):
                return {"ok": False, "error": "Не удалось прочитать настройки Helper из папки data\\helper."}
            existing = config.get("voice_profiles", {})
            if not isinstance(existing, dict): existing = {}
            if active_voice not in existing and active_voice not in {"Jarvis", "Eva"}:
                return {"ok": False, "error": "Выбранный голосовой профиль не существует."}
            for name, draft in profiles.items():
                name = str(name).strip()
                if not name or len(name) > 40 or not isinstance(draft, dict):
                    continue
                current = existing.get(name, {})
                if not isinstance(current, dict): current = {}
                raw_words = draft.get("wake_words", current.get("wake_words", []))
                if not isinstance(raw_words, list):
                    return {"ok": False, "error": f"Слова активации профиля {name} должны быть списком."}
                words: list[str] = []
                seen: set[str] = set()
                for raw_word in raw_words:
                    word = re.sub(r"\s+", " ", str(raw_word or "").strip().lower().replace("ё", "е"))
                    if not word or len(word) > 64 or word in seen: continue
                    seen.add(word); words.append(word)
                if not words:
                    return {"ok": False, "error": f"У профиля {name} должно остаться хотя бы одно слово активации."}
                current["wake_words"] = words
                gender = str(draft.get("gender", current.get("gender", "")) or "").strip().casefold()
                if gender not in {"male", "female", "unknown"}:
                    gender = "male" if _norm(name) == "jarvis" else ("female" if _norm(name) == "eva" else "unknown")
                current["gender"] = gender
                existing[name] = current
            if active_voice not in existing:
                return {"ok": False, "error": "Сначала создай голосовой профиль."}
            config["voice_profiles"] = existing
            config["voice_pack"] = active_voice
            _atomic_json_write(config_path, config)
            self._add_event("system", text=f"Сохранены голосовые профили. Активный профиль: {active_voice}.")
            running = self.process is not None and self.process.poll() is None
            return {"ok": True, "active_voice": active_voice, "restart_required": running}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def create_voice_profile(self, name: str, wake_word: str, gender: str = "unknown") -> dict[str, Any]:
        """Create a local voice profile and its sound/numbers folders."""
        try:
            root = self._require_project()
            clean_name = re.sub(r"\s+", " ", str(name or "").strip())
            word = _norm(wake_word)
            if not clean_name or len(clean_name) > 40 or clean_name in {".", ".."}:
                return {"ok": False, "error": "Название должно содержать от 1 до 40 символов."}
            if any(ch in clean_name for ch in '<>:"/\\|?*') or clean_name.endswith((".", " ")):
                return {"ok": False, "error": "В названии нельзя использовать символы \\ / : * ? \" < > | и точку в конце."}
            if not word or len(word) > 64:
                return {"ok": False, "error": "Укажи одно слово или короткую фразу активации."}
            gender = str(gender or "unknown").strip().casefold()
            if gender not in {"male", "female", "unknown"}:
                return {"ok": False, "error": "Выбери тег голоса: мужской, женский или не указан."}
            config_path = _helper_config_path(root)
            config = _safe_read_json(config_path, None)
            if not isinstance(config, dict): return {"ok": False, "error": "Не удалось прочитать настройки Helper из папки data\\helper."}
            profiles = config.get("voice_profiles", {})
            if not isinstance(profiles, dict): profiles = {}
            reserved_devices = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}
            if _norm(clean_name).split(".", 1)[0] in reserved_devices:
                return {"ok": False, "error": "Имя профиля не должно совпадать с системным устройством Windows."}
            deleted_profiles = config.get("deleted_voice_profiles", [])
            if not isinstance(deleted_profiles, list):
                deleted_profiles = []
            deleted_keys = {_norm(x) for x in deleted_profiles if _norm(x)}
            visible_builtin_names = [name for name in ("Jarvis", "Eva") if _norm(name) not in deleted_keys]
            existing_names = [*visible_builtin_names, *(str(existing) for existing in profiles)]
            if any(_norm(existing) == _norm(clean_name) for existing in existing_names):
                return {"ok": False, "error": "Профиль с таким названием уже существует."}
            sound_dir = _helper_asset_dir(root, "sounds") / clean_name
            sound_dir.mkdir(parents=True, exist_ok=True)
            (sound_dir / "numbers").mkdir(parents=True, exist_ok=True)
            profiles[clean_name] = {"wake_words": [word], "gender": gender, "phrases": {}, "sounds": {}}
            config["voice_profiles"] = profiles
            config["deleted_voice_profiles"] = [x for x in deleted_profiles if _norm(x) != _norm(clean_name)]
            _atomic_json_write(config_path, config)
            self._add_event("system", text=f"Создан голосовой профиль «{clean_name}» и папка звуков.")
            return {"ok": True, "name": clean_name, "sound_dir": str(sound_dir), "restart_required": self.process is not None and self.process.poll() is None}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def delete_voice_profile(self, name: str) -> dict[str, Any]:
        """Delete a voice profile and its private sounds folder; keep at least one profile."""
        try:
            root = self._require_project()
            requested = str(name or "").strip()
            if not requested:
                return {"ok": False, "error": "Не указано название голосового профиля."}
            config_path = _helper_config_path(root)
            config = _safe_read_json(config_path, None)
            if not isinstance(config, dict):
                return {"ok": False, "error": "Не удалось прочитать настройки Helper из папки data\\helper."}
            profiles = config.get("voice_profiles", {})
            if not isinstance(profiles, dict):
                profiles = {}
            deleted_profiles = config.get("deleted_voice_profiles", [])
            if not isinstance(deleted_profiles, list):
                deleted_profiles = []
            deleted_keys = {_norm(x) for x in deleted_profiles if _norm(x)}

            # The two built-in packs are part of the default profile list until the
            # user explicitly removes them. This preserves legacy projects while
            # allowing helper/Eva to be deleted and not silently recreated.
            available: list[str] = [name for name in ("Jarvis", "Eva") if _norm(name) not in deleted_keys]
            available.extend(str(key) for key in profiles if str(key).strip())
            deduped: list[str] = []
            seen: set[str] = set()
            for item in available:
                key = _norm(item)
                if key and key not in seen:
                    seen.add(key)
                    deduped.append(item)
            actual_name = next((candidate for candidate in deduped if _norm(candidate) == _norm(requested)), None)
            if actual_name is None:
                return {"ok": False, "error": "Голосовой профиль не найден."}
            if len(deduped) <= 1:
                return {"ok": False, "code": "last_profile", "error": "Это последний голосовой профиль. Его нельзя удалить."}

            remaining = [candidate for candidate in deduped if _norm(candidate) != _norm(actual_name)]
            if not remaining:
                return {"ok": False, "code": "last_profile", "error": "Это последний голосовой профиль. Его нельзя удалить."}

            active_before = str(config.get("voice_pack", "Jarvis") or "Jarvis")
            existing_key = next((str(key) for key in profiles if _norm(key) == _norm(actual_name)), None)
            if existing_key is not None:
                profiles.pop(existing_key, None)
            if _norm(actual_name) in {_norm("Jarvis"), _norm("Eva")}:
                canonical = "Jarvis" if _norm(actual_name) == _norm("Jarvis") else "Eva"
                deleted_profiles = [x for x in deleted_profiles if _norm(x) != _norm(canonical)]
                deleted_profiles.append(canonical)
            config["voice_profiles"] = profiles
            config["deleted_voice_profiles"] = deleted_profiles
            if _norm(active_before) == _norm(actual_name):
                config["voice_pack"] = remaining[0]
            _atomic_json_write(config_path, config)

            sound_cleanup_warning = None
            try:
                sound_root = _helper_asset_dir(root, "sounds").resolve()
                sound_folder = sound_root / actual_name
                if sound_folder.is_symlink():
                    sound_folder.unlink(missing_ok=True)
                elif sound_folder.exists():
                    resolved_folder = sound_folder.resolve()
                    if resolved_folder.parent == sound_root and resolved_folder.is_dir():
                        shutil.rmtree(resolved_folder)
            except OSError as cleanup_error:
                sound_cleanup_warning = f"Профиль удалён из настроек, но папку звуков не удалось полностью удалить: {cleanup_error}"

            active_after = str(config.get("voice_pack", "Jarvis") or "Jarvis")
            running = self.process is not None and self.process.poll() is None
            self._add_event("system", text=f"Удалён голосовой профиль «{actual_name}». Осталось профилей: {len(remaining)}.")
            return {"ok": True, "deleted": actual_name, "active_voice": active_after, "restart_required": running, "remaining": len(remaining), "warning": sound_cleanup_warning}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def add_voice_sound(self, profile: str, event: str) -> dict[str, Any]:
        """Choose an MP3/WAV and copy it into the selected profile, assigning it to an event."""
        try:
            root = self._require_project()
            event_info = next((x for x in VOICE_SOUND_EVENTS if x["id"] == str(event)), None)
            if event_info is None: return {"ok": False, "error": "Неизвестное голосовое событие."}
            if event_info.get("private"):
                self._require_codeword_settings_unlocked()
            config_path = _helper_config_path(root)
            config = _safe_read_json(config_path, None)
            if not isinstance(config, dict): return {"ok": False, "error": "Не удалось прочитать настройки Helper из папки data\\helper."}
            profiles = config.get("voice_profiles", {})
            if not isinstance(profiles, dict) or profile not in profiles:
                return {"ok": False, "error": "Голосовой профиль не найден."}
            result = webview.windows[0].create_file_dialog(
                webview.OPEN_DIALOG, allow_multiple=False,
                file_types=("Аудиофайлы (*.mp3;*.wav)", "MP3 (*.mp3)", "WAV (*.wav)"),
            )
            if not result: return {"ok": False, "cancelled": True}
            source = Path(result[0]).resolve()
            if not source.is_file() or source.suffix.lower() not in {".mp3", ".wav"}:
                return {"ok": False, "error": "Можно добавлять только файлы MP3 и WAV."}
            if source.stat().st_size > 50 * 1024 * 1024:
                return {"ok": False, "error": "Аудиофайл больше 50 МБ. Выбери файл меньшего размера."}
            sound_dir = _helper_asset_dir(root, "sounds") / profile
            sound_dir.mkdir(parents=True, exist_ok=True)
            (sound_dir / "numbers").mkdir(parents=True, exist_ok=True)
            safe_suffix = source.suffix.lower()
            destination_name = f"{event_info['id']}{safe_suffix}"
            destination = sound_dir / destination_name
            shutil.copy2(source, destination)
            profile_config = profiles[profile] if isinstance(profiles[profile], dict) else {}
            sounds = profile_config.get("sounds", {})
            if not isinstance(sounds, dict): sounds = {}
            # Remove an older extension of this event to avoid ambiguous duplicates.
            for ext in (".mp3", ".wav"):
                old = sound_dir / f"{event_info['id']}{ext}"
                if old != destination and old.exists():
                    try: old.unlink()
                    except OSError: pass
            sounds[event] = destination_name
            profile_config["sounds"] = sounds
            profiles[profile] = profile_config
            config["voice_profiles"] = profiles
            _atomic_json_write(config_path, config)
            self._add_event("system", text=f"Для «{profile}» назначен звук «{event_info['label']}»: {destination_name}.")
            return {"ok": True, "file": destination_name, "restart_required": self.process is not None and self.process.poll() is None}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def add_number_clip(self, profile: str, filename: str) -> dict[str, Any]:
        """Choose and copy an MP3 recording for one numeric speech component."""
        try:
            root = self._require_project()
            clip = NUMBER_SOUND_CLIP_BY_FILE.get(str(filename))
            if clip is None:
                return {"ok": False, "error": "Неизвестная числовая запись."}
            config_path = _helper_config_path(root)
            config = _safe_read_json(config_path, None)
            profiles = config.get("voice_profiles", {}) if isinstance(config, dict) else {}
            if not isinstance(profiles, dict) or not isinstance(profiles.get(profile), dict):
                return {"ok": False, "error": "Голосовой профиль не найден."}
            # The native file picker must be opened by the existing pywebview window.
            windows = list(getattr(webview, "windows", []) or [])
            if not windows:
                return {"ok": False, "error": "Окно Atroba не найдено. Открой приложение и повтори добавление."}
            result = windows[0].create_file_dialog(
                webview.OPEN_DIALOG, allow_multiple=False,
                file_types=("MP3 (*.mp3)", "Все файлы (*.*)"),
            )
            if not result:
                return {"ok": False, "cancelled": True}
            selected = result if isinstance(result, (str, Path)) else (result[0] if result else "")
            if not selected:
                return {"ok": False, "cancelled": True}
            source = Path(str(selected)).expanduser().resolve()
            if not source.is_file() or source.suffix.casefold() != ".mp3":
                return {"ok": False, "error": "Числовые записи должны быть в формате MP3."}
            if source.stat().st_size <= 0:
                return {"ok": False, "error": "Выбранный MP3-файл пустой."}
            if source.stat().st_size > 50 * 1024 * 1024:
                return {"ok": False, "error": "Аудиофайл больше 50 МБ. Выбери файл меньшего размера."}
            number_dir = _helper_asset_dir(root, "sounds") / profile / "numbers"
            number_dir.mkdir(parents=True, exist_ok=True)
            destination = number_dir / clip["file"]
            shutil.copy2(source, destination)
            self._add_event("system", text=f"Для «{profile}» добавлена числовая запись «{clip['label']}». ")
            return {
                "ok": True, "file": clip["file"], "label": clip["label"],
                "path": str(destination), "restart_required": False,
            }
        except Exception as exc:
            return {"ok": False, "error": f"Не удалось добавить числовую запись: {exc}"}

    def clear_number_clip(self, profile: str, filename: str) -> dict[str, Any]:
        """Remove only a known numeric MP3 component from a voice profile."""
        try:
            root = self._require_project()
            clip = NUMBER_SOUND_CLIP_BY_FILE.get(str(filename))
            if clip is None:
                return {"ok": False, "error": "Неизвестная числовая запись."}
            config = self._get_config()
            profiles = config.get("voice_profiles", {}) if isinstance(config, dict) else {}
            if not isinstance(profiles, dict) or not isinstance(profiles.get(profile), dict):
                return {"ok": False, "error": "Голосовой профиль не найден."}
            target = _helper_asset_dir(root, "sounds") / profile / "numbers" / clip["file"]
            target.unlink(missing_ok=True)
            return {"ok": True, "file": clip["file"]}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def clear_voice_sound(self, profile: str, event: str) -> dict[str, Any]:
        try:
            root = self._require_project()
            event_info = next((x for x in VOICE_SOUND_EVENTS if x["id"] == event), None)
            if event_info is None: return {"ok": False, "error": "Неизвестное голосовое событие."}
            if event_info.get("private"):
                self._require_codeword_settings_unlocked()
            path = _helper_config_path(root)
            config = _safe_read_json(path, None)
            profiles = config.get("voice_profiles", {}) if isinstance(config, dict) else {}
            if not isinstance(profiles, dict) or not isinstance(profiles.get(profile), dict): return {"ok": False, "error": "Профиль не найден."}
            sounds = profiles[profile].get("sounds", {})
            if not isinstance(sounds, dict): sounds = {}
            old = sounds.pop(event, None)
            profiles[profile]["sounds"] = sounds
            config["voice_profiles"] = profiles
            _atomic_json_write(path, config)
            if old:
                try: (_helper_asset_dir(root, "sounds") / profile / Path(str(old)).name).unlink(missing_ok=True)
                except OSError: pass
            return {"ok": True}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def stop_voice_sound_preview(self) -> dict[str, Any]:
        """Request a currently playing voice preview to stop."""
        with self._sound_preview_lock:
            stop_event = self._sound_preview_stop_event
            thread = self._sound_preview_thread
            if stop_event is not None:
                stop_event.set()
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=0.25)
        return {"ok": True}

    def preview_voice_sound(self, profile: str, event: str) -> dict[str, Any]:
        """Play one assigned profile sound asynchronously using Windows MCI."""
        try:
            if os.name != "nt":
                return {"ok": False, "error": "Прослушивание назначенных звуков доступно в Windows."}
            root = self._require_project()
            event_name = str(event)
            is_number_clip = event_name.startswith("number:")
            number_filename = event_name.split(":", 1)[1] if is_number_clip else ""
            event_info = None if is_number_clip else next((item for item in VOICE_SOUND_EVENTS if item["id"] == event_name), None)
            if is_number_clip and number_filename not in NUMBER_SOUND_CLIP_BY_FILE:
                return {"ok": False, "error": "Неизвестная числовая запись."}
            if not is_number_clip and event_info is None:
                return {"ok": False, "error": "Неизвестное голосовое событие."}
            if event_info is not None and event_info.get("private"):
                self._require_codeword_settings_unlocked()

            config = self._get_config()
            profiles = config.get("voice_profiles", {}) if isinstance(config, dict) else {}
            profile_config = profiles.get(str(profile), {}) if isinstance(profiles, dict) else {}
            if not isinstance(profile_config, dict):
                return {"ok": False, "error": "Голосовой профиль не найден."}

            sound_root = _helper_asset_dir(root, "sounds")
            sound_dir = sound_root / str(profile)
            if is_number_clip:
                candidate = sound_dir / "numbers" / number_filename
                safe_name = number_filename
            else:
                configured_sounds = profile_config.get("sounds", {})
                if not isinstance(configured_sounds, dict):
                    configured_sounds = {}
                configured_name = str(configured_sounds.get(event_name, "") or "").strip()
                assigned_name = configured_name or str(event_info["legacy"])
                safe_name = Path(assigned_name).name
                if safe_name != assigned_name or Path(safe_name).suffix.lower() not in {".mp3", ".wav"}:
                    return {"ok": False, "error": "В настройках указан некорректный аудиофайл."}
                candidate = sound_dir / safe_name
                if not candidate.is_file() and not configured_name and _norm(profile) == "jarvis":
                    legacy_candidate = sound_root / safe_name
                    if legacy_candidate.is_file():
                        candidate = legacy_candidate
            if not candidate.is_file():
                return {"ok": False, "error": "Назначенный аудиофайл не найден. Проверь его в папке звуков профиля."}

            suffix = candidate.suffix.lower()
            alias = "ccsnd" + uuid.uuid4().hex[:12]
            self.stop_voice_sound_preview()
            stop_event = threading.Event()
            with self._sound_preview_lock:
                self._sound_preview_stop_event = stop_event

            def playback_worker() -> None:
                mci_send = None
                opened = False
                try:
                    winmm = ctypes.WinDLL("winmm", use_last_error=True)
                    mci_send = winmm.mciSendStringW
                    mci_send.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint, ctypes.c_void_p]
                    mci_send.restype = ctypes.c_uint
                    mci_error = winmm.mciGetErrorStringW
                    mci_error.argtypes = [ctypes.c_uint, ctypes.c_wchar_p, ctypes.c_uint]
                    mci_error.restype = ctypes.c_int
                    media_type = "mpegvideo" if suffix == ".mp3" else "waveaudio"
                    command = f'open "{candidate}" type {media_type} alias {alias}'
                    error_code = int(mci_send(command, None, 0, None))
                    if error_code:
                        message = ctypes.create_unicode_buffer(256)
                        mci_error(error_code, message, len(message))
                        raise RuntimeError(message.value or f"Ошибка открытия аудио (MCI {error_code}).")
                    opened = True
                    error_code = int(mci_send(f"play {alias}", None, 0, None))
                    if error_code:
                        message = ctypes.create_unicode_buffer(256)
                        mci_error(error_code, message, len(message))
                        raise RuntimeError(message.value or f"Ошибка воспроизведения (MCI {error_code}).")

                    while not stop_event.wait(0.12):
                        mode = ctypes.create_unicode_buffer(32)
                        status_code = int(mci_send(f"status {alias} mode", mode, len(mode), None))
                        if status_code == 0 and mode.value.casefold() == "stopped":
                            break
                except Exception as exc:
                    try:
                        self._add_event("error", title="Прослушивание звукового события", detail=str(exc))
                    except Exception:
                        pass
                finally:
                    if mci_send is not None and opened:
                        try:
                            mci_send(f"stop {alias}", None, 0, None)
                        except Exception:
                            pass
                        try:
                            mci_send(f"close {alias}", None, 0, None)
                        except Exception:
                            pass
                    with self._sound_preview_lock:
                        if self._sound_preview_stop_event is stop_event:
                            self._sound_preview_stop_event = None
                            self._sound_preview_thread = None

            thread = threading.Thread(target=playback_worker, name="VoiceSoundPreview", daemon=True)
            with self._sound_preview_lock:
                self._sound_preview_thread = thread
            thread.start()
            return {"ok": True, "file": candidate.name, "profile": str(profile), "event": str(event)}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def open_sound_folder(self, profile: str) -> dict[str, Any]:
        """Open the selected profile's sounds directory in Windows Explorer."""
        try:
            root = self._require_project()
            config = self._get_config()
            profiles = config.get("voice_profiles", {})
            if not isinstance(profiles, dict) or profile not in profiles:
                return {"ok": False, "error": "Неизвестный голосовой профиль."}
            folder = _helper_asset_dir(root, "sounds") / profile
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "numbers").mkdir(parents=True, exist_ok=True)
            if os.name == "nt" and hasattr(os, "startfile"):
                os.startfile(str(folder))  # type: ignore[attr-defined]
            else:
                subprocess.Popen(["xdg-open", str(folder)])
            return {"ok": True, "path": str(folder)}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def _read_process_output(self, process: subprocess.Popen[str]) -> None:
        assert process.stdout is not None

        def flush_traceback() -> None:
            if not self._traceback_buffer:
                self._traceback_active = False
                return
            detail = "\n".join(self._traceback_buffer)
            self._add_event("error", title="Python traceback", detail=detail)
            self._add_event("chat", speaker="Helper", text="Не удалось выполнить действие. Подробности доступны в разделе «Ошибки».")
            self._traceback_buffer = []
            self._traceback_active = False

        ready_announced = False
        for raw_line in process.stdout:
            line = raw_line.rstrip("\r\n")
            if line.startswith("[CC_MIC_LEVEL] "):
                # Meter samples arrive several times per second: keep them out of the
                # output tail and the event log so error context stays useful.
                self._ingest_mic_levels(line[len("[CC_MIC_LEVEL] "):])
                continue
            if line.startswith("[CC_WEATHER_ACTION] "):
                request_id = ""
                try:
                    payload = json.loads(line[len("[CC_WEATHER_ACTION] "):])
                    request_id = str(payload.get("id", "")) if isinstance(payload, dict) else ""
                    action = str(payload.get("action", "")) if isinstance(payload, dict) else ""
                    if not re.fullmatch(r"[a-f0-9]{32}", request_id):
                        raise ValueError("Некорректный идентификатор запроса Weather.")
                    result = self.weather_action(action)
                    if result.get("ok"):
                        self._add_event("system", text=f"Голосовая команда Weather выполнена: {action}.")
                    else:
                        self._add_event("error", title="Голосовая команда Weather", detail=str(result.get("error", "Не удалось выполнить действие.")))
                except Exception as exc:
                    result = {"ok": False, "error": str(exc)}
                    self._add_event("error", title="Запрос к Weather", detail=str(exc))
                if request_id and re.fullmatch(r"[a-f0-9]{32}", request_id):
                    try:
                        result_path = _helper_config_path(self._require_project()).parent / f".cc_weather_action_{request_id}.json"
                        _atomic_json_write(result_path, result)
                    except Exception as exc:
                        self._add_event("error", title="Ответ Weather", detail=f"Не удалось вернуть результат Helper: {exc}")
                continue
            if line.startswith("[CC_FOLDER_PROGRESS] "):
                try:
                    payload = json.loads(line[len("[CC_FOLDER_PROGRESS] "):])
                    if isinstance(payload, dict):
                        self._folder_operation_progress = dict(payload)
                        self._folder_operation_active = bool(payload.get("active"))
                        self._refresh_tray()
                        self._add_event("folder_progress", **payload)
                except Exception as exc:
                    self._add_event("error", title="Прогресс защиты папки", detail=f"{exc}: {line[:1000]}")
                continue
            if line:
                self._process_output_tail.append(line)
            if not self._helper_ready and line.strip().startswith(("Ожидаю слово активации", "[Push-to-talk] Ожидаю", "[Голос] Микрофон отключён")):
                self._helper_ready = True
            if not ready_announced and line.strip().startswith("Ожидаю слово активации"):
                self._add_event("chat", speaker="Helper", text="Helper запущен и готов слушать. Ожидаю слово активации.")
                ready_announced = True
            if not line:
                if self._traceback_active:
                    self._traceback_buffer.append(line)
                continue

            if self._traceback_active:
                self._traceback_buffer.append(line)
                is_continuation = line.startswith((" ", "\t", "File ", "During handling", "The above exception", "Traceback"))
                if not is_continuation:
                    flush_traceback()
                continue

            if "Traceback (most recent call last)" in line:
                self._traceback_active = True
                self._traceback_buffer = [line]
                continue

            if line.startswith("[CC_EVENT] "):
                try:
                    payload = json.loads(line[len("[CC_EVENT] "):])
                    if isinstance(payload, dict): self._record_pipeline_event(payload)
                except Exception as exc:
                    self._add_event("error", title="Событие Helper", detail=f"{exc}: {line[:1200]}")
                continue

            if line.strip() == "[CC_ORB_ACTIVITY] START":
                self._orb_active = True
                self._refresh_tray()
                self._add_event("orb_activity", active=True)
                continue
            if line.strip() == "[CC_ORB_ACTIVITY] END":
                self._orb_active = False
                self._refresh_tray()
                self._add_event("orb_activity", active=False)
                continue

            if line.startswith(("[Ева]", "[Джарвис]")):
                self._add_event("chat", text=line.split("]", 1)[-1].strip(), speaker=line.split("]", 1)[0].lstrip("["))
                lowered = line.casefold()
                if "не удалось" in lowered or "ошибка" in lowered:
                    self._add_event("error", title="Ответ Helper об ошибке", detail=line)
            elif any(token in line.casefold() for token in ("traceback", "exception", "ошибка", "не удалось", "не найдена", "не найден", "не обнаружен", "error:")):
                self._add_event("error", title="Диагностическое сообщение", detail=line)
            elif line.startswith(("Ожидаю слово активации", "Загружаю", "[Пути]", "[ASR]", "[Команда]", "[Протокол", "[Push-to-talk]")):
                self._add_event("log", text=line)

        if self._traceback_active:
            flush_traceback()

        return_code = process.wait()
        with self.process_lock:
            if self.process is process:
                self.process = None
        self._helper_ready = False
        self._helper_stopping = False
        if self._folder_operation_active:
            self._folder_operation_active = False
            self._folder_operation_progress = {"active": False, "phase": "interrupted", "percent": 0}
            self._refresh_tray()
            self._add_event("folder_progress", active=False, phase="interrupted", percent=0)
        self._mic_levels = [0, 0, 0, 0]
        self._mic_seq += 1
        self.hide_choice_overlay()
        self._orb_active = False
        self._hotkey_down = False
        try: self._write_runtime_control()
        except Exception: pass
        self._refresh_tray()
        if return_code == 0:
            self._add_event("chat", speaker="Helper", text="Работа завершена.")
        else:
            tail = "\n".join(list(self._process_output_tail)[-80:])
            detail = f"Процесс main.py завершился с кодом {return_code}."
            if tail:
                detail += "\n\nПоследний вывод Helper:\n" + tail[-10000:]
            self._add_event("error", title=f"Helper завершился с кодом {return_code}", detail=detail)
            self._add_event("chat", speaker="Helper", text="Helper завершился с ошибкой. Подробности и последние строки запуска доступны в разделе «Ошибки».")
        self._add_event("status", running=False)

    def start_helper(self) -> dict[str, Any]:
        try:
            root = self._require_project()
            if not (root / "main.py").is_file():
                return {"ok": False, "error": f"Не найден файл запуска main.py в {root}."}
            config = _safe_read_json(_helper_config_path(root), None)
            if not isinstance(config, dict):
                return {"ok": False, "error": "Не удалось загрузить раздельные настройки Helper из папки data\\helper."}
            model_path = _helper_model_path(root, config)
            if not (model_path / "am").is_dir():
                return {"ok": False, "error": (
                    "Helper не запущен: не найдена русская модель Vosk.\n"
                    f"Ожидаемый каталог: {model_path}\n"
                    "Проверь data\\helper\\settings.json → model_path и наличие внутри каталога папки am. "
                    "Модель не входит в архив проекта, её нельзя удалить при обновлении."
                )}
            with self.process_lock:
                with self._voice_test_lock:
                    if self._voice_test_job and self._voice_test_job.get("running"):
                        return {"ok": False, "error": "Сначала дождись окончания проверки микрофона."}
                if self.process is not None and self.process.poll() is None:
                    return {"ok": True, "already_running": True}
                python = _helper_python(root)
                if python is None:
                    return {"ok": False, "error": "Не найден встроенный Python для Helper (папка runtime). Переустанови Atroba."}
                stop_signal = _helper_stop_signal(root)
                stop_signal.unlink(missing_ok=True)
                self._hotkey_down = False
                self._helper_ready = False
                self._helper_stopping = False
                self._mic_levels = [0, 0, 0, 0]
                self._mic_levels_ts = 0.0
                self._write_runtime_control()
                env = os.environ.copy()
                env["PYTHONUNBUFFERED"] = "1"
                env["PYTHONIOENCODING"] = "utf-8"
                flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                process = subprocess.Popen(
                    [str(python), "-u", "main.py"],
                    cwd=str(root), stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    text=True, encoding="utf-8", errors="replace", bufsize=1,
                    creationflags=flags, env=env,
                )
                self.process = process
                self._traceback_active = False
                self._traceback_buffer = []
                self._add_event("chat", speaker="Панель", text="Запускаю Helper…")
                self._add_event("status", running=True)
                self._process_output_tail.clear()
                self.reader_thread = threading.Thread(target=self._read_process_output, args=(process,), daemon=True)
                self.reader_thread.start()
                self._refresh_tray()
                return {"ok": True, "pid": process.pid}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def stop_helper(self) -> dict[str, Any]:
        try:
            if self._folder_operation_active:
                return {"ok": False, "error": "Сейчас выполняется шифрование или расшифровка папки. Остановить Helper до завершения операции нельзя."}
            root = self._require_project()
            with self.process_lock:
                process = self.process
                if process is None or process.poll() is not None:
                    self.process = None
                    return {"ok": True, "already_stopped": True}
                stop_paths = (
                    _helper_stop_signal(root),
                    root / "data" / "helper" / ".helper_panel_stop",
                    root / "data" / "jarvis" / ".helper_panel_stop",
                )
                for stop_path in stop_paths:
                    try:
                        stop_path.parent.mkdir(parents=True, exist_ok=True)
                        stop_path.write_text("stop", encoding="utf-8")
                    except OSError as signal_error:
                        self._add_event("error", title="Сигнал остановки Helper", detail=f"{stop_path}: {signal_error}")
                self._helper_stopping = True
                self._add_event("chat", speaker="Панель", text="Отправлена команда остановки Helper…")
                self._refresh_tray()
                threading.Thread(target=self._stop_fallback, args=(process,), daemon=True).start()
                return {"ok": True, "stopping": True}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def _stop_fallback(self, process: subprocess.Popen[str]) -> None:
        try:
            process.wait(timeout=20)
        except subprocess.TimeoutExpired:
            self._add_event("error", title="Helper не ответил на мягкую остановку", detail="Через 20 секунд процесс ещё работал. Панель завершает его принудительно.")
            try:
                process.terminate()
                process.wait(timeout=3)
            except Exception:
                try:
                    process.kill()
                except Exception:
                    pass

    def _ingest_mic_levels(self, payload: str) -> None:
        try:
            values = [max(0, min(100, int(float(x)))) for x in payload.split(",") if x.strip()]
        except ValueError:
            return
        if not values:
            return
        self._mic_levels = values[:8]
        self._mic_seq += 1
        self._mic_levels_ts = time.monotonic()

    def get_live_status(self) -> dict[str, Any]:
        """Cheap status snapshot for the always-visible sidebar indicator."""
        process = self.process
        running = process is not None and process.poll() is None
        if not running:
            phase = "stopped"
        elif self._helper_stopping:
            phase = "stopping"
        elif not self._helper_ready:
            phase = "starting"
        else:
            phase = "ready"
        age = (time.monotonic() - self._mic_levels_ts) if self._mic_levels_ts else None
        return {
            "ok": True, "running": running, "phase": phase,
            "listening": bool(running and self._orb_active),
            "mic_enabled": bool(self._microphone_enabled),
            "ptt_enabled": bool(self._push_to_talk_enabled),
            "hotkey": self._push_to_talk_hotkey,
            "hotkey_down": bool(self._hotkey_down),
            "mic_levels": list(self._mic_levels), "mic_seq": self._mic_seq,
            "mic_age": age,
            "folder_operation": dict(self._folder_operation_progress or {"active": False}),
        }

    def restart_helper(self) -> dict[str, Any]:
        """Stop helper (if running), wait for the process to exit, then start it again."""
        try:
            process = self.process
            if process is not None and process.poll() is None:
                result = self.stop_helper()
                if not result.get("ok"):
                    return result
                deadline = time.monotonic() + 15
                while time.monotonic() < deadline:
                    current = self.process
                    if current is None or current.poll() is not None:
                        break
                    time.sleep(0.15)
                else:
                    return {"ok": False, "error": "Helper не завершился за 15 секунд. Остановку можно повторить вручную."}
                thread = self.reader_thread
                if thread is not None and thread.is_alive():
                    thread.join(timeout=3)
            return self.start_helper()
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def run_protocol_now(self, protocol_id: str) -> dict[str, Any]:
        """Ask the running helper to execute a protocol exactly as if its phrase had been spoken."""
        try:
            root = self._require_project()
            process = self.process
            if process is None or process.poll() is not None:
                return {"ok": False, "error": "Сначала запусти Helper: протокол выполняется внутри него."}
            if not self._helper_ready:
                return {"ok": False, "error": "Helper ещё запускается. Подожди, пока он будет готов слушать."}
            state = self.get_state()
            if not state.get("ok"):
                return {"ok": False, "error": state.get("error", "Проект не подключён.")}
            protocol = next((p for p in state.get("protocols", []) if p.get("id") == str(protocol_id)), None)
            if not protocol:
                return {"ok": False, "error": "Протокол не найден."}
            if not protocol.get("available", True) or not protocol.get("enabled", True):
                return {"ok": False, "error": "Протокол отключён. Включи его переключателем справа."}
            phrases = [str(protocol.get("trigger", "")), *[str(x) for x in (protocol.get("aliases") or [])]]
            phrase = next((x.strip() for x in phrases if x.strip()), "")
            if not phrase:
                return {"ok": False, "error": "У протокола нет голосовой команды. Задай её в настройках протокола."}
            _atomic_json_write(_helper_config_path(root).parent / ".helper_panel_run.json",
                               {"phrase": phrase, "protocol_id": str(protocol_id), "created_at": time.time()})
            self._add_event("chat", speaker="Панель", text=f"Запускаю протокол «{protocol.get('title', phrase)}» из панели…")
            return {"ok": True, "phrase": phrase}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    _ACCENT_RE = re.compile(r"^#[0-9a-fA-F]{6}$")

    @classmethod
    def _sanitize_ui_prefs(cls, value: Any) -> dict[str, Any]:
        clean: dict[str, Any] = {}
        if not isinstance(value, dict):
            return clean
        accent = value.get("accent")
        if isinstance(accent, str) and cls._ACCENT_RE.match(accent.strip()):
            clean["accent"] = accent.strip().lower()
        stats_protocol_color = value.get("stats_protocol_color")
        if isinstance(stats_protocol_color, str) and cls._ACCENT_RE.match(stats_protocol_color.strip()):
            clean["stats_protocol_color"] = stats_protocol_color.strip().lower()
        raw_module_colors = value.get("module_icon_colors")
        if isinstance(raw_module_colors, dict):
            module_colors: dict[str, str] = {}
            for module_id in ("helper", "folders", "weather", "pins"):
                raw_color = raw_module_colors.get(module_id)
                if isinstance(raw_color, str) and cls._ACCENT_RE.match(raw_color.strip()):
                    module_colors[module_id] = raw_color.strip().lower()
            if module_colors:
                clean["module_icon_colors"] = module_colors
        layout = value.get("protocol_layout")
        if isinstance(layout, dict):
            groups: list[dict[str, Any]] = []
            seen: set[str] = set()
            for raw in layout.get("groups", []) if isinstance(layout.get("groups"), list) else []:
                if not isinstance(raw, dict):
                    continue
                gid = str(raw.get("id", "")).strip()[:40]
                name = str(raw.get("name", "")).strip()[:60]
                if gid and name and gid not in seen and len(groups) < 40:
                    seen.add(gid)
                    group_item = {"id": gid, "name": name, "collapsed": bool(raw.get("collapsed", False))}
                    icon = raw.get("icon")
                    if isinstance(icon, str) and icon.strip() and len(icon.strip()) <= 32:
                        group_item["icon"] = icon.strip()
                    color = raw.get("color")
                    if isinstance(color, str) and cls._ACCENT_RE.match(color.strip()):
                        group_item["color"] = color.strip().lower()
                    groups.append(group_item)
            assign: dict[str, str] = {}
            raw_assign = layout.get("assign", {})
            if isinstance(raw_assign, dict):
                for pid, gid in list(raw_assign.items())[:500]:
                    if str(gid) in seen:
                        assign[str(pid)[:80]] = str(gid)
            order = [str(x)[:80] for x in layout.get("order", [])[:500]] if isinstance(layout.get("order"), list) else []
            clean["protocol_layout"] = {"groups": groups, "assign": assign, "order": order}
        favorites = value.get("protocol_favorites")
        if isinstance(favorites, list):
            seen_favorites: set[str] = set()
            clean_favorites: list[str] = []
            for raw_id in favorites[:500]:
                if not isinstance(raw_id, str):
                    continue
                pid = raw_id.strip()[:80]
                if pid and pid not in seen_favorites:
                    seen_favorites.add(pid)
                    clean_favorites.append(pid)
                    if len(clean_favorites) >= 100:
                        break
            clean["protocol_favorites"] = clean_favorites
        appearance = value.get("protocol_appearance")
        if isinstance(appearance, dict):
            clean_appearance: dict[str, dict[str, str]] = {}
            for raw_id, raw_style in list(appearance.items())[:500]:
                if not isinstance(raw_style, dict):
                    continue
                pid = str(raw_id).strip()[:80]
                if not pid:
                    continue
                style: dict[str, str] = {}
                icon = raw_style.get("icon")
                if isinstance(icon, str) and icon.strip() and len(icon.strip()) <= 32:
                    style["icon"] = icon.strip()
                color = raw_style.get("color")
                if isinstance(color, str) and cls._ACCENT_RE.match(color.strip()):
                    style["color"] = color.strip().lower()
                if style:
                    clean_appearance[pid] = style
            clean["protocol_appearance"] = clean_appearance

        def sanitize_layout(raw_layout: Any, key_prefix: str) -> dict[str, Any] | None:
            if not isinstance(raw_layout, dict):
                return None
            groups: list[dict[str, Any]] = []
            seen: set[str] = set()
            raw_groups = raw_layout.get("groups", [])
            if isinstance(raw_groups, list):
                for raw in raw_groups[:60]:
                    if not isinstance(raw, dict):
                        continue
                    gid = str(raw.get("id", "")).strip()[:40]
                    name = str(raw.get("name", "")).strip()[:60]
                    if not gid or not name or gid in seen:
                        continue
                    seen.add(gid)
                    group = {"id": gid, "name": name, "collapsed": bool(raw.get("collapsed", False))}
                    icon = raw.get("icon")
                    if isinstance(icon, str) and icon.strip() and len(icon.strip()) <= 32:
                        group["icon"] = icon.strip()
                    color = raw.get("color")
                    if isinstance(color, str) and cls._ACCENT_RE.match(color.strip()):
                        group["color"] = color.strip().lower()
                    groups.append(group)
            assign: dict[str, str] = {}
            raw_assign = raw_layout.get("assign", {})
            if isinstance(raw_assign, dict):
                for item_id, gid in list(raw_assign.items())[:1000]:
                    clean_id, clean_gid = str(item_id).strip()[:256], str(gid).strip()[:40]
                    if clean_id and clean_gid in seen:
                        assign[clean_id] = clean_gid
            order_raw = raw_layout.get("order", [])
            order = list(dict.fromkeys(str(x).strip()[:256] for x in order_raw[:1000] if str(x).strip())) if isinstance(order_raw, list) else []
            return {"groups": groups, "assign": assign, "order": order}

        app_layout = sanitize_layout(value.get("application_layout"), "application")
        if app_layout is not None:
            clean["application_layout"] = app_layout

        folder_layout = sanitize_layout(value.get("folder_layout"), "folder")
        if folder_layout is not None:
            clean["folder_layout"] = folder_layout

        app_appearance = value.get("application_appearance")
        if isinstance(app_appearance, dict):
            clean_app_appearance: dict[str, dict[str, str]] = {}
            for raw_id, raw_style in list(app_appearance.items())[:1000]:
                if not isinstance(raw_style, dict):
                    continue
                app_id = str(raw_id).strip()[:256]
                if not app_id:
                    continue
                style: dict[str, str] = {}
                icon = raw_style.get("icon")
                if isinstance(icon, str) and icon.strip() and len(icon.strip()) <= 32:
                    style["icon"] = icon.strip()
                color = raw_style.get("color")
                if isinstance(color, str) and cls._ACCENT_RE.match(color.strip()):
                    style["color"] = color.strip().lower()
                if style:
                    clean_app_appearance[app_id] = style
            clean["application_appearance"] = clean_app_appearance

        orb_animation = value.get("orb_animation")
        if isinstance(orb_animation, bool):
            clean["orb_animation"] = orb_animation
        update_check = value.get("update_check")
        if isinstance(update_check, bool):
            clean["update_check"] = update_check
        fullscreen_key = str(value.get("fullscreen_key", "")).strip().upper()
        if re.fullmatch(r"F([1-9]|1[0-2])", fullscreen_key):
            clean["fullscreen_key"] = fullscreen_key
        raw_note_hotkey = value.get("folder_note_hotkey")
        if isinstance(raw_note_hotkey, dict):
            key = str(raw_note_hotkey.get("key", "N")).strip().upper()
            if key not in PTT_VIRTUAL_KEYS:
                key = "N"
            hotkey = {
                "enabled": bool(raw_note_hotkey.get("enabled", False)),
                "key": key,
                "ctrl": bool(raw_note_hotkey.get("ctrl", True)),
                "alt": bool(raw_note_hotkey.get("alt", True)),
                "shift": bool(raw_note_hotkey.get("shift", False)),
            }
            if not (hotkey["ctrl"] or hotkey["alt"] or hotkey["shift"]) and not re.fullmatch(r"F\d+", key):
                hotkey["ctrl"] = True  # a bare letter/digit would hijack normal typing in Explorer
            clean["folder_note_hotkey"] = hotkey
        collapsed = value.get("sidebar_nav_collapsed")
        if isinstance(collapsed, list):
            clean["sidebar_nav_collapsed"] = list(dict.fromkeys(
                str(x).strip() for x in collapsed[:10]
                if str(x).strip() in {"work", "settings", "diagnostics"}
            ))
        return clean

    def get_ui_prefs(self) -> dict[str, Any]:
        try:
            return {"ok": True, "prefs": self._sanitize_ui_prefs(self._load_local_settings().get("ui_prefs"))}
        except Exception as exc:
            return {"ok": False, "prefs": {}, "error": str(exc)}

    def save_ui_prefs(self, prefs: dict[str, Any]) -> dict[str, Any]:
        try:
            current = self._sanitize_ui_prefs(self._load_local_settings().get("ui_prefs"))
            current.update(self._sanitize_ui_prefs(prefs))
            self._save_local_settings({"ui_prefs": current})
            self._refresh_note_hotkey_cfg()
            return {"ok": True, "prefs": current}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def send_chat(self, text: str) -> dict[str, Any]:
        raw = str(text or "").strip()
        normalized = _norm(raw)
        if not normalized:
            return {"ok": False, "error": "Напиши «Запуск» или «Остановка»."}
        self._add_event("user", text=raw)
        if normalized in {"запуск", "запусти", "старт", "включи helper", "запусти helper"}:
            result = self.start_helper()
        elif normalized in {"остановка", "останови", "стоп", "выключись", "останови helper", "выключи helper"}:
            result = self.stop_helper()
        elif normalized in {"статус", "состояние"}:
            running = self.process is not None and self.process.poll() is None
            self._add_event("chat", speaker="Helper", text="Я работаю." if running else "Сейчас я остановлен.")
            result = {"ok": True, "running": running}
        else:
            self._add_event("chat", speaker="Панель", text="Пока здесь доступны команды «Запуск», «Остановка» и «Статус». Голосовые команды по-прежнему произносятся микрофону.")
            result = {"ok": True, "unsupported": True}
        if not result.get("ok"):
            self._add_event("error", title="Не удалось выполнить действие панели", detail=str(result.get("error", "Неизвестная ошибка")))
        return result

    def get_updates(self, after_id: int = 0) -> dict[str, Any]:
        with self.event_lock:
            new_events = [event for event in self.events if event["id"] > int(after_id)]
            latest = self.event_id
        running = self.process is not None and self.process.poll() is None
        return {"events": new_events, "latest_id": latest, "running": running}

    def _check_configured_path(self, raw_path: str, kind: str = "path") -> dict[str, Any]:
        raw = str(raw_path or "").strip().strip('"')
        if not raw:
            return {"exists": kind == "application", "reason": "Встроенная команда Windows" if kind == "application" else "Путь не задан", "resolved": ""}
        expanded = os.path.expandvars(os.path.expanduser(raw))
        candidate = Path(expanded)
        if kind == "folder":
            exists = candidate.is_dir()
        elif kind == "application":
            exists = candidate.is_file()
        else:
            exists = candidate.exists()
        if kind == "application" and not exists and not any(sep in expanded for sep in ("\\", "/")):
            exists = shutil.which(expanded) is not None
        reason = "Путь найден" if exists else ("Папка не существует или носитель отключён" if kind == "folder" else "Файл приложения не найден или носитель отключён")
        return {"exists": bool(exists), "reason": reason, "resolved": str(candidate)}

    @staticmethod
    def _stats_trim_days(days: Any, keep: int = 400) -> dict[str, int]:
        if not isinstance(days, dict):
            return {}
        cleaned: dict[str, int] = {}
        for key, value in days.items():
            try:
                datetime.strptime(str(key), "%Y-%m-%d")
                cleaned[str(key)] = max(0, int(value))
            except (TypeError, ValueError):
                continue
        return dict(sorted(cleaned.items())[-keep:])

    def get_command_stats(self, period: str = "all") -> dict[str, Any]:
        """Totals, rankings and per-day history for successfully completed commands/protocols.

        period: "all" (default), "today", "7" or "30". Per-day history starts when the
        panel first records a completion with this version; older counts are only in "all".
        """
        try:
            root = self._require_project()
            payload = _safe_read_json(_helper_data_path(root, "command_stats.json"), {"schema_version": 2, "items": []})
            items = payload.get("items", []) if isinstance(payload, dict) else []
            if not isinstance(items, list): items = []
            daily_raw = payload.get("daily", {}) if isinstance(payload, dict) else {}
            daily: dict[str, dict[str, int]] = {}
            if isinstance(daily_raw, dict):
                for key, value in daily_raw.items():
                    try:
                        datetime.strptime(str(key), "%Y-%m-%d")
                        daily[str(key)] = {"commands": max(0, int((value or {}).get("commands", 0))),
                                           "protocols": max(0, int((value or {}).get("protocols", 0)))}
                    except (TypeError, ValueError, AttributeError):
                        continue
            period = str(period or "all")
            window: set[str] | None = None
            if period in {"today", "7", "30"}:
                span = 1 if period == "today" else int(period)
                today_date = datetime.now().date()
                window = {(today_date - timedelta(days=n)).isoformat() for n in range(span)}
            protocol_ids = {"open_my_site", "close_my_site", "valorant_protocol", "continue_valorant", "restore_colors"}
            normalized: list[dict[str, Any]] = []
            for raw in items:
                if not isinstance(raw, dict):
                    continue
                # The protected Folders voice route must not be disclosed in the
                # public command catalogue or statistics leaderboard.
                if str(raw.get("id", "")) == "folder_codewords" or str(raw.get("group_id", "")) == "folder_codewords":
                    continue
                item = dict(raw)
                kind = str(item.get("type", ""))
                if kind not in {"command", "protocol"}:
                    kind = "protocol" if str(item.get("id", "")) in protocol_ids else "command"
                item["type"] = kind
                try: total_count = max(0, int(item.get("count", 0)))
                except (TypeError, ValueError): total_count = 0
                item["total_count"] = total_count
                days = self._stats_trim_days(item.get("days"))
                if window is None:
                    item["count"] = total_count
                else:
                    item["count"] = sum(v for d, v in days.items() if d in window)
                item.pop("days", None)
                if item["count"] > 0 or window is None:
                    normalized.append(item)
            commands = sorted([x for x in normalized if x["type"] == "command"], key=lambda x: x["count"], reverse=True)
            protocols = sorted([x for x in normalized if x["type"] == "protocol"], key=lambda x: x["count"], reverse=True)
            totals = {
                "commands": sum(x["count"] for x in commands),
                "protocols": sum(x["count"] for x in protocols),
            }
            today_key = datetime.now().date().isoformat()
            today = daily.get(today_key, {"commands": 0, "protocols": 0})
            last_item = max((x for x in normalized if x.get("last_used")), key=lambda x: str(x.get("last_used")), default=None)
            if window is not None and last_item is not None and not last_item.get("count"):
                last_item = None
            daily_list = [{"date": d, **daily[d]} for d in sorted(daily)[-120:]]
            return {"ok": True, "period": period,
                    "items": sorted(normalized, key=lambda x: x["count"], reverse=True)[:100],
                    "commands": commands[:50], "protocols": protocols[:50], "totals": totals,
                    "today": today, "daily": daily_list,
                    "tracking_since": daily_list[0]["date"] if daily_list else None,
                    "last": ({"title": last_item.get("title") or last_item.get("id"), "type": last_item["type"],
                              "last_used": last_item.get("last_used")} if last_item else None)}
        except Exception as exc:
            return {"ok": False, "items": [], "commands": [], "protocols": [], "daily": [],
                    "today": {"commands": 0, "protocols": 0}, "last": None,
                    "totals": {"commands": 0, "protocols": 0}, "error": str(exc)}

    def reset_command_stats(self) -> dict[str, Any]:
        """Clear all usage statistics. The previous payload is returned so the UI can offer Undo."""
        try:
            root = self._require_project()
            path = _helper_data_path(root, "command_stats.json")
            previous = _safe_read_json(path, {"schema_version": 2, "items": []})
            _atomic_json_write(path, {"schema_version": 2, "items": [], "daily": {}})
            self._add_event("system", text="Статистика команд и протоколов сброшена.")
            return {"ok": True, "backup": previous}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def restore_command_stats(self, backup: dict[str, Any]) -> dict[str, Any]:
        try:
            if not isinstance(backup, dict) or not isinstance(backup.get("items", []), list):
                return {"ok": False, "error": "Нет данных для восстановления."}
            root = self._require_project()
            path = _helper_data_path(root, "command_stats.json")
            _atomic_json_write(path, backup)
            self._add_event("system", text="Статистика восстановлена.")
            return {"ok": True}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def _record_command_usage(self, event: dict[str, Any]) -> None:
        """Persist one successful command/protocol completion (not just a phrase match)."""
        try:
            root = self._require_project()
            path = _helper_data_path(root, "command_stats.json")
            payload = _safe_read_json(path, {"schema_version": 2, "items": []})
            items = payload.get("items", []) if isinstance(payload, dict) else []
            if not isinstance(items, list): items = []
            daily = payload.get("daily", {}) if isinstance(payload, dict) else {}
            if not isinstance(daily, dict): daily = {}
            legacy_protocol_ids = {"open_my_site", "close_my_site", "valorant_protocol", "continue_valorant", "restore_colors"}
            for old_item in items:
                if isinstance(old_item, dict) and str(old_item.get("type", "")) not in {"command", "protocol"}:
                    old_item["type"] = "protocol" if str(old_item.get("id", "")) in legacy_protocol_ids else "command"
            kind = "protocol" if str(event.get("type", "command")) == "protocol" else "command"
            group_id = str(event.get("group_id") or "")
            title = str(event.get("title") or event.get("command") or "Неопознанная команда")
            key = group_id or _norm(title)[:100]
            now_dt = datetime.now()
            now = now_dt.isoformat(timespec="seconds")
            today_key = now_dt.date().isoformat()
            entry = next((x for x in items if isinstance(x, dict) and str(x.get("id")) == key and str(x.get("type", "command")) == kind), None)
            if entry is None:
                entry = {"id": key, "type": kind, "title": title, "count": 0, "last_used": now}
                items.append(entry)
            entry["type"] = kind
            entry["title"] = title
            entry["count"] = int(entry.get("count", 0)) + 1
            entry["last_used"] = now
            days = self._stats_trim_days(entry.get("days"))
            days[today_key] = days.get(today_key, 0) + 1
            entry["days"] = dict(sorted(days.items())[-400:])
            day_bucket = daily.get(today_key) if isinstance(daily.get(today_key), dict) else {"commands": 0, "protocols": 0}
            field = "protocols" if kind == "protocol" else "commands"
            day_bucket[field] = int(day_bucket.get(field, 0)) + 1
            day_bucket.setdefault("commands", 0)
            day_bucket.setdefault("protocols", 0)
            daily[today_key] = day_bucket
            daily = dict(sorted(daily.items())[-400:])
            payload = {"schema_version": 2, "items": sorted(items, key=lambda x: int(x.get("count", 0)), reverse=True)[:200], "daily": daily}
            _atomic_json_write(path, payload)
        except Exception as exc:
            self._add_event("error", title="Статистика команд", detail=str(exc))

    def add_alias_from_recognition(self, phrase: str, group_id: str, target: str = "", mode: str = "prefix") -> dict[str, Any]:
        try:
            raw_phrase = _norm(phrase)
            if not raw_phrase or len(raw_phrase) > 100:
                return {"ok": False, "error": "Распознанная фраза пуста или слишком длинная."}
            reference = self._load_reference()
            group = next((g for g in reference.get("command_groups", []) if isinstance(g, dict) and str(g.get("id")) == str(group_id)), None)
            if not group:
                return {"ok": False, "error": "Не удалось определить команду, к которой добавить вариант."}
            if str(group_id) == "folder_codewords":
                return {"ok": False, "error": "Эти команды доступны только в защищённых настройках Folders."}
            patterns = group.get("patterns", []) if isinstance(group.get("patterns"), list) else []
            phrases = group.get("phrases", []) if isinstance(group.get("phrases"), list) else []
            default_target = str(target or "").strip()
            if not default_target:
                default_target = next((str(x).split("{", 1)[0].strip() for x in patterns if str(x).split("{", 1)[0].strip()), "")
                if not default_target and phrases: default_target = str(phrases[0])
            if not default_target:
                return {"ok": False, "error": "Для этой команды не найдено безопасное целевое выражение. Добавь вариант вручную через справочник."}
            payload = self._get_alias_payload()
            aliases = [x for x in payload.get("aliases", []) if isinstance(x, dict)]
            if any(str(x.get("group_id")) == str(group_id) and _norm(x.get("phrase", "")) == raw_phrase for x in aliases):
                return {"ok": True, "already_exists": True, "message": "Такой вариант уже существует."}
            aliases.append({"id": f"{group_id}:{raw_phrase}", "group_id": str(group_id), "phrase": raw_phrase, "target": default_target, "mode": mode if mode in {"exact", "prefix"} else "prefix", "enabled": True})
            saved = self.save_aliases(aliases)
            if saved.get("ok"):
                self._add_event("system", text=f"Из журнала добавлен вариант «{raw_phrase}» к команде «{group.get('title', group_id)}». ")
            return {**saved, "phrase": raw_phrase, "group_id": group_id, "title": str(group.get("title", group_id)), "target": default_target}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def check_configured_paths(self) -> dict[str, Any]:
        """Check configured paths on demand, never during application startup."""
        try:
            config = self._get_config()
            invalid: list[dict[str, Any]] = []
            paths: list[dict[str, Any]] = []
            checked = 0
            apps = config.get("applications", {})
            seen: set[str] = set()
            if isinstance(apps, dict):
                for alias, raw in apps.items():
                    # Application values may be alternate-path lists in older configs.
                    candidates = raw if isinstance(raw, (list, tuple)) else [raw]
                    for raw_candidate in candidates:
                        path = str(raw_candidate or "").strip()
                        if not path or path.casefold() in seen:
                            continue
                        seen.add(path.casefold())
                        checked += 1
                        status = self._check_configured_path(path, "application")
                        item = {"kind": "application", "name": str(alias), "path": path,
                                "exists": bool(status["exists"]), "reason": str(status["reason"])}
                        paths.append(item)
                        if not status["exists"]:
                            invalid.append(item)
            xampp_path = str(config.get("xampp_control_panel_path", "") or "").strip()
            if xampp_path and xampp_path.casefold() not in seen:
                checked += 1
                status = self._check_configured_path(xampp_path, "application")
                item = {"kind": "application", "name": "XAMPP Control Panel", "path": xampp_path,
                        "exists": bool(status["exists"]), "reason": str(status["reason"])}
                paths.append(item)
                if not status["exists"]:
                    invalid.append(item)
            for folder in config.get("folders", []) if isinstance(config.get("folders"), list) else []:
                if not isinstance(folder, dict):
                    continue
                path = str(folder.get("path", ""))
                checked += 1
                status = self._check_configured_path(path, "folder")
                item = {"kind": "folder", "name": str(folder.get("name", "Папка")), "path": path,
                        "exists": bool(status["exists"]), "reason": str(status["reason"])}
                paths.append(item)
                if not status["exists"]:
                    invalid.append(item)
            return {"ok": True, "paths": paths, "invalid": invalid,
                    "checked": checked, "invalid_count": len(invalid)}
        except Exception as exc:
            return {"ok": False, "error": str(exc), "paths": [], "invalid": []}

    def preview_protocol(self, protocol_id: str) -> dict[str, Any]:
        """Return a read-only protocol dry run. Never launches, clicks or sends keys."""
        try:
            state = self.get_state()
            if not state.get("ok"):
                return {"ok":False, "error":state.get("error", "Проект не подключён.")}
            protocol = next((p for p in state.get("protocols", []) if p.get("id") == protocol_id), None)
            if not protocol:
                return {"ok":False, "error":"Протокол не найден."}
            config = self._get_config()
            app_map = config.get("applications", {}) if isinstance(config.get("applications"), dict) else {}
            button_calibrations = config.get("button_calibrations", {}) if isinstance(config.get("button_calibrations"), dict) else {}
            steps = protocol.get("steps", []) if isinstance(protocol.get("steps"), list) else []
            preview = []
            for index, step in enumerate(steps, 1):
                if not isinstance(step, dict):
                    preview.append({"number":index, "title":f"Шаг {index}", "description":"Некорректная запись шага.", "status":"warn", "note":"Шаг пропущен при проверке структуры."})
                    continue
                kind = str(step.get("kind") or step.get("type") or "")
                title = str(step.get("title") or step.get("label") or step.get("type") or f"Шаг {index}")
                description = str(step.get("description") or "")
                status, note = "info", "Будет выполнено только при реальном запуске протокола."

                if kind in {"launch_app", "launch"}:
                    alias = str(step.get("app_alias", "")).strip()
                    if alias:
                        app_key = next((k for k in app_map if _norm(k) == _norm(alias)), None)
                        path = str(app_map.get(app_key, "") or "") if app_key is not None else ""
                        if not path and _norm(alias) in {_norm("xampp"), _norm("панель xampp")}:
                            path = str(config.get("xampp_control_panel_path", "") or "")
                        path_status = self._check_configured_path(path, "application") if path else {"exists":False, "reason":"Приложение не найдено в data\\helper\\applications.json."}
                        status = "ok" if path_status["exists"] else "warn"
                        note = f"Путь найден: {path}" if path_status["exists"] else f"Путь приложения «{alias}» не подтверждён: {path_status['reason']}"
                    else:
                        note = "Встроенный шаг запуска. Конкретное приложение проверяется самим протоколом."
                elif kind in {"wait_confirmation", "confirm"}:
                    prompt = str(step.get("prompt") or "Ожидается голосовое подтверждение пользователя.")
                    note = f"Будет ожидаться подтверждение: {prompt} Никаких действий не выполняется."
                elif kind == "delay":
                    seconds = step.get("seconds", 0)
                    note = f"Запланирована пауза {seconds} с. Во время пробного прогона ожидания нет."
                elif kind in {"click", "nvidia", "nvidia_desktop", "riot", "xampp"}:
                    calibration = str(step.get("calibration") or step.get("calibration_id") or kind).strip()
                    if calibration in button_calibrations:
                        item = button_calibrations[calibration]
                        status = "ok"
                        note = f"Найдена пользовательская калибровка «{item.get('label', calibration) if isinstance(item, dict) else calibration}». Клики не выполняются."
                    else:
                        cal_file_name = "nvidia_ui_calibration.json" if calibration in {"nvidia", "nvidia_desktop"} else "riot_ui_calibration.json" if calibration == "riot" else f"{calibration}_ui_calibration.json"
                        cal_file = _helper_module_dir(self._require_project()) / "calibrations" / cal_file_name
                        if cal_file.is_file():
                            status, note = "ok", f"Файл калибровки найден: {cal_file.name}. Клики не выполняются."
                        elif kind in {"click", "xampp"}:
                            status, note = "warn", f"Калибровка «{calibration}» не найдена. Нажатия не выполняются."
                        else:
                            note = "Шаг использует встроенную логику протокола; отдельный файл калибровки не требуется для этого описания."
                elif kind == "open_url":
                    url = str(step.get("url", "")).strip()
                    status = "ok" if url.startswith(("http://", "https://")) else "warn"
                    note = "Адрес проверен; сайт не открывается." if status == "ok" else "Некорректный адрес. Открытие не выполняется."
                elif kind == "process":
                    note = "Проверка или завершение процесса описано в шаге, но процессы не запускаются и не завершаются."

                action_details = step.get("actions", [])
                if isinstance(action_details, list) and action_details:
                    details = "; ".join(
                        f"{str(action.get('title', 'Действие'))}: {str(action.get('detail', ''))}"
                        for action in action_details if isinstance(action, dict)
                    )
                    if details:
                        description = (description + " Действия: " + details).strip()
                preview.append({"number":index, "title":title, "description":description, "status":status, "note":note})
            return {
                "ok":True, "title":protocol.get("title", protocol_id), "steps":preview, "safe":True,
                "message":"Пробный прогон завершён: проверены структура, пути и калибровки. Приложения не запускались, процессы не завершались, мышь и клавиатура не использовались."
            }
        except Exception as exc:
            return {"ok":False, "error":str(exc)}

    def show_choice_overlay(self, payload: dict[str, Any]) -> None:
        """Show folder/file choices in a lightweight native window.

        This deliberately avoids creating a second WebView2 instance. Choice
        events arrive from helper' subprocess-output thread, while WebView2 child
        windows and their JS bridge are tied to the WinForms GUI thread. A small
        Tk window runs its own message loop and communicates through a queue.
        """
        safe_payload = dict(payload or {})
        safe_payload["items"] = [
            dict(item) for item in safe_payload.get("items", []) if isinstance(item, dict)
        ]
        with self._choice_overlay_lock:
            self._choice_payload = safe_payload
            thread = self._choice_overlay_thread
            if thread is None or not thread.is_alive():
                thread = threading.Thread(
                    target=self._choice_overlay_worker,
                    name="helperChoiceOverlay",
                    daemon=True,
                )
                self._choice_overlay_thread = thread
                thread.start()
        self._choice_overlay_queue.put(("show", safe_payload))

    def _choice_overlay_worker(self) -> None:
        """Own the entire Tk UI on a dedicated thread; other threads use its queue."""
        try:
            import tkinter as tk

            root = tk.Tk()
            root.withdraw()
            root.title("Helper — найденные варианты")
            root.overrideredirect(True)
            root.configure(bg="#111b2a")
            root.attributes("-topmost", True)
            root.resizable(False, False)

            panel = tk.Frame(
                root, bg="#111b2a", highlightthickness=1,
                highlightbackground="#527da7", bd=0,
            )
            panel.pack(fill="both", expand=True, padx=8, pady=8)

            header = tk.Frame(panel, bg="#17263a")
            header.pack(fill="x", padx=12, pady=(11, 5))
            heading = tk.Frame(header, bg="#17263a")
            heading.pack(side="left", fill="x", expand=True)
            title_label = tk.Label(
                heading, text="Найдено несколько вариантов", anchor="w",
                justify="left", bg="#17263a", fg="#eaf2ff",
                font=("Segoe UI", 10, "bold"), wraplength=315,
            )
            title_label.pack(fill="x")
            hint_label = tk.Label(
                heading, text="Нажми на нужный пункт или произнеси его номер.",
                anchor="w", justify="left", bg="#17263a", fg="#91aac6",
                font=("Segoe UI", 8), wraplength=315,
            )
            hint_label.pack(fill="x", pady=(3, 0))
            close_button = tk.Button(
                header, text="×", command=lambda: self.hide_choice_overlay(),
                bg="#1a2a3e", fg="#b9c9dc", activebackground="#294766",
                activeforeground="#ffffff", relief="flat", bd=0,
                font=("Segoe UI", 13), width=2, cursor="hand2",
            )
            close_button.pack(side="right", padx=(8, 0), anchor="n")

            list_host = tk.Frame(panel, bg="#111b2a")
            list_host.pack(fill="both", expand=True, padx=12, pady=(4, 8))
            canvas = tk.Canvas(
                list_host, bg="#111b2a", highlightthickness=0,
                bd=0, relief="flat",
            )
            scrollbar = tk.Scrollbar(
                list_host, orient="vertical", command=canvas.yview,
                bg="#1b2b40", troughcolor="#111b2a", activebackground="#527da7",
                relief="flat", bd=0, width=9,
            )
            canvas.configure(yscrollcommand=scrollbar.set)
            canvas.pack(side="left", fill="both", expand=True)
            scrollbar.pack(side="right", fill="y")
            items_frame = tk.Frame(canvas, bg="#111b2a")
            items_window = canvas.create_window((0, 0), window=items_frame, anchor="nw")
            items_frame.bind(
                "<Configure>",
                lambda _event: canvas.configure(scrollregion=canvas.bbox("all")),
            )
            canvas.bind(
                "<Configure>",
                lambda event: canvas.itemconfigure(items_window, width=event.width),
            )

            footer = tk.Label(
                panel, text="Окно не забирает фокус у активного приложения",
                anchor="w", bg="#111b2a", fg="#8da5bf",
                font=("Segoe UI", 7),
            )
            footer.pack(fill="x", padx=13, pady=(0, 10))

            widgets = {
                "root": root,
                "title": title_label,
                "hint": hint_label,
                "canvas": canvas,
                "items_frame": items_frame,
            }
            root.after(35, lambda: self._drain_choice_overlay_queue(widgets))
            root.mainloop()
        except Exception as exc:
            self._add_event(
                "error", title="Окно вариантов",
                detail=(
                    "Не удалось запустить системное окно выбора: "
                    f"{type(exc).__name__}: {exc}. Голосовой выбор по номеру остаётся доступен."
                ),
            )
        finally:
            with self._choice_overlay_lock:
                if self._choice_overlay_thread is threading.current_thread():
                    self._choice_overlay_thread = None

    def _drain_choice_overlay_queue(self, widgets: dict[str, Any]) -> None:
        """Apply queued show/hide/close requests from the Tk thread."""
        root = widgets["root"]
        try:
            while True:
                action, payload = self._choice_overlay_queue.get_nowait()
                if action == "show":
                    self._render_choice_overlay(widgets, payload if isinstance(payload, dict) else {})
                elif action == "hide":
                    root.withdraw()
                elif action == "close":
                    root.destroy()
                    return
        except queue.Empty:
            pass
        except Exception as exc:
            self._add_event(
                "error", title="Окно вариантов",
                detail=f"Не удалось обновить системное окно выбора: {type(exc).__name__}: {exc}",
            )
        try:
            if root.winfo_exists():
                root.after(45, lambda: self._drain_choice_overlay_queue(widgets))
        except Exception:
            pass

    def _render_choice_overlay(self, widgets: dict[str, Any], payload: dict[str, Any]) -> None:
        """Render current items; called only by the Tk owner thread."""
        root = widgets["root"]
        title_label = widgets["title"]
        hint_label = widgets["hint"]
        canvas = widgets["canvas"]
        items_frame = widgets["items_frame"]
        items = payload.get("items", []) if isinstance(payload.get("items"), list) else []
        title_label.configure(text=str(payload.get("title") or f"Найдено вариантов: {len(items)}"))
        hint_label.configure(
            text=("Нажми на нужный пункт или произнеси его номер." if items
                  else "Скажи «отмена», чтобы закрыть ожидание")
        )
        for child in items_frame.winfo_children():
            child.destroy()

        if not items:
            tk_module = __import__("tkinter")
            tk_module.Label(
                items_frame, text="Список вариантов пуст.", anchor="center",
                bg="#111b2a", fg="#9eb2c9", font=("Segoe UI", 9),
                padx=8, pady=18,
            ).pack(fill="x")
        else:
            tk_module = __import__("tkinter")
            for index, item in enumerate(items, start=1):
                name = str(item.get("title") or f"Вариант {index}")
                detail = str(item.get("detail") or "")
                button_text = f"{index}   {name}"
                if detail:
                    button_text += f"\n      {detail}"
                button = tk_module.Button(
                    items_frame, text=button_text, anchor="w", justify="left",
                    wraplength=320, padx=10, pady=8,
                    bg="#142236", fg="#eaf2ff",
                    activebackground="#1b3048", activeforeground="#ffffff",
                    disabledforeground="#92a8c1", relief="flat", bd=0,
                    highlightthickness=1, highlightbackground="#2e435e",
                    highlightcolor="#78c7ff", cursor="hand2",
                    font=("Segoe UI", 9),
                    command=lambda choice_index=index, token=str(payload.get("choice_id", "")): self._choose_from_native_overlay(choice_index, token, title_label),
                )
                button.pack(fill="x", pady=3)

        root.update_idletasks()
        width = 410
        screen_w = max(600, int(root.winfo_screenwidth()))
        screen_h = max(500, int(root.winfo_screenheight()))
        desired_h = 175 + max(1, len(items)) * 55
        height = min(max(245, desired_h), max(245, screen_h - 90))
        x = max(0, screen_w - width - 18)
        y = max(0, screen_h - height - 58)
        root.geometry(f"{width}x{height}+{x}+{y}")
        root.attributes("-topmost", True)
        root.update_idletasks()
        self._set_native_overlay_no_activate(root, x, y, width, height)
        root.deiconify()
        root.update_idletasks()
        # Reassert TOPMOST/NOACTIVATE after Tk maps the window.
        self._set_native_overlay_no_activate(root, x, y, width, height)
        canvas.yview_moveto(0)

    def _choose_from_native_overlay(self, index: int, choice_id: str, title_label: Any) -> None:
        result = self.set_overlay_choice(index, expected_choice_id=choice_id)
        if not result.get("ok"):
            try:
                title_label.configure(text=str(result.get("error") or "Не удалось выбрать вариант"))
            except Exception:
                pass

    @staticmethod
    def _set_native_overlay_no_activate(root: Any, x: int, y: int, width: int, height: int) -> None:
        """Keep the popup above other windows without taking keyboard focus."""
        if os.name != "nt":
            return
        try:
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            try:
                handle_text = str(root.tk.call("wm", "frame", root._w))
                hwnd_value = int(handle_text, 0)
            except Exception:
                hwnd_value = int(root.winfo_id())
            hwnd = ctypes.c_void_p(hwnd_value)
            GWL_EXSTYLE = -20
            WS_EX_NOACTIVATE = 0x08000000
            WS_EX_TOOLWINDOW = 0x00000080
            SWP_NOACTIVATE = 0x0010
            SWP_SHOWWINDOW = 0x0040
            SWP_FRAMECHANGED = 0x0020
            HWND_TOPMOST = ctypes.c_void_p(-1)
            SW_SHOWNOACTIVATE = 4
            user32.GetWindowLongW.argtypes = [ctypes.c_void_p, ctypes.c_int]
            user32.GetWindowLongW.restype = ctypes.c_long
            user32.SetWindowLongW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_long]
            user32.SetWindowLongW.restype = ctypes.c_long
            user32.SetWindowPos.argtypes = [
                ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int, ctypes.c_int,
                ctypes.c_int, ctypes.c_int, ctypes.c_uint,
            ]
            user32.SetWindowPos.restype = ctypes.c_bool
            user32.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
            user32.ShowWindow.restype = ctypes.c_bool
            style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
            user32.SetWindowLongW(hwnd, GWL_EXSTYLE, style | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW)
            user32.SetWindowPos(
                hwnd, HWND_TOPMOST, x, y, width, height,
                SWP_NOACTIVATE | SWP_SHOWWINDOW | SWP_FRAMECHANGED,
            )
            user32.ShowWindow(hwnd, SW_SHOWNOACTIVATE)
        except Exception:
            # Tk's -topmost attribute remains as a functional fallback.
            pass

    def hide_choice_overlay(self) -> None:
        with self._choice_overlay_lock:
            self._choice_payload = None
            thread = self._choice_overlay_thread
        if thread is not None and thread.is_alive():
            self._choice_overlay_queue.put(("hide", None))

    def destroy_choice_overlay(self) -> None:
        with self._choice_overlay_lock:
            self._choice_payload = None
            thread = self._choice_overlay_thread
        if thread is not None and thread.is_alive():
            self._choice_overlay_queue.put(("close", None))

    def on_main_window_closing(self) -> bool:
        """The X button hides Atroba to the tray; explicit tray exit may close it."""
        if self._folder_operation_active:
            self._add_event("system", text="Закрытие Atroba заблокировано: дождись завершения защиты папки.")
            return False
        if self._allow_window_exit:
            return True
        if os.name != "nt":
            # Hide-to-tray is a Windows-only behavior in this build.
            return True
        if not bool(getattr(self._tray, "icon_added", False)):
            # Never hide the only usable window if the shell icon failed to register.
            self._add_event("error", title="Системный трей", detail="Atroba не скрыт: значок трея ещё не зарегистрирован Windows.")
            return False
        self.hide_main_window()
        return False

    def on_main_window_closed(self) -> None:
        """Stop companion windows when Atroba is explicitly closed."""
        self.destroy_tray_panel()
        self.destroy_choice_overlay()

    def set_overlay_choice(self, index: int, expected_choice_id: str = "") -> dict[str, Any]:
        try:
            root = self._require_project()
            with self._choice_overlay_lock:
                payload = dict(self._choice_payload or {})
                items = payload.get("items", [])
                if not 1 <= int(index) <= len(items):
                    return {"ok":False, "error":"Этот вариант уже недоступен."}
                choice_id = str(payload.get("choice_id", ""))
                if expected_choice_id and expected_choice_id != choice_id:
                    return {"ok":False, "error":"Список уже обновился. Выбери пункт из нового списка."}
            if not choice_id:
                return {"ok":False, "error":"У списка отсутствует идентификатор. Повтори команду."}
            signal = _helper_config_path(root).parent / ".helper_panel_choice.json"
            _atomic_json_write(signal, {"index":int(index), "created_at":time.time(), "choice_id":choice_id})
            self.hide_choice_overlay()
            return {"ok":True}
        except Exception as exc:
            return {"ok":False, "error":str(exc)}

    def _record_pipeline_event(self, payload: dict[str, Any]) -> None:
        stage = str(payload.get("stage", ""))
        if stage == "choices":
            self.show_choice_overlay(payload)
            choice_kind = str(payload.get("kind", "item"))
            event_payload = {key: value for key, value in payload.items() if key not in {"kind", "id"}}
            if payload.get("id") is not None:
                event_payload["pipeline_id"] = str(payload["id"])
            self._add_event("choices", choice_kind=choice_kind, **event_payload)
            return
        if stage == "choices_clear":
            self.hide_choice_overlay()
            self._add_event("choices_clear")
            return
        if stage == "heard":
            phrase = str(payload.get("text", ""))
            matched = self.match_voice_test_phrase(phrase) if phrase else {"matches": [], "command_text": ""}
            match = (matched.get("matches") or [None])[0]
            payload["command_text"] = matched.get("command_text", "")
            payload["match"] = match
            self._pipeline_last_seen = {"text": phrase, "match": match}
        elif stage == "understood":
            payload.setdefault("heard", self._pipeline_last_seen.get("text", ""))
            matched = self.match_voice_test_phrase(str(payload.get("text", "")))
            match = (matched.get("matches") or [None])[0]
            if match:
                payload["match"] = match
                self._pipeline_last_seen["match"] = match
            else:
                payload["reason"] = "Не найдено совпадение в справочнике или пользовательских вариантах. Можно добавить распознанную фразу как вариант, если ниже показана подсказка."
        elif stage == "completed":
            heard = str(payload.get("heard") or self._pipeline_last_seen.get("text", ""))
            command_text = str(payload.get("command", "") or heard)
            match = self._pipeline_last_seen.get("match")
            if not match and command_text:
                matched = self.match_voice_test_phrase(command_text)
                match = (matched.get("matches") or [None])[0]
            if match:
                payload["match"] = match
            status = str(payload.get("status", "completed")).casefold()
            normalized_command = _norm(command_text)
            choice_words = {"первый", "второй", "третий", "четвертый", "четвертый", "пятый", "шестой", "седьмой", "восьмой",
                            "один", "два", "три", "четыре", "пять", "шесть", "семь", "восемь"}
            is_choice_followup = bool(re.fullmatch(r"(?:выбери\s*)?\d+", normalized_command)) or (
                normalized_command in choice_words or
                normalized_command.startswith("номер ") or
                bool(re.fullmatch(r"выбери\s+(?:(?:номер\s+)?(?:первый|второй|третий|четвертый|пятый|шестой|седьмой|восьмой|один|два|три|четыре|пять|шесть|семь|восемь))(?:\s+вариант)?", normalized_command)) or
                bool(re.fullmatch(r"(?:первый|второй|третий|четвертый|пятый|шестой|седьмой|восьмой)\s+вариант", normalized_command))
            )
            if normalized_command in {"отмена", "отмени", "джарвис отмена", "ева отмена"}:
                self._pending_choice_stats = None
            elif status == "pending":
                # Store the initiating command; count it only after successful selection.
                category = str((match or {}).get("category", ""))
                group_id = str((match or {}).get("group_id", ""))
                title = str((match or {}).get("title") or payload.get("title") or command_text or "Команда")
                kind = "protocol" if category == "protocols" or group_id in {"open_my_site", "close_my_site", "valorant_protocol", "continue_valorant", "restore_colors"} else "command"
                self._pending_choice_stats = {"group_id": group_id, "title": title, "type": kind,
                                              "command": command_text, "created_at": time.time()}
            elif status in {"completed", "success", "succeeded", "ok"}:
                stats_event: dict[str, Any] | None = None
                if is_choice_followup and self._pending_choice_stats:
                    pending = self._pending_choice_stats
                    if time.time() - float(pending.get("created_at", 0)) <= 90:
                        stats_event = {k: v for k, v in pending.items() if k != "created_at"}
                    self._pending_choice_stats = None
                elif not is_choice_followup:
                    # A new command abandons any stale pending chooser.
                    self._pending_choice_stats = None
                    group_id = str((match or {}).get("group_id", ""))
                    category = str((match or {}).get("category", ""))
                    title = str((match or {}).get("title") or payload.get("title") or command_text or "Команда")
                    stats_type = "protocol" if category == "protocols" or group_id in {
                        "open_my_site", "close_my_site", "valorant_protocol", "continue_valorant", "restore_colors"
                    } or group_id.startswith("custom:") else "command"
                    # User-defined protocols are not part of the static phrase catalogue.
                    try:
                        config = self._get_config()
                        custom_protocols = config.get("custom_protocols", [])
                        for protocol in custom_protocols if isinstance(custom_protocols, list) else []:
                            if not isinstance(protocol, dict):
                                continue
                            phrases = [protocol.get("trigger", ""), *(protocol.get("aliases", []) if isinstance(protocol.get("aliases"), list) else [])]
                            phrase_keys = {_norm(p) for p in phrases if _norm(p)}
                            if any(normalized_command in {phrase, "протокол " + phrase} for phrase in phrase_keys):
                                stats_type = "protocol"
                                title = str(protocol.get("name") or title)
                                group_id = f"custom:{protocol.get('id', _norm(title))}"
                                break
                    except Exception:
                        pass
                    stats_event = {"group_id": group_id, "title": title, "command": command_text, "type": stats_type}
                if stats_event:
                    self._record_command_usage(stats_event)
                    payload["stats_type"] = str(stats_event.get("type", "command"))
                    payload["title"] = str(stats_event.get("title") or command_text)
            elif status in {"failed", "error", "cancelled"} and not is_choice_followup:
                self._pending_choice_stats = None
        pipeline_id = payload.pop("id", None)
        if pipeline_id is not None:
            payload["pipeline_id"] = str(pipeline_id)
        self._add_event("pipeline", **payload)

    def get_errors(self) -> list[dict[str, Any]]:
        with self.event_lock:
            return [event for event in self.events if event.get("kind") == "error"]



# Keep one desktop Atroba instance per Windows logon session.
_SINGLE_INSTANCE_MUTEX_HANDLE = None
_SINGLE_INSTANCE_MUTEX_NAME = r"Local\Atroba_Desktop_Instance"
_ERROR_ALREADY_EXISTS = 183


def _acquire_single_instance() -> bool:
    """Return False and notify the user when another Atroba is already open."""
    global _SINGLE_INSTANCE_MUTEX_HANDLE
    if os.name != "nt":
        return True

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
    kernel32.CreateMutexW.restype = ctypes.c_void_p
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = ctypes.c_int

    # A copy started before the rename still owns the old mutex name.
    kernel32.OpenMutexW.argtypes = [ctypes.c_uint, ctypes.c_int, ctypes.c_wchar_p]
    kernel32.OpenMutexW.restype = ctypes.c_void_p
    legacy_handle = kernel32.OpenMutexW(0x00100000, False, r"Local\helperControlCenter_Desktop_Instance_2026")  # SYNCHRONIZE
    if legacy_handle:
        kernel32.CloseHandle(legacy_handle)
        ctypes.WinDLL("user32", use_last_error=True).MessageBoxW(
            None, "Старая версия (Control Center) ещё запущена. Закрой её и запусти Atroba снова.", "Atroba", 0x00000040)
        return False

    ctypes.set_last_error(0)
    handle = kernel32.CreateMutexW(None, False, _SINGLE_INSTANCE_MUTEX_NAME)
    error_code = ctypes.get_last_error()
    if not handle:
        raise ctypes.WinError(error_code or ctypes.get_last_error())

    if error_code == _ERROR_ALREADY_EXISTS:
        kernel32.CloseHandle(handle)
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.MessageBoxW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint]
        user32.MessageBoxW.restype = ctypes.c_int
        user32.MessageBoxW(
            None,
            "Atroba уже запущен. Открой уже работающую программу — второй экземпляр не нужен.",
            "Atroba",
            0x00000040,  # MB_ICONINFORMATION | MB_OK
        )
        return False

    # The kernel object remains alive as long as this handle stays open.
    _SINGLE_INSTANCE_MUTEX_HANDLE = handle
    return True


def _release_single_instance() -> None:
    global _SINGLE_INSTANCE_MUTEX_HANDLE
    handle = _SINGLE_INSTANCE_MUTEX_HANDLE
    _SINGLE_INSTANCE_MUTEX_HANDLE = None
    if handle and os.name == "nt":
        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
            kernel32.CloseHandle.restype = ctypes.c_int
            kernel32.CloseHandle(handle)
        except Exception:
            pass

def _create_tray_panel_window(api: "HelperPanelApi") -> None:
    """Create the hidden HTML tray popup AFTER the main WebView is up.

    Creating two WebView2 environments before webview.start() makes the startup depend
    on both initialising at once; a stall in either leaves the main window blank.
    """
    try:
        if os.name != "nt" or api._tray_panel_window is not None:
            return
        if not TRAY_PANEL_FILE.is_file():
            raise FileNotFoundError(f"Не найден HTML панели трея: {TRAY_PANEL_FILE}")
        _startup_log("creating tray panel window")
        tray_html = TRAY_PANEL_FILE.read_text(encoding="utf-8-sig")
        tray_api = TrayPanelApi(api)
        tray_window = webview.create_window(
            "Atroba · Быстрое управление",
            html=tray_html, js_api=tray_api,
            width=356, height=480, min_size=(356, 480),
            hidden=True, frameless=True, easy_drag=False, shadow=True,
            focus=True, on_top=True, confirm_close=False,
            background_color="#0b1019", text_select=False, zoomable=False,
        )
        if tray_window is None:
            raise RuntimeError("pywebview не создал скрытое окно трея.")
        api.register_tray_panel(tray_window, tray_api)
        _startup_log("tray panel window created")
    except Exception as exc:
        # A popup failure must never prevent the regular Atroba window.
        api._tray_panel_init_error = f"Не удалось подготовить HTML-трей: {type(exc).__name__}: {exc}"
        api._add_event("error", title="Системный трей", detail=api._tray_panel_init_error)
        _startup_log(api._tray_panel_init_error)


def main() -> None:
    _startup_log("main() entered")
    if not UI_FILE.is_file():
        raise SystemExit(f"Не найден интерфейс: {UI_FILE}")
    if not _acquire_single_instance():
        _startup_log("another instance is running; exit")
        return
    _startup_log("single instance acquired")
    _start_startup_watchdog()

    api = None
    try:
        api = HelperPanelApi()
        _startup_log("HelperPanelApi created")
        window = webview.create_window(
            "Atroba", str(UI_FILE), js_api=api,
            width=1440, height=940, min_size=(1100, 720), background_color="#0c111b",
        )
        api.main_window = window
        window.events.closing += api.on_main_window_closing
        window.events.closed += api.on_main_window_closed

        def _on_shown(*_args) -> None:
            _startup_log("main window shown")
            api._on_webview_loop_started()
            # The tray popup is built later, on its own thread, once the main
            # window exists. Never block the GUI loop on it.
            if os.name == "nt":
                threading.Timer(1.5, lambda: threading.Thread(
                    target=_create_tray_panel_window, args=(api,), name="TrayPanelInit", daemon=True).start()
                ).start()

        def _on_loaded(*_args) -> None:
            _startup_log("main page loaded")
            _stop_startup_watchdog()

        window.events.shown += _on_shown
        window.events.loaded += _on_loaded

        api.start_desktop_services(window)
        _startup_log("desktop services started; calling webview.start()")
        webview.start(debug=False, http_server=False)
        _startup_log("webview.start() returned")
    finally:
        _stop_startup_watchdog()
        if api is not None:
            try: api.stop_desktop_services()
            except Exception: pass
            try: api.cancel_voice_test()
            except Exception: pass
            try: api.stop_weather()
            except Exception: pass
        _release_single_instance()
        _startup_log("shutdown complete")


if __name__ == "__main__":
    main()
