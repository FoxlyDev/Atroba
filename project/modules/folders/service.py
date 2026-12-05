from __future__ import annotations

import base64
import ctypes
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import unicodedata
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from ctypes import wintypes

from cryptography.hazmat.primitives import hashes, padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC


MAGIC = b"JFC1"
SALT_SIZE = 16
NONCE_SIZE = 12
TAG_SIZE = 16
HEADER_SIZE = 4 + SALT_SIZE + NONCE_SIZE + 4
DEFAULT_ITERATIONS = 450_000
CHUNK_SIZE = 1024 * 1024
VAULT_MASTER_ITERATIONS = 600_000
VAULT_CODEWORD_ITERATIONS = 250_000
VAULT_VERSION = 1
_DPAPI_ENTROPY = b"Jarvis.Folders.CodewordVault.v1"


class _DATA_BLOB(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_ubyte))]


def _dpapi_transform(data: bytes, *, protect: bool) -> bytes:
    """Protect/unprotect a value for the current Windows user using DPAPI."""
    if os.name != "nt":
        raise FolderManagerError("Защищённое хранилище паролей доступно только в Windows.")
    crypt32 = ctypes.WinDLL("Crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("Kernel32", use_last_error=True)
    crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB), wintypes.LPCWSTR,
        ctypes.POINTER(_DATA_BLOB), ctypes.c_void_p, ctypes.c_void_p,
        wintypes.DWORD, ctypes.POINTER(_DATA_BLOB),
    ]
    crypt32.CryptProtectData.restype = wintypes.BOOL
    crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB), ctypes.POINTER(wintypes.LPWSTR),
        ctypes.POINTER(_DATA_BLOB), ctypes.c_void_p, ctypes.c_void_p,
        wintypes.DWORD, ctypes.POINTER(_DATA_BLOB),
    ]
    crypt32.CryptUnprotectData.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    input_buffer = ctypes.create_string_buffer(data, len(data))
    input_blob = _DATA_BLOB(len(data), ctypes.cast(input_buffer, ctypes.POINTER(ctypes.c_ubyte)))
    entropy_buffer = ctypes.create_string_buffer(_DPAPI_ENTROPY, len(_DPAPI_ENTROPY))
    entropy_blob = _DATA_BLOB(len(_DPAPI_ENTROPY), ctypes.cast(entropy_buffer, ctypes.POINTER(ctypes.c_ubyte)))
    output_blob = _DATA_BLOB()
    description = wintypes.LPWSTR()
    flags = 0x1  # CRYPTPROTECT_UI_FORBIDDEN
    if protect:
        ok = crypt32.CryptProtectData(
            ctypes.byref(input_blob), "helper Folder Password", ctypes.byref(entropy_blob),
            None, None, flags, ctypes.byref(output_blob),
        )
    else:
        ok = crypt32.CryptUnprotectData(
            ctypes.byref(input_blob), ctypes.byref(description), ctypes.byref(entropy_blob),
            None, None, flags, ctypes.byref(output_blob),
        )
    if not ok:
        error = ctypes.get_last_error()
        raise FolderManagerError(f"Windows не смогло открыть защищённый пароль (код {error}).")
    try:
        return ctypes.string_at(output_blob.pbData, output_blob.cbData)
    finally:
        if output_blob.pbData:
            kernel32.LocalFree(ctypes.cast(output_blob.pbData, ctypes.c_void_p))
        if description:
            kernel32.LocalFree(ctypes.cast(description, ctypes.c_void_p))


def _dpapi_protect(data: bytes) -> bytes:
    return _dpapi_transform(data, protect=True)


def _dpapi_unprotect(data: bytes) -> bytes:
    return _dpapi_transform(data, protect=False)


class FolderManagerError(RuntimeError):
    pass


def _read_json(path: Path, fallback: Any) -> Any:
    try:
        with path.open("r", encoding="utf-8-sig") as stream:
            return json.load(stream)
    except (OSError, json.JSONDecodeError):
        return fallback


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + f".{uuid.uuid4().hex}.tmp")
    with temp.open("w", encoding="utf-8", newline="\n") as stream:
        json.dump(payload, stream, ensure_ascii=False, indent=4)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temp, path)


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _to_display_date(value: Any) -> str:
    if value is None:
        return "—"
    text = str(value)
    match = re.fullmatch(r"/Date\((\d+)\)/", text)
    try:
        if match:
            dt = datetime.fromtimestamp(int(match.group(1)) / 1000).astimezone()
        else:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.astimezone()
        return dt.strftime("%d.%m.%Y %H:%M")
    except (ValueError, OSError, OverflowError):
        return text


def _legacy_date_now() -> str:
    milliseconds = int(datetime.now(tz=timezone.utc).timestamp() * 1000)
    return f"/Date({milliseconds})/"


def _expand_environment(path: str) -> str:
    expanded = os.path.expandvars(path)
    if os.name == "nt":
        expanded = re.sub(
            r"%([^%]+)%",
            lambda match: os.environ.get(match.group(1), match.group(0)),
            expanded,
        )
    return expanded


def _safe_path(path: str, *, must_exist: bool = True) -> Path:
    raw = _expand_environment(str(path or "").strip().strip('"'))
    if not raw:
        raise FolderManagerError("Укажи путь к папке.")
    candidate = Path(raw).expanduser()
    try:
        resolved = candidate.resolve(strict=must_exist)
    except (OSError, RuntimeError) as exc:
        raise FolderManagerError(f"Не удалось определить путь: {exc}") from exc
    if must_exist and not resolved.is_dir():
        raise FolderManagerError("Указанный путь не является существующей папкой.")
    return resolved


def _derive_key(password: str, salt: bytes, iterations: int) -> bytes:
    if not password:
        raise FolderManagerError("Пароль не может быть пустым.")
    if iterations < 100_000 or iterations > 2_000_000:
        raise FolderManagerError("Недопустимый параметр защиты файла.")
    kdf = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=salt, iterations=iterations)
    return kdf.derive(password.encode("utf-8"))


def _new_file_temp(directory: Path, prefix: str) -> Path:
    fd, name = tempfile.mkstemp(prefix=prefix, suffix=".tmp", dir=str(directory))
    os.close(fd)
    return Path(name)


def _iter_regular_files(folder: Path) -> list[Path]:
    found: list[Path] = []
    for current, dirnames, filenames in os.walk(folder, followlinks=False):
        base = Path(current)
        dirnames[:] = [d for d in dirnames if not (base / d).is_symlink()]
        for filename in filenames:
            item = base / filename
            try:
                if item.is_symlink() or not item.is_file():
                    continue
            except OSError:
                continue
            if filename.casefold().endswith(".locked"):
                continue
            # Never process our own incomplete work files.
            if filename.startswith(".__LEGACYhelper_LOCK_"):
                continue
            found.append(item)
    return found


def _hide_folder(path: Path, hidden: bool) -> None:
    if os.name != "nt":
        return
    flag = "+h" if hidden else "-h"
    # Keep the same hidden + system behavior as the original FolderLocker.
    system_flag = "+s" if hidden else "-s"
    completed = subprocess.run(
        ["attrib", flag, system_flag, str(path)],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if completed.returncode != 0:
        message = (completed.stderr or completed.stdout or "Не удалось изменить атрибуты папки.").strip()
        raise FolderManagerError(message)


class FolderManager:
    """Data and protection layer. Existing JSON schemas remain readable."""

    def __init__(self, data_dir: Path):
        self.data_dir = Path(data_dir)
        self.notes_file = self.data_dir / "folder_data.json"
        self.history_file = self.data_dir / "folders.json"
        self.backup_dir = self.data_dir / "Backups"
        self._lock = threading.RLock()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        if not self.notes_file.exists():
            _write_json(self.notes_file, [])
        if not self.history_file.exists():
            _write_json(self.history_file, {"folders": []})
        self.codeword_vault_file = self.data_dir / "code_words.json"

    @staticmethod
    def _normalise_code_word(value: str) -> str:
        text = unicodedata.normalize("NFKC", str(value or "")).casefold().replace("ё", "е")
        text = re.sub(r"[^\w\s]", " ", text, flags=re.UNICODE)
        return re.sub(r"\s+", " ", text).strip()

    @staticmethod
    def _secret_verifier(secret: str, salt: bytes, iterations: int) -> bytes:
        return hashlib.pbkdf2_hmac("sha256", secret.encode("utf-8"), salt, iterations, dklen=32)

    def _load_codeword_vault(self) -> dict[str, Any]:
        if not self.codeword_vault_file.exists():
            return {"version": VAULT_VERSION, "master": None, "folders": []}
        try:
            payload = _read_json(self.codeword_vault_file, None)
            if not isinstance(payload, dict) or payload.get("version") != VAULT_VERSION:
                raise ValueError("неподдерживаемая версия")
            if not isinstance(payload.get("folders", []), list):
                raise ValueError("повреждён список папок")
            return {"version": VAULT_VERSION, "master": payload.get("master"),
                    "folders": [dict(x) for x in payload.get("folders", []) if isinstance(x, dict)]}
        except Exception as exc:
            raise FolderManagerError(f"Файл кодовых слов повреждён: {exc}") from exc

    def _save_codeword_vault(self, payload: dict[str, Any]) -> None:
        _write_json(self.codeword_vault_file, {
            "version": VAULT_VERSION,
            "master": payload.get("master"),
            "folders": payload.get("folders", []),
        })

    def get_codeword_vault_status(self) -> dict[str, Any]:
        with self._lock:
            payload = self._load_codeword_vault()
            return {"configured": isinstance(payload.get("master"), dict),
                    "entry_count": len(payload.get("folders", []))}

    def setup_codeword_master_password(self, password: str) -> dict[str, Any]:
        secret = str(password or "")
        if len(secret) < 8:
            raise FolderManagerError("Пароль доступа должен содержать не менее 8 символов.")
        if len(secret) > 1024:
            raise FolderManagerError("Пароль доступа слишком длинный.")
        with self._lock:
            payload = self._load_codeword_vault()
            if isinstance(payload.get("master"), dict):
                raise FolderManagerError("Пароль доступа уже настроен. Введи существующий пароль.")
            salt = secrets.token_bytes(16)
            verifier = self._secret_verifier(secret, salt, VAULT_MASTER_ITERATIONS)
            payload["master"] = {"salt": base64.b64encode(salt).decode("ascii"),
                                 "verifier": base64.b64encode(verifier).decode("ascii"),
                                 "iterations": VAULT_MASTER_ITERATIONS}
            self._save_codeword_vault(payload)
        return {"ok": True}

    def verify_codeword_master_password(self, password: str) -> bool:
        with self._lock:
            master = self._load_codeword_vault().get("master")
            if not isinstance(master, dict):
                return False
            try:
                salt = base64.b64decode(master["salt"], validate=True)
                expected = base64.b64decode(master["verifier"], validate=True)
                iterations = int(master.get("iterations", VAULT_MASTER_ITERATIONS))
                if not 100_000 <= iterations <= 2_000_000:
                    return False
                actual = self._secret_verifier(str(password or ""), salt, iterations)
                return hmac.compare_digest(actual, expected)
            except (KeyError, ValueError, TypeError):
                return False

    def _folder_is_locked(self, folder: Path) -> bool:
        try:
            return any(item.is_file() and not item.is_symlink() for item in folder.rglob("*.locked"))
        except OSError:
            return False

    def _verify_locked_folder_password(self, folder: Path, password: str) -> None:
        locked_items = sorted(p for p in folder.rglob("*.locked") if p.is_file() and not p.is_symlink())
        if not locked_items:
            raise FolderManagerError("В папке не найдены зашифрованные файлы .locked.")
        staged: list[Path] = []
        try:
            for encrypted in locked_items:
                temp = _new_file_temp(encrypted.parent, ".__LEGACYhelper_VERIFY_")
                staged.append(temp)
                self._decrypt_to_temp(encrypted, temp, password)
        except Exception as exc:
            if isinstance(exc, FolderManagerError):
                raise FolderManagerError("Пароль не подходит для этой папки или один из файлов повреждён.") from exc
            raise FolderManagerError("Не удалось проверить пароль папки.") from exc
        finally:
            for temp in staged:
                try:
                    temp.unlink(missing_ok=True)
                except OSError:
                    pass

    def _encrypt_folder_password(self, password: str) -> str:
        ciphertext = _dpapi_protect(str(password).encode("utf-8"))
        return base64.b64encode(ciphertext).decode("ascii")

    def _decrypt_folder_password(self, encrypted: str) -> str:
        try:
            ciphertext = base64.b64decode(str(encrypted), validate=True)
            return _dpapi_unprotect(ciphertext).decode("utf-8")
        except FolderManagerError:
            raise
        except Exception as exc:
            raise FolderManagerError("Не удалось расшифровать пароль папки в Windows. Проверь, что используешь ту же учётную запись Windows.") from exc

    @staticmethod
    def _strip_path_format_controls(value: str) -> str:
        """Remove invisible Unicode format characters from a stored Windows path.

        Some Windows UI/shell paths can acquire bidirectional formatting marks when
        copied or passed through a text field. They are not normally part of a folder
        name. We only try this cleaned path when the exact stored path is missing, so
        a real directory whose name intentionally contains such a character wins.
        """
        return "".join(ch for ch in str(value) if unicodedata.category(ch) != "Cf")

    def _resolve_stored_codeword_folder(self, raw_path: str) -> Path:
        expanded = _expand_environment(str(raw_path or "").strip().strip('"'))
        exact = Path(expanded).expanduser()
        try:
            if exact.is_dir():
                return exact.resolve()
        except (OSError, RuntimeError):
            pass

        cleaned_text = self._strip_path_format_controls(expanded)
        if cleaned_text and cleaned_text != expanded:
            cleaned = Path(cleaned_text).expanduser()
            try:
                if cleaned.is_dir():
                    return cleaned.resolve()
            except (OSError, RuntimeError):
                pass
        try:
            return exact.resolve(strict=False)
        except (OSError, RuntimeError):
            return exact

    @classmethod
    def _path_match_key(cls, value: str | Path) -> str:
        raw = _expand_environment(str(value or "")).strip().strip('"')
        exact = Path(raw).expanduser()
        # Prefer an exact existing path; only remove formatting controls as a
        # recovery step, avoiding collisions with intentionally named folders.
        try:
            if exact.exists():
                return os.path.normcase(str(exact.resolve(strict=False))).casefold()
        except (OSError, RuntimeError, ValueError):
            pass
        text = cls._strip_path_format_controls(raw)
        try:
            return os.path.normcase(str(Path(text).expanduser().resolve(strict=False))).casefold()
        except (OSError, RuntimeError, ValueError):
            return os.path.normcase(text).casefold()

    def _find_codeword_entry(self, payload: dict[str, Any], path: Path) -> dict[str, Any] | None:
        key = self._path_match_key(path)
        return next((item for item in payload.get("folders", [])
                     if self._path_match_key(str(item.get("path", ""))) == key), None)

    def get_codeword_entries(self) -> list[dict[str, Any]]:
        with self._lock:
            payload = self._load_codeword_vault()
            entries = []
            migrated = False
            for item in payload.get("folders", []):
                raw_path = str(item.get("path", ""))
                folder = self._resolve_stored_codeword_folder(raw_path)
                exists = folder.is_dir()
                # Persist the corrected, canonical path only when the cleaned path
                # resolves to a real directory. This also repairs old vault records.
                if exists and str(folder) != raw_path:
                    item["path"] = str(folder)
                    item["name"] = folder.name
                    raw_path = str(folder)
                    migrated = True
                locked = self._folder_is_locked(folder) if exists else False
                display_code_word = ""
                code_word_available = False
                encrypted_code_word = str(item.get("codeword_dpapi", "") or "")
                if encrypted_code_word:
                    try:
                        display_code_word = self._decrypt_folder_password(encrypted_code_word)
                        code_word_available = bool(display_code_word)
                    except FolderManagerError:
                        # Keep the rest of the vault usable when an older Windows account
                        # cannot decrypt a DPAPI-protected display value.
                        display_code_word = ""
                entries.append({"id": str(item.get("id", "")), "path": raw_path,
                                "name": str(item.get("name", folder.name or raw_path)),
                                "exists": exists, "locked": locked,
                                "code_word": display_code_word,
                                "code_word_available": code_word_available,
                                "can_delete": not locked})
            if migrated:
                self._save_codeword_vault(payload)
            return sorted(entries, key=lambda x: x["name"].casefold())

    def add_codeword_entry(self, path_text: str, code_word: str, folder_password: str) -> dict[str, Any]:
        folder = _safe_path(path_text)
        code = self._normalise_code_word(code_word)
        password = str(folder_password or "")
        if len(code) < 3 or len(code) > 100:
            raise FolderManagerError("Кодовое слово должно содержать от 3 до 100 символов.")
        if code in {"отмена", "отмени", "джарвис отмена", "ева отмена"}:
            raise FolderManagerError("Это слово зарезервировано для отмены операции. Выбери другое кодовое слово.")
        if code in {"джарвис", "жарвис", "джарвес", "ева"}:
            raise FolderManagerError("Это слово используется для активации голосового помощника. Выбери другое кодовое слово.")
        if not password:
            raise FolderManagerError("Укажи пароль от папки.")
        if len(password) > 1024:
            raise FolderManagerError("Пароль папки слишком длинный.")
        if folder.parent == folder:
            raise FolderManagerError("Нельзя привязать кодовое слово к корню диска. Выбери конкретную папку.")
        project_root = self.data_dir.parent.parent.resolve()
        protected_roots = (project_root, self.data_dir.resolve())
        if any(folder == protected or protected in folder.parents or folder in protected.parents for protected in protected_roots):
            raise FolderManagerError("Нельзя привязать кодовое слово к корневой папке helper или каталогу данных менеджера.")
        with self._lock:
            payload = self._load_codeword_vault()
            existing = self._find_codeword_entry(payload, folder)
            if self._folder_is_locked(folder):
                self._verify_locked_folder_password(folder, password)
            salt = secrets.token_bytes(16)
            verifier = self._secret_verifier(code, salt, VAULT_CODEWORD_ITERATIONS)
            record = {
                "id": str(existing.get("id")) if existing else uuid.uuid4().hex,
                "path": str(folder), "name": folder.name,
                "code_salt": base64.b64encode(salt).decode("ascii"),
                "code_verifier": base64.b64encode(verifier).decode("ascii"),
                "code_iterations": VAULT_CODEWORD_ITERATIONS,
                "codeword_dpapi": self._encrypt_folder_password(code),
                "password_dpapi": self._encrypt_folder_password(password),
                "created_at": str(existing.get("created_at")) if existing else _now_iso(),
                "updated_at": _now_iso(),
            }
            folders = [x for x in payload.get("folders", []) if str(x.get("path", "")).casefold() != str(folder).casefold()]
            folders.append(record)
            payload["folders"] = folders
            self._save_codeword_vault(payload)
        return {"ok": True, "path": str(folder), "updated": existing is not None}

    def remove_codeword_entry(self, entry_id: str) -> None:
        with self._lock:
            payload = self._load_codeword_vault()
            selected = next((x for x in payload.get("folders", []) if str(x.get("id", "")) == str(entry_id)), None)
            if selected is None:
                raise FolderManagerError("Привязка кодового слова не найдена.")
            folder = Path(_expand_environment(str(selected.get("path", ""))))
            if folder.is_dir() and self._folder_is_locked(folder):
                raise FolderManagerError("Нельзя удалить кодовое слово у заблокированной папки: сначала разблокируй её, иначе Helper потеряет сохранённый способ доступа.")
            payload["folders"] = [x for x in payload.get("folders", []) if str(x.get("id", "")) != str(entry_id)]
            self._save_codeword_vault(payload)

    def list_codeword_folders(self, action: str) -> list[dict[str, str]]:
        action = str(action or "").strip().lower()
        if action not in {"lock", "unlock"}:
            raise FolderManagerError("Неизвестное действие с кодовым словом.")
        with self._lock:
            payload = self._load_codeword_vault()
            result = []
            migrated = False
            for item in payload.get("folders", []):
                raw_path = str(item.get("path", ""))
                folder = self._resolve_stored_codeword_folder(raw_path)
                if not folder.is_dir():
                    continue
                if str(folder) != raw_path:
                    item["path"] = str(folder)
                    item["name"] = folder.name
                    raw_path = str(folder)
                    migrated = True
                locked = self._folder_is_locked(folder)
                if (action == "unlock" and locked) or (action == "lock" and not locked):
                    result.append({"id": str(item.get("id", "")), "path": str(folder),
                                   "name": str(item.get("name", folder.name or raw_path))})
            if migrated:
                self._save_codeword_vault(payload)
            return sorted(result, key=lambda x: x["name"].casefold())

    def lock_folder_by_codeword(self, path_text: str, progress_callback: Callable[[dict[str, Any]], None] | None = None) -> dict[str, Any]:
        folder = _safe_path(path_text)
        with self._lock:
            payload = self._load_codeword_vault()
            entry = self._find_codeword_entry(payload, folder)
            if not entry:
                raise FolderManagerError("Для этой папки не настроено кодовое слово.")
            password = self._decrypt_folder_password(str(entry.get("password_dpapi", "")))
        if progress_callback is not None:
            try:
                progress_callback({"phase": "prepare", "percent": 0, "file_index": 0, "file_count": 0,
                                   "current_file": "", "processed_bytes": 0, "total_bytes": 0})
            except Exception:
                pass
        result = self.lock_folder(str(folder), password, progress_callback=progress_callback)
        return result

    def unlock_folder_by_codeword(self, path_text: str, spoken_code_word: str, progress_callback: Callable[[dict[str, Any]], None] | None = None) -> dict[str, Any]:
        folder = _safe_path(path_text)
        spoken = self._normalise_code_word(spoken_code_word)
        with self._lock:
            payload = self._load_codeword_vault()
            entry = self._find_codeword_entry(payload, folder)
            if not entry:
                raise FolderManagerError("Для этой папки не настроено кодовое слово.")
            try:
                salt = base64.b64decode(entry["code_salt"], validate=True)
                expected = base64.b64decode(entry["code_verifier"], validate=True)
                iterations = int(entry.get("code_iterations", VAULT_CODEWORD_ITERATIONS))
                if not 100_000 <= iterations <= 2_000_000:
                    raise ValueError("invalid iterations")
                actual = self._secret_verifier(spoken, salt, iterations)
            except (KeyError, ValueError, TypeError) as exc:
                raise FolderManagerError("Запись кодового слова повреждена.") from exc
            if not spoken or not hmac.compare_digest(actual, expected):
                raise FolderManagerError("Кодовое слово не подходит.")
            password = self._decrypt_folder_password(str(entry.get("password_dpapi", "")))
        if progress_callback is not None:
            try:
                progress_callback({"phase": "prepare", "percent": 0, "file_index": 0, "file_count": 0,
                                   "current_file": "", "processed_bytes": 0, "total_bytes": 0})
            except Exception:
                pass
        return self.unlock_folder(str(folder), password, progress_callback=progress_callback)

    def _sync_codeword_password(self, folder: Path, password: str) -> None:
        """Keep the stored password in sync when the folder is locked/unlocked manually."""
        try:
            payload = self._load_codeword_vault()
            entry = self._find_codeword_entry(payload, folder)
            if entry:
                entry["password_dpapi"] = self._encrypt_folder_password(password)
                entry["updated_at"] = _now_iso()
                self._save_codeword_vault(payload)
        except Exception:
            # The actual encryption/decryption result must not be rolled back because
            # a metadata refresh failed. Voice code-word operations report vault errors.
            pass

    def _load_notes(self) -> list[dict[str, Any]]:
        raw = _read_json(self.notes_file, [])
        if not isinstance(raw, list):
            raise FolderManagerError("База заметок повреждена: ожидался список записей.")
        return [dict(x) for x in raw if isinstance(x, dict) and str(x.get("Path", "")).strip()]

    def _save_notes(self, records: list[dict[str, Any]]) -> None:
        if self.notes_file.exists():
            stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
            backup = self.backup_dir / f"folder_data_{stamp}.json"
            if not backup.exists():
                shutil.copy2(self.notes_file, backup)
            backups = sorted(self.backup_dir.glob("folder_data_*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
            for old in backups[20:]:
                try:
                    old.unlink()
                except OSError:
                    pass
        _write_json(self.notes_file, records)

    def _load_history(self) -> list[dict[str, Any]]:
        payload = _read_json(self.history_file, {"folders": []})
        values = payload.get("folders", []) if isinstance(payload, dict) else []
        if not isinstance(values, list):
            values = []
        return [dict(x) for x in values if isinstance(x, dict) and str(x.get("path", "")).strip()]

    def _save_history(self, items: list[dict[str, Any]]) -> None:
        _write_json(self.history_file, {"folders": items})

    def _touch_history(self, path: Path, locked: bool) -> None:
        items = self._load_history()
        key = str(path).casefold()
        item = next((x for x in items if str(x.get("path", "")).casefold() == key), None)
        if item is None:
            item = {"path": str(path), "locked": bool(locked), "lastUsed": _now_iso()}
            items.append(item)
        else:
            item["path"] = str(path)
            item["locked"] = bool(locked)
            item["lastUsed"] = _now_iso()
        self._save_history(items)

    def get_state(self) -> dict[str, Any]:
        with self._lock:
            notes = []
            for record in self._load_notes():
                raw_path = str(record.get("Path", ""))
                expanded = _expand_environment(raw_path)
                note_path = Path(expanded)
                description = str(record.get("Description", "") or "")
                notes.append({
                    "path": raw_path,
                    "name": note_path.name or raw_path,
                    "description": description,
                    "created": _to_display_date(record.get("Created")),
                    "modified": _to_display_date(record.get("Modified")),
                    "exists": note_path.is_dir(),
                    "preview": description.replace("\r", " ").replace("\n", " ")[:180],
                })
            history = []
            for item in sorted(self._load_history(), key=lambda x: str(x.get("lastUsed", "")), reverse=True):
                raw_path = str(item.get("path", ""))
                path = Path(_expand_environment(raw_path))
                locked = bool(item.get("locked", False))
                lock_files = 0
                if locked and path.is_dir():
                    try:
                        lock_files = sum(1 for _ in path.rglob("*.locked"))
                    except OSError:
                        lock_files = 0
                history.append({
                    "path": raw_path,
                    "name": path.name or raw_path,
                    "locked": locked,
                    "last_used": _to_display_date(item.get("lastUsed")),
                    "exists": path.is_dir(),
                    "locked_files": lock_files,
                })
            return {
                "notes": notes,
                "history": history,
                "locked_count": sum(1 for x in history if x["locked"]),
                "note_count": len(notes),
            }

    def save_note(self, path_text: str, description: str, allow_missing: bool = False) -> dict[str, Any]:
        # allow_missing is used only to restore a note whose folder is currently gone (Undo).
        path = _safe_path(path_text, must_exist=not allow_missing)
        text = str(description or "")
        if len(text) > 200_000:
            raise FolderManagerError("Заметка слишком большая (максимум 200 000 символов).")
        with self._lock:
            records = self._load_notes()
            key = str(path).casefold()
            record = next((x for x in records if str(x.get("Path", "")).casefold() == key), None)
            now = _legacy_date_now()
            if record is None:
                record = {"Path": str(path), "Description": text, "Created": now, "Modified": now}
                records.append(record)
            else:
                record["Description"] = text
                record["Modified"] = now
            self._save_notes(records)
        return {"ok": True, "path": str(path)}

    def delete_note(self, path_text: str) -> None:
        raw = str(path_text or "").strip()
        with self._lock:
            records = self._load_notes()
            new_records = [x for x in records if str(x.get("Path", "")).casefold() != raw.casefold()]
            if len(new_records) == len(records):
                raise FolderManagerError("Заметка не найдена.")
            self._save_notes(new_records)

    def reassign_note(self, old_path_text: str, new_path_text: str) -> dict[str, Any]:
        """Point an existing note at another (existing) folder, keeping its text and dates."""
        raw = str(old_path_text or "").strip()
        new_path = _safe_path(new_path_text)
        with self._lock:
            records = self._load_notes()
            record = next((x for x in records if str(x.get("Path", "")).casefold() == raw.casefold()), None)
            if record is None:
                raise FolderManagerError("Заметка не найдена.")
            new_key = str(new_path).casefold()
            if new_key != raw.casefold() and any(str(x.get("Path", "")).casefold() == new_key for x in records):
                raise FolderManagerError("Для выбранной папки уже есть заметка. Открой её и объедини тексты вручную или выбери другую папку.")
            record["Path"] = str(new_path)
            record["Modified"] = _legacy_date_now()
            self._save_notes(records)
        return {"ok": True, "path": str(new_path)}

    def open_folder(self, path_text: str, *, parent: bool = False) -> None:
        path = _safe_path(path_text)
        target = path.parent if parent else path
        if not target.is_dir():
            raise FolderManagerError("Родительская папка не найдена.")
        if os.name == "nt":
            os.startfile(str(target))  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(target)])
        else:
            subprocess.Popen(["xdg-open", str(target)])

    def _encrypt_file(self, source: Path, target: Path, key: bytes, salt: bytes, nonce: bytes, on_bytes: Callable[[int], None] | None = None) -> None:
        iterations = DEFAULT_ITERATIONS
        header = MAGIC + salt + nonce + struct.pack(">I", iterations)
        encryptor = Cipher(algorithms.AES(key), modes.GCM(nonce)).encryptor()
        encryptor.authenticate_additional_data(header)
        with source.open("rb") as src, target.open("wb") as dst:
            dst.write(header)
            while True:
                chunk = src.read(CHUNK_SIZE)
                if not chunk:
                    break
                dst.write(encryptor.update(chunk))
                if on_bytes is not None:
                    on_bytes(len(chunk))
            dst.write(encryptor.finalize())
            dst.write(encryptor.tag)
            dst.flush()
            os.fsync(dst.fileno())

    def _decrypt_modern_to(self, source: Path, output: Path, password: str, on_bytes: Callable[[int], None] | None = None) -> None:
        total_size = source.stat().st_size
        if total_size < HEADER_SIZE + TAG_SIZE:
            raise FolderManagerError(f"Файл повреждён или имеет неверный формат: {source.name}")
        with source.open("rb") as src:
            header = src.read(HEADER_SIZE)
            if len(header) != HEADER_SIZE or header[:4] != MAGIC:
                raise FolderManagerError(f"Неверный заголовок защищённого файла: {source.name}")
            salt = header[4:4 + SALT_SIZE]
            nonce = header[4 + SALT_SIZE:4 + SALT_SIZE + NONCE_SIZE]
            iterations = struct.unpack(">I", header[-4:])[0]
            key = _derive_key(password, salt, iterations)
            src.seek(-TAG_SIZE, os.SEEK_END)
            tag = src.read(TAG_SIZE)
            src.seek(HEADER_SIZE)
            remaining = total_size - HEADER_SIZE - TAG_SIZE
            decryptor = Cipher(algorithms.AES(key), modes.GCM(nonce, tag)).decryptor()
            decryptor.authenticate_additional_data(header)
            with output.open("wb") as dst:
                while remaining > 0:
                    chunk = src.read(min(CHUNK_SIZE, remaining))
                    if not chunk:
                        raise FolderManagerError(f"Файл обрезан: {source.name}")
                    remaining -= len(chunk)
                    dst.write(decryptor.update(chunk))
                    if on_bytes is not None:
                        on_bytes(len(chunk))
                dst.write(decryptor.finalize())
                dst.flush()
                os.fsync(dst.fileno())

    def _decrypt_legacy_to(self, source: Path, output: Path, password: str, on_bytes: Callable[[int], None] | None = None) -> None:
        # Compatibility with the original PowerShell FolderLocker.ps1:
        # SHA256(password) as AES-256 key, random 16-byte IV prefix, CBC + PKCS7.
        if not password:
            raise FolderManagerError("Пароль не может быть пустым.")
        if source.stat().st_size < 32 or source.stat().st_size % 16 != 0:
            raise FolderManagerError(f"Старый зашифрованный файл повреждён: {source.name}")
        key = hashlib.sha256(password.encode("utf-8")).digest()
        unpadder = padding.PKCS7(algorithms.AES.block_size).unpadder()
        with source.open("rb") as src:
            iv = src.read(16)
            decryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
            with output.open("wb") as dst:
                while True:
                    chunk = src.read(CHUNK_SIZE)
                    if not chunk:
                        break
                    plain = decryptor.update(chunk)
                    if on_bytes is not None:
                        on_bytes(len(chunk))
                    if plain:
                        dst.write(unpadder.update(plain))
                tail = decryptor.finalize()
                if tail:
                    dst.write(unpadder.update(tail))
                dst.write(unpadder.finalize())
                dst.flush()
                os.fsync(dst.fileno())

    def _decrypt_to_temp(self, source: Path, output: Path, password: str, on_bytes: Callable[[int], None] | None = None) -> None:
        with source.open("rb") as stream:
            marker = stream.read(4)
        if marker == MAGIC:
            self._decrypt_modern_to(source, output, password, on_bytes=on_bytes)
        else:
            self._decrypt_legacy_to(source, output, password, on_bytes=on_bytes)

    def lock_folder(self, path_text: str, password: str, progress_callback: Callable[[dict[str, Any]], None] | None = None) -> dict[str, Any]:
        if not password:
            raise FolderManagerError("Введи пароль.")
        folder = _safe_path(path_text)
        if folder.parent == folder:
            raise FolderManagerError("Нельзя блокировать корень диска. Выбери конкретную папку.")
        project_root = self.data_dir.parent.parent.resolve()
        protected_roots = (project_root, self.data_dir.resolve())
        if any(folder == protected or protected in folder.parents or folder in protected.parents for protected in protected_roots):
            raise FolderManagerError("Нельзя блокировать корневую папку Atroba или каталог, в котором хранятся данные менеджера. Выбери другую папку.")

        def notify(phase: str, percent: float, *, index: int = 0, current: str = "", processed: int = 0, total: int = 0) -> None:
            if progress_callback is None:
                return
            payload = {"phase": phase, "percent": max(0, min(100, round(percent))), "file_index": index,
                       "file_count": len(items), "current_file": current, "processed_bytes": processed, "total_bytes": total}
            try:
                progress_callback(payload)
            except Exception:
                # UI telemetry must never break the filesystem transaction.
                pass

        with self._lock:
            items = _iter_regular_files(folder)
            if not items:
                raise FolderManagerError("В папке нет обычных файлов для шифрования. Пустые папки пока не блокируются.")
            sizes = [max(1, item.stat().st_size) for item in items]
            total_units = max(1, sum(sizes))
            total_actual = sum(item.stat().st_size for item in items)
            completed_units = 0
            processed_bytes = 0
            notify("prepare", 0, total=len(items))
            destinations = [item.with_name(item.name + ".locked") for item in items]
            collisions = [dest for dest in destinations if dest.exists()]
            if collisions:
                raise FolderManagerError(f"Уже найдены файлы с окончанием .locked, например: {collisions[0].name}. Сначала проверь содержимое папки.")
            salt = secrets.token_bytes(SALT_SIZE)
            key = _derive_key(password, salt, DEFAULT_ITERATIONS)
            staged: list[tuple[Path, Path, Path]] = []
            committed: list[Path] = []
            source_deleted = False
            try:
                for index, (source, dest, weight) in enumerate(zip(items, destinations, sizes), start=1):
                    temp = _new_file_temp(source.parent, ".__LEGACYhelper_LOCK_")
                    staged.append((source, dest, temp))
                    before = processed_bytes
                    def on_bytes(amount: int, *, base=before, file_weight=weight, idx=index, name=source.name) -> None:
                        nonlocal processed_bytes
                        processed_bytes += amount
                        portion = min(file_weight, max(0, processed_bytes - base))
                        percent = 82 * (completed_units + portion) / total_units
                        notify("encrypting", percent, index=idx, current=name, processed=processed_bytes, total=total_actual)
                    self._encrypt_file(source, temp, key, salt, secrets.token_bytes(NONCE_SIZE), on_bytes=on_bytes)
                    completed_units += weight
                    notify("encrypting", 82 * completed_units / total_units, index=index, current=source.name, processed=processed_bytes, total=total_actual)
                notify("committing", 82, index=len(items), processed=processed_bytes, total=total_actual)
                for index, (_source, dest, temp) in enumerate(staged, start=1):
                    os.replace(temp, dest)
                    committed.append(dest)
                    notify("committing", 82 + 10 * index / len(staged), index=index, current=dest.name, processed=processed_bytes, total=total_actual)
                deleted: list[Path] = []
                try:
                    notify("removing_originals", 92, index=0, processed=processed_bytes, total=total_actual)
                    for index, (source, _dest, _temp) in enumerate(staged, start=1):
                        source.unlink()
                        deleted.append(source)
                        notify("removing_originals", 92 + 7 * index / len(staged), index=index, current=source.name, processed=processed_bytes, total=total_actual)
                    source_deleted = True
                except OSError as exc:
                    for source, dest, _temp in staged:
                        if not source.exists() and dest.exists():
                            restore_temp = _new_file_temp(source.parent, ".__LEGACYhelper_ROLLBACK_")
                            try:
                                self._decrypt_to_temp(dest, restore_temp, password)
                                os.replace(restore_temp, source)
                            finally:
                                if restore_temp.exists():
                                    restore_temp.unlink(missing_ok=True)
                    raise FolderManagerError(f"Не удалось удалить исходные файлы после шифрования. Данные восстановлены, проверь папку: {exc}") from exc
                warning = ""
                try:
                    _hide_folder(folder, True)
                except FolderManagerError as hide_exc:
                    warning = f" Шифрование выполнено, но скрыть папку не удалось: {hide_exc}"
                try:
                    self._touch_history(folder, True)
                except Exception as db_exc:
                    warning += f" Не удалось записать историю: {db_exc}"
                notify("complete", 100, index=len(items), processed=processed_bytes, total=total_actual)
            except Exception:
                for _source, _dest, temp in staged:
                    if temp.exists():
                        temp.unlink(missing_ok=True)
                if not source_deleted:
                    for dest in committed:
                        if dest.exists():
                            dest.unlink(missing_ok=True)
                raise
            self._sync_codeword_password(folder, password)
            return {"ok": True, "path": str(folder), "encrypted_count": len(items), "format": "JFC1", "warning": warning}


    def unlock_folder(self, path_text: str, password: str, progress_callback: Callable[[dict[str, Any]], None] | None = None) -> dict[str, Any]:
        if not password:
            raise FolderManagerError("Введи пароль.")
        folder = _safe_path(path_text)

        def notify(phase: str, percent: float, *, index: int = 0, current: str = "", processed: int = 0, total: int = 0) -> None:
            if progress_callback is None:
                return
            payload = {"phase": phase, "percent": max(0, min(100, round(percent))), "file_index": index,
                       "file_count": len(locked_items), "current_file": current, "processed_bytes": processed, "total_bytes": total}
            try:
                progress_callback(payload)
            except Exception:
                pass

        with self._lock:
            locked_items = sorted(p for p in folder.rglob("*.locked") if p.is_file() and not p.is_symlink())
            if not locked_items:
                raise FolderManagerError("В этой папке не найдены файлы .locked.")
            restore_targets = [Path(str(item)[:-7]) for item in locked_items]
            for target in restore_targets:
                if target.exists():
                    raise FolderManagerError(f"Нельзя восстановить файл, потому что он уже существует: {target.name}. Сначала перемести или переименуй его.")
            sizes = [max(1, max(0, item.stat().st_size - HEADER_SIZE - TAG_SIZE)) for item in locked_items]
            total_units = max(1, sum(sizes))
            total_actual = sum(max(0, item.stat().st_size - HEADER_SIZE - TAG_SIZE) for item in locked_items)
            completed_units = 0
            processed_bytes = 0
            notify("prepare", 0, total=len(locked_items))
            staged: list[tuple[Path, Path, Path]] = []
            restored: list[Path] = []
            try:
                for index, (encrypted, target, weight) in enumerate(zip(locked_items, restore_targets, sizes), start=1):
                    temp = _new_file_temp(target.parent, ".__LEGACYhelper_UNLOCK_")
                    staged.append((encrypted, target, temp))
                    before = processed_bytes
                    def on_bytes(amount: int, *, base=before, file_weight=weight, idx=index, name=encrypted.name) -> None:
                        nonlocal processed_bytes
                        processed_bytes += amount
                        portion = min(file_weight, max(0, processed_bytes - base))
                        percent = 88 * (completed_units + portion) / total_units
                        notify("decrypting", percent, index=idx, current=name, processed=processed_bytes, total=total_actual)
                    try:
                        self._decrypt_to_temp(encrypted, temp, password, on_bytes=on_bytes)
                    except Exception as exc:
                        if isinstance(exc, FolderManagerError):
                            raise
                        raise FolderManagerError("Пароль неверный либо один из зашифрованных файлов повреждён. Ни один файл не был восстановлен.") from exc
                    completed_units += weight
                    notify("decrypting", 88 * completed_units / total_units, index=index, current=encrypted.name, processed=processed_bytes, total=total_actual)
                notify("restoring", 88, index=0, processed=processed_bytes, total=total_actual)
                for index, (_encrypted, target, temp) in enumerate(staged, start=1):
                    os.replace(temp, target)
                    restored.append(target)
                    notify("restoring", 88 + 7 * index / len(staged), index=index, current=target.name, processed=processed_bytes, total=total_actual)
            except Exception:
                for _encrypted, _target, temp in staged:
                    if temp.exists():
                        temp.unlink(missing_ok=True)
                for target in restored:
                    if target.exists():
                        target.unlink(missing_ok=True)
                raise
            cleanup_errors = []
            for index, encrypted in enumerate(locked_items, start=1):
                try:
                    encrypted.unlink()
                except OSError as exc:
                    cleanup_errors.append(f"{encrypted.name}: {exc}")
                notify("cleanup", 95 + 4 * index / len(locked_items), index=index, current=encrypted.name, processed=processed_bytes, total=total_actual)
            warnings = []
            try:
                _hide_folder(folder, False)
            except FolderManagerError as hide_exc:
                warnings.append(f"Не удалось снять атрибуты скрытия: {hide_exc}")
            try:
                self._touch_history(folder, False)
            except Exception as db_exc:
                warnings.append(f"Не удалось записать историю: {db_exc}")
            result = {"ok": True, "path": str(folder), "decrypted_count": len(restored), "cleanup_warnings": cleanup_errors}
            if cleanup_errors:
                warnings.append("Данные восстановлены, но часть .locked-файлов не удалось удалить: " + "; ".join(cleanup_errors[:3]))
            if warnings:
                result["warning"] = " ".join(warnings)
            self._sync_codeword_password(folder, password)
            notify("complete", 100, index=len(locked_items), processed=processed_bytes, total=total_actual)
            return result


    def remove_history(self, path_text: str) -> None:
        raw = str(path_text or "").strip()
        with self._lock:
            items = self._load_history()
            selected = next((x for x in items if str(x.get("path", "")).casefold() == raw.casefold()), None)
            if selected is None:
                raise FolderManagerError("Запись истории не найдена.")
            if bool(selected.get("locked")):
                raise FolderManagerError("Нельзя удалить историю для папки, которая помечена как заблокированная.")
            self._save_history([x for x in items if x is not selected])
