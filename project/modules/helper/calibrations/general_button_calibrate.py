from __future__ import annotations

"""PyAutoGUI-based generic button calibration, matching the Riot/NVIDIA workflow."""

import ctypes
import json
import os
import sys
import threading
from ctypes import wintypes
from pathlib import Path
import tkinter as tk
from tkinter import ttk, messagebox


def _process_path_for_window(hwnd: int) -> str:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)
    ]
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

    pid = wintypes.DWORD(0)
    user32.GetWindowThreadProcessId(wintypes.HWND(hwnd), ctypes.byref(pid))
    if not pid.value:
        return ""
    handle = kernel32.OpenProcess(0x1000, False, int(pid.value))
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


def _window_info(pyautogui: object) -> dict:
    """Capture the foreground window using PyGetWindow geometry and PyAutoGUI cursor APIs."""
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.GetForegroundWindow.argtypes = []
    user32.GetForegroundWindow.restype = wintypes.HWND
    hwnd = int(user32.GetForegroundWindow() or 0)
    if not hwnd:
        raise RuntimeError("Не удалось определить активное окно.")

    try:
        window = pyautogui.getActiveWindow()  # type: ignore[attr-defined]
    except Exception as exc:
        raise RuntimeError(f"PyAutoGUI не смог получить активное окно: {exc}") from exc
    if window is None:
        raise RuntimeError("PyAutoGUI не видит активное окно. Повтори F8, когда нужное приложение будет на переднем плане.")
    window_hwnd = int(getattr(window, "_hWnd", 0) or 0)
    if not window_hwnd or window_hwnd != hwnd:
        raise RuntimeError("Активное окно изменилось во время захвата. Наведи курсор на кнопку и нажми F8 ещё раз.")

    try:
        left, top = int(window.left), int(window.top)
        width, height = int(window.width), int(window.height)
        title = str(window.title or "").strip()
        minimized = bool(window.isMinimized)
    except Exception as exc:
        raise RuntimeError(f"Не удалось прочитать геометрию окна через PyAutoGUI: {exc}") from exc
    if minimized or width < 100 or height < 80:
        raise RuntimeError("Активное окно свёрнуто или слишком маленькое. Разверни его вручную и повтори калибровку.")

    try:
        cursor = pyautogui.position()  # type: ignore[attr-defined]
        x, y = int(cursor.x), int(cursor.y)
        screen = pyautogui.size()  # type: ignore[attr-defined]
        screen_size = [int(screen.width), int(screen.height)]
        if not pyautogui.onScreen(x, y):  # type: ignore[attr-defined]
            raise RuntimeError("Курсор находится за пределами экрана.")
    except RuntimeError:
        raise
    except Exception as exc:
        raise RuntimeError(f"PyAutoGUI не смог прочитать положение курсора: {exc}") from exc

    if not (left <= x < left + width and top <= y < top + height):
        raise RuntimeError(
            "Курсор находится за пределами активного окна. Наведи его внутрь нужного окна, "
            "в центр кнопки, и нажми F8 ещё раз."
        )

    return {
        "window_title": title,
        "process_path": _process_path_for_window(hwnd),
        "screen_size": screen_size,
        "window_size": [width, height],
        "point": {
            "x_ratio": round((x - left) / width, 6),
            "y_ratio": round((y - top) / height, 6),
        },
    }


def main() -> int:
    if os.name != "nt":
        print("Общая калибровка кнопок доступна только в Windows.")
        return 1
    if len(sys.argv) < 3:
        return 2
    try:
        import pyautogui
    except Exception as exc:
        root = tk.Tk()
        root.withdraw()
        messagebox.showerror(
            "Не найдена библиотека PyAutoGUI",
            "Для общей калибровки нужна та же библиотека, что используется в калибровках NVIDIA и Riot.\n\n"
            "Выполни в папке установки Atroba:\n"
            r".venv\Scripts\python.exe -m pip install pyautogui" + f"\n\nПодробности: {exc}",
        )
        root.destroy()
        return 1

    label = sys.argv[1].strip() or "Кнопка"
    output = Path(sys.argv[2])
    finished = threading.Event()
    outcome: dict = {}

    def hotkey_worker() -> None:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.RegisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT]
        user32.RegisterHotKey.restype = wintypes.BOOL
        user32.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
        user32.UnregisterHotKey.restype = wintypes.BOOL
        user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
        user32.GetMessageW.restype = ctypes.c_int
        if not user32.RegisterHotKey(None, 1, 0x4000, 0x77):  # MOD_NOREPEAT + F8
            outcome["error"] = "Не удалось зарегистрировать F8. Закрой приложение, которое использует эту клавишу, затем повтори калибровку."
            outcome["fatal"] = True
            finished.set()
            return
        if not user32.RegisterHotKey(None, 2, 0x4000, 0x1B):  # Escape cancels
            user32.UnregisterHotKey(None, 1)
            outcome["error"] = "Не удалось зарегистрировать Esc для отмены калибровки. Закрой приложение, которое использует эту клавишу."
            outcome["fatal"] = True
            finished.set()
            return
        msg = wintypes.MSG()
        try:
            while True:
                result = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if result <= 0:
                    break
                if msg.message == 0x0312:  # WM_HOTKEY
                    if int(msg.wParam) == 2:
                        outcome["cancelled"] = True
                        break
                    if int(msg.wParam) == 1:
                        try:
                            outcome["data"] = _window_info(pyautogui)
                        except Exception as exc:
                            outcome["error"] = str(exc)
                            continue
                        break
        finally:
            user32.UnregisterHotKey(None, 1)
            user32.UnregisterHotKey(None, 2)
            finished.set()

    root = tk.Tk()
    root.title("Калибровка кнопки Helper")
    root.geometry("490x265")
    root.resizable(False, False)
    root.attributes("-topmost", True)
    frame = ttk.Frame(root, padding=20)
    frame.pack(fill="both", expand=True)
    ttk.Label(frame, text=f"Калибровка: {label}", font=("Segoe UI", 13, "bold")).pack(anchor="w")
    ttk.Label(
        frame,
        text=(
            "Нажми «Начать», переключись в нужное приложение и наведи курсор на середину кнопки. "
            "Нажми F8 — координата снимется через PyAutoGUI, как в калибровках Riot/NVIDIA. "
            "Окно не будет разворачиваться, перемещаться или менять размер."
        ),
        wraplength=450,
        justify="left",
    ).pack(anchor="w", pady=(12, 10))
    status = ttk.Label(frame, text="Точка сохраняется относительно окна, в котором находится курсор.", wraplength=450)
    status.pack(anchor="w", pady=(0, 12))
    controls = ttk.Frame(frame)
    controls.pack(fill="x", side="bottom")
    started = {"value": False}
    thread: threading.Thread | None = None

    def close() -> None:
        if started["value"]:
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            user32.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
            user32.PostThreadMessageW.restype = wintypes.BOOL
            if thread and thread.ident:
                user32.PostThreadMessageW(thread.ident, 0x0012, 0, 0)
        root.destroy()

    def begin() -> None:
        if started["value"]:
            return
        started["value"] = True
        outcome.clear()
        finished.clear()
        start_button.configure(state="disabled")
        status.configure(text="Калибровка активна. Переключись в приложение, наведи курсор и нажми F8. Esc отменяет.")
        root.withdraw()
        nonlocal thread
        thread = threading.Thread(target=hotkey_worker, daemon=True)
        thread.start()
        root.after(150, poll)

    def poll() -> None:
        if outcome.get("error"):
            error_text = str(outcome.pop("error"))
            fatal = bool(outcome.pop("fatal", False))
            root.deiconify()
            messagebox.showerror("Ошибка калибровки", error_text, parent=root)
            if fatal:
                status.configure(text="Не удалось зарегистрировать горячую клавишу. Исправь конфликт и начни заново.")
                start_button.configure(state="normal")
                started["value"] = False
                return
            status.configure(text="Наведи курсор внутрь нужного окна и нажми F8 ещё раз. Для отмены нажми Esc.")
            root.withdraw()
            root.after(150, poll)
            return
        if not finished.is_set():
            root.after(150, poll)
            return
        if outcome.get("data"):
            result = {"label": label, **outcome["data"]}
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            root.deiconify()
            messagebox.showinfo("Калибровка готова", f"Кнопка «{label}» откалибрована через PyAutoGUI и сохранена.", parent=root)
            root.destroy()
        else:
            root.destroy()

    start_button = ttk.Button(controls, text="Начать калибровку", command=begin)
    start_button.pack(side="left")
    ttk.Button(controls, text="Отмена", command=close).pack(side="right")
    root.protocol("WM_DELETE_WINDOW", close)
    root.mainloop()
    return 0 if output.exists() else 1


if __name__ == "__main__":
    raise SystemExit(main())
