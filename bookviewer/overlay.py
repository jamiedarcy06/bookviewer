"""Arb overlay: new racing arbs stack up as cards at the top right of the
furthest-right monitor until acknowledged with a double tap of Shift (from any app).

A small always-on-top, never-focused window (tkinter, stdlib only) that polls
the server's alert feed (/api/alerts, notify.feed) every POLL_SECONDS:

  * each card is one arb, titled "WIN #4 @ 5.50" (market, runner number, back
    price) over book/back/lay/edge/race/runner, with its age; a card
    whose arb has since closed turns grey, with a line saying what changed
    (notify.set_change), but stays until acknowledged;
  * double-Shift (two clean taps: Shift down/up with no other key between, see
    KeyGestures) acknowledges the TOP card (the newest), via a low-level
    keyboard hook so it works whichever window has focus -- typing capitals
    never triggers it;
  * Shift+Esc opens the top card's race on our own race sheet (localhost);
  * Shift+Tab opens the top card's race on the back book's own site (the key still reaches
    the focused app -- the hook only watches -- so there it also steps focus
    back one field, as usual);
  * a new card plays CHIME (a low beep then a higher one), unless muted from
    the Racing header's "Sound" box (/api/settings/arb_alert_sound);
  * clicking a card opens its race on our race sheet and acknowledges just it.

web.py launches it detached at startup; a named mutex keeps it to one copy, so
it carries on across server restarts (it just shows nothing while the server
is down). While it's polling, notify.py sends no toasts.

    pythonw -m bookviewer.overlay [--url http://127.0.0.1:4000]
"""
from __future__ import annotations

import argparse
import ctypes
import json
import os
import queue
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from ctypes import wintypes

POLL_SECONDS = 0.5
# A Shift tap is a press+release within TAP_MAX_SECONDS with no other key in
# between; two taps within DOUBLE_GAP_SECONDS make a double-Shift.
TAP_MAX_SECONDS = 0.35
DOUBLE_GAP_SECONDS = 0.45
MAX_CARDS = 8
# New-card chime: (Hz, ms) tones played in order -- low, then quickly higher.
CHIME = ((660, 90), (990, 140))
CARD_WIDTH = 400  # at 96 dpi; scaled to the screen's dpi
_MUTEX_NAME = "Local\\bookviewer-arb-overlay"

# This file's modification time when the overlay started. It outlives server
# restarts on purpose (and holds the single-copy mutex, so web.py's fresh copy
# just exits), so it watches its own source instead: once the file changes it
# relaunches itself on the new code (Overlay._restart_if_updated).
_SOURCE = os.path.abspath(__file__)
_STARTED_MTIME = os.path.getmtime(_SOURCE)
_mutex = None  # the single-copy mutex handle (see _single_instance)

_SHIFT_KEYS = {0x10, 0xA0, 0xA1}  # VK_SHIFT, VK_LSHIFT, VK_RSHIFT
# Ctrl, Alt and Win (generic + left/right): any of these held blocks "open".
_MODIFIER_KEYS = {0x11, 0xA2, 0xA3, 0x12, 0xA4, 0xA5, 0x5B, 0x5C}
# Shift+<key> chords -> gesture: Tab opens the back book's race page, Esc
# opens the race on our own race sheet (localhost). Shift+backtick (0xC0,
# VK_OEM_3) counts as Shift+Esc too: on a 60% board like the user's Ducky One 2
# Mini, Esc shares its key with backtick/tilde and Shift+Esc TYPES "~" -- the
# firmware sends Shift+` and the hook never sees an Esc (caught live). The cost:
# typing a real "~" while a card is up opens the sheet too.
_CHORDS = {0x09: "open", 0x1B: "sheet", 0xC0: "sheet"}

# Colours (the app's green/grey arb tiers, on a dark card for contrast over
# anything on screen).
_BG = "#1f2328"
_FG = "#f2f2f2"
_MUTED = "#9aa3ad"
_GREEN = "#2ea043"
_CLOSED = "#59636e"


class KeyGestures:
    """Recognises the overlay's two global gestures from raw key down/up
    events. Pure (no Windows calls), so the rules are unit-tested:

      "ack"   a double tap of Shift -- two clean taps (press+release within
              TAP_MAX_SECONDS, no other key in between) within
              DOUBLE_GAP_SECONDS; a held Shift or auto-repeat isn't a tap;
      "open"  Shift+Tab with no Ctrl/Alt/Win held, so the browser's
              Ctrl+Shift+Tab (previous tab) never fires it; auto-repeat of a
              held Tab doesn't fire it again;
      "sheet" Shift+Esc (or Shift+backtick, which is what a 60% keyboard's
              Esc key sends with Shift held -- see _CHORDS), same rules -- so
              Ctrl+Shift+Esc (Task Manager) never fires it."""

    def __init__(self) -> None:
        self._held: set[int] = set()
        self._down_at: float | None = None
        self._clean = False
        self._last_tap: float | None = None

    def down(self, vk: int, t: float) -> str | None:
        repeat = vk in self._held
        self._held.add(vk)
        if vk in _SHIFT_KEYS:
            if self._down_at is None:  # ignore auto-repeat while held
                self._down_at = t
                self._clean = True
            return None
        self._clean = False
        self._last_tap = None
        if vk in _CHORDS and not repeat and self._held & _SHIFT_KEYS and not self._held & _MODIFIER_KEYS:
            return _CHORDS[vk]
        return None

    def up(self, vk: int, t: float) -> str | None:
        self._held.discard(vk)
        if vk not in _SHIFT_KEYS or self._down_at is None:
            return None
        if self._held & _SHIFT_KEYS:  # the other Shift is still down
            return None
        tapped = self._clean and t - self._down_at <= TAP_MAX_SECONDS
        self._down_at = None
        if not tapped:
            self._last_tap = None
            return None
        if self._last_tap is not None and t - self._last_tap <= DOUBLE_GAP_SECONDS:
            self._last_tap = None
            return "ack"
        self._last_tap = t
        return None


# -- Windows plumbing --------------------------------------------------------

class _KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("vkCode", wintypes.DWORD),
        ("scanCode", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


def _hook_thread(on_gesture: callable) -> None:
    """Install a low-level keyboard hook and pump its messages forever. The
    callback only watches; it always passes the key on (CallNextHookEx)."""
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    LRESULT = ctypes.c_ssize_t
    proc_type = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)
    user32.SetWindowsHookExW.argtypes = [ctypes.c_int, proc_type, wintypes.HINSTANCE, wintypes.DWORD]
    user32.SetWindowsHookExW.restype = wintypes.HHOOK
    user32.CallNextHookEx.argtypes = [wintypes.HHOOK, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM]
    user32.CallNextHookEx.restype = LRESULT
    kernel32.GetModuleHandleW.restype = wintypes.HMODULE
    detector = KeyGestures()

    def callback(code, wparam, lparam):
        if code == 0:
            kb = ctypes.cast(lparam, ctypes.POINTER(_KBDLLHOOKSTRUCT)).contents
            t = kb.time / 1000.0
            if wparam in (0x0100, 0x0104):  # WM_KEYDOWN / WM_SYSKEYDOWN
                gesture = detector.down(kb.vkCode, t)
            elif wparam in (0x0101, 0x0105):  # WM_KEYUP / WM_SYSKEYUP
                gesture = detector.up(kb.vkCode, t)
            else:
                gesture = None
            if gesture:
                on_gesture(gesture)
        return user32.CallNextHookEx(None, code, wparam, lparam)

    proc = proc_type(callback)  # kept referenced for the hook's lifetime
    hook = user32.SetWindowsHookExW(13, proc, kernel32.GetModuleHandleW(None), 0)  # WH_KEYBOARD_LL
    if not hook:
        return
    msg = wintypes.MSG()
    while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
        user32.TranslateMessage(ctypes.byref(msg))
        user32.DispatchMessageW(ctypes.byref(msg))


class _MonitorInfo(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", wintypes.RECT),
        ("rcWork", wintypes.RECT),
        ("dwFlags", wintypes.DWORD),
    ]


def _work_area() -> tuple[int, int, int, int]:
    """The furthest-right monitor minus its taskbar: (left, top, right, bottom).
    Looked up on every placement, so plugging a screen in or out is followed;
    falls back to the primary screen if the monitors can't be enumerated."""
    user32 = ctypes.windll.user32
    areas: list[tuple[int, int, int, int]] = []
    proc_type = ctypes.WINFUNCTYPE(
        wintypes.BOOL, wintypes.HMONITOR, wintypes.HDC, ctypes.POINTER(wintypes.RECT), wintypes.LPARAM
    )

    def callback(hmon, _hdc, _rect, _lparam):
        info = _MonitorInfo()
        info.cbSize = ctypes.sizeof(_MonitorInfo)
        if user32.GetMonitorInfoW(hmon, ctypes.byref(info)):
            w = info.rcWork
            areas.append((w.left, w.top, w.right, w.bottom))
        return True

    user32.EnumDisplayMonitors(None, None, proc_type(callback), 0)
    if areas:
        return max(areas, key=lambda a: (a[2], -a[1]))  # rightmost; then the higher one
    rect = wintypes.RECT()
    user32.SystemParametersInfoW(0x30, 0, ctypes.byref(rect), 0)  # SPI_GETWORKAREA
    return rect.left, rect.top, rect.right, rect.bottom


def _set_window_pos(hwnd: int, x: int, y: int, w: int, h: int, flags: int) -> None:
    """SetWindowPos into the topmost band (HWND_TOPMOST), typed so the -1
    handle goes through as a full pointer-width value on 64-bit Python."""
    user32 = ctypes.windll.user32
    user32.SetWindowPos.argtypes = [
        wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT
    ]
    user32.SetWindowPos(hwnd, wintypes.HWND(-1), x, y, w, h, flags)


def _single_instance() -> bool:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    global _mutex  # held for the process lifetime (released only to relaunch)
    _mutex = kernel32.CreateMutexW(None, False, _MUTEX_NAME)
    return ctypes.get_last_error() != 183  # ERROR_ALREADY_EXISTS


# -- the overlay -------------------------------------------------------------

def _ago(ts: float) -> str:
    s = max(0, int(time.time() - ts))
    if s < 60:
        return f"{s}s ago"
    m = s // 60
    return f"{m}m ago" if m < 60 else f"{m // 60}h {m % 60}m ago"


class Overlay:
    def __init__(self, base_url: str) -> None:
        import tkinter as tk

        self.tk = tk
        self.base = base_url.rstrip("/")
        self.events: queue.Queue = queue.Queue()
        self.cards: list[dict] = []
        self.hidden_ids: set[int] = set()  # acked here, until the server agrees
        self.seen_ids: set[int] = set()
        self.sound = True  # the server's mute switch, read with each feed
        self.signature = None
        self.age_labels: list[tuple] = []

        self.root = tk.Tk()
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        self.root.attributes("-alpha", 0.96)
        self.root.configure(bg=_BG)
        # Tk reports 96 dpi even on a scaled 4K screen, so take the real DPI
        # from Windows and scale fonts (tk scaling = pixels per point) to it.
        try:
            dpi = ctypes.windll.user32.GetDpiForSystem()
        except Exception:  # noqa: BLE001 -- pre-Windows-10
            dpi = 96
        self.scale = dpi / 96.0
        self.root.tk.call("tk", "scaling", dpi / 72.0)
        self.width = int(CARD_WIDTH * self.scale)
        self.body = tk.Frame(self.root, bg=_BG)
        self.body.pack(fill="both", expand=True)
        self.root.update_idletasks()
        self.hwnd = int(self.root.wm_frame(), 16)
        self._no_activate()
        self._place(0)

        threading.Thread(target=self._poll_loop, daemon=True).start()
        threading.Thread(target=_hook_thread, args=(lambda g: self.events.put((g, None)),), daemon=True).start()
        self.root.after(100, self._drain)
        self.root.after(1000, self._tick)

    def _no_activate(self) -> None:
        """Never take focus or show in the taskbar (WS_EX_NOACTIVATE |
        WS_EX_TOOLWINDOW): typing carries on in whatever app you're in."""
        hwnd = self.hwnd
        user32 = ctypes.windll.user32
        user32.GetWindowLongW.restype = ctypes.c_long
        style = user32.GetWindowLongW(hwnd, -20)  # GWL_EXSTYLE
        user32.SetWindowLongW(hwnd, -20, style | 0x08000000 | 0x00000080)

    def _place(self, height: int) -> None:
        """Top-right of the furthest-right screen's work area, topmost, never
        activated. Moved with SetWindowPos: Tk's own geometry() keeps an
        overrideredirect window where it first was -- caught live, the stack
        stayed at the parked spot, spilling onto the monitor to the right."""
        left, top, right, bottom = _work_area()
        margin = int(12 * self.scale)
        if height <= 0:  # nothing to show: a transparent pixel in the corner
            self.root.attributes("-alpha", 0.0)
            x, y, w, h = right - 1, top, 1, 1
        else:
            self.root.attributes("-alpha", 0.96)
            x, y, w, h = right - self.width - margin, top + margin, self.width, height
        self.root.geometry(f"{w}x{h}")
        # HWND_TOPMOST; SWP_NOACTIVATE | SWP_SHOWWINDOW
        _set_window_pos(self.hwnd, x, y, w, h, 0x0010 | 0x0040)

    # -- server I/O (background threads) --

    def _poll_loop(self) -> None:
        while True:
            try:
                with urllib.request.urlopen(self.base + "/api/alerts", timeout=3) as resp:
                    data = json.load(resp)
                    self.sound = bool(data.get("sound", True))
                    self.events.put(("feed", data.get("alerts", [])))
            except Exception:  # noqa: BLE001 -- server down/restarting: keep what's shown
                pass
            time.sleep(POLL_SECONDS)

    def _post_ack(self, ids: list[int] | None) -> None:
        def go():
            body = json.dumps({} if ids is None else {"ids": ids}).encode()
            req = urllib.request.Request(
                self.base + "/api/alerts/ack", data=body, headers={"Content-Type": "application/json"}
            )
            try:
                urllib.request.urlopen(req, timeout=3).close()
            except Exception:  # noqa: BLE001 -- stays hidden locally regardless
                pass

        threading.Thread(target=go, daemon=True).start()

    # -- UI thread --

    def _drain(self) -> None:
        try:
            while True:
                kind, payload = self.events.get_nowait()
                if kind == "feed":
                    ids = {c["id"] for c in payload}
                    self.hidden_ids &= ids  # the server caught up on those
                    self.cards = [c for c in payload if c["id"] not in self.hidden_ids]
                    if ids - self.seen_ids:
                        self.seen_ids |= ids
                        if self.sound:
                            self._beep()
                elif kind == "open" and self.cards:
                    self._open_books(self.cards[-1])
                elif kind == "sheet" and self.cards:
                    webbrowser.open_new_tab(self.cards[-1]["url"])  # our race sheet
                elif kind == "ack" and self.cards:
                    top = self.cards[-1]  # newest = the card shown on top
                    self.hidden_ids.add(top["id"])
                    self._post_ack([top["id"]])
                    self.cards = self.cards[:-1]
                self._render()
        except queue.Empty:
            pass
        self.root.after(100, self._drain)

    def _beep(self) -> None:
        """A low then a high tone for a new card -- on its own thread, since
        winsound.Beep blocks for the length of the tone."""

        def play():
            try:
                import winsound

                for freq, ms in CHIME:
                    winsound.Beep(freq, ms)
            except Exception:  # noqa: BLE001 -- no audio device: silent
                pass

        threading.Thread(target=play, daemon=True).start()

    def _open_books(self, card: dict) -> None:
        """Shift+Tab: the top card's race on the back book's own site. Falls
        back to our race sheet when no book page is known."""
        for url in card.get("links") or [card["url"]]:
            webbrowser.open_new_tab(url)

    def _open(self, card: dict) -> None:
        webbrowser.open(card["url"])
        self.hidden_ids.add(card["id"])
        self._post_ack([card["id"]])
        self.cards = [c for c in self.cards if c["id"] != card["id"]]
        self._render()

    def _render(self) -> None:
        # headline/line too: a live card's prices are refreshed every arb pass.
        sig = tuple((c["id"], c["live"], c.get("change"), c.get("headline"), c["line"]) for c in self.cards)
        if sig == self.signature:
            return
        self.signature = sig
        tk = self.tk
        for w in self.body.winfo_children():
            w.destroy()
        self.age_labels = []
        if not self.cards:
            self._place(0)
            return
        pad = int(6 * self.scale)
        wrap = self.width - int(40 * self.scale)
        head = tk.Label(
            self.body, bg=_BG, fg=_MUTED, anchor="w", font=("Segoe UI", 9),
            text=f"{len(self.cards)} arb{'s' if len(self.cards) != 1 else ''}  ·  Shift+Tab: bookie  ·  Shift+Esc: race sheet  ·  double-Shift: clear",
        )
        head.pack(fill="x", padx=pad, pady=(pad, 0))
        shown = list(reversed(self.cards))[:MAX_CARDS]  # newest on top
        for c in shown:
            colour = _GREEN if c["live"] else _CLOSED
            card = tk.Frame(self.body, bg=_BG, highlightthickness=1, highlightbackground=colour, cursor="hand2")
            card.pack(fill="x", padx=pad, pady=(pad, 0))
            tk.Frame(card, bg=colour, width=int(5 * self.scale)).pack(side="left", fill="y")
            inner = tk.Frame(card, bg=_BG)
            inner.pack(side="left", fill="both", expand=True, padx=pad, pady=int(4 * self.scale))
            top = tk.Frame(inner, bg=_BG)
            top.pack(fill="x")
            tk.Label(
                top, bg=_BG, fg=colour if c["live"] else _MUTED, font=("Segoe UI", 12, "bold"),
                text=c.get("headline") or f"{c['edge'] * 100:+.1f}%",
            ).pack(side="left")
            status = "" if c["live"] else "  closed"
            age = tk.Label(top, bg=_BG, fg=_MUTED, font=("Segoe UI", 9), text=_ago(c["ts"]) + status)
            age.pack(side="right")
            self.age_labels.append((age, c["ts"], status))
            tk.Label(
                inner, bg=_BG, fg=_FG if c["live"] else _MUTED, font=("Segoe UI", 10), anchor="w",
                justify="left", wraplength=wrap, text=c["line"],
            ).pack(fill="x")
            if not c["live"] and c.get("change"):
                tk.Label(
                    inner, bg=_BG, fg=_FG, font=("Segoe UI", 10, "italic"), anchor="w",
                    justify="left", wraplength=wrap, text=c["change"],
                ).pack(fill="x")
            for w in (card, inner, top, *inner.winfo_children(), *top.winfo_children()):
                w.bind("<Button-1>", lambda _e, c=c: self._open(c))
        if len(self.cards) > MAX_CARDS:
            tk.Label(
                self.body, bg=_BG, fg=_MUTED, font=("Segoe UI", 9), anchor="w",
                text=f"+{len(self.cards) - MAX_CARDS} older",
            ).pack(fill="x", padx=pad)
        self.root.update_idletasks()
        self._place(self.body.winfo_reqheight() + pad)

    def _restart_if_updated(self) -> bool:
        """Relaunch on the new code once overlay.py changes on disk: release
        the single-copy mutex, start a fresh detached copy, then close. Cards
        survive -- they live in the server's feed until acknowledged."""
        global _mutex
        try:
            if os.path.getmtime(_SOURCE) == _STARTED_MTIME:
                return False
        except OSError:
            return False
        if _mutex:
            ctypes.windll.kernel32.CloseHandle(_mutex)
            _mutex = None
        DETACHED_PROCESS, CREATE_NEW_PROCESS_GROUP = 0x00000008, 0x00000200
        subprocess.Popen(
            [sys.executable, "-m", "bookviewer.overlay", "--url", self.base],
            cwd=os.path.dirname(os.path.dirname(_SOURCE)),
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP,
            close_fds=True,
        )
        self.root.destroy()
        return True

    def _tick(self) -> None:
        if self._restart_if_updated():
            return
        for label, ts, status in self.age_labels:
            label.configure(text=_ago(ts) + status)
        if self.cards:  # stay above newly opened windows
            # HWND_TOPMOST; SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE
            _set_window_pos(self.hwnd, 0, 0, 0, 0, 0x0002 | 0x0001 | 0x0010)
        self.root.after(1000, self._tick)

    def run(self) -> None:
        self.root.mainloop()


def main() -> None:
    parser = argparse.ArgumentParser(description="Bookviewer arb overlay")
    parser.add_argument("--url", default="http://127.0.0.1:4000")
    args = parser.parse_args()
    if sys.platform != "win32":
        sys.exit("the arb overlay is Windows-only")
    if not _single_instance():
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # crisp on a scaled 4K screen
    except Exception:  # noqa: BLE001
        pass
    Overlay(args.url).run()


if __name__ == "__main__":
    main()
