from __future__ import annotations

"""Runtime for user-authored, block-based protocols stored in data/helper/protocols.json."""

import ctypes
import json
import os
import re
import subprocess
import time
import webbrowser
from ctypes import wintypes
from pathlib import Path
from typing import Any

from protocols.runtime_control import OperationCancelled, wait_for_confirmation, wait_or_cancel


def _norm(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "").lower().replace("ё", "е")).strip()


def match_custom_protocol(command: str, config: dict[str, Any]) -> dict[str, Any] | None:
    protocols = config.get("custom_protocols", [])
    if not isinstance(protocols, list):
        return None
    target = _norm(command)
    for item in protocols:
        if not isinstance(item, dict):
            continue
        phrases = [item.get("trigger", ""), *(item.get("aliases", []) if isinstance(item.get("aliases"), list) else [])]
        for phrase in phrases:
            normalized = _norm(phrase)
            if normalized and target in {normalized, f"протокол {normalized}"}:
                return item
    return None


def _launch_application(alias: str, config: dict[str, Any]) -> str:
    wanted = _norm(alias)
    applications = config.get("applications", {})
    if not isinstance(applications, dict):
        applications = {}
    entry = next(((str(name), str(path or "")) for name, path in applications.items() if _norm(name) == wanted), None)
    if entry is None and wanted in {_norm("xampp"), _norm("панель xampp")}:
        xampp_path = str(config.get("xampp_control_panel_path", "") or "").strip()
        if xampp_path:
            entry = ("XAMPP Control Panel", xampp_path)
    if entry is None:
        raise RuntimeError(f"Приложение «{alias}» больше не найдено во вкладке «Приложения». ")
    name, raw_path = entry
    if not raw_path:
        raise RuntimeError(f"Для приложения «{name}» не задан путь запуска.")
    expanded = os.path.expandvars(os.path.expanduser(raw_path.strip().strip('"')))
    path = Path(expanded)
    if not path.exists():
        raise RuntimeError(f"Файл запуска приложения «{name}» не найден: {path}")
    if path.suffix.casefold() in {".lnk", ".url"} and os.name == "nt":
        os.startfile(str(path))  # type: ignore[attr-defined]
    elif os.name == "nt":
        subprocess.Popen([str(path)], cwd=str(path.parent), shell=False)
    else:
        subprocess.Popen([str(path)], cwd=str(path.parent))
    return f"Запущено приложение {name}."


def _window_process_path(pid: int) -> str:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel32.OpenProcess(0x1000, False, pid)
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


def _find_calibrated_window(calibration: dict[str, Any]) -> tuple[int, tuple[int, int, int, int]] | None:
    if os.name != "nt":
        return None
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

    expected_path = str(calibration.get("process_path", "")).casefold()
    expected_title = _norm(calibration.get("window_title", ""))
    matches: list[tuple[int, tuple[int, int, int, int], int, bool]] = []

    def callback(hwnd: Any, _param: int) -> bool:
        if not user32.IsWindowVisible(hwnd):
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return True
        title_buffer = ctypes.create_unicode_buffer(min(length + 1, 4096))
        user32.GetWindowTextW(hwnd, title_buffer, len(title_buffer))
        title = title_buffer.value.strip()
        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        image_path = _window_process_path(int(pid.value)) if pid.value else ""
        path_matches = bool(expected_path and image_path.casefold() == expected_path)
        title_matches = bool(expected_title and expected_title in _norm(title))
        if expected_path:
            if not path_matches:
                return True
        elif not title_matches:
            return True
        rect = wintypes.RECT()
        if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            return True
        width, height = int(rect.right - rect.left), int(rect.bottom - rect.top)
        if width < 80 or height < 60:
            return True
        matches.append((int(hwnd), (int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)), width * height, title_matches))
        return True

    callback_ref = callback_type(callback)
    user32.EnumWindows(callback_ref, 0)
    if not matches:
        return None
    if len(matches) > 1 and expected_title:
        title_matches = [item for item in matches if item[3]]
        if len(title_matches) == 1:
            matches = title_matches
        else:
            # Never guess between multiple windows from the same application.
            return None
    if len(matches) != 1:
        return None
    hwnd, rect, _area, _title_match = matches[0]
    return hwnd, rect


def _get_pyautogui_window(hwnd: int, pyautogui: Any) -> Any | None:
    """Return the PyGetWindow object for one exact HWND, never a similarly named window."""
    try:
        windows = pyautogui.getAllWindows()
    except Exception as exc:
        raise RuntimeError(f"PyAutoGUI не смог получить список окон: {exc}") from exc
    for window in windows:
        try:
            if int(getattr(window, "_hWnd", 0) or 0) == int(hwnd):
                return window
        except Exception:
            continue
    return None


def _click_calibrated_button(calibration: dict[str, Any], click_count: int, click_interval_ms: int = 120) -> str:
    """Activate the calibrated window without restoring/resizing it, then click via PyAutoGUI."""
    if os.name != "nt":
        raise RuntimeError("Калиброванные нажатия доступны только в Windows.")
    try:
        import pyautogui
    except Exception as exc:
        raise RuntimeError(
            "Для откалиброванных кнопок нужна библиотека PyAutoGUI, как в калибровках NVIDIA и Riot. "
            r"Установи её командой .venv\Scripts\python.exe -m pip install pyautogui. "
            f"Подробности: {exc}"
        ) from exc

    point = calibration.get("point", {})
    try:
        x_ratio, y_ratio = float(point["x_ratio"]), float(point["y_ratio"])
        if not (0.0 <= x_ratio <= 1.0 and 0.0 <= y_ratio <= 1.0):
            raise ValueError
        saved_screen = [int(x) for x in calibration.get("screen_size", [])]
    except (TypeError, ValueError, KeyError):
        raise RuntimeError("Калибровка кнопки повреждена. Откалибруй её заново.")

    current_screen_obj = pyautogui.size()
    current_screen = [int(current_screen_obj.width), int(current_screen_obj.height)]
    if saved_screen != current_screen:
        raise RuntimeError(
            f"Разрешение экрана изменилось: калибровка {saved_screen}, сейчас {current_screen}. "
            "Откалибруй кнопку заново."
        )

    found = _find_calibrated_window(calibration)
    if found is None:
        raise RuntimeError(
            f"Не найдено однозначное окно «{calibration.get('window_title') or calibration.get('label', 'приложения')}». "
            "Клик не выполнен. Открой нужное приложение и проверь его калибровку."
        )
    hwnd, _win32_rect = found
    window = _get_pyautogui_window(hwnd, pyautogui)
    if window is None:
        raise RuntimeError("PyAutoGUI не смог получить именно то окно, для которого сохранена калибровка. Клик не выполнен.")

    try:
        if bool(window.isMinimized):
            raise RuntimeError(
                f"Окно «{calibration.get('window_title') or calibration.get('label', 'приложения')}» свёрнуто. "
                "Разверни его вручную — helper не будет восстанавливать или перемещать окно."
            )
        left, top = int(window.left), int(window.top)
        width, height = int(window.width), int(window.height)
    except RuntimeError:
        raise
    except Exception as exc:
        raise RuntimeError(f"Не удалось прочитать границы окна через PyAutoGUI: {exc}") from exc

    if width < 100 or height < 80:
        raise RuntimeError("Окно приложения слишком маленькое. Клик отменён.")
    saved_size = calibration.get("window_size")
    if isinstance(saved_size, list) and len(saved_size) == 2:
        try:
            expected_w, expected_h = int(saved_size[0]), int(saved_size[1])
        except (TypeError, ValueError):
            raise RuntimeError("Размер окна в калибровке повреждён. Откалибруй кнопку заново.")
        if abs(width - expected_w) > 8 or abs(height - expected_h) > 8:
            raise RuntimeError(
                f"Размер окна изменился с {expected_w}x{expected_h} на {width}x{height}. "
                "Верни прежний размер или откалибруй кнопку заново."
            )

    x = left + min(width - 1, round(x_ratio * width))
    y = top + min(height - 1, round(y_ratio * height))
    if not pyautogui.onScreen(x, y):
        raise RuntimeError("Рассчитанная точка находится за пределами экрана. Клик отменён.")

    # PyGetWindow.activate() changes focus only. Deliberately do not call restore(),
    # maximize(), ShowWindow(SW_RESTORE), SetWindowPos(), or move/resize the window.
    try:
        window.activate()
        time.sleep(0.25)
        active = pyautogui.getActiveWindow()
        active_hwnd = int(getattr(active, "_hWnd", 0) or 0) if active else 0
    except Exception as exc:
        raise RuntimeError(f"Не удалось безопасно активировать нужное окно: {exc}") from exc
    if active_hwnd != hwnd:
        raise RuntimeError("Windows не передал фокус нужному окну. Клик отменён, чтобы не нажать в другом приложении.")

    # Use the same PyAutoGUI input stack as the existing VALORANT/NVIDIA/Riot workflows.
    pyautogui.FAILSAFE = True
    interval_seconds = max(0.0, min(5.0, int(click_interval_ms) / 1000.0))
    pyautogui.click(x=x, y=y, clicks=click_count, interval=interval_seconds, button="left")
    return (
        f"Нажата кнопка «{calibration.get('label', 'без названия')}» ({click_count} "
        f"{'раза' if click_count in (2, 3, 4) else 'раз'})."
    )

def browser_executable(config: dict[str, Any], browser_id: str = "default") -> str:
    """Resolve a configured browser profile, falling back to the Windows default browser."""
    browser_id = str(browser_id or "default").strip() or "default"
    profiles = config.get("browser_profiles", [])
    if browser_id != "default" and isinstance(profiles, list):
        selected = next((item for item in profiles if isinstance(item, dict) and str(item.get("id", "")) == browser_id), None)
        if not selected:
            raise RuntimeError("Выбранный браузер больше не существует в настройках Control Center.")
        path = os.path.expandvars(os.path.expanduser(str(selected.get("path", "")).strip().strip('"')))
        if not path or not Path(path).is_file():
            raise RuntimeError(f"Не найден EXE браузера «{selected.get('name', 'браузер')}»: {path or 'путь не задан'}")
        if Path(path).suffix.casefold() != ".exe":
            raise RuntimeError("Для профиля браузера требуется путь именно к .exe.")
        return path

    path = os.path.expandvars(os.path.expanduser(str(config.get("default_browser_exe", "") or "").strip().strip('"')))
    if path:
        if not Path(path).is_file() or Path(path).suffix.casefold() != ".exe":
            raise RuntimeError(f"EXE браузера по умолчанию не найден или имеет неверный формат: {path}")
        return path
    return ""


def open_url_in_browser(url: str, config: dict[str, Any], browser_id: str = "default") -> str:
    """Open a URL in a selected saved browser profile or the configured/system default."""
    value = str(url or "").strip()
    if not re.match(r"^https?://", value, re.IGNORECASE):
        raise RuntimeError("Адрес сайта должен начинаться с http:// или https://.")
    executable = browser_executable(config, browser_id)
    if executable:
        path = Path(executable)
        subprocess.Popen([str(path), value], cwd=str(path.parent), shell=False)
        profiles = config.get("browser_profiles", [])
        selected = next((x for x in profiles if isinstance(x, dict) and str(x.get("id", "")) == str(browser_id)), None) if isinstance(profiles, list) else None
        label = str(selected.get("name", path.stem)) if selected else "браузере по умолчанию"
        return f"Открыта ссылка в {label}."
    opened = webbrowser.open(value, new=2, autoraise=True)
    if not opened and os.name == "nt" and hasattr(os, "startfile"):
        try:
            os.startfile(value)  # type: ignore[attr-defined]
            opened = True
        except OSError:
            opened = False
    if not opened:
        raise RuntimeError(f"Windows не открыл ссылку в браузере по умолчанию: {value}")
    return "Открыта ссылка в браузере Windows по умолчанию."


def _running_process_names() -> set[str]:
    """Read Windows process image names through Toolhelp without adding a dependency."""
    if os.name != "nt":
        return set()
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD), ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", wintypes.DWORD), ("szExeFile", wintypes.WCHAR * 260),
        ]

    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    kernel32.Process32FirstW.restype = wintypes.BOOL
    kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    kernel32.Process32NextW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    snapshot = kernel32.CreateToolhelp32Snapshot(0x00000002, 0)  # TH32CS_SNAPPROCESS
    invalid = ctypes.c_void_p(-1).value
    if not snapshot or int(snapshot) == int(invalid):
        raise RuntimeError("Windows не смог получить список запущенных процессов.")
    names: set[str] = set()
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        ok = kernel32.Process32FirstW(snapshot, ctypes.byref(entry))
        while ok:
            name = str(entry.szExeFile or "").strip().casefold()
            if name:
                names.add(name)
            ok = kernel32.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        kernel32.CloseHandle(snapshot)
    return names


def _window_records(process_names: set[str] | None = None, title_contains: str = "") -> list[dict[str, Any]]:
    if os.name != "nt":
        raise RuntimeError("Управление окнами протоколов доступно только в Windows.")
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
    wanted = {str(x).casefold() for x in (process_names or set())}
    title_key = _norm(title_contains)
    found: list[dict[str, Any]] = []

    def callback(hwnd: Any, _param: int) -> bool:
        if not user32.IsWindowVisible(hwnd):
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return True
        buffer = ctypes.create_unicode_buffer(min(length + 1, 4096))
        user32.GetWindowTextW(hwnd, buffer, len(buffer))
        title = buffer.value.strip()
        if not title or (title_key and title_key not in _norm(title)):
            return True
        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        image_path = _window_process_path(int(pid.value)) if pid.value else ""
        image_name = Path(image_path).name.casefold() if image_path else ""
        if wanted and image_name not in wanted:
            return True
        found.append({"hwnd": int(hwnd), "title": title, "pid": int(pid.value), "image_name": image_name})
        return True

    callback_ref = callback_type(callback)
    user32.EnumWindows(callback_ref, 0)
    return found


def _wait_for_processes(names: list[str], should_run: bool, timeout: float) -> str:
    wanted = {Path(str(x)).name.casefold() for x in names if str(x).strip()}
    if not wanted:
        raise RuntimeError("Для ожидания процесса укажи хотя бы одно имя .exe.")
    if os.name != "nt":
        raise RuntimeError("Проверка процессов протоколов доступна только в Windows.")
    deadline = time.monotonic() + max(0.0, min(300.0, timeout))
    while True:
        active = _running_process_names() & wanted
        matched = bool(active)
        if matched == should_run:
            state = "запущен" if should_run else "остановлен"
            return f"Состояние процесса подтверждено: {', '.join(sorted(active or wanted))} — {state}."
        if time.monotonic() >= deadline:
            expected = "запуска" if should_run else "остановки"
            raise RuntimeError(f"Не дождалась {expected} процесса: {', '.join(sorted(wanted))}.")
        wait_or_cancel(min(0.5, max(0.05, deadline - time.monotonic())))


def _wait_for_window(title: str, should_exist: bool, timeout: float) -> str:
    if not str(title).strip():
        raise RuntimeError("Для ожидания окна укажи часть его заголовка.")
    deadline = time.monotonic() + max(0.0, min(300.0, timeout))
    while True:
        windows = _window_records(title_contains=title)
        if bool(windows) == should_exist:
            return f"Окно «{title}» {'найдено' if should_exist else 'закрыто'}."
        if time.monotonic() >= deadline:
            raise RuntimeError(f"Не удалось дождаться {'появления' if should_exist else 'закрытия'} окна «{title}». ")
        wait_or_cancel(min(0.5, max(0.05, deadline - time.monotonic())))


def _close_window(title: str) -> str:
    matches = _window_records(title_contains=title)
    if not matches:
        return f"Окно «{title}» уже закрыто."
    if len(matches) > 1:
        raise RuntimeError(f"Найдено несколько окон по запросу «{title}». Не закрываю их наугад.")
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.PostMessageW.restype = wintypes.BOOL
    hwnd = wintypes.HWND(int(matches[0]["hwnd"]))
    if not user32.PostMessageW(hwnd, 0x0010, 0, 0):  # WM_CLOSE
        raise RuntimeError(f"Не удалось отправить окну «{title}» команду закрытия.")
    return f"Окну «{title}» отправлена команда закрытия."


def _close_process_windows(names: list[str], timeout: float) -> str:
    wanted = {Path(str(x)).name.casefold() for x in names if str(x).strip()}
    if not wanted:
        raise RuntimeError("Для закрытия укажи хотя бы одно имя .exe.")
    if os.name != "nt":
        raise RuntimeError("Закрытие процессов протоколов доступно только в Windows.")
    before = _running_process_names() & wanted
    if not before:
        return f"Процессы уже закрыты: {', '.join(sorted(wanted))}."
    windows = _window_records(process_names=wanted)
    if not windows:
        raise RuntimeError(f"Процесс работает без доступного окна: {', '.join(sorted(before))}. Ничего принудительно не завершаю.")
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.PostMessageW.restype = wintypes.BOOL
    for item in windows:
        if not user32.PostMessageW(wintypes.HWND(int(item["hwnd"])), 0x0010, 0, 0):
            raise RuntimeError(f"Не удалось отправить окну «{item['title']}» команду закрытия.")
    _wait_for_processes(list(wanted), False, timeout)
    return f"Процессы закрыты: {', '.join(sorted(before))}."


def _terminate_processes(names: list[str], timeout: float = 15.0) -> str:
    """Terminate only explicitly named executable images and verify that they exit."""
    wanted = {Path(str(x).strip().strip('"')).name.casefold() for x in names if str(x).strip()}
    if not wanted:
        raise RuntimeError("Для завершения укажи хотя бы одно имя процесса .exe.")
    if any(not re.fullmatch(r"[a-z0-9_.-]+\.exe", name) for name in wanted):
        raise RuntimeError("Имя процесса должно быть обычным именем файла вида program.exe.")
    if os.name != "nt":
        raise RuntimeError("Завершение процессов протоколов доступно только в Windows.")
    before = _running_process_names() & wanted
    if not before:
        return f"Процессы уже не запущены: {', '.join(sorted(wanted))}."
    taskkill = os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "System32", "taskkill.exe")
    if not os.path.isfile(taskkill):
        taskkill = "taskkill.exe"
    failures: list[str] = []
    for name in sorted(before):
        try:
            result = subprocess.run(
                [taskkill, "/F", "/T", "/IM", name],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=max(3.0, min(30.0, float(timeout))), check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if result.returncode not in (0, 128):
                # Final process check below decides success; taskkill's text may refer
                # to already-exited child processes in a process tree.
                failures.append((result.stderr or result.stdout or "").strip())
        except (OSError, subprocess.SubprocessError) as exc:
            failures.append(str(exc))
    deadline = time.monotonic() + max(1.0, min(30.0, float(timeout)))
    while True:
        remaining = _running_process_names() & wanted
        if not remaining:
            return f"Завершены процессы: {', '.join(sorted(before))}."
        if time.monotonic() >= deadline:
            extra = next((x for x in failures if x), "")
            suffix = f" Подробности: {extra}" if extra else ""
            raise RuntimeError(f"Не удалось завершить процессы: {', '.join(sorted(remaining))}.{suffix}")
        wait_or_cancel(min(0.35, max(0.05, deadline - time.monotonic())))


def _press_key(key: str, count: int, interval_ms: int) -> str:
    if os.name != "nt":
        raise RuntimeError("Нажатия клавиш в протоколах доступны только в Windows.")
    raw_key = str(key or "").strip().casefold()
    parts = [part.strip().replace(" ", "_").replace("control", "ctrl").replace("windows", "win") for part in raw_key.split("+")]
    allowed = {
        "enter", "return", "esc", "escape", "tab", "space", "backspace", "delete", "insert",
        "home", "end", "pageup", "pagedown", "up", "down", "left", "right",
        "shift", "ctrl", "alt", "win", "capslock", "numlock", "scrolllock",
        "printscreen", "pause", "volumeup", "volumedown", "volumemute",
    }
    modifiers = {"ctrl", "alt", "shift", "win"}
    def supported(part: str) -> bool:
        return bool(part and (part in allowed or re.fullmatch(r"f([1-9]|1[0-9]|2[0-4])", part) or re.fullmatch(r"[a-z0-9]", part)))
    valid_combo = (len(parts) > 1 and len(parts) <= 4 and len(set(parts)) == len(parts)
                   and all(part in modifiers for part in parts[:-1]) and parts[-1] not in modifiers
                   and all(supported(part) for part in parts))
    valid_single = len(parts) == 1 and supported(parts[0])
    if not (valid_single or valid_combo):
        raise RuntimeError(f"Неподдерживаемая клавиша или сочетание «{raw_key}». Используй формат Ctrl+Shift+S.")
    count = max(1, min(1000, int(count)))
    interval = max(0.0, min(2.0, int(interval_ms) / 1000.0))
    try:
        import pyautogui
    except Exception as exc:
        raise RuntimeError(f"Для нажатий клавиатуры нужна библиотека PyAutoGUI: {exc}") from exc
    pyautogui.FAILSAFE = True
    if valid_combo:
        for index in range(count):
            pyautogui.hotkey(*parts)
            if interval and index + 1 < count:
                time.sleep(interval)
        label = " + ".join(part.upper() for part in parts)
        return f"Сочетание {label} нажато {count} раз(а)."
    pyautogui.press(parts[0], presses=count, interval=interval)
    return f"Клавиша {parts[0].upper()} нажата {count} раз(а)."


def _click_screen_point(step: dict[str, Any]) -> str:
    if os.name != "nt":
        raise RuntimeError("Клик по координате экрана доступен только в Windows.")
    try:
        import pyautogui
    except Exception as exc:
        raise RuntimeError(f"Для экранных кликов нужна библиотека PyAutoGUI: {exc}") from exc
    try:
        x, y = int(step["x"]), int(step["y"])
        expected_screen = [int(v) for v in step.get("screen_size", [])]
        if len(expected_screen) != 2:
            raise ValueError
    except (KeyError, TypeError, ValueError):
        raise RuntimeError("Координаты экранного клика повреждены.")
    actual = pyautogui.size()
    if [int(actual.width), int(actual.height)] != expected_screen:
        raise RuntimeError(f"Разрешение экрана изменилось: сохранено {expected_screen}, сейчас {[int(actual.width), int(actual.height)]}.")
    if not pyautogui.onScreen(x, y):
        raise RuntimeError("Координата клика находится за пределами экрана.")
    expected_title = _norm(step.get("window_title", ""))
    if not expected_title:
        raise RuntimeError("Для экранного клика обязательно укажи заголовок активного окна. Клик без проверки окна запрещён.")
    if expected_title:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.GetForegroundWindow.argtypes = []
        user32.GetForegroundWindow.restype = wintypes.HWND
        user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
        user32.GetWindowTextLengthW.restype = ctypes.c_int
        user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        user32.GetWindowTextW.restype = ctypes.c_int
        hwnd = user32.GetForegroundWindow()
        length = user32.GetWindowTextLengthW(hwnd) if hwnd else 0
        buffer = ctypes.create_unicode_buffer(min(length + 1, 4096))
        if hwnd and length:
            user32.GetWindowTextW(hwnd, buffer, len(buffer))
        if expected_title not in _norm(buffer.value):
            raise RuntimeError(
                f"Перед кликом должно быть активно окно «{step.get('window_title')}», "
                f"но сейчас активно «{buffer.value or 'неизвестное окно'}». Клик отменён."
            )
    click_count = max(1, min(100, int(step.get("click_count", 1))))
    interval = max(0.0, min(5.0, int(step.get("click_interval_ms", 120)) / 1000.0))
    pyautogui.FAILSAFE = True
    pyautogui.click(x, y, clicks=click_count, interval=interval, button="left")
    return f"Выполнен клик по координате ({x}, {y}), повторов: {click_count}."


def _launch_executable(raw_path: str, window_title: str = "") -> str:
    expanded = os.path.expandvars(os.path.expanduser(str(raw_path or "").strip().strip('"')))
    path = Path(expanded)
    if not expanded:
        raise RuntimeError("Для запуска программы укажи путь к EXE или ярлыку.")
    if not path.is_file():
        raise RuntimeError(f"Файл запуска не найден: {path}")
    if window_title and os.name == "nt" and _window_records(title_contains=window_title):
        return f"Окно «{window_title}» уже открыто; повторный запуск пропущен."
    if os.name == "nt" and path.suffix.casefold() in {".lnk", ".url"}:
        os.startfile(str(path))  # type: ignore[attr-defined]
    else:
        subprocess.Popen([str(path)], cwd=str(path.parent), shell=False)
    return f"Запущено: {path.name}."


def _condition_processes(step: dict[str, Any], config: dict[str, Any]) -> bool:
    """Return False to skip a click when its optional process condition is not met."""
    absent = step.get("only_if_process_absent", [])
    present = step.get("only_if_process_running", [])
    if isinstance(absent, str):
        absent = [x.strip() for x in re.split(r"[,;]+", absent) if x.strip()]
    if isinstance(present, str):
        present = [x.strip() for x in re.split(r"[,;]+", present) if x.strip()]
    running = _running_process_names() if (absent or present) else set()
    if absent and running & {Path(str(x)).name.casefold() for x in absent}:
        return False
    if present and not running & {Path(str(x)).name.casefold() for x in present}:
        return False
    return True


def migrate_legacy_protocols(config: dict[str, Any], module_dir: str | Path) -> bool:
    """Convert the old code-backed VALORANT/XAMPP workflows into editable generic protocols once."""
    if config.get("generic_protocol_migration") == 1:
        return False
    custom = config.get("custom_protocols", [])
    if not isinstance(custom, list):
        custom = []
    existing_ids = {str(x.get("id", "")) for x in custom if isinstance(x, dict)}
    module_path = Path(module_dir).resolve()
    project_root = module_path.parents[1] if module_path.name.casefold() == "helper" and module_path.parent.name.casefold() == "modules" else module_path
    data_calibrations = project_root / "data" / "helper" / "calibrations"
    legacy_calibrations = module_path / "calibrations"
    calibration_dir = data_calibrations if data_calibrations.is_dir() else legacy_calibrations
    button_calibrations = config.get("button_calibrations", {})
    if not isinstance(button_calibrations, dict):
        button_calibrations = {}
    changed = False

    def add_relative(old_file: str, old_key: str, new_id: str, label: str, title: str) -> str:
        old = {}
        try:
            payload = json.loads((calibration_dir / old_file).read_text(encoding="utf-8-sig"))
            old = payload.get(old_key, {}) if isinstance(payload, dict) else {}
            if not isinstance(old, dict):
                old = {}
            if not isinstance(payload, dict) or not old:
                return ""
            point = {"x_ratio": float(old["x_ratio"]), "y_ratio": float(old["y_ratio"])}
            screen = [int(v) for v in payload.get("screen_size", [])]
            window = [int(v) for v in payload.get("window_size", [])]
            if len(screen) != 2 or len(window) != 2 or not (0 <= point["x_ratio"] <= 1 and 0 <= point["y_ratio"] <= 1):
                return ""
            button_calibrations.setdefault(new_id, {
                "label": label, "window_title": title, "process_path": "",
                "screen_size": screen, "window_size": window, "point": point,
                "migrated_from": old_file,
            })
            return new_id
        except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError):
            return ""

    # These are editable user protocols, not protected built-ins. Keep the existing
    # calibration points where their format is compatible with the general click engine.
    if "legacy_valorant" not in existing_ids:
        settings = config.get("valorant_protocol", {})
        settings = settings if isinstance(settings, dict) else {}
        nvidia_path = str(settings.get("nvidia_control_panel_path", "") or "").strip()
        riot_path = str(settings.get("riot_client_path", "") or settings.get("riot_client_services_path", "") or "").strip()
        game_path = str(settings.get("valorant_path", "") or "").strip()
        riot_exe = Path(riot_path) if riot_path else None
        game_exe = Path(game_path) if game_path else None
        riot_ui_candidates: list[Path] = []
        if riot_exe:
            riot_ui_candidates.extend([riot_exe.with_name("RiotClientUx.exe"), riot_exe.parent / "UX" / "RiotClientUx.exe"])
        if game_exe and len(game_exe.parents) >= 3:
            riot_ui_candidates.append(game_exe.parents[2] / "Riot Client" / "RiotClientUx.exe")
        public_shortcut = Path(os.environ.get("PUBLIC", r"C:\\Users\\Public")) / "Desktop" / "Riot Client.lnk"
        resolved_riot_ui = next((x for x in riot_ui_candidates if x.is_file()), None)
        riot_launch = str(public_shortcut) if public_shortcut.is_file() else (str(resolved_riot_ui) if resolved_riot_ui else (riot_path if riot_path and Path(riot_path).is_file() else ""))

        nvidia_data = {}
        try:
            nvidia_data = json.loads((calibration_dir / "nvidia_ui_calibration.json").read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError):
            nvidia_data = {}
        screen_size = [int(v) for v in nvidia_data.get("screen_size", [])] if isinstance(nvidia_data, dict) else []
        nvidia_steps: list[dict[str, Any]] = []
        if nvidia_path:
            nvidia_steps.append({"type": "launch_exe", "path": nvidia_path, "window_title": "NVIDIA Control Panel"})
            nvidia_steps.append({"type": "wait_window", "title": "NVIDIA Control Panel", "state": "open", "timeout": max(5, min(90, int(settings.get("nvidia_ui_wait_seconds", 12))))})
            nvidia_steps.append({"type": "wait_confirmation", "prompt": "Когда окно NVIDIA Control Panel полностью появится и будет готово, скажи «Продолжай»."})
            nav = nvidia_data.get("color_settings_navigation") if isinstance(nvidia_data, dict) else None
            if len(screen_size) == 2 and isinstance(nav, list) and len(nav) == 2:
                nvidia_steps.append({"type": "click_screen", "x": int(nav[0]), "y": int(nav[1]), "screen_size": screen_size, "window_title": "NVIDIA"})
                nvidia_steps.append({"type": "delay", "seconds": 1.5})
                slider_rows = nvidia_data.get("slider_rows", {})
                target_values = [("brightness", 26), ("contrast", 22), ("gamma", 82)]
                for slider_name, right_count in target_values:
                    point = slider_rows.get(slider_name) if isinstance(slider_rows, dict) else None
                    if not isinstance(point, list) or len(point) != 2:
                        continue
                    nvidia_steps.extend([
                        {"type": "click_screen", "x": int(point[0]), "y": int(point[1]), "screen_size": screen_size, "window_title": "NVIDIA"},
                        {"type": "delay", "seconds": 0.25},
                        {"type": "press_key", "key": "home", "count": 1, "interval_ms": 0},
                        {"type": "delay", "seconds": 0.15},
                        {"type": "press_key", "key": "right", "count": right_count, "interval_ms": 18},
                        {"type": "delay", "seconds": 0.5},
                    ])
                vibrance = slider_rows.get("digital_vibrance") if isinstance(slider_rows, dict) else None
                if isinstance(vibrance, list) and len(vibrance) == 2:
                    nvidia_steps.extend([
                        {"type": "click_screen", "x": int(vibrance[0]), "y": int(vibrance[1]), "screen_size": screen_size, "window_title": "NVIDIA"},
                        {"type": "delay", "seconds": 0.25},
                        {"type": "press_key", "key": "end", "count": 1, "interval_ms": 0},
                        {"type": "delay", "seconds": 0.5},
                    ])
                apply_point = nvidia_data.get("apply_button") if isinstance(nvidia_data, dict) else None
                if isinstance(apply_point, list) and len(apply_point) == 2:
                    nvidia_steps.extend([
                        {"type": "click_screen", "x": int(apply_point[0]), "y": int(apply_point[1]), "screen_size": screen_size, "window_title": "NVIDIA"},
                        {"type": "delay", "seconds": 1.2},
                    ])
            if riot_launch:
                nvidia_steps.append({
                    "type": "wait_confirmation",
                    "prompt": "Настройки NVIDIA применены. Когда будешь готов продолжить запуск Riot Client, скажи «Продолжай».",
                })
                nvidia_steps.extend([
                    {"type": "launch_exe", "path": riot_launch, "window_title": "Riot Client"},
                    {"type": "wait_window", "title": "Riot Client", "state": "open", "timeout": max(5, min(120, int(settings.get("client_wait_seconds", 8))))},
                    {"type": "wait_confirmation", "prompt": "Когда Riot Client полностью загрузится и будет готов к кликам, скажи «Продолжай»."},
                ])
                tile_id = add_relative("riot_ui_calibration.json", "valorant_tile", "legacy_riot_valorant_tile", "Плитка VALORANT", "Riot Client")
                play_id = add_relative("riot_ui_calibration.json", "play_button", "legacy_riot_play", "Кнопка «Играть»", "Riot Client")
                if tile_id:
                    nvidia_steps.append({"type": "click", "calibration_id": tile_id, "click_count": 1, "click_interval_ms": 120})
                if play_id:
                    nvidia_steps.extend([
                        {"type": "delay", "seconds": max(2, min(20, float(settings.get("riot_game_page_wait_seconds", 6))))},
                        {"type": "click", "calibration_id": play_id, "click_count": 1, "click_interval_ms": 120},
                    ])
        if nvidia_steps:
            custom.append({
                "id": "legacy_valorant", "name": "VALORANT", "description": "Перенесённый сценарий настройки NVIDIA и запуска Riot Client. Его шаги можно редактировать, удалять и копировать.",
                "trigger": "протокол валорант", "aliases": ["протокол валик", "протокол в лоран", "протокол валоран"],
                "steps": nvidia_steps, "enabled": config.get("protocols_enabled", {}).get("valorant_protocol", True) is not False,
            })
            changed = True

    if "legacy_restore_colors" not in existing_ids:
        settings = config.get("valorant_protocol", {})
        settings = settings if isinstance(settings, dict) else {}
        nvidia_path = str(settings.get("nvidia_control_panel_path", "") or "").strip()
        nvidia_data = {}
        try:
            nvidia_data = json.loads((calibration_dir / "nvidia_ui_calibration.json").read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError):
            nvidia_data = {}
        screen_size = [int(v) for v in nvidia_data.get("screen_size", [])] if isinstance(nvidia_data, dict) else []
        steps: list[dict[str, Any]] = [
            {"type": "terminate_process", "process_names": ["VALORANT-Win64-Shipping.exe", "VALORANT.exe"], "timeout": 15},
        ]
        if nvidia_path:
            steps.extend([
                {"type": "launch_exe", "path": nvidia_path, "window_title": "NVIDIA Control Panel"},
                {"type": "wait_window", "title": "NVIDIA Control Panel", "state": "open", "timeout": max(5, min(90, int(settings.get("nvidia_ui_wait_seconds", 12))))},
                {"type": "wait_confirmation", "prompt": "Когда окно NVIDIA Control Panel полностью появится и будет готово, скажи «Продолжай»."},
            ])
            slider_rows = nvidia_data.get("slider_rows", {}) if isinstance(nvidia_data, dict) else {}
            if len(screen_size) == 2:
                for slider_name, right_count in [("brightness", 20), ("contrast", 20), ("gamma", 70), ("digital_vibrance", 50)]:
                    point = slider_rows.get(slider_name) if isinstance(slider_rows, dict) else None
                    if not isinstance(point, list) or len(point) != 2:
                        continue
                    steps.extend([
                        {"type": "click_screen", "x": int(point[0]), "y": int(point[1]), "screen_size": screen_size, "window_title": "NVIDIA"},
                        {"type": "delay", "seconds": 0.25},
                        {"type": "press_key", "key": "home", "count": 1, "interval_ms": 0},
                        {"type": "delay", "seconds": 0.15},
                        {"type": "press_key", "key": "right", "count": right_count, "interval_ms": 18},
                        {"type": "delay", "seconds": 0.5},
                    ])
                apply_point = nvidia_data.get("apply_button") if isinstance(nvidia_data, dict) else None
                if isinstance(apply_point, list) and len(apply_point) == 2:
                    steps.extend([
                        {"type": "click_screen", "x": int(apply_point[0]), "y": int(apply_point[1]), "screen_size": screen_size, "window_title": "NVIDIA"},
                        {"type": "delay", "seconds": 1.2},
                    ])
        steps.append({"type": "terminate_process", "process_names": ["RiotClientUx.exe", "RiotClientUxRender.exe", "RiotClientServices.exe"], "timeout": 15})
        if len(steps) > 1:
            custom.append({
                "id": "legacy_restore_colors", "name": "Обычный режим", "description": "Возвращает стандартные параметры NVIDIA и закрывает игровые процессы. Сценарий полностью редактируемый.",
                "trigger": "протокол обычный режим", "aliases": ["верни обычные цвета", "верни обычный режим", "обычные настройки экрана"],
                "steps": steps, "enabled": config.get("protocols_enabled", {}).get("restore_colors", True) is not False,
            })
            changed = True

    if "legacy_site_start" not in existing_ids and str(config.get("xampp_control_panel_path", "") or "").strip():
        apache_id = add_relative("xampp_ui_calibration.json", "apache_start_button", "legacy_xampp_apache", "Apache Start / Stop", "XAMPP Control Panel")
        mysql_id = add_relative("xampp_ui_calibration.json", "mysql_start_button", "legacy_xampp_mysql", "MySQL Start / Stop", "XAMPP Control Panel")
        steps: list[dict[str, Any]] = [
            {"type": "launch_exe", "path": str(config.get("xampp_control_panel_path", "")), "window_title": "XAMPP Control Panel"},
            {"type": "wait_window", "title": "XAMPP Control Panel", "state": "open", "timeout": max(5, min(120, int(config.get("xampp_window_wait_seconds", 18))))},
        ]
        if apache_id:
            steps.extend([
                {"type": "click", "calibration_id": apache_id, "click_count": 1, "click_interval_ms": 120, "only_if_process_absent": ["httpd.exe"]},
                {"type": "wait_process", "process_names": ["httpd.exe"], "state": "running", "timeout": max(10, min(300, int(config.get("xampp_service_start_timeout_seconds", 60))))},
            ])
        if mysql_id:
            steps.extend([
                {"type": "click", "calibration_id": mysql_id, "click_count": 1, "click_interval_ms": 120, "only_if_process_absent": ["mysqld.exe", "mariadbd.exe"]},
                {"type": "wait_process", "process_names": ["mysqld.exe", "mariadbd.exe"], "state": "running", "timeout": max(10, min(300, int(config.get("xampp_service_start_timeout_seconds", 60))))},
            ])
        url = str(config.get("my_site_url", "http://localhost/") or "http://localhost/").strip()
        steps.extend([
            {"type": "delay", "seconds": max(0, min(60, float(config.get("xampp_site_open_wait_seconds", 2))))},
            {"type": "open_url", "url": url, "browser_id": "default"},
        ])
        if apache_id and mysql_id:
            custom.append({
                "id": "legacy_site_start", "name": "Мой сайт — запуск", "description": "Запускает Apache и MySQL в XAMPP, затем открывает локальный сайт. Все шаги можно изменить.",
                "trigger": "открой мой сайт", "aliases": ["открой сайт", "запусти мой сайт", "открой мой веб сайт", "открой веб сайт"],
                "steps": steps, "enabled": config.get("protocols_enabled", {}).get("site_protocol", True) is not False,
            })
            changed = True

    if "legacy_site_stop" not in existing_ids and str(config.get("xampp_control_panel_path", "") or "").strip():
        apache_id = "legacy_xampp_apache" if "legacy_xampp_apache" in button_calibrations else ""
        mysql_id = "legacy_xampp_mysql" if "legacy_xampp_mysql" in button_calibrations else ""
        steps = [
            {"type": "launch_exe", "path": str(config.get("xampp_control_panel_path", "")), "window_title": "XAMPP Control Panel"},
            {"type": "wait_window", "title": "XAMPP Control Panel", "state": "open", "timeout": max(5, min(120, int(config.get("xampp_window_wait_seconds", 18))))},
        ]
        if apache_id:
            steps.extend([
                {"type": "click", "calibration_id": apache_id, "click_count": 1, "click_interval_ms": 120, "only_if_process_running": ["httpd.exe"]},
                {"type": "wait_process", "process_names": ["httpd.exe"], "state": "stopped", "timeout": max(10, min(300, int(config.get("xampp_service_stop_timeout_seconds", 45))))},
            ])
        if mysql_id:
            steps.extend([
                {"type": "click", "calibration_id": mysql_id, "click_count": 1, "click_interval_ms": 120, "only_if_process_running": ["mysqld.exe", "mariadbd.exe"]},
                {"type": "wait_process", "process_names": ["mysqld.exe", "mariadbd.exe"], "state": "stopped", "timeout": max(10, min(300, int(config.get("xampp_service_stop_timeout_seconds", 45))))},
            ])
        steps.append({"type": "close_window", "title": "XAMPP Control Panel"})
        if len(steps) > 2:
            custom.append({
                "id": "legacy_site_stop", "name": "Мой сайт — остановка", "description": "Останавливает Apache и MySQL и закрывает панель XAMPP. Сценарий полностью редактируемый.",
                "trigger": "закрой мой сайт", "aliases": ["закрой сайт", "закрой мой веб сайт", "выключи мой сайт", "выключи сайт", "останови сайт", "заверши работу сайта"],
                "steps": steps, "enabled": config.get("protocols_enabled", {}).get("site_protocol", True) is not False,
            })
            changed = True

    if changed:
        config["custom_protocols"] = custom
        config["button_calibrations"] = button_calibrations
        config["generic_protocol_migration"] = 1
        return True

    # If there were no old protocol settings, record that the one-time check is done.
    # If old settings exist but required calibration data is temporarily unavailable,
    # leave the marker unset so a later startup can retry without losing the workflow.
    has_legacy_settings = isinstance(config.get("valorant_protocol"), dict) or bool(str(config.get("xampp_control_panel_path", "") or "").strip())
    if not has_legacy_settings:
        config["generic_protocol_migration"] = 1
        return True
    return False


def run_custom_protocol(protocol: dict[str, Any], config: dict[str, Any]) -> tuple[bool, str]:
    steps = protocol.get("steps", [])
    if not isinstance(steps, list) or not steps:
        return False, "В протоколе пока нет шагов. Открой его настройки и добавь действия."
    calibrations = config.get("button_calibrations", {})
    if not isinstance(calibrations, dict):
        calibrations = {}
    messages: list[str] = []
    title = str(protocol.get("name", "Пользовательский протокол"))
    print(f"[Пользовательский протокол] Начинаю: {title}")
    try:
        for index, step in enumerate(steps, 1):
            if not isinstance(step, dict):
                continue
            kind = str(step.get("type", ""))
            print(f"[Пользовательский протокол] Шаг {index}/{len(steps)}: {kind}")
            if kind == "launch_app":
                messages.append(_launch_application(str(step.get("app_alias", "")), config))
            elif kind == "launch_exe":
                messages.append(_launch_executable(str(step.get("path", "")), str(step.get("window_title", ""))))
            elif kind == "wait_confirmation":
                prompt = str(step.get("prompt", "Когда можно продолжать, скажи «Продолжай»."))
                wait_for_confirmation(prompt)
                messages.append("Подтверждение получено.")
            elif kind == "delay":
                seconds = max(0.0, min(300.0, float(step.get("seconds", 1))))
                wait_or_cancel(seconds)
                messages.append(f"Ожидание {seconds:g} с завершено.")
            elif kind == "click":
                if not _condition_processes(step, config):
                    messages.append(f"Клик «{step.get('label', 'кнопка')}» пропущен: условие процесса не выполнено.")
                    continue
                calibration_id = str(step.get("calibration_id", ""))
                calibration = calibrations.get(calibration_id)
                if not isinstance(calibration, dict):
                    raise RuntimeError(f"Калибровка кнопки «{step.get('label', '')}» не найдена. Открой настройки протокола и откалибруй её.")
                click_count = max(1, min(100, int(step.get("click_count", 1))))
                interval_ms = max(0, min(5000, int(step.get("click_interval_ms", 120))))
                messages.append(_click_calibrated_button(calibration, click_count, interval_ms))
            elif kind == "click_screen":
                messages.append(_click_screen_point(step))
            elif kind == "press_key":
                messages.append(_press_key(str(step.get("key", "")), int(step.get("count", 1)), int(step.get("interval_ms", 80))))
            elif kind == "wait_process":
                names = step.get("process_names", [])
                if isinstance(names, str):
                    names = [x.strip() for x in re.split(r"[,;]+", names) if x.strip()]
                messages.append(_wait_for_processes(names, str(step.get("state", "running")) != "stopped", float(step.get("timeout", 60))))
            elif kind == "wait_window":
                messages.append(_wait_for_window(str(step.get("title", "")), str(step.get("state", "open")) != "closed", float(step.get("timeout", 60))))
            elif kind == "close_window":
                messages.append(_close_window(str(step.get("title", ""))))
            elif kind == "close_process":
                names = step.get("process_names", [])
                if isinstance(names, str):
                    names = [x.strip() for x in re.split(r"[,;]+", names) if x.strip()]
                messages.append(_close_process_windows(names, float(step.get("timeout", 15))))
            elif kind == "terminate_process":
                names = step.get("process_names", [])
                if isinstance(names, str):
                    names = [x.strip() for x in re.split(r"[,;]+", names) if x.strip()]
                messages.append(_terminate_processes(names, float(step.get("timeout", 15))))
            elif kind == "open_url":
                url = str(step.get("url", "")).strip()
                messages.append(open_url_in_browser(url, config, str(step.get("browser_id", "default"))))
            else:
                raise RuntimeError(f"Неизвестный тип шага: {kind}")
    except OperationCancelled:
        raise
    except Exception as exc:
        print(f"[Пользовательский протокол] Ошибка на шаге: {exc}")
        return False, f"Протокол «{title}» остановлен. {exc}"
    summary = " ".join(messages[-3:])
    print(f"[Пользовательский протокол] Завершён: {title}")
    return True, f"Протокол «{title}» выполнен. {summary}".strip()
