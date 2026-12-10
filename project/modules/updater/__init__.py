"""Update checking and downloading for Atroba (GitHub Pages manifest + GitHub Releases installer).

The manifest (docs/update.json in the repository, published by GitHub Pages) says which version is
the latest, what to show in the news card and where the installer is. The installer is a regular
Atroba-setup.exe attached to a GitHub release; its SHA-256 is pinned in the manifest.
"""
from __future__ import annotations

import hashlib
import json
import re
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

MANIFEST_URL = "https://foxlydev.github.io/Atroba/update.json"
DOWNLOAD_PREFIX = "https://github.com/FoxlyDev/Atroba/releases/download/"
LINK_PREFIXES = ("https://github.com/FoxlyDev/Atroba", "https://foxlydev.github.io/Atroba")
RELEASES_URL = "https://github.com/FoxlyDev/Atroba/releases"
MAX_MANIFEST_BYTES = 256 * 1024
MAX_INSTALLER_BYTES = 1024 * 1024 * 1024
_VERSION_RE = re.compile(r"^\d+(\.\d+){0,3}$")
_SHA_RE = re.compile(r"^[0-9a-fA-F]{64}$")


class UpdateError(Exception):
    """A user-facing message."""


def parse_version(text: Any) -> tuple[int, ...]:
    parts = [int(x) for x in re.findall(r"\d+", str(text or ""))][:4]
    return tuple(parts + [0] * (4 - len(parts)))


def is_newer(candidate: Any, current: Any) -> bool:
    return parse_version(candidate) > parse_version(current)


def safe_link(url: Any, default: str, prefixes: tuple[str, ...] = LINK_PREFIXES) -> str:
    text = str(url or "").strip()
    if "\n" in text or " " in text or len(text) > 400:
        return default
    for base in prefixes:
        if text == base or text.startswith((base + "/", base + "?", base + "#")):
            return text
    return default


def _text(value: Any, limit: int) -> str:
    return str(value or "").strip()[:limit]


def parse_manifest(raw: Any, *, download_prefix: str = DOWNLOAD_PREFIX) -> dict[str, Any]:
    """Validate and normalise a manifest; anything unexpected is dropped or rejected."""
    if not isinstance(raw, dict):
        raise UpdateError("Файл обновлений имеет неверный формат.")
    latest = _text(raw.get("latest"), 20)
    if not _VERSION_RE.match(latest):
        raise UpdateError("В файле обновлений не указана корректная версия.")
    notes_raw = raw.get("notes", [])
    if isinstance(notes_raw, str):
        notes_raw = [notes_raw]
    notes = [_text(x, 300) for x in notes_raw if _text(x, 300)] if isinstance(notes_raw, list) else []
    release_url = safe_link(raw.get("release_url"), f"https://github.com/FoxlyDev/Atroba/releases/tag/v{latest}")
    news_raw = raw.get("news") if isinstance(raw.get("news"), dict) else {}
    news = {
        "title": _text(news_raw.get("title"), 120),
        "text": _text(news_raw.get("text"), 400),
        "url": safe_link(news_raw.get("url"), release_url),
    }
    installer = None
    inst_raw = raw.get("installer")
    if isinstance(inst_raw, dict):
        url = str(inst_raw.get("url", "")).strip()
        sha = str(inst_raw.get("sha256", "")).strip()
        try:
            size = int(inst_raw.get("size", 0) or 0)
        except (TypeError, ValueError):
            size = 0
        if url.startswith(download_prefix) and _SHA_RE.match(sha) and 0 <= size <= MAX_INSTALLER_BYTES:
            installer = {"url": url, "sha256": sha.lower(), "size": size}
    return {
        "latest": latest,
        "released": _text(raw.get("released"), 32),
        "title": _text(raw.get("title"), 120) or f"Atroba {latest}",
        "notes": notes[:12],
        "release_url": release_url,
        "news": news,
        "installer": installer,
    }


def fetch_manifest(url: str = MANIFEST_URL, *, user_agent: str = "Atroba", timeout: float = 8.0,
                   download_prefix: str = DOWNLOAD_PREFIX) -> dict[str, Any]:
    request = urllib.request.Request(
        f"{url}{'&' if '?' in url else '?'}t={int(time.time())}",
        headers={"User-Agent": user_agent, "Cache-Control": "no-cache", "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            data = response.read(MAX_MANIFEST_BYTES + 1)
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        raise UpdateError(f"Нет связи с сервером обновлений: {exc}") from exc
    if len(data) > MAX_MANIFEST_BYTES:
        raise UpdateError("Файл обновлений слишком большой.")
    try:
        raw = json.loads(data.decode("utf-8-sig"))
    except (ValueError, UnicodeError) as exc:
        raise UpdateError("Файл обновлений повреждён.") from exc
    return parse_manifest(raw, download_prefix=download_prefix)


def download_installer(url: str, destination: Path, expected_sha256: str, expected_size: int = 0, *,
                       user_agent: str = "Atroba", progress: Callable[[int, int], None] | None = None,
                       timeout: float = 30.0) -> Path:
    """Download to <destination>.part, verify size and SHA-256, then move into place."""
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    part = destination.with_name(destination.name + ".part")
    digest = hashlib.sha256()
    done = 0
    request = urllib.request.Request(url, headers={"User-Agent": user_agent})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response, open(part, "wb") as stream:
            total = int(response.headers.get("Content-Length") or expected_size or 0)
            while True:
                chunk = response.read(1024 * 256)
                if not chunk:
                    break
                done += len(chunk)
                if done > MAX_INSTALLER_BYTES:
                    raise UpdateError("Файл установщика слишком большой.")
                stream.write(chunk)
                digest.update(chunk)
                if progress:
                    progress(done, total)
    except UpdateError:
        part.unlink(missing_ok=True)
        raise
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        part.unlink(missing_ok=True)
        raise UpdateError(f"Не удалось скачать обновление: {exc}") from exc
    if expected_size and done != expected_size:
        part.unlink(missing_ok=True)
        raise UpdateError("Скачанный файл неполный. Попробуй ещё раз.")
    if digest.hexdigest().lower() != expected_sha256.lower():
        part.unlink(missing_ok=True)
        raise UpdateError("Контрольная сумма не совпала: файл повреждён или подменён. Обновление отменено.")
    destination.unlink(missing_ok=True)
    part.replace(destination)
    return destination


def load_state(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(path: Path, state: dict[str, Any]) -> None:
    try:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(path)
    except OSError:
        pass


def build_payload(manifest: dict[str, Any] | None, *, current: str, dismissed: str, can_install_here: bool,
                  offline: bool = False, checked_at: float = 0.0) -> dict[str, Any]:
    """Everything the UI needs, computed from a validated manifest."""
    if not manifest:
        return {"ok": True, "current": current, "known": False, "available": False, "offline": offline,
                "show_banner": False, "news": None, "checked_at": checked_at}
    latest = manifest["latest"]
    available = is_newer(latest, current)
    hidden = bool(dismissed) and not is_newer(latest, dismissed)
    return {
        "ok": True, "known": True, "current": current, "latest": latest, "available": available,
        "dismissed": hidden, "show_banner": available and not hidden, "offline": offline,
        "title": manifest["title"], "notes": manifest["notes"], "released": manifest["released"],
        "release_url": manifest["release_url"], "news": manifest["news"],
        "can_install": bool(available and manifest.get("installer") and can_install_here),
        "checked_at": checked_at,
    }
