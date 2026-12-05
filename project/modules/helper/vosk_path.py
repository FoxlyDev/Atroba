"""Vosk (Kaldi) on Windows cannot open a model whose path contains non-ASCII characters
(for example a Cyrillic user name). This returns an ASCII-only path to the same folder."""
from __future__ import annotations

import ctypes
import hashlib
import os
import subprocess
from pathlib import Path


def _is_model(path: Path) -> bool:
    try:
        return (path / "am").is_dir()
    except OSError:
        return False


def ascii_model_path(path: str | Path) -> str:
    text = str(Path(path))
    if os.name != "nt" or text.isascii():
        return text

    # 1) Short 8.3 name, when Windows keeps one for this folder.
    try:
        buffer = ctypes.create_unicode_buffer(1024)
        length = ctypes.windll.kernel32.GetShortPathNameW(text, buffer, 1024)  # type: ignore[attr-defined]
        if 0 < length < 1024 and buffer.value.isascii() and _is_model(Path(buffer.value)):
            return buffer.value
    except Exception:
        pass

    # 2) Directory junction with an ASCII name (no administrator rights needed).
    digest = hashlib.sha1(text.lower().encode("utf-8")).hexdigest()[:10]
    for base in (os.environ.get("ProgramData"), os.environ.get("PUBLIC"), (os.environ.get("SystemDrive") or "C:") + "\\"):
        if not base or not base.isascii():
            continue
        link = Path(base) / "Atroba" / f"vosk-{digest}"
        try:
            if _is_model(link):
                return str(link)
            link.parent.mkdir(parents=True, exist_ok=True)
            subprocess.run(
                ["cmd.exe", "/c", "mklink", "/J", str(link), text],
                capture_output=True, timeout=15,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if _is_model(link):
                return str(link)
        except Exception:
            continue
    return text
