"""Microphone / speech diagnostic used by Atroba (setup wizard and the Helper page).

Runs as a short-lived child process of Atroba and talks to it through stdout,
one JSON object per line (ASCII-only, so Windows code pages cannot damage it):

    {"event": "status", "stage": "loading" | "listening"}
    {"event": "level",  "level": 0..100, "peak": 0..100, "t": seconds}
    {"event": "partial", "text": "..."}
    {"event": "result", "ok": true, ...}          <- always the last line

Two modes:
    --mode level   only opens the microphone and measures the signal. It never
                   loads the speech model, so it works even if the model is
                   missing and starts instantly. Used for "is this the right mic".
    --mode speech  additionally runs Vosk and returns the transcript.

The device is, in order of priority: --device-name/--device-api (what the person
has just picked in the UI, not yet saved), the saved Helper setting, or the
Windows default input.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import queue
import sys
import time
from array import array
from pathlib import Path
from typing import Any

SAMPLE_RATE = 16_000
BLOCK_SIZE = 1_600  # 0.1 s: smooth level meter, still fine for Vosk

# Level meter scale: -60 dBFS (room hiss) .. -10 dBFS (loud speech) -> 0..100.
_DB_FLOOR = -60.0
_DB_CEIL = -10.0
# Below this the device is delivering (almost) digital silence.
_SILENCE_PEAK_DB = -72.0
# Below this speech is too quiet for reliable recognition.
_QUIET_PEAK_DB = -42.0


def emit(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, ensure_ascii=True, separators=(",", ":")), flush=True)


def read_json(path: Path) -> dict[str, Any]:
    try:
        with path.open("r", encoding="utf-8-sig") as stream:
            value = json.load(stream)
        return value if isinstance(value, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def resolve_config(root: Path) -> tuple[Path, dict[str, Any]]:
    project = root.resolve()
    if str(project) not in sys.path:
        sys.path.insert(0, str(project))
    from modules.helper.config_store import load_config
    config_path = project / "data" / "helper" / "config.json"
    return config_path, load_config(project)


def resolve_model_path(root: Path, config_path: Path, config: dict[str, Any]) -> Path:
    raw = os.path.expandvars(str(config.get("model_path", "models/vosk-model-small-ru-0.22")))
    configured = Path(raw).expanduser()
    if configured.is_absolute():
        return configured
    module_dir = root / "modules" / "helper"
    candidates = [config_path.parent / configured, module_dir / configured, root / configured]
    return next((candidate for candidate in candidates if (candidate / "am").is_dir()), candidates[0])


def block_db(data: bytes) -> tuple[float, int]:
    """Return (RMS in dBFS, absolute peak sample) of one int16 mono block."""
    samples = array("h")
    samples.frombytes(data[: len(data) - (len(data) % 2)])
    if not samples:
        return -120.0, 0
    peak = max(max(samples), -min(samples))
    mean_square = sum(value * value for value in samples) / len(samples)
    rms = math.sqrt(mean_square)
    if rms <= 0:
        return -120.0, peak
    return 20.0 * math.log10(rms / 32768.0), peak


def db_to_percent(db: float) -> int:
    return int(round(max(0.0, min(1.0, (db - _DB_FLOOR) / (_DB_CEIL - _DB_FLOOR))) * 100))


def classify_signal(peak_db: float, clipped: bool) -> tuple[str, str]:
    """Plain-language verdict about the signal that was actually received."""
    if peak_db <= _SILENCE_PEAK_DB:
        return "none", (
            "Микрофон не передаёт звук. Проверь, что он не выключен кнопкой на гарнитуре, "
            "что в «Параметры Windows → Конфиденциальность → Микрофон» разрешён доступ "
            "классическим приложениям, и что выбрано правильное устройство."
        )
    if clipped:
        return "loud", "Сигнал перегружен (слышен срез). Уменьши громкость микрофона в Windows или отодвинься."
    if peak_db < _QUIET_PEAK_DB:
        return "quiet", "Сигнал очень тихий. Подвинься ближе к микрофону или увеличь его громкость в Windows."
    return "ok", ""


def open_stream(sd: Any, device: int | None, callback: Any) -> tuple[Any, str]:
    from audio_devices import open_input_stream
    return open_input_stream(sd, device, samplerate=SAMPLE_RATE, blocksize=BLOCK_SIZE, callback=callback)


def run_test(root: Path, duration: int, mode: str, device_name: str | None, device_api: str | None) -> dict[str, Any]:
    try:
        import sounddevice as sd
    except Exception as exc:
        return {"ok": False, "error": f"Не удалось импортировать sounddevice из .venv helper: {exc}"}

    config_path, config = resolve_config(root)

    # ---- which microphone ------------------------------------------------
    if device_name is None:  # not overridden by the UI: use the saved choice
        device_name = str(config.get("input_device_name") or "")
        device_api = str(config.get("input_device_host_api") or "")
    device_name = (device_name or "").strip()
    device_index: int | None = None
    device_note = ""
    if device_name:
        try:
            if str(root / "modules" / "helper") not in sys.path:
                sys.path.insert(0, str(root / "modules" / "helper"))
            from audio_devices import resolve_input_device
            device_index, device_note = resolve_input_device(sd, device_name, device_api or "")
        except Exception as exc:
            # A chosen microphone that is gone must be reported, not silently
            # swapped for another one: a test of the wrong device is worse than none.
            return {"ok": False, "error": str(exc), "device_missing": True, "device_name": device_name}
    try:
        shown_name = device_name or str(sd.query_devices(sd.default.device[0]).get("name", "")) or "по умолчанию"
    except Exception:
        shown_name = device_name or "по умолчанию"

    # ---- speech model (speech mode only) -----------------------------------
    recognizer = None
    model_path = None
    if mode == "speech":
        try:
            from vosk import KaldiRecognizer, Model, SetLogLevel
        except Exception as exc:
            return {"ok": False, "error": f"Не удалось импортировать Vosk из .venv helper: {exc}"}
        model_path = resolve_model_path(root, config_path, config)
        if not (model_path / "am").is_dir():
            return {"ok": False, "error": f"Не найдена модель Vosk: {model_path}. Проверь model_path в data\\helper\\settings.json."}
        emit({"event": "status", "stage": "loading"})
        try:
            SetLogLevel(-1)
            try:
                from modules.helper.vosk_path import ascii_model_path
            except ImportError:
                def ascii_model_path(path):
                    return str(path)
            model = Model(ascii_model_path(model_path))
            recognizer = KaldiRecognizer(model, SAMPLE_RATE)
        except Exception as exc:
            return {"ok": False, "error": f"Не удалось загрузить модель Vosk: {exc}"}

    audio_queue: queue.Queue[bytes] = queue.Queue(maxsize=60)
    callback_errors: list[str] = []

    def callback(indata, frames, time_info, status) -> None:
        if status:
            callback_errors.append(str(status))
        try:
            audio_queue.put_nowait(bytes(indata))
        except queue.Full:
            try:
                audio_queue.get_nowait()
                audio_queue.put_nowait(bytes(indata))
            except (queue.Empty, queue.Full):
                pass

    recognized: list[str] = []
    partial = ""
    last_partial_sent = ""
    peak_db = -120.0
    peak_sample = 0
    loud_blocks = 0
    blocks = 0
    started = time.monotonic()
    try:
        if str(root / "modules" / "helper") not in sys.path:
            sys.path.insert(0, str(root / "modules" / "helper"))
        stream, open_note = open_stream(sd, device_index, callback)
        device_note = open_note or device_note
        with stream:
            started = time.monotonic()
            emit({"event": "status", "stage": "listening", "duration": duration, "device": shown_name})
            deadline = started + duration
            while time.monotonic() < deadline:
                try:
                    data = audio_queue.get(timeout=0.2)
                except queue.Empty:
                    continue
                blocks += 1
                db, peak = block_db(data)
                peak_db = max(peak_db, db)
                peak_sample = max(peak_sample, peak)
                if peak >= 32000:
                    loud_blocks += 1
                emit({"event": "level", "level": db_to_percent(db), "peak": db_to_percent(peak_db),
                      "t": round(time.monotonic() - started, 2)})
                if recognizer is None:
                    continue
                if recognizer.AcceptWaveform(data):
                    try:
                        text = str(json.loads(recognizer.Result()).get("text", "")).strip()
                    except (json.JSONDecodeError, AttributeError):
                        text = ""
                    if text:
                        recognized.append(text)
                    partial = ""
                else:
                    try:
                        partial = str(json.loads(recognizer.PartialResult()).get("partial", "")).strip()
                    except (json.JSONDecodeError, AttributeError):
                        partial = ""
                shown = " ".join([*recognized, partial]).strip()
                if shown and shown != last_partial_sent:
                    last_partial_sent = shown
                    emit({"event": "partial", "text": shown})
    except Exception as exc:
        return {
            "ok": False, "device_name": shown_name,
            "error": f"Не удалось открыть микрофон «{shown_name}»: {exc}. "
                     "Проверь, что устройство подключено, не занято другой программой и что Windows разрешает доступ к микрофону.",
        }

    if blocks == 0:
        return {"ok": False, "device_name": shown_name,
                "error": f"Микрофон «{shown_name}» открылся, но не прислал ни одного фрагмента звука."}

    signal, signal_message = classify_signal(peak_db, loud_blocks >= 3)
    result: dict[str, Any] = {
        "ok": True, "mode": mode, "device_name": shown_name, "device_note": device_note,
        "signal": signal, "signal_message": signal_message,
        "peak_percent": db_to_percent(peak_db), "peak_db": round(peak_db, 1),
        "duration": round(time.monotonic() - started, 1),
        "audio_warning": "; ".join(callback_errors[-3:]),
    }
    if recognizer is not None:
        try:
            final_text = str(json.loads(recognizer.FinalResult()).get("text", "")).strip()
        except (json.JSONDecodeError, AttributeError):
            final_text = ""
        if final_text and (not recognized or final_text != recognized[-1]):
            recognized.append(final_text)
        if not recognized and partial:
            recognized.append(partial)
        result["segments"] = list(recognized)
        result["transcript"] = " ".join(part for part in recognized if part).strip()
        result["model"] = str(model_path)
    return result


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", required=True)
    parser.add_argument("--duration", type=int, default=8)
    parser.add_argument("--mode", choices=("level", "speech"), default="speech")
    parser.add_argument("--device-name", default=None, help="'' = Windows default; omitted = saved Helper setting")
    parser.add_argument("--device-api", default=None)
    args = parser.parse_args()
    root = Path(args.root).resolve()
    duration = max(3, min(12, int(args.duration)))
    result = run_test(root, duration, args.mode, args.device_name, args.device_api)
    result["event"] = "result"
    emit(result)
    return 0 if result.get("ok") else 2


if __name__ == "__main__":
    raise SystemExit(main())
