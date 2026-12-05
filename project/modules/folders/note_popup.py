"""Small stand-alone window that shows a folder note (started by Atroba from the Explorer hotkey).

Usage: note_popup.py <payload.json>
Exit code 10 means that the user pressed the "Edit" button; 0 means the window was just closed.
"""
from __future__ import annotations

import json
import os
import sys

EXIT_EDIT = 10


def _readable_ink(color: str) -> str:
    try:
        r, g, b = (int(color[i:i + 2], 16) for i in (1, 3, 5))
    except Exception:
        return "#ffffff"
    return "#092033" if (0.2126 * r + 0.7152 * g + 0.0722 * b) / 255 > 0.56 else "#ffffff"


def _make_scrollbar_class(tk):
    class AccentScrollbar(tk.Canvas):
        """Slim rounded scrollbar: panel-coloured track, accent thumb."""

        def __init__(self, master, command, track, thumb, hover, width=12):
            super().__init__(master, width=width, bg=track, highlightthickness=0, bd=0)
            self.command, self.thumb, self.hover = command, thumb, hover
            self.lo, self.hi, self._grab, self._hot = 0.0, 1.0, None, False
            self.bind("<Configure>", lambda _e: self._draw())
            self.bind("<ButtonPress-1>", self._press)
            self.bind("<B1-Motion>", self._drag)
            self.bind("<ButtonRelease-1>", lambda _e: setattr(self, "_grab", None))
            self.bind("<Enter>", lambda _e: self._set_hot(True))
            self.bind("<Leave>", lambda _e: self._set_hot(False))

        def set(self, lo, hi):
            self.lo, self.hi = float(lo), float(hi)
            self._draw()

        def _set_hot(self, value):
            self._hot = value
            self._draw()

        def _bounds(self):
            height = max(self.winfo_height(), 1)
            top, bottom = self.lo * height, self.hi * height
            if bottom - top < 36:
                bottom = min(height, top + 36)
                top = max(0, bottom - 36)
            return top, bottom, height

        def _draw(self):
            self.delete("all")
            if self.hi - self.lo >= 0.999:
                return
            top, bottom, _height = self._bounds()
            width = max(self.winfo_width(), 1)
            thickness = max(width - 6, 4)
            self.create_line(width / 2, top + thickness / 2 + 2, width / 2, bottom - thickness / 2 - 2, width=thickness,
                             capstyle="round", fill=self.hover if (self._hot or self._grab is not None) else self.thumb)

        def _press(self, event):
            top, bottom, height = self._bounds()
            if top <= event.y <= bottom:
                self._grab = event.y - top
            else:
                self._grab = (bottom - top) / 2
                self.command("moveto", max(0.0, (event.y - self._grab) / height))
            self._draw()

        def _drag(self, event):
            if self._grab is None:
                return
            _top, _bottom, height = self._bounds()
            self.command("moveto", max(0.0, (event.y - self._grab) / height))

    return AccentScrollbar


def main() -> int:
    payload: dict = {}
    try:
        with open(sys.argv[1], "r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except Exception:
        pass
    try:
        os.unlink(sys.argv[1])
    except Exception:
        pass

    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass

    import tkinter as tk

    bg, panel, line, text_color, muted = "#0b1019", "#141e2d", "#29384c", "#edf3fb", "#91a2b8"
    accent = str(payload.get("accent") or "#7ac7ff")
    if len(accent) != 7 or not accent.startswith("#"):
        accent = "#7ac7ff"
    ink = _readable_ink(accent)

    has_note = bool(payload.get("has_note"))
    name = str(payload.get("name") or "Папка")
    path = str(payload.get("path") or "")

    root = tk.Tk()
    root.title("Atroba · Заметка о папке")
    root.configure(bg=bg)
    root.attributes("-topmost", True)

    # Pixel sizes must follow the Windows display scale, otherwise the buttons fall off the window.
    try:
        scale = max(1.0, float(root.winfo_fpixels("1i")) / 96.0)
    except Exception:
        scale = 1.0

    def px(value: int) -> int:
        return int(value * scale)

    screen_w, screen_h = root.winfo_screenwidth(), root.winfo_screenheight()
    width = min(px(580), int(screen_w * 0.9))
    height = min(px(500), int(screen_h * 0.9))
    root.minsize(min(px(460), width), min(px(380), height))
    root.geometry(f"{width}x{height}+{max(0, (screen_w - width) // 2)}+{max(0, (screen_h - height) // 3)}")

    result = {"code": 0}

    def close(_event=None) -> None:
        result["code"] = 0
        root.destroy()

    def edit(_event=None) -> None:
        result["code"] = EXIT_EDIT
        root.destroy()

    wrap = width - px(60)

    # Buttons are packed first (bottom) so they stay visible however long the note is.
    buttons = tk.Frame(root, bg=bg)
    buttons.pack(side="bottom", fill="x", padx=px(22), pady=(px(8), px(18)))
    tk.Button(buttons, text="Закрыть", command=close, bg=panel, fg=text_color, activebackground=line, activeforeground=text_color,
              relief="flat", bd=0, padx=px(20), pady=px(9), font=("Segoe UI", 10), cursor="hand2").pack(side="right")
    tk.Button(buttons, text="Изменить" if has_note else "Создать заметку", command=edit, bg=accent, fg=ink,
              activebackground=accent, activeforeground=ink, relief="flat", bd=0, padx=px(22), pady=px(9),
              font=("Segoe UI Semibold", 10), cursor="hand2").pack(side="right", padx=(0, px(10)))

    meta = ""
    if has_note:
        created, modified = payload.get("created") or "—", payload.get("modified") or "—"
        meta = f"Создано: {created}   ·   Изменено: {modified}"
    tk.Label(root, text=meta, bg=bg, fg=muted, font=("Segoe UI", 9), anchor="w").pack(side="bottom", fill="x", padx=px(22))

    tk.Frame(root, bg=accent, height=px(3)).pack(side="top", fill="x")
    head = tk.Frame(root, bg=bg)
    head.pack(side="top", fill="x", padx=px(22), pady=(px(16), px(6)))
    tk.Label(head, text=name, bg=bg, fg=text_color, font=("Segoe UI Semibold", 15), anchor="w", justify="left", wraplength=wrap).pack(fill="x")
    tk.Label(head, text=path, bg=bg, fg=muted, font=("Segoe UI", 9), anchor="w", justify="left", wraplength=wrap).pack(fill="x", pady=(3, 0))
    if has_note and not payload.get("exists", True):
        tk.Label(head, text="Папка сейчас не найдена, заметка сохранена.", bg=bg, fg="#ff9d9d", font=("Segoe UI", 9), anchor="w").pack(fill="x", pady=(3, 0))

    body = tk.Frame(root, bg=panel, highlightbackground=line, highlightthickness=1)
    body.pack(side="top", fill="both", expand=True, padx=px(22), pady=px(8))
    box = tk.Text(body, wrap="word", bg=panel, fg=text_color, relief="flat", bd=0, padx=px(14), pady=px(12),
                  font=("Segoe UI", 11), insertbackground=text_color, highlightthickness=0, cursor="arrow")
    scroll = _make_scrollbar_class(tk)(body, box.yview, panel, accent, "#ffffff" if ink == "#092033" else accent)
    box.configure(yscrollcommand=scroll.set)
    scroll.pack(side="right", fill="y")
    box.pack(side="left", fill="both", expand=True)
    if has_note:
        description = str(payload.get("text") or "").strip()
        box.insert("1.0", description or "Заметка пока пустая.")
    else:
        box.insert("1.0", "У этой папки пока нет заметки.\nНажми «Создать заметку», чтобы открыть Atroba и написать её.")
        box.configure(fg=muted)
    box.configure(state="disabled")

    root.bind("<Escape>", close)
    root.bind("<Return>", edit)
    root.protocol("WM_DELETE_WINDOW", close)
    root.after(80, lambda: (root.lift(), root.focus_force()))
    root.mainloop()
    return result["code"]


if __name__ == "__main__":
    sys.exit(main())
