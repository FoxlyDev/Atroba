from __future__ import annotations

import ctypes
import json
import os
import sys
import threading
from pathlib import Path
from typing import Any

class WeatherEngineError(RuntimeError):
    pass

class WeatherNativeEngine:
    """Thin ctypes bridge to the original native seasonal renderer."""

    def __init__(self, project_root: Path, resource_dir: Path) -> None:
        self.project_root = Path(project_root).resolve()
        self.resource_dir = Path(resource_dir).resolve()
        self._dll: Any = None
        self._dll_path: Path | None = None
        self.features: int = 0
        self._lock = threading.RLock()

    def _dll_candidates(self) -> list[Path]:
        candidates = [
            self.resource_dir / "native" / "WeatherEngine.dll",
            self.project_root / "modules" / "weather" / "native" / "WeatherEngine.dll",
            self.project_root / "_build" / "native" / "WeatherEngine.dll",
        ]
        if getattr(sys, "frozen", False):
            candidates.append(Path(sys.executable).resolve().parent / "native" / "WeatherEngine.dll")
        # Preserve order while removing duplicates.
        result: list[Path] = []
        seen: set[str] = set()
        for path in candidates:
            key = os.path.normcase(str(path))
            if key not in seen:
                seen.add(key)
                result.append(path)
        return result

    def _load(self) -> None:
        if self._dll is not None:
            return
        errors: list[str] = []
        for path in self._dll_candidates():
            if not path.is_file():
                continue
            try:
                dll = ctypes.CDLL(str(path))
                dll.Weather_Start.argtypes = [ctypes.c_wchar_p]
                dll.Weather_Start.restype = ctypes.c_int
                dll.Weather_Stop.argtypes = []
                dll.Weather_Stop.restype = None
                dll.Weather_ApplyJson.argtypes = [ctypes.c_char_p, ctypes.c_int]
                dll.Weather_ApplyJson.restype = ctypes.c_int
                dll.Weather_Action.argtypes = [ctypes.c_char_p]
                dll.Weather_Action.restype = ctypes.c_int
                dll.Weather_GetStatus.argtypes = []
                dll.Weather_GetStatus.restype = ctypes.c_int
                dll.Weather_GetSeason.argtypes = []
                dll.Weather_GetSeason.restype = ctypes.c_int
                dll.Weather_GetWeatherText.argtypes = []
                dll.Weather_GetWeatherText.restype = ctypes.c_char_p
                dll.Weather_GetLastError.argtypes = []
                dll.Weather_GetLastError.restype = ctypes.c_char_p
                self._dll = dll
                self._dll_path = path
                try:
                    dll.Weather_GetFeatures.argtypes = []
                    dll.Weather_GetFeatures.restype = ctypes.c_int
                    self.features = int(dll.Weather_GetFeatures())
                except AttributeError:
                    # Старая DLL, собранная до появления переключателя травы.
                    self.features = 0
                return
            except Exception as exc:
                errors.append(f"{path}: {exc}")
        detail = "\n".join(errors) if errors else "WeatherEngine.dll не найден."
        raise WeatherEngineError(
            "Не найден или не загружен встроенный движок WeatherEngine.dll. "
            "Сначала собери Центр управления штатным build_exe.ps1.\n" + detail
        )

    @staticmethod
    def _decode(raw: bytes | None) -> str:
        if not raw:
            return ""
        return raw.decode("utf-8", errors="replace")

    def start(self, data_dir: Path) -> dict[str, Any]:
        with self._lock:
            self._load()
            Path(data_dir).mkdir(parents=True, exist_ok=True)
            if self._dll.Weather_GetStatus() == 2:
                return {"ok": True, "running": True, "already_running": True}
            ok = self._dll.Weather_Start(str(Path(data_dir).resolve()))
            status = int(self._dll.Weather_GetStatus())
            if not ok or status != 2:
                err = self.last_error()
                # Do not leave a failed native worker/window behind after a startup timeout.
                try:
                    self._dll.Weather_Stop()
                except Exception:
                    pass
                raise WeatherEngineError(err or f"Движок не запустился (код состояния {status}).")
            return {"ok": True, "running": True}

    def apply(self, settings: dict[str, Any]) -> bool:
        with self._lock:
            self._load()
            payload = json.dumps(settings, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            if not self._dll.Weather_ApplyJson(payload, len(payload)):
                return False
            return True

    def action(self, name: str) -> bool:
        with self._lock:
            self._load()
            return bool(self._dll.Weather_Action(str(name).encode("ascii")))

    def status(self) -> int:
        with self._lock:
            if self._dll is None:
                return 0
            return int(self._dll.Weather_GetStatus())

    def season(self) -> int:
        with self._lock:
            self._load()
            return int(self._dll.Weather_GetSeason())

    def weather_text(self) -> str:
        with self._lock:
            if self._dll is None:
                return ""
            return self._decode(self._dll.Weather_GetWeatherText())

    def stale_warning(self) -> str:
        """Непустая строка, если загруженная WeatherEngine.dll не знает про переключатель травы."""
        with self._lock:
            if self._dll is None or self.features & 1:
                return ""
            return (
                "Загружена СТАРАЯ WeatherEngine.dll без переключателя травы"
                + (f" ({self._dll_path})" if self._dll_path else "")
                + ". Пересобери её: control_center\\build_weather_engine.ps1 "
                "(или build_exe.ps1), затем перезапусти Центр управления."
            )

    def last_error(self) -> str:
        with self._lock:
            if self._dll is None:
                return ""
            return self._decode(self._dll.Weather_GetLastError()) or self.stale_warning()

    def stop(self) -> None:
        with self._lock:
            if self._dll is not None:
                self._dll.Weather_Stop()
