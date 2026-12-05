from __future__ import annotations

import re
from typing import Any


def _clean_name(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def _name_key(value: Any) -> str:
    return _clean_name(value).casefold()


def _portable_name_key(value: Any) -> str:
    """Keep the stable ASCII part of a Windows endpoint name.

    Some Windows/PortAudio combinations expose Cyrillic endpoint labels in a
    different code page between the selector process and the Helper process.
    Old settings can therefore contain replacement characters while the
    current device name is valid Unicode. Matching the complete stable Latin
    model/endpoint suffix lets us recover that selection without guessing from
    a short generic word such as "Microphone".
    """
    cleaned = _clean_name(value)
    return "".join(char.casefold() for char in cleaned if char.isascii() and char.isalnum())


# Endpoints that appear in Windows as "inputs" but are not microphones a person
# would pick for voice commands: loopback captures, mixers, driver mappers and
# virtual routing channels. They are not hidden for good; the UI offers them
# behind "Show all devices" so nothing becomes unreachable.
_NOT_A_MICROPHONE = re.compile(
    r"stereo\s*mix|стерео\s*микшер|what\s*u\s*hear|loopback|wave\s*out|"
    r"sound\s*mapper|переназначение|primary\s*sound|основной\s*драйвер|"
    r"output|выход|speakers?|динамик|headphones?\b(?!.*mic)|"
    r"voicemeeter|vb-audio|cable\s*(output|input)|steam\s*streaming|"
    r"virtual|виртуальн|monitor of|мониторинг",
    re.IGNORECASE,
)


def _is_regular_microphone(name: str) -> bool:
    return _NOT_A_MICROPHONE.search(name) is None


def enumerate_input_devices(sd: Any) -> dict[str, Any]:
    """Return a short, Discord-like microphone list.

    PortAudio exposes one physical microphone through several Windows host APIs
    (MME, DirectSound, WASAPI, WDM-KS) and also lists loopbacks, mixers and
    virtual channels as inputs, which is how a settings list grows to ten rows.
    This function keeps one entry per endpoint (preferring WASAPI), and splits
    the result into:

    * ``devices``       - regular microphones, the only ones shown by default;
    * ``other_devices`` - mixers, loopbacks and virtual channels, shown only when
                          the person asks for every device.

    The Windows default input is reported separately as ``default_name`` so the
    UI can offer "Windows default" as the first, recommended choice.
    """
    devices = list(sd.query_devices())
    host_apis = list(sd.query_hostapis())

    entries: list[dict[str, Any]] = []
    for index, device in enumerate(devices):
        try:
            input_channels = int(device.get("max_input_channels", 0))
        except (TypeError, ValueError, AttributeError):
            input_channels = 0
        if input_channels <= 0:
            continue
        try:
            host_index = int(device.get("hostapi", -1))
            host_name = _clean_name(host_apis[host_index].get("name", "")) if 0 <= host_index < len(host_apis) else ""
        except (TypeError, ValueError, IndexError, AttributeError):
            host_index, host_name = -1, ""
        name = _clean_name(device.get("name", ""))
        if not name:
            continue
        entries.append({
            "device_index": index, "name": name, "host_api": host_name,
            "host_api_index": host_index, "max_input_channels": input_channels,
        })

    priorities = ("wasapi", "directsound", "mme", "wdm-ks")
    selected_api, selected_host_index = "", -1
    for needle in priorities:
        matching = [item for item in entries if needle in item["host_api"].casefold()]
        if matching:
            selected_api, selected_host_index = needle, matching[0]["host_api_index"]
            entries = matching
            break

    # The Windows default input *within the chosen host API* (not PortAudio's
    # global default, which may belong to a different API and show another name).
    default_index = None
    try:
        if 0 <= selected_host_index < len(host_apis):
            default_index = int(host_apis[selected_host_index].get("default_input_device", -1))
        if default_index is None or default_index < 0:
            default_index = int(sd.default.device[0])
    except (TypeError, ValueError, IndexError):
        default_index = None
    default_name = ""

    unique: dict[str, dict[str, Any]] = {}
    for item in entries:
        item["is_default"] = item["device_index"] == default_index
        if item["is_default"]:
            default_name = item["name"]
        key = _name_key(item["name"])
        current = unique.get(key)
        if current is None or (item["is_default"] and not current["is_default"]):
            unique[key] = item

    microphones: list[dict[str, Any]] = []
    others: list[dict[str, Any]] = []
    for item in sorted(unique.values(), key=lambda value: (not value["is_default"], value["name"].casefold())):
        # The device Windows itself marks as default is always a real choice,
        # even when its driver name happens to contain a filtered word.
        regular = item["is_default"] or _is_regular_microphone(item["name"])
        entry = {
            "id": f"{item['host_api']}::{item['name']}",
            "name": item["name"],
            "host_api": item["host_api"],
            "is_default": bool(item["is_default"]),
        }
        (microphones if regular else others).append(entry)

    return {
        "ok": True,
        "devices": microphones,
        "other_devices": others,
        "default_name": default_name,
        "default_device_id": next((item["id"] for item in microphones if item["is_default"]), ""),
        "host_api": selected_api,
    }


def resolve_input_device(sd: Any, device_name: str = "", host_api_name: str = "") -> tuple[int | None, str]:
    """Resolve a saved microphone by endpoint name, without silently changing it."""
    wanted_name = _name_key(device_name)
    wanted_api = _name_key(host_api_name)
    if not wanted_name:
        return None, ""

    host_apis = list(sd.query_hostapis())
    devices = list(sd.query_devices())
    same_name: list[tuple[int, str]] = []
    portable_name: list[tuple[int, str]] = []
    wanted_portable = _portable_name_key(device_name)
    for index, device in enumerate(devices):
        try:
            if int(device.get("max_input_channels", 0)) <= 0:
                continue
        except (TypeError, ValueError, AttributeError):
            continue
        raw_name = device.get("name", "")
        name = _name_key(raw_name)
        try:
            host_index = int(device.get("hostapi", -1))
            api_name = _clean_name(host_apis[host_index].get("name", "")) if 0 <= host_index < len(host_apis) else ""
        except (TypeError, ValueError, IndexError, AttributeError):
            api_name = ""
        if name == wanted_name:
            same_name.append((index, api_name))
            if wanted_api and _name_key(api_name) == wanted_api:
                return index, ""
        elif len(wanted_portable) >= 8 and _portable_name_key(raw_name) == wanted_portable:
            portable_name.append((index, api_name))

    if same_name:
        preferred = next((entry for entry in same_name if "wasapi" in entry[1].casefold()), same_name[0])
        return preferred[0], ""

    # Recovery for an endpoint previously saved with a damaged non-ASCII name.
    # Prefer the stored host API where possible, then WASAPI.
    if portable_name:
        if wanted_api:
            exact_api = next((entry for entry in portable_name if _name_key(entry[1]) == wanted_api), None)
            if exact_api:
                return exact_api[0], ""
        preferred = next((entry for entry in portable_name if "wasapi" in entry[1].casefold()), portable_name[0])
        return preferred[0], "Имя микрофона восстановлено по стабильной части названия устройства."
    raise RuntimeError(
        f"Выбранный микрофон «{device_name}» не найден. Подключи его или выбери другое устройство в настройках Atroba."
    )


def _same_endpoint(first: str, second: str) -> bool:
    """Same physical endpoint seen through another host API.

    MME truncates names to 31 characters, so a prefix match counts too.
    """
    a, b = _name_key(first), _name_key(second)
    if not a or not b:
        return False
    if a == b:
        return True
    short, long_ = (a, b) if len(a) <= len(b) else (b, a)
    return len(short) >= 12 and long_.startswith(short)


def _input_attempts(sd: Any, device: int | None) -> list[tuple[int | None, Any, str]]:
    """Ordered ways to open one chosen microphone: (device, extra_settings, note)."""
    if device is None:
        return [(None, None, "")]
    attempts: list[tuple[int | None, Any, str]] = []
    try:
        info = sd.query_devices(device)
        host = str(sd.query_hostapis(int(info.get("hostapi", -1))).get("name", "")).casefold()
    except Exception:
        return [(device, None, "")]
    # WASAPI shared mode rejects any rate except the device's mix rate
    # (PaErrorCode -9997) unless auto-convert is requested.
    if "wasapi" in host and hasattr(sd, "WasapiSettings"):
        try:
            attempts.append((device, sd.WasapiSettings(auto_convert=True), ""))
        except Exception:
            pass
    attempts.append((device, None, ""))
    # Last resort: the same endpoint through an API that resamples by itself.
    try:
        wanted = str(info.get("name", ""))
        apis = list(sd.query_hostapis())
        siblings: list[tuple[int, int]] = []
        for index, other in enumerate(sd.query_devices()):
            if index == device or int(other.get("max_input_channels", 0)) <= 0:
                continue
            if not _same_endpoint(wanted, str(other.get("name", ""))):
                continue
            api_name = str(apis[int(other.get("hostapi", -1))].get("name", "")).casefold()
            rank = 0 if "mme" in api_name else 1 if "directsound" in api_name else 2
            siblings.append((rank, index))
        for _, index in sorted(siblings):
            attempts.append((index, None, "Выбранное устройство не приняло 16 кГц, использован тот же микрофон через другой драйвер Windows."))
    except Exception:
        pass
    return attempts


def open_input_stream(sd: Any, device: int | None, *, samplerate: int, blocksize: int,
                      callback: Any, dtype: str = "int16", channels: int = 1) -> tuple[Any, str]:
    """Open a RawInputStream for a chosen microphone, working around host-API quirks.

    Returns (stream, note). Raises the last error if every way fails.
    """
    last_error: Exception | None = None
    for dev, extra, note in _input_attempts(sd, device):
        try:
            kwargs: dict[str, Any] = {}
            if extra is not None:
                kwargs["extra_settings"] = extra
            stream = sd.RawInputStream(samplerate=samplerate, blocksize=blocksize, device=dev,
                                       dtype=dtype, channels=channels, callback=callback, **kwargs)
            return stream, note
        except Exception as exc:  # PortAudioError and friends
            last_error = exc
    raise last_error if last_error else RuntimeError("Не удалось открыть микрофон.")


def main() -> int:
    import json
    import sys
    try:
        import sounddevice as sd
        payload = enumerate_input_devices(sd)
    except Exception as exc:
        payload = {"ok": False, "error": str(exc), "devices": []}
    # ASCII-only JSON avoids Windows console code-page corruption when this
    # script is launched by Atroba with subprocess encoding="utf-8".
    print(json.dumps(payload, ensure_ascii=True, separators=(",", ":")))
    return 0 if payload.get("ok") else 2


if __name__ == "__main__":
    raise SystemExit(main())
