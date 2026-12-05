"""Pins: saved links grouped like protocols, optionally encrypted with the shared Folders password.

Data file: <data>/pins/pins.json
  plain:     {"version": 1, "protected": false, "data": {"groups": [...], "items": [...]}}
  protected: {"version": 1, "protected": true, "token": "<Fernet(DEK) token>",
              "salt": "...", "kek_token": "<Fernet(KEK(password)) wrapped DEK>",   # when a password was typed
              "dek_dpapi": "<DEK protected by Windows DPAPI>"}                     # Windows only
The password is the Folders "master" password (code-word vault), so the check is exactly the one
Folders uses. If it does not exist yet, enabling the password here creates it. The data key (DEK)
can be opened either with the typed password (KEK) or, after the master password was verified,
through DPAPI, so a password that Folders accepts is always accepted here too.
"""
from __future__ import annotations

import base64
import json
import os
import re
import secrets
import tempfile
import threading
import uuid
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

VERSION = 1
KDF_ITERATIONS = 300_000
MAX_ITEMS = 2000
MAX_GROUPS = 100
_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")


class PinsError(Exception):
    """A user-facing error message."""


def _derive_key(password: str, salt: bytes) -> bytes:
    kdf = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=salt, iterations=KDF_ITERATIONS)
    return base64.urlsafe_b64encode(kdf.derive(password.encode("utf-8")))


def _dpapi_wrap(data: bytes) -> str | None:
    try:
        from ..folders.service import _dpapi_protect
        return base64.b64encode(_dpapi_protect(data)).decode("ascii")
    except Exception:
        return None


def _dpapi_unwrap(text: str) -> bytes | None:
    try:
        from ..folders.service import _dpapi_unprotect
        return _dpapi_unprotect(base64.b64decode(text, validate=True))
    except Exception:
        return None


def normalize_url(raw: str) -> str:
    text = str(raw or "").strip()
    if not text or len(text) > 2048 or any(ch in text for ch in "\r\n\t "):
        raise PinsError("Введи корректную ссылку без пробелов.")
    if "://" not in text:
        # "javascript:..", "mailto:..", "file:.." and similar are not websites; "localhost:8080" is.
        if re.match(r"^[A-Za-z][A-Za-z0-9+.-]*:(?!\d+(?:/|$))", text):
            raise PinsError("Поддерживаются только ссылки http:// и https://.")
        text = "https://" + text
    try:
        parts = urlsplit(text)
        host, _port = parts.hostname, parts.port
    except ValueError:
        raise PinsError("Ссылка выглядит некорректно.") from None
    if parts.scheme.lower() not in {"http", "https"} or not host:
        raise PinsError("Поддерживаются только ссылки http:// и https://.")
    return text


def _clean_color(value: Any) -> str:
    text = str(value or "").strip()
    return text.lower() if _COLOR_RE.match(text) else ""


def _clean_icon(value: Any) -> str:
    return str(value or "").strip()[:32]


class PinsService:
    def __init__(self, data_dir: Path, master_factory: Callable[[], Any]) -> None:
        self.data_dir = Path(data_dir)
        self.file = self.data_dir / "pins.json"
        self._master_factory = master_factory
        self._lock = threading.RLock()
        self._key: bytes | None = None  # in memory only, set by unlock

    # ---------------- file access ----------------
    def _read_doc(self) -> dict[str, Any]:
        if not self.file.is_file():
            return {"version": VERSION, "protected": False, "data": {"groups": [], "items": []}}
        try:
            doc = json.loads(self.file.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as exc:
            raise PinsError(f"Файл закладок повреждён: {exc}") from exc
        if not isinstance(doc, dict) or doc.get("version") != VERSION:
            raise PinsError("Файл закладок имеет неподдерживаемый формат.")
        return doc

    def _write_doc(self, doc: dict[str, Any]) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix="pins_", suffix=".tmp", dir=str(self.data_dir))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(doc, stream, ensure_ascii=False, indent=2)
            os.replace(tmp, self.file)
        finally:
            if os.path.exists(tmp):
                try:
                    os.unlink(tmp)
                except OSError:
                    pass

    @staticmethod
    def _normalize_data(data: Any) -> dict[str, list[dict[str, Any]]]:
        data = data if isinstance(data, dict) else {}
        groups: list[dict[str, Any]] = []
        seen: set[str] = set()
        for raw in data.get("groups", []) if isinstance(data.get("groups"), list) else []:
            if not isinstance(raw, dict):
                continue
            gid = str(raw.get("id", "")).strip()[:40]
            name = str(raw.get("name", "")).strip()[:60]
            if gid and name and gid not in seen:
                seen.add(gid)
                groups.append({"id": gid, "name": name, "icon": _clean_icon(raw.get("icon")), "color": _clean_color(raw.get("color"))})
        items: list[dict[str, Any]] = []
        item_ids: set[str] = set()
        for raw in data.get("items", []) if isinstance(data.get("items"), list) else []:
            if not isinstance(raw, dict):
                continue
            iid = str(raw.get("id", "")).strip()[:40]
            name = str(raw.get("name", "")).strip()[:80]
            url = str(raw.get("url", "")).strip()
            if not (iid and name and url) or iid in item_ids:
                continue
            item_ids.add(iid)
            group = str(raw.get("group", "")).strip()
            items.append({
                "id": iid, "name": name, "url": url,
                "description": str(raw.get("description", "")).strip()[:500],
                "icon": _clean_icon(raw.get("icon")), "color": _clean_color(raw.get("color")),
                "group": group if group in seen else "",
            })
        return {"groups": groups, "items": items}

    def _is_locked(self, doc: dict[str, Any]) -> bool:
        return bool(doc.get("protected")) and self._key is None

    def _load(self) -> dict[str, list[dict[str, Any]]]:
        doc = self._read_doc()
        if not doc.get("protected"):
            return self._normalize_data(doc.get("data"))
        if self._key is None:
            raise PinsError("Закладки заблокированы. Введи пароль.")
        try:
            raw = Fernet(self._key).decrypt(str(doc.get("token", "")).encode("ascii"))
            return self._normalize_data(json.loads(raw.decode("utf-8")))
        except (InvalidToken, ValueError, UnicodeError) as exc:
            self._key = None
            raise PinsError("Не удалось расшифровать закладки. Разблокируй их заново.") from exc

    def _save(self, data: dict[str, Any]) -> None:
        doc = self._read_doc()
        data = self._normalize_data(data)
        if doc.get("protected"):
            if self._key is None:
                raise PinsError("Закладки заблокированы. Введи пароль.")
            doc["token"] = Fernet(self._key).encrypt(json.dumps(data, ensure_ascii=False).encode("utf-8")).decode("ascii")
            self._write_doc(doc)
        else:
            self._write_doc({"version": VERSION, "protected": False, "data": data})

    # ---------------- state / password ----------------
    def _master(self) -> Any:
        return self._master_factory()

    def master_configured(self) -> bool:
        try:
            return bool(self._master().get_codeword_vault_status().get("configured"))
        except Exception:
            return False

    def get_state(self) -> dict[str, Any]:
        with self._lock:
            doc = self._read_doc()
            protected = bool(doc.get("protected"))
            locked = self._is_locked(doc)
            state: dict[str, Any] = {
                "ok": True, "protected": protected, "locked": locked,
                "master_configured": self.master_configured(),
                "groups": [], "items": [],
            }
            if not locked:
                data = self._load()
                state["groups"], state["items"] = data["groups"], data["items"]
            return state

    def _master_accepts(self, secret: str) -> bool:
        try:
            return bool(self._master().verify_codeword_master_password(secret))
        except Exception:
            return False

    def _protect_doc(self, data: dict[str, Any], secret: str | None) -> bytes:
        """Encrypt data with a fresh DEK and write the protected file; returns the DEK."""
        dek = Fernet.generate_key()
        doc: dict[str, Any] = {
            "version": VERSION, "protected": True,
            "token": Fernet(dek).encrypt(json.dumps(data, ensure_ascii=False).encode("utf-8")).decode("ascii"),
        }
        wrapped = _dpapi_wrap(dek)
        if wrapped:
            doc["dek_dpapi"] = wrapped
        if secret is not None:
            salt = secrets.token_bytes(16)
            doc["salt"] = base64.b64encode(salt).decode("ascii")
            doc["kek_token"] = Fernet(_derive_key(secret, salt)).encrypt(dek).decode("ascii")
        if "dek_dpapi" not in doc and "kek_token" not in doc:
            raise PinsError("Windows не смогло защитить ключ. Введи пароль, чтобы включить защиту.")
        self._write_doc(doc)
        return dek

    def enable_password(self, password: str = "", repeat: str = "") -> None:
        secret = str(password or "")
        with self._lock:
            doc = self._read_doc()
            if doc.get("protected"):
                raise PinsError("Пароль для закладок уже включён.")
            data = self._normalize_data(doc.get("data"))
            if self.master_configured():
                # The Folders password already exists: nothing to type, the same password is used.
                typed = secret if secret and self._master_accepts(secret) else None
                if secret and typed is None:
                    raise PinsError("Неверный пароль. Введи пароль, который уже создан в Folders.")
                self._key = self._protect_doc(data, typed)
                return
            if secret != str(repeat or ""):
                raise PinsError("Пароли не совпадают.")
            try:
                self._master().setup_codeword_master_password(secret)
            except Exception as exc:
                raise PinsError(str(exc)) from exc
            self._key = self._protect_doc(data, secret)

    def unlock(self, password: str) -> None:
        secret = str(password or "")
        with self._lock:
            doc = self._read_doc()
            if not doc.get("protected"):
                return
            token = str(doc.get("token", "")).encode("ascii", "ignore")
            master_ok = self._master_accepts(secret)
            key: bytes | None = None
            if "kek_token" not in doc and "dek_dpapi" not in doc:
                # Older format: the data key is derived straight from the password.
                try:
                    candidate = _derive_key(secret, base64.b64decode(str(doc.get("salt", "")), validate=True))
                    Fernet(candidate).decrypt(token)
                    key = candidate
                except (InvalidToken, ValueError, TypeError):
                    key = None
            else:
                if doc.get("kek_token"):
                    try:
                        salt = base64.b64decode(str(doc.get("salt", "")), validate=True)
                        key = Fernet(_derive_key(secret, salt)).decrypt(str(doc["kek_token"]).encode("ascii"))
                    except (InvalidToken, ValueError, TypeError):
                        key = None
                if key is None and master_ok and doc.get("dek_dpapi"):
                    key = _dpapi_unwrap(str(doc["dek_dpapi"]))
                if key is not None:
                    try:
                        Fernet(key).decrypt(token)
                    except (InvalidToken, ValueError):
                        key = None
            if key is None:
                if master_ok:
                    raise PinsError("Пароль совпадает с паролем Folders, но расшифровать закладки не удалось. "
                                    "Они были защищены на другом компьютере или другим паролем. "
                                    "Если пароль утерян, закладки можно сбросить.")
                raise PinsError("Неверный пароль.")
            self._key = key

    def lock(self) -> None:
        with self._lock:
            self._key = None

    def disable_password(self, password: str) -> None:
        with self._lock:
            doc = self._read_doc()
            if not doc.get("protected"):
                return
            self.unlock(password)
            data = self._load()
            self._write_doc({"version": VERSION, "protected": False, "data": data})
            self._key = None

    def reset(self) -> None:
        """Forgotten password: remove all saved links (they cannot be recovered)."""
        with self._lock:
            self._key = None
            try:
                self.file.unlink()
            except FileNotFoundError:
                pass
            except OSError as exc:
                raise PinsError(f"Не удалось удалить файл закладок: {exc}") from exc

    # ---------------- items and groups ----------------
    def save_item(self, item: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(item, dict):
            raise PinsError("Некорректные данные закладки.")
        name = str(item.get("name", "")).strip()
        if not name:
            raise PinsError("Укажи название закладки.")
        if len(name) > 80:
            raise PinsError("Название закладки не должно быть длиннее 80 символов.")
        url = normalize_url(item.get("url", ""))
        description = str(item.get("description", "")).strip()
        if len(description) > 500:
            raise PinsError("Описание не должно быть длиннее 500 символов.")
        with self._lock:
            data = self._load()
            group = str(item.get("group", "")).strip()
            if group and group not in {g["id"] for g in data["groups"]}:
                group = ""
            iid = str(item.get("id", "")).strip()
            existing = next((x for x in data["items"] if x["id"] == iid), None) if iid else None
            if existing is None:
                if len(data["items"]) >= MAX_ITEMS:
                    raise PinsError(f"Можно сохранить не более {MAX_ITEMS} закладок.")
                existing = {"id": uuid.uuid4().hex[:12], "icon": "", "color": ""}
                data["items"].append(existing)
            existing.update({"name": name, "url": url, "description": description, "group": group})
            if "icon" in item:
                existing["icon"] = _clean_icon(item.get("icon"))
            if "color" in item:
                existing["color"] = _clean_color(item.get("color"))
            self._save(data)
            return {"id": existing["id"]}

    def delete_item(self, item_id: str) -> None:
        with self._lock:
            data = self._load()
            before = len(data["items"])
            data["items"] = [x for x in data["items"] if x["id"] != str(item_id)]
            if len(data["items"]) == before:
                raise PinsError("Закладка не найдена.")
            self._save(data)

    def get_url(self, item_id: str) -> str:
        with self._lock:
            for item in self._load()["items"]:
                if item["id"] == str(item_id):
                    return normalize_url(item["url"])
        raise PinsError("Закладка не найдена.")

    def move_item(self, item_id: str, group_id: str = "", before_id: str = "") -> None:
        with self._lock:
            data = self._load()
            items = data["items"]
            moving = next((x for x in items if x["id"] == str(item_id)), None)
            if moving is None:
                raise PinsError("Закладка не найдена.")
            group_id = str(group_id or "")
            if group_id and group_id not in {g["id"] for g in data["groups"]}:
                group_id = ""
            items.remove(moving)
            moving["group"] = group_id
            index = next((i for i, x in enumerate(items) if x["id"] == str(before_id or "")), None)
            if index is None:
                items.append(moving)
            else:
                items.insert(index, moving)
            self._save(data)

    def save_group(self, group: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(group, dict):
            raise PinsError("Некорректные данные группы.")
        name = str(group.get("name", "")).strip()
        if not name:
            raise PinsError("Укажи название группы.")
        if len(name) > 60:
            raise PinsError("Название группы не должно быть длиннее 60 символов.")
        with self._lock:
            data = self._load()
            gid = str(group.get("id", "")).strip()
            existing = next((g for g in data["groups"] if g["id"] == gid), None) if gid else None
            if any(g["name"].casefold() == name.casefold() and g is not existing for g in data["groups"]):
                raise PinsError("Группа с таким названием уже есть.")
            if existing is None:
                if len(data["groups"]) >= MAX_GROUPS:
                    raise PinsError(f"Можно создать не более {MAX_GROUPS} групп.")
                existing = {"id": uuid.uuid4().hex[:10], "icon": "", "color": ""}
                data["groups"].append(existing)
            existing["name"] = name
            if "icon" in group:
                existing["icon"] = _clean_icon(group.get("icon"))
            if "color" in group:
                existing["color"] = _clean_color(group.get("color"))
            self._save(data)
            return {"id": existing["id"]}

    def delete_group(self, group_id: str) -> None:
        with self._lock:
            data = self._load()
            before = len(data["groups"])
            data["groups"] = [g for g in data["groups"] if g["id"] != str(group_id)]
            if len(data["groups"]) == before:
                raise PinsError("Группа не найдена.")
            for item in data["items"]:
                if item["group"] == str(group_id):
                    item["group"] = ""
            self._save(data)

    def move_group(self, group_id: str, direction: int) -> None:
        with self._lock:
            data = self._load()
            groups = data["groups"]
            index = next((i for i, g in enumerate(groups) if g["id"] == str(group_id)), None)
            if index is None:
                raise PinsError("Группа не найдена.")
            target = index + (1 if int(direction) > 0 else -1)
            if 0 <= target < len(groups):
                groups[index], groups[target] = groups[target], groups[index]
                self._save(data)
