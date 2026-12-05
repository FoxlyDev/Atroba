from __future__ import annotations

"""Record Telegram UI coordinates only. This script never clicks, moves, activates,
restores, maximizes, resizes, or otherwise controls any window.

Run once to capture five points in the same Telegram window size:
- play button of the target bottom track
- Previous Track
- Next Track
- microphone button in the chat input field for voice messages
- pause/stop control for the music track
"""

import ctypes
import json
import os
from ctypes import wintypes
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[3]
CALIBRATION_PATH = PROJECT_ROOT / "data" / "helper" / "calibrations" / "music_ui_calibration.json"
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

POINTS: list[tuple[str, str, str]] = [
    (
        "track_play_button",
        "Play у самого нижнего нужного трека",
        "Вручную открой группу «Музыка» и наведи курсор на треугольник Play у самого нижнего нужного трека.",
    ),
    (
        "previous_track_button",
        "Previous Track / предыдущий трек",
        "Вручную покажи элементы управления плеером и наведи курсор на кнопку Previous Track (предыдущий трек). Если элементы скрыты, открой их вручную; скрипт ничего не нажимает.",
    ),
    (
        "next_track_button",
        "Next Track / следующий трек",
        "Наведи курсор на кнопку Next Track (следующий трек) в том же элементе управления плеером.",
    ),
    (
        "voice_record_button",
        "Микрофон для записи голосового сообщения",
        "Вручную открой чат, в котором будешь отправлять голосовые, и наведи курсор на значок микрофона рядом с полем ввода сообщения. Не нажимай его.",
    ),
    (
        "stop_music_button",
        "Пауза / выключение музыки",
        "Вручную открой группу «Музыка» и наведи курсор на кнопку Pause/Stop у проигрываемого трека. Не нажимай её.",
    ),
]


def _process_image_path(pid: int) -> str:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return ""
    try:
        buffer = ctypes.create_unicode_buffer(32768)
        size = wintypes.DWORD(len(buffer))
        if kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
            return buffer.value
        return ""
    finally:
        kernel32.CloseHandle(handle)


def _telegram_windows() -> list[dict[str, Any]]:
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
    user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    user32.GetWindowRect.restype = wintypes.BOOL

    windows: list[dict[str, Any]] = []

    def callback(hwnd: Any, _lparam: int) -> bool:
        if not user32.IsWindowVisible(hwnd):
            return True
        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        image_path = _process_image_path(int(pid.value)) if pid.value else ""
        if Path(image_path).name.casefold() != "telegram.exe":
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        title = ""
        if length > 0:
            buffer = ctypes.create_unicode_buffer(min(length + 1, 4096))
            user32.GetWindowTextW(hwnd, buffer, len(buffer))
            title = buffer.value.strip()
        rect = wintypes.RECT()
        if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            return True
        windows.append(
            {
                "hwnd": hwnd,
                "title": title,
                "pid": int(pid.value),
                "image_path": image_path,
                "rect": (int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)),
            }
        )
        return True

    callback_ref = callback_type(callback)
    user32.EnumWindows(callback_ref, 0)
    return windows


def _screen_size() -> tuple[int, int]:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.GetSystemMetrics.argtypes = [ctypes.c_int]
    user32.GetSystemMetrics.restype = ctypes.c_int
    return int(user32.GetSystemMetrics(0)), int(user32.GetSystemMetrics(1))


def _cursor_position() -> tuple[int, int]:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    point = wintypes.POINT()
    user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
    user32.GetCursorPos.restype = wintypes.BOOL
    if not user32.GetCursorPos(ctypes.byref(point)):
        raise OSError(ctypes.get_last_error(), "Не удалось прочитать координаты мыши.")
    return int(point.x), int(point.y)


def _capture_point(point_name: str, label: str, instruction: str, base_size: tuple[int, int] | None) -> tuple[dict[str, float], tuple[int, int]]:
    print()
    print(f"[{point_name}] {label}")
    print(instruction)
    print("Наведи курсор, НЕ нажимая мышь. Переключись Alt+Tab в этот терминал и нажми Enter.")
    input("Готово? Enter — записать координаты… ")

    windows = _telegram_windows()
    if not windows:
        raise RuntimeError("Видимое окно Telegram Desktop не найдено. Открой Telegram и повтори калибровку.")
    window = max(
        windows,
        key=lambda item: max(0, item["rect"][2] - item["rect"][0]) * max(0, item["rect"][3] - item["rect"][1]),
    )
    left, top, right, bottom = window["rect"]
    width, height = right - left, bottom - top
    if width < 300 or height < 250:
        raise RuntimeError("Окно Telegram слишком маленькое или свёрнуто. Открой его и повтори.")
    if base_size is not None and base_size != (width, height):
        raise RuntimeError(
            f"Размер окна изменился между точками: в начале {base_size}, сейчас {(width, height)}. "
            "Верни прежний размер окна и запусти калибровку заново."
        )
    x, y = _cursor_position()
    if not (left <= x < right and top <= y < bottom):
        raise RuntimeError(
            f"Курсор ({x}, {y}) вне Telegram ({left}, {top}, {width}, {height}). "
            "Наведи на элемент Telegram, затем Alt+Tab, не двигая мышь."
        )
    point = {"x_ratio": round((x - left) / width, 6), "y_ratio": round((y - top) / height, 6)}
    print(f"[{point_name}] Сохранена точка x_ratio={point['x_ratio']}, y_ratio={point['y_ratio']} (только чтение курсора).")
    return point, (width, height)


def main() -> int:
    if os.name != "nt":
        print("Калибровка рассчитана на Windows 10/11.")
        return 1

    print("=" * 72)
    print("КАЛИБРОВКА TELEGRAM: PLAY, PREVIOUS, NEXT, PAUSE И МИКРОФОН")
    print("=" * 72)
    print("Этот скрипт только читает положение курсора и границы окна.")
    print("Он НЕ нажимает мышь, НЕ двигает курсор, НЕ активирует, НЕ разворачивает и НЕ перемещает окна.")
    print("Во всех пяти шагах оставляй Telegram одного и того же размера и на том же разрешении экрана.")
    print("Если калибровка завершится ошибкой, существующий файл калибровки не будет изменён.")

    try:
        if not _telegram_windows():
            print("Не найдено видимое окно Telegram Desktop. Открой Telegram и повтори.")
            return 1
        size: tuple[int, int] | None = None
        points: dict[str, dict[str, float]] = {}
        screen = _screen_size()
        for point_name, label, instruction in POINTS:
            point, captured_size = _capture_point(point_name, label, instruction, size)
            points[point_name] = point
            if size is None:
                size = captured_size
            if _screen_size() != screen:
                raise RuntimeError("Разрешение экрана изменилось в процессе калибровки. Запусти её заново.")

        data = {
            "version": 2,
            "screen_size": list(screen),
            "window_size": list(size or (0, 0)),
            **points,
            "note": "Captured from cursor coordinates only. No mouse clicks or window control are performed during calibration.",
        }
        temporary = CALIBRATION_PATH.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        temporary.replace(CALIBRATION_PATH)
        print("\nКалибровка сохранена:")
        for point_name, label, _instruction in POINTS:
            point = points[point_name]
            print(f"  {label}: x_ratio={point['x_ratio']}, y_ratio={point['y_ratio']}")
        print(f"Файл: {CALIBRATION_PATH}")
        print("Готово. Не меняй размер окна Telegram или разрешение экрана без повторной калибровки.")
        return 0
    except KeyboardInterrupt:
        print("\nКалибровка отменена. Старый файл не изменён.")
        return 130
    except Exception as exc:
        print(f"Ошибка калибровки: {exc}")
        print("Существующий файл калибровки не изменён.")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
