#!/usr/bin/env python3
"""
STARS keyboard helper for CRC (Windows).

Run this on the Windows PC that runs CRC:

    py stars_keyboard_crc.py

It does two jobs:
  1. Serves the STARS keyboard page to your iPad over your home network.
  2. Turns each key you tap into a real key press for CRC.

Nothing else is needed beyond Python itself. Keys are typed like a normal
keyboard, but only while CRC is the front window.

Options:
    --port 8765     use a different port
    --system        type into whatever app is in front, no questions asked
    --app crc       name of the program to send keys to
    --dry-run       print keys without typing them
    --verbose       print every key as it arrives
"""

import argparse
import ctypes
import ctypes.util
import hmac
import json
import os
import queue
import secrets
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

VERSION = "0.2"
DEFAULT_PORT = 8765

# ---------------------------------------------------------------------------
# KEY MAP. Left: the key on the STARS keyboard. Right: CRC's Windows key for it
# (https://docs.virtualnas.net/crc/stars/, "STARS Keys"). Edit freely.
# A value of None means CRC does not simulate that key.
# ---------------------------------------------------------------------------
KEYMAP = {
    # Top block: display control (DCB) keys
    "CNTR": "ctrl+f1",
    "MAPS": "ctrl+f2",
    "WX": "ctrl+f11",
    "BRITE": "ctrl+f3",
    "LDR": "ctrl+f4",
    "CHAR_SIZE": "ctrl+f5",
    "SHIFT": "ctrl+f7",
    "DCB": "ctrl+f8",
    "RNG_RING": "ctrl+f9",
    "RANGE": "ctrl+f10",
    "PREF_SET": "insert",
    "SITE": None,
    "CORE": None,
    "SIGN_ON": None,
    "MODE": None,
    # Entry bar
    "CLEAR": "escape",
    "BACKSPACE": "backspace",
    "SPACE": "space",
    "ENTER": "return",
    # Function rows
    "INIT_CNTL": "f3",
    "TRK_RPOS": "f2",
    "TRK_SUSP": None,
    "TERM_CNTL": "f4",
    "HND_OFF": "f5",
    "FLT_DATA": "f6",
    "MULTI_FUNC": "f7",
    "F8": None,
    "F9": "f9",
    "F10": None,
    "CA": "f11",
    "F12": None,
    "F13": "shift+f3",
    "F14": None,
    "TGT_GEN": None,
    "F16": None,
    # Symbols
    "TRIANGLE": "grave",
    "DOT": "period",
    "IFR_PLUS": "kp_plus",
    "VFR_SLASH": "slash",
    "STAR": "kp_multiply",
    "MIN": "end",
    # Extras
    "BEACON": "f1",        # hold: beacon code readout
    "PTT": "rctrl",        # hold: Right Ctrl
}
for _c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789":
    KEYMAP[_c] = _c.lower()

# macOS virtual key codes (US layout positions).
KEYCODES = {
    "a": 0, "s": 1, "d": 2, "f": 3, "h": 4, "g": 5, "z": 6, "x": 7, "c": 8,
    "v": 9, "b": 11, "q": 12, "w": 13, "e": 14, "r": 15, "y": 16, "t": 17,
    "1": 18, "2": 19, "3": 20, "4": 21, "6": 22, "5": 23, "9": 25, "7": 26,
    "8": 28, "0": 29, "o": 31, "u": 32, "i": 34, "p": 35, "l": 37, "j": 38,
    "k": 40, "n": 45, "m": 46,
    "return": 36, "tab": 48, "space": 49, "backspace": 51, "escape": 53,
    "semicolon": 41, "backslash": 42, "slash": 44, "period": 47, "grave": 50,
    "kp_multiply": 67, "kp_plus": 69,
    "f1": 122, "f2": 120, "f3": 99, "f4": 118, "f5": 96, "f6": 97, "f7": 98,
    "f8": 100, "f9": 101, "f10": 109, "f11": 103, "f12": 111, "f13": 105,
    "f14": 107, "f15": 113, "f16": 106,
    "end": 119,
    "kp_pgdn": 85, "insert": 114,
}
# Modifier name -> (left hand key code, event flag). CRC reads the state of
# the actual Control and Shift keys, so these are sent as real key presses.
MODIFIERS = {"ctrl": (59, 0x40000), "shift": (56, 0x20000)}

FLAG_FN = 0x800000       # carried by function keys and End on a real keyboard
FLAG_NUMPAD = 0x200000   # carried by number pad keys

# Windows virtual key codes for the same key names: name -> (code, extended).
WIN_VK = {
    "return": (0x0D, False), "tab": (0x09, False), "space": (0x20, False),
    "backspace": (0x08, False), "escape": (0x1B, False),
    "semicolon": (0xBA, False), "backslash": (0xDC, False), "slash": (0xBF, False),
    "period": (0xBE, False), "grave": (0xC0, False),
    "kp_multiply": (0x6A, False), "kp_plus": (0x6B, False),
    "end": (0x23, True),
    "kp_pgdn": (0x22, False),   # not "extended", so it is the keypad's PgDn
    "insert": (0x2D, True),
}
for _c in "abcdefghijklmnopqrstuvwxyz0123456789":
    WIN_VK[_c] = (ord(_c.upper()), False)
for _n in range(1, 17):
    WIN_VK["f%d" % _n] = (0x70 + _n - 1, False)
WIN_MODIFIER_VK = {"ctrl": 0xA2, "shift": 0xA0}   # left Control, left Shift

PRETTY = {
    "ctrl": "Ctrl", "shift": "Shift", "return": "Return", "escape": "Esc",
    "backspace": "Backspace", "space": "Space", "tab": "Tab", "end": "End",
    "grave": "`", "period": ".", "slash": "/", "semicolon": ";",
    "backslash": "\\", "kp_pgdn": "Num PgDn", "insert": "Ins", "kp_plus": "+", "kp_multiply": "*",
}

# Timing, in seconds. CRC reads keys once per drawn frame, so presses are
# paced to land in separate frames.
KEY_DOWN_TIME = 0.015    # how long a tapped key stays down
MOD_LEAD_TIME = 0.012    # Ctrl/Shift goes down this long before the key
MOD_HOLD_TIME = 0.070    # Ctrl/Shift stays down this long after the key
TAP_GAP = 0.030          # pause between one key and the next
MAX_HOLD = 60.0          # a held key (push to talk) is let go after this

MAX_PIN_FAILURES = 10
LOCKOUT_SECONDS = 300


def parse_combo(combo):
    """'ctrl+f3' -> (['ctrl'], 'f3'). Raises on anything unknown."""
    parts = combo.lower().split("+")
    mods, key = parts[:-1], parts[-1]
    for m in mods:
        if m not in MODIFIERS:
            raise ValueError("unknown modifier %r in %r" % (m, combo))
    if key not in KEYCODES:
        raise ValueError("unknown key %r in %r" % (key, combo))
    return mods, key


def pretty_combo(combo):
    if combo is None:
        return ""
    out = []
    for part in combo.lower().split("+"):
        out.append(PRETTY.get(part, part.upper()))
    return "+".join(out)


def key_labels():
    """What each STARS key sends, as text for the page to display."""
    return {k: pretty_combo(v) for k, v in KEYMAP.items()}


def validate_keymap():
    for name, combo in KEYMAP.items():
        if combo is not None:
            parse_combo(combo)
    missing = [n for n in KEYCODES if n not in WIN_VK]
    if missing:
        raise ValueError("no Windows key for: %s" % ", ".join(missing))


# ---------------------------------------------------------------------------
# Backends: where key events actually go.
# ---------------------------------------------------------------------------
class LogBackend:
    """Prints events instead of typing them (dry run, or not on a Mac)."""

    name = "dry"

    def __init__(self, echo=True):
        self.echo = echo
        self.events = []

    def trusted(self):
        return True

    def ready(self):
        return True

    def target(self):
        return None

    def post(self, keycode, down, flags, is_modifier):
        self.events.append((keycode, down, flags, is_modifier))
        if self.echo:
            print("    key %3d %s flags=%#x%s" % (
                keycode, "down" if down else "up  ", flags,
                " (modifier)" if is_modifier else ""))


class MacBackend:
    """Posts key events through macOS Core Graphics."""

    def __init__(self, app_name="crc", system_wide=False):
        self.app_name = app_name.lower()
        self.system_wide = system_wide
        cg_path = (ctypes.util.find_library("ApplicationServices") or
                   "/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices")
        cf_path = (ctypes.util.find_library("CoreFoundation") or
                   "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        self.cg = cg = ctypes.CDLL(cg_path)
        self.cf = cf = ctypes.CDLL(cf_path)

        cg.CGEventSourceCreate.restype = ctypes.c_void_p
        cg.CGEventSourceCreate.argtypes = [ctypes.c_int32]
        cg.CGEventCreateKeyboardEvent.restype = ctypes.c_void_p
        cg.CGEventCreateKeyboardEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint16, ctypes.c_bool]
        cg.CGEventSetFlags.restype = None
        cg.CGEventSetFlags.argtypes = [ctypes.c_void_p, ctypes.c_uint64]
        cg.CGEventSetType.restype = None
        cg.CGEventSetType.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        cg.CGEventPost.restype = None
        cg.CGEventPost.argtypes = [ctypes.c_uint32, ctypes.c_void_p]
        cg.CGEventPostToPid.restype = None
        cg.CGEventPostToPid.argtypes = [ctypes.c_int32, ctypes.c_void_p]
        cf.CFRelease.restype = None
        cf.CFRelease.argtypes = [ctypes.c_void_p]

        self.source = cg.CGEventSourceCreate(1)  # HID system state
        self._pid = None
        self._pid_checked = 0.0
        self._trusted = None
        self._trusted_checked = 0.0

    @property
    def name(self):
        if self.system_wide:
            return "system"
        return "direct" if self.target() else "fallback"

    def trusted(self):
        """True when macOS allows this program to send key presses."""
        now = time.time()
        if self._trusted is None or now - self._trusted_checked > 3:
            self._trusted_checked = now
            ok = True
            try:
                fn = self.cg.CGPreflightPostEventAccess
                fn.restype = ctypes.c_bool
                ok = bool(fn())
            except AttributeError:
                try:
                    fn = self.cg.AXIsProcessTrusted
                    fn.restype = ctypes.c_bool
                    ok = bool(fn())
                except AttributeError:
                    ok = True
            self._trusted = ok
        return self._trusted

    def ready(self):
        return True

    def request_access(self):
        """Ask macOS to show its permission prompt."""
        try:
            fn = self.cg.CGRequestPostEventAccess
            fn.restype = ctypes.c_bool
            fn()
        except AttributeError:
            pass

    def target(self):
        """Process id of CRC, or None if it is not running."""
        if self.system_wide:
            return None
        now = time.time()
        if now - self._pid_checked > 2:
            self._pid_checked = now
            self._pid = find_process(self.app_name)
        return self._pid

    def post(self, keycode, down, flags, is_modifier):
        ev = self.cg.CGEventCreateKeyboardEvent(self.source, keycode, down)
        if not ev:
            return
        if is_modifier:
            self.cg.CGEventSetType(ev, 12)  # flags changed
        self.cg.CGEventSetFlags(ev, flags)
        pid = self.target()
        if pid:
            self.cg.CGEventPostToPid(pid, ev)
        else:
            self.cg.CGEventPost(0, ev)  # HID event tap: like a real keyboard
        self.cf.CFRelease(ev)


def _win_input_types():
    """The structures Windows' SendInput expects (64 and 32 bit safe)."""
    ULONG_PTR = ctypes.c_size_t

    class KEYBDINPUT(ctypes.Structure):
        _fields_ = [("wVk", ctypes.c_uint16), ("wScan", ctypes.c_uint16),
                    ("dwFlags", ctypes.c_uint32), ("time", ctypes.c_uint32),
                    ("dwExtraInfo", ULONG_PTR)]

    class MOUSEINPUT(ctypes.Structure):
        _fields_ = [("dx", ctypes.c_int32), ("dy", ctypes.c_int32),
                    ("mouseData", ctypes.c_uint32), ("dwFlags", ctypes.c_uint32),
                    ("time", ctypes.c_uint32), ("dwExtraInfo", ULONG_PTR)]

    class HARDWAREINPUT(ctypes.Structure):
        _fields_ = [("uMsg", ctypes.c_uint32), ("wParamL", ctypes.c_uint16),
                    ("wParamH", ctypes.c_uint16)]

    class _U(ctypes.Union):
        _fields_ = [("ki", KEYBDINPUT), ("mi", MOUSEINPUT), ("hi", HARDWAREINPUT)]

    class INPUT(ctypes.Structure):
        _anonymous_ = ("u",)
        _fields_ = [("type", ctypes.c_uint32), ("u", _U)]

    return INPUT


class WindowsBackend:
    """Types keys through Windows' SendInput, like a real keyboard.

    Windows has no way to aim a key press at one program, so keys go to
    whatever window is in front. To keep them out of other apps, nothing
    is typed unless CRC is the front window (--system switches that off).
    """

    def __init__(self, app_name="crc", system_wide=False, user32=None, kernel32=None):
        name = app_name.lower()
        self.app_name = name[:-4] if name.endswith(".exe") else name
        self.system_wide = system_wide
        self.INPUT = _win_input_types()
        if user32 is None:
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            user32.SendInput.argtypes = [ctypes.c_uint, ctypes.POINTER(self.INPUT), ctypes.c_int]
            user32.SendInput.restype = ctypes.c_uint
            user32.MapVirtualKeyW.argtypes = [ctypes.c_uint, ctypes.c_uint]
            user32.MapVirtualKeyW.restype = ctypes.c_uint
            user32.GetForegroundWindow.argtypes = []
            user32.GetForegroundWindow.restype = ctypes.c_void_p
            user32.GetWindowThreadProcessId.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
            user32.GetWindowThreadProcessId.restype = ctypes.c_uint32
            kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
            kernel32.OpenProcess.restype = ctypes.c_void_p
            kernel32.QueryFullProcessImageNameW.argtypes = [
                ctypes.c_void_p, ctypes.c_uint32, ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_uint32)]
            kernel32.QueryFullProcessImageNameW.restype = ctypes.c_int
            kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
            kernel32.CloseHandle.restype = ctypes.c_int
        self.user32 = user32
        self.kernel32 = kernel32
        self.refused = 0
        # Mac key code (what the Typist speaks) -> Windows (code, extended)
        self.keys = {KEYCODES[n]: WIN_VK[n] for n in KEYCODES}
        for m, (mac_code, _flag) in MODIFIERS.items():
            self.keys[mac_code] = (WIN_MODIFIER_VK[m], False)

    @property
    def name(self):
        if self.system_wide:
            return "system"
        return "direct" if self.in_front() else "notfront"

    def trusted(self):
        return True

    def target(self):
        return True if (not self.system_wide and self.in_front()) else None

    def ready(self):
        return self.system_wide or self.in_front()

    def front_program(self):
        """File name of the program that owns the front window.

        None means there is no front window. An empty string means Windows
        would not say, in which case typing is allowed.
        """
        try:
            hwnd = self.user32.GetForegroundWindow()
            if not hwnd:
                return None
            pid = ctypes.c_uint32(0)
            self.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            handle = self.kernel32.OpenProcess(0x1000, 0, pid.value)  # limited query
            if not handle:
                return ""
            try:
                buf = ctypes.create_unicode_buffer(1024)
                size = ctypes.c_uint32(1024)
                ok = self.kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size))
                if not ok:
                    return ""
                return buf.value.replace("\\", "/").rsplit("/", 1)[-1].lower()
            finally:
                self.kernel32.CloseHandle(handle)
        except Exception:
            return ""

    def in_front(self):
        prog = self.front_program()
        if prog is None:
            return False
        if prog == "":
            return True
        if prog.endswith(".exe"):
            prog = prog[:-4]
        return prog == self.app_name

    def post(self, keycode, down, flags, is_modifier):
        vk, extended = self.keys[keycode]
        inp = self.INPUT()
        inp.type = 1  # keyboard
        inp.ki.wVk = vk
        inp.ki.wScan = self.user32.MapVirtualKeyW(vk, 0) & 0xFF
        inp.ki.dwFlags = (0 if down else 0x0002) | (0x0001 if extended else 0)
        sent = self.user32.SendInput(1, ctypes.pointer(inp), ctypes.sizeof(self.INPUT))
        if sent != 1:
            self.refused += 1
            if self.refused == 1:
                print("  ! Windows refused a key press. If CRC was started as")
                print("    administrator, start this helper the same way.")


def find_process(name):
    """Find a running program by the name of its executable."""
    try:
        out = subprocess.run(["ps", "-axo", "pid=,comm="], capture_output=True,
                             text=True, timeout=3).stdout
    except Exception:
        return None
    for line in out.splitlines():
        line = line.strip()
        if not line:
            continue
        pid, _, comm = line.partition(" ")
        if os.path.basename(comm.strip()).lower() == name:
            try:
                return int(pid)
            except ValueError:
                pass
    return None


# ---------------------------------------------------------------------------
# Typist: turns STARS key names into paced key events, one at a time.
# ---------------------------------------------------------------------------
class Typist:
    def __init__(self, backend, verbose=False, sleep=time.sleep):
        self.backend = backend
        self.verbose = verbose
        self.sleep = sleep
        self.q = queue.Queue()
        self.held = {}          # key name -> time it went down
        self.lock = threading.Lock()
        self.thread = threading.Thread(target=self._run, daemon=True)

    def start(self):
        self.thread.start()

    def submit(self, name, action):
        self.q.put((name, action))

    def _run(self):
        while True:
            try:
                name, action = self.q.get(timeout=1.0)
            except queue.Empty:
                self._expire_holds()
                continue
            try:
                self.handle(name, action)
            except Exception as e:  # never let one bad event stop the typist
                print("  ! could not send %s: %s" % (name, e))
            self._expire_holds()

    def handle(self, name, action):
        combo = KEYMAP.get(name)
        if combo is None:
            return
        mods, key = parse_combo(combo)
        if action != "u" and not self.backend.ready():
            # CRC is not the front window: do not type into some other app.
            if self.verbose:
                print("  %-10s held back: CRC is not in front" % name)
            return
        if self.verbose:
            print("  %-10s %-4s -> %s" % (name, action, pretty_combo(combo)))
        if action == "t":
            self._down(mods, key, tap=True)
            self.sleep(KEY_DOWN_TIME)
            self._up(mods, key, tap=True)
            self.sleep(TAP_GAP)
        elif action == "d":
            if name not in self.held:
                self._down(mods, key, tap=False)
                self.held[name] = time.time()
        elif action == "u":
            if name in self.held:
                del self.held[name]
                self._up(mods, key, tap=False)
                self.sleep(TAP_GAP)

    def _key_flags(self, key):
        if key.startswith("f") and key[1:].isdigit() or key == "end":
            return FLAG_FN
        if key.startswith("kp_"):
            return FLAG_NUMPAD
        return 0

    def _down(self, mods, key, tap):
        flags = 0
        for m in mods:
            code, flag = MODIFIERS[m]
            flags |= flag
            self.backend.post(code, True, flags, True)
        if mods:
            self.sleep(MOD_LEAD_TIME)
        self.backend.post(KEYCODES[key], True, flags | self._key_flags(key), False)

    def _up(self, mods, key, tap):
        flags = 0
        for m in mods:
            flags |= MODIFIERS[m][1]
        self.backend.post(KEYCODES[key], False, flags | self._key_flags(key), False)
        if mods:
            if tap:
                # Keep Ctrl/Shift down until CRC has drawn a frame, or it
                # would see the key without its modifier.
                self.sleep(MOD_HOLD_TIME)
            for m in reversed(mods):
                code, flag = MODIFIERS[m]
                flags &= ~flag
                self.backend.post(code, False, flags, True)

    def _expire_holds(self):
        now = time.time()
        for name, since in list(self.held.items()):
            if now - since > MAX_HOLD:
                self.handle(name, "u")

    def release_all(self):
        for name in list(self.held):
            try:
                self.handle(name, "u")
            except Exception:
                pass


# ---------------------------------------------------------------------------
# Web server
# ---------------------------------------------------------------------------
PAGE = r'''<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>STARS keyboard</title>
<meta name="claude:search" content="A touch replica of the STARS air traffic control keyboard, built to drive the CRC radar client from an iPad. Tap the green function keys, yellow entry bar, white letter keys and blue number pad; a side panel shows which computer key each one sends. Black hardware panel look with coloured sculpted keycaps. Also called a TRACON keyboard or radar scope keypad.">
<meta name="viewport" content="width=device-width, initial-scale=1, maximum-scale=1, user-scalable=no, viewport-fit=cover">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black">
<meta name="apple-mobile-web-app-title" content="STARS">
<meta name="theme-color" content="#0b0c0d">
<style>
/* Layout: one black hardware panel. A slim status rail (side in landscape, top in portrait) and the keyboard scaled to fill the rest. Single theme by choice: it is a replica of real equipment. */
:root{
  --panel:#0b0c0d; --well:#040404; --rail:#141617; --rail-line:#2a2d2f;
  --text:#c9cdc8; --dim:#7d837f; --amber:#f2a93b; --ok:#3ddc74; --bad:#ef5a4c;
  --f-label:"Arial Rounded MT Bold","Helvetica Rounded","Nunito","Helvetica Neue",Arial,sans-serif;
  --f-rail:"Avenir Next Condensed","DIN Condensed","Arial Narrow","Helvetica Neue",Arial,sans-serif;
  --f-mono:ui-monospace,"SF Mono",Menlo,Consolas,monospace;
  --rail-w:150px; --rail-h:58px;
  color-scheme:dark;
}
@media (prefers-reduced-motion:reduce){*,*::before,*::after{animation:none!important;transition:none!important}}
*{box-sizing:border-box}
html,body{height:100%;margin:0;background:var(--panel);color:var(--text);overflow:hidden;overscroll-behavior:none;
  -webkit-user-select:none;user-select:none;-webkit-touch-callout:none;touch-action:none}
body{font-family:var(--f-rail)}

.app{height:100%;display:flex;flex-direction:column;
  padding:env(safe-area-inset-top) env(safe-area-inset-right) env(safe-area-inset-bottom) env(safe-area-inset-left);
  --u:min(calc((100vw - 16px) / 10.08), calc((100vh - var(--rail-h) - 20px) / 9.46));
  --u:min(calc((100vw - 16px) / 10.08), calc((100dvh - var(--rail-h) - 20px) / 9.46));
  background:
    radial-gradient(120% 90% at 50% 0%, #17191a 0%, transparent 60%),
    var(--panel);
}
.deck{flex:1;min-height:0;display:grid;place-items:center}

/* ---------- status rail ---------- */
.rail{flex:0 0 var(--rail-h);display:flex;align-items:center;gap:10px;padding:6px 10px;
  background:var(--rail);border-bottom:1px solid var(--rail-line);min-width:0}
.plate{display:none}
.link{display:flex;align-items:center;gap:7px;font-size:13px;letter-spacing:.06em;text-transform:uppercase;white-space:nowrap}
.led{width:9px;height:9px;border-radius:50%;background:#3a3d3e;box-shadow:inset 0 0 0 1px #000}
.link[data-s=green] .led{background:var(--ok);box-shadow:0 0 8px var(--ok)}
.link[data-s=amber] .led{background:var(--amber);box-shadow:0 0 8px var(--amber)}
.link[data-s=red] .led{background:var(--bad);box-shadow:0 0 8px var(--bad)}
.readout{flex:1;min-width:0;height:34px;display:flex;align-items:center;justify-content:space-between;gap:8px;
  padding:0 9px;border-radius:4px;background:#050706;border:1px solid #1f2422;
  font-family:var(--f-mono);font-size:12px;color:#7fe3a1;white-space:nowrap;overflow:hidden}
.readout #roSend{color:var(--amber)}
.xtras{display:flex;gap:6px}
.x{font:inherit;font-size:12px;letter-spacing:.07em;line-height:1.05;text-transform:uppercase;color:var(--text);
  min-width:52px;height:38px;padding:0 8px;border-radius:5px;border:1px solid #34383a;
  background:linear-gradient(180deg,#26292b,#1a1c1e);touch-action:none;cursor:pointer;-webkit-tap-highlight-color:transparent}
.x small{display:block;font-size:9px;color:var(--dim);letter-spacing:.1em}
.x.down,.x[aria-pressed=true]{border-color:var(--amber);color:var(--amber);box-shadow:inset 0 0 10px rgba(242,169,59,.25)}
.x.down small{color:var(--amber)}
.x:focus-visible,.key:focus-visible{outline:2px solid var(--amber);outline-offset:2px}
.note{display:none;margin:0;font-size:12px;line-height:1.35;color:var(--dim);letter-spacing:.02em}

@media (orientation:portrait) and (max-width:560px){
  :root{--rail-h:96px}
  .rail{flex-wrap:wrap;align-content:center;gap:6px 10px}
  .xtras{flex:1 1 100%;justify-content:space-between}
  .x{flex:1;min-width:0;height:34px}
}
@media (min-aspect-ratio:6/5){
  .app{flex-direction:row;
    --u:min(calc((100vw - var(--rail-w) - 24px) / 10.08), calc((100vh - 16px) / 9.46));
    --u:min(calc((100vw - var(--rail-w) - 24px) / 10.08), calc((100dvh - 16px) / 9.46));}
  .rail{flex:0 0 var(--rail-w);flex-direction:column;align-items:stretch;gap:12px;padding:14px 12px;
    border-bottom:0;border-right:1px solid var(--rail-line)}
  .plate{display:block;padding-bottom:10px;border-bottom:1px solid var(--rail-line)}
  .plate b{display:block;font-size:22px;letter-spacing:.2em;color:#e7ebe6}
  .plate span{font-size:11px;letter-spacing:.14em;text-transform:uppercase;color:var(--dim)}
  .readout{flex:0 0 auto;height:auto;flex-direction:column;align-items:flex-start;justify-content:center;gap:3px;padding:8px 9px;min-height:52px}
  .xtras{flex-direction:column;gap:8px}
  .x{height:44px;font-size:13px}
  .note{display:block;margin-top:auto}
}

/* ---------- keyboard ---------- */
.kb{font-size:var(--u);width:10.08em;font-family:var(--f-label);font-weight:700}
.well{background:var(--well);border-radius:.07em;padding:.04em;box-shadow:0 0 0 1px #1c1e1f, inset 0 .03em .08em #000}
.well + .well{margin-top:.3em}
.row{display:flex}
.key{position:relative;flex:0 0 auto;display:block;width:calc(var(--w,1) * 1em);height:1em;margin:0;padding:0;border:0;
  background:none;color:inherit;font:inherit;touch-action:none;cursor:pointer;-webkit-tap-highlight-color:transparent}
.key.blank{cursor:default}
.key::before{content:"";position:absolute;inset:.022em;border-radius:.075em;background:var(--skirt);
  box-shadow:inset 0 -.06em .07em rgba(0,0,0,.38), inset 0 .015em 0 rgba(255,255,255,.2)}
.cap{position:absolute;left:.105em;right:.105em;top:.06em;bottom:.15em;border-radius:.085em;
  background:linear-gradient(180deg,var(--hi),var(--top));color:var(--ink);
  box-shadow:inset 0 .012em 0 rgba(255,255,255,.3), 0 .035em .05em rgba(0,0,0,.4);
  display:grid;place-items:center;overflow:hidden;transition:transform .05s}
.key.down .cap{transform:translateY(.032em);filter:brightness(.88)}
.key.down::before{filter:brightness(.8)}
.g{--skirt:#125f2b;--top:#1b8240;--hi:#23974a;--ink:#f3f7f2}
.w{--skirt:#c2c0b5;--top:#e4e2d8;--hi:#f2f1ea;--ink:#1b1b1b}
.y{--skirt:#cf9510;--top:#eeb31f;--hi:#f7c63c;--ink:#1b1b1b}
.r{--skirt:#9c2622;--top:#c93831;--hi:#da4b43;--ink:#fdeeed}
.b{--skirt:#2a83b8;--top:#41a3db;--hi:#5cb7ea;--ink:#102030}
.lg{font-size:.185em;line-height:1.08;letter-spacing:.02em;text-align:center}
.lg.one{font-size:.3em}
.lg.bar{font-size:.2em;letter-spacing:.08em}
.stack{display:flex;flex-direction:column;align-items:center;line-height:1}
.stack .sub{font-size:.17em;letter-spacing:.03em}
.stack .ch{font-size:.27em;margin-top:.05em}
.sym{width:.34em;height:.34em}
.dot{width:.075em;height:.075em;border-radius:50%;background:currentColor}
.num{font-size:.3em}
.arw{position:absolute;width:.17em;height:.17em;left:calc(50% + var(--dx) - .085em);top:calc(50% + var(--dy) - .085em);transform:rotate(var(--r))}

/* ---------- PIN dialog ---------- */
.pinwrap{position:fixed;inset:0;display:grid;place-items:center;background:rgba(0,0,0,.72);padding:16px;z-index:5}
.pinwrap[hidden]{display:none}
.pinbox{width:min(340px,100%);padding:20px;border-radius:10px;background:var(--rail);border:1px solid var(--rail-line);
  display:grid;gap:12px;font-size:15px;line-height:1.35}
.pinbox input{font:600 28px var(--f-mono);letter-spacing:.3em;text-align:center;padding:10px;border-radius:6px;
  border:1px solid #3a3e40;background:#050706;color:#7fe3a1;width:100%;-webkit-user-select:text;user-select:text}
.pinbox button{font:inherit;font-size:16px;letter-spacing:.08em;text-transform:uppercase;padding:12px;border-radius:6px;border:0;
  background:#1b8240;color:#fff;cursor:pointer}
.pinbox p{margin:0;min-height:1.3em;color:var(--amber);font-size:13px}
</style>
</head>
<body>
<div class="app" id="app">
  <aside class="rail" aria-label="Link status and extras">
    <div class="plate"><b>STARS</b><span>keyboard for CRC</span></div>
    <div class="link" id="link" data-s="off"><i class="led"></i><span id="linkText">Starting</span></div>
    <div class="readout"><span id="roKey">Ready</span><span id="roSend"></span></div>
    <div class="xtras">
      <button type="button" class="x" id="xBeacon" data-id="BEACON" data-hold aria-label="Beaconator, hold">Beacon<small>hold</small></button>
      <button type="button" class="x" id="xPtt" data-id="PTT" data-hold aria-label="Push to talk, hold">PTT<small>hold</small></button>
      <button type="button" class="x" id="snd" aria-pressed="true" aria-label="Key click sound">Click<small id="sndState">on</small></button>
    </div>
    <p class="note" id="note"></p>
  </aside>
  <main class="deck">
    <div class="kb" id="kb" aria-label="STARS keyboard"></div>
  </main>
</div>

<div class="pinwrap" id="pinwrap" hidden>
  <form class="pinbox" id="pinform" autocomplete="off">
    <label for="pin">Enter the 6 digit PIN shown in the helper window on your computer.</label>
    <input id="pin" name="pin" inputmode="numeric" pattern="[0-9]*" maxlength="6" autocomplete="off">
    <button type="submit" id="pinGo">Connect</button>
    <p id="pinmsg"></p>
  </form>
</div>

<script>
"use strict";
// What each key sends on the Mac. Filled in by the helper when it serves this page.
const LABELS = /*__KEYMAP__*/{};
const DEMO = /*__DEMO__*/false || location.protocol === "https:";

// ---- layout, copied from the real keyboard ----
const k = (c, id, lg, o) => Object.assign({c, id, lg}, o || {});
const TOP = [
  [k("g"), k("g","CNTR","CNTR"), k("g","MAPS","MAPS"), k("g","WX","WX"), k("w","CORE","CORE"), k("w","SIGN_ON","SIGN|ON"),
   k("g","BRITE","BRITE"), k("g","LDR","LDR"), k("g","CHAR_SIZE","CHAR|SIZE"), k("g","SHIFT","SHIFT")],
  [k("g","DCB","DCB"), k("g","RNG_RING","RNG|RING"), k("g","RANGE","RANGE"), k("g"), k("w","PREF_SET","PREF|SET"), k("w"),
   k("g"), k("g"), k("g","SITE","SITE"), k("g","MODE","MODE")]
];
const L = (ch, sub) => k("w", ch, ch, sub ? {sub} : {one: 1});
const N = (d, r, dx, dy) => k("b", String(d), String(d), {arw: r, dx, dy});
const MAIN = [
  [k("y","CLEAR","CLEAR",{w:1.5,bar:1}), k("y","BACKSPACE","BACK|SPACE",{w:1}), k("y","SPACE","SPACE",{w:6,bar:1}), k("r","ENTER","ENTER",{w:1.5,bar:1})],
  [k("g","INIT_CNTL","INIT|CNTL"), k("g","TRK_RPOS","TRK|RPOS"), k("g","TRK_SUSP","TRK|SUSP"), k("g","TERM_CNTL","TERM|CNTL"),
   k("g","HND_OFF","HND|OFF"), k("g","FLT_DATA","FLT|DATA"), k("g","MULTI_FUNC","MULTI|FUNC"), k("g","F8","F8"),
   k("w","TRIANGLE","",{sym:"tri",name:"Triangle"}), k("w","DOT","",{sym:"dot",name:"Period"})],
  [k("g","F9","F9"), k("g","F10","F10"), k("g","CA","CA"), k("g","F12","F12"), k("g","F13","F13"), k("g","F14","F14"),
   k("g","TGT_GEN","TGT|GEN"), k("g","F16","F16"),
   k("w","IFR_PLUS","+",{sub:"IFR",name:"IFR plus"}), k("w","VFR_SLASH","/",{sub:"VFR",name:"VFR slash"})],
  [L("A"), L("B","BCN"), L("C","CFG"), L("D","DIS"), L("E","EMG"), L("F","FIL"), L("G"), N(1,-45,-.16,-.14), N(2,0,-.16,-.07), N(3,45,.16,-.14)],
  [L("H"), L("I"), L("J"), L("K"), L("L","LDR"), L("M","MOD"), L("N"), N(4,-90,-.15,.13), N(5), N(6,90,.15,.13)],
  [L("O","OFF"), L("P","PRE"), L("Q"), L("R"), L("S","SYS"), L("T","TAB"), L("U"), N(7,-135,-.16,.14), N(8,180,-.16,.07), N(9,135,.16,.14)],
  [L("V"), L("W"), L("X"), L("Y"), L("Z"), k("w","STAR","",{sym:"star",name:"Asterisk"}), k("w","MIN","MIN"), k("w"), N(0), k("w")]
];
const NAMES = {};

const SVG = {
  tri: '<svg class="sym" viewBox="0 0 24 24" aria-hidden="true"><path d="M12 4.5 20.5 19.5H3.5Z" fill="none" stroke="currentColor" stroke-width="2.1" stroke-linejoin="round"/></svg>',
  star: '<svg class="sym" viewBox="0 0 24 24" aria-hidden="true"><path d="M12 4v16M5.1 8l13.8 8M18.9 8 5.1 16" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round"/></svg>',
  dot: '<span class="dot"></span>',
  arw: '<svg class="arw" viewBox="0 0 24 24" aria-hidden="true"><path d="M12 21V4M5.5 10.5 12 4l6.5 6.5" fill="none" stroke="currentColor" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round"/></svg>'
};

function legend(d){
  if (d.sym) return SVG[d.sym];
  if (d.sub) return '<span class="stack"><span class="sub">' + d.sub + '</span><span class="ch">' + d.lg + '</span></span>';
  if (d.c === "b") return '<span class="num">' + d.lg + '</span>' + (d.arw === undefined ? "" : SVG.arw);
  if (!d.lg) return "";
  return '<span class="lg' + (d.one ? " one" : "") + (d.bar ? " bar" : "") + '">' + d.lg.split("|").join("<br>") + '</span>';
}
function makeKey(d){
  const el = document.createElement(d.id ? "button" : "div");
  el.className = "key " + d.c + (d.id ? "" : " blank");
  if (d.w) el.style.setProperty("--w", d.w);
  if (d.id){
    el.type = "button";
    el.dataset.id = d.id;
    const name = d.name || (d.sub ? d.lg + " " + d.sub : d.lg.replace("|", " "));
    NAMES[d.id] = d.name || d.lg.replace("|", " ");
    el.setAttribute("aria-label", name);
  }
  const cap = document.createElement("span");
  cap.className = "cap";
  cap.innerHTML = legend(d);
  if (d.arw !== undefined){
    cap.style.setProperty("--r", d.arw + "deg");
    cap.style.setProperty("--dx", d.dx + "em");
    cap.style.setProperty("--dy", d.dy + "em");
  }
  el.appendChild(cap);
  return el;
}
function makeWell(rows){
  const well = document.createElement("div");
  well.className = "well";
  for (const r of rows){
    const row = document.createElement("div");
    row.className = "row";
    r.forEach(d => row.appendChild(makeKey(d)));
    well.appendChild(row);
  }
  return well;
}
const kb = document.getElementById("kb");
kb.appendChild(makeWell(TOP));
kb.appendChild(makeWell(MAIN));
Object.assign(NAMES, {BEACON: "BEACON", PTT: "PTT"});

// ---- small helpers ----
const $ = id => document.getElementById(id);
const store = {
  get(key){ try { return localStorage.getItem(key); } catch (e) { return null; } },
  set(key, v){ try { localStorage.setItem(key, v); } catch (e) {} }
};
function setLink(state, text){ $("link").dataset.s = state; $("linkText").textContent = text; }
function show(id){
  $("roKey").textContent = NAMES[id] || id;
  $("roSend").textContent = LABELS[id] ? LABELS[id] : (id in LABELS ? "not in CRC" : "");
}

// ---- key click sound ----
let soundOn = store.get("stars.sound") !== "0";
let audio = null;
function paintSound(){ $("snd").setAttribute("aria-pressed", soundOn ? "true" : "false"); $("sndState").textContent = soundOn ? "on" : "off"; }
function wakeAudio(){
  // iPad Safari only lets sound start once a touch has finished, so this runs on press and on release.
  if (!soundOn) return;
  try {
    if (!audio) audio = new (window.AudioContext || window.webkitAudioContext)();
    if (audio.state === "suspended") audio.resume();
  } catch (e) {}
}
function click(){
  if (!soundOn) return;
  wakeAudio();
  try {
    if (!audio || audio.state !== "running") return;
    const t = audio.currentTime, o = audio.createOscillator(), g = audio.createGain();
    o.type = "square"; o.frequency.setValueAtTime(1500, t); o.frequency.exponentialRampToValueAtTime(420, t + 0.018);
    g.gain.setValueAtTime(0.09, t); g.gain.exponentialRampToValueAtTime(0.0001, t + 0.03);
    o.connect(g); g.connect(audio.destination); o.start(t); o.stop(t + 0.035);
  } catch (e) {}
}
paintSound();

// ---- sending keys to the helper, in order ----
let pin = store.get("stars.pin") || "";
const outbox = [];
let sending = false;
function send(id, action){
  if (DEMO) return;
  outbox.push([id, action]);
  pump();
}
async function pump(){
  if (sending) return;
  sending = true;
  while (outbox.length){
    const batch = outbox.splice(0, outbox.length);
    try {
      const r = await fetch("/k", {method: "POST", cache: "no-store",
        headers: {"Content-Type": "application/json", "X-Pin": pin}, body: JSON.stringify({e: batch})});
      if (r.status === 401) askPin(pin ? "That PIN did not match. Try again." : "");
      else if (r.status === 429) setLink("red", "Locked 5 min");
      else if (!r.ok) setLink("red", "Helper error");
    } catch (e) {
      setLink("red", "No link");
    }
  }
  sending = false;
}

// ---- touch handling: act on touch down, like a real key ----
const active = new Map();
function press(el, pointerId){
  el.classList.add("down");
  active.set(pointerId, el);
  try { el.setPointerCapture(pointerId); } catch (e) {}
  if (el.id === "snd"){
    soundOn = !soundOn; store.set("stars.sound", soundOn ? "1" : "0"); paintSound(); click();
    return;
  }
  click();
  const id = el.dataset.id;
  if (!id) return;
  show(id);
  send(id, el.hasAttribute("data-hold") ? "d" : "t");
}
function release(pointerId){
  wakeAudio();
  const el = active.get(pointerId);
  if (!el) return;
  active.delete(pointerId);
  el.classList.remove("down");
  if (el.hasAttribute("data-hold")) send(el.dataset.id, "u");
}
function releaseAll(){ for (const id of Array.from(active.keys())) release(id); }
$("app").addEventListener("pointerdown", e => {
  const el = e.target.closest(".key, .x");
  if (!el) return;
  e.preventDefault();
  press(el, e.pointerId);
});
addEventListener("pointerup", e => release(e.pointerId));
addEventListener("pointercancel", e => release(e.pointerId));
addEventListener("blur", releaseAll);
document.addEventListener("visibilitychange", () => { if (document.hidden) releaseAll(); else poll(); });
// Keyboard users: Enter or Space on a focused key taps it.
$("app").addEventListener("keydown", e => {
  if (e.key !== "Enter" && e.key !== " ") return;
  const el = e.target.closest(".key, .x");
  if (!el || e.repeat) return;
  e.preventDefault();
  press(el, "kbd"); setTimeout(() => release("kbd"), 90);
});
for (const type of ["contextmenu", "gesturestart", "dblclick"]) document.addEventListener(type, e => e.preventDefault());

// ---- PIN and link status ----
function askPin(msg){
  $("pinmsg").textContent = msg || "";
  if ($("pinwrap").hidden){ $("pinwrap").hidden = false; $("pin").value = ""; setTimeout(() => $("pin").focus(), 50); }
  setLink("amber", "PIN needed");
}
$("pinform").addEventListener("submit", e => {
  e.preventDefault();
  pin = $("pin").value.trim();
  store.set("stars.pin", pin);
  $("pinwrap").hidden = true;
  $("pinform").reset();
  poll();
});
async function poll(){
  if (DEMO) return;
  try {
    const r = await fetch("/status", {cache: "no-store", headers: {"X-Pin": pin}});
    if (r.status === 401) return askPin(pin ? "That PIN did not match. Try again." : "");
    if (r.status === 429) return setLink("red", "Locked 5 min");
    const s = await r.json();
    if (!s.trusted){ setLink("amber", "Mac needs permission"); $("note").textContent = "On the Mac: System Settings, Privacy & Security, Accessibility. Switch on Terminal."; }
    else if (s.mode === "dry"){ setLink("amber", "Dry run"); $("note").textContent = "The helper is printing keys, not typing them."; }
    else if (s.mode === "direct"){ setLink("green", "Linked to CRC"); $("note").textContent = "Keep the CRC window in front."; }
    else if (s.mode === "notfront"){ setLink("amber", "CRC not in front"); $("note").textContent = "Click the CRC window on the PC. Keys are held back until it is in front."; }
    else if (s.mode === "system"){ setLink("green", "Linked"); $("note").textContent = "Typing like a normal keyboard. Keep CRC in front."; }
    else { setLink("amber", "CRC not found"); $("note").textContent = "Start CRC. Until then keys go to whatever app is in front."; }
  } catch (e) {
    setLink("red", "No link");
    $("note").textContent = "Check the helper is running and both devices are on the same Wi-Fi.";
  }
}
if (DEMO){
  setLink("off", "Preview only");
  $("roKey").textContent = "Tap a key";
  $("note").textContent = "Preview only. To send keys, run the helper on your Windows PC and open its address on the iPad.";
} else {
  setLink("off", "Linking");
  poll();
  setInterval(() => { if (!document.hidden) poll(); }, 4000);
}
</script>
</body>
</html>
'''


class State:
    def __init__(self, typist, backend, pin):
        self.typist = typist
        self.backend = backend
        self.pin = pin
        self.failures = {}   # ip -> [count, time of last failure]
        self.lock = threading.Lock()
        self.page = PAGE.replace("/*__KEYMAP__*/{}", json.dumps(key_labels()))

    def locked_out(self, ip):
        with self.lock:
            rec = self.failures.get(ip)
            if not rec:
                return False
            if time.time() - rec[1] > LOCKOUT_SECONDS:
                del self.failures[ip]
                return False
            return rec[0] >= MAX_PIN_FAILURES

    def note_failure(self, ip):
        with self.lock:
            rec = self.failures.setdefault(ip, [0, 0.0])
            rec[0] += 1
            rec[1] = time.time()

    def note_success(self, ip):
        with self.lock:
            self.failures.pop(ip, None)


def make_handler(state):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "STARSKeyboard/" + VERSION

        def log_message(self, fmt, *args):
            pass

        def _send(self, code, body, ctype="application/json"):
            if isinstance(body, (dict, list)):
                body = json.dumps(body)
            data = body.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", ctype + "; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def _authorised(self):
            ip = self.client_address[0]
            if state.locked_out(ip):
                self._send(429, {"ok": False, "error": "locked"})
                return False
            given = self.headers.get("X-Pin", "")
            if not hmac.compare_digest(given.encode(), state.pin.encode()):
                if given:
                    state.note_failure(ip)
                self._send(401, {"ok": False, "error": "pin"})
                return False
            state.note_success(ip)
            return True

        def do_GET(self):
            path = self.path.split("?", 1)[0]
            if path in ("/", "/index.html"):
                self._send(200, state.page, "text/html")
            elif path == "/status":
                if not self._authorised():
                    return
                b = state.backend
                self._send(200, {
                    "ok": True,
                    "mode": b.name,
                    "crc": b.target() is not None,
                    "trusted": bool(b.trusted()),
                    "version": VERSION,
                })
            else:
                self._send(404, {"ok": False})

        def do_POST(self):
            path = self.path.split("?", 1)[0]
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                length = -1
            if length < 0 or length > 8192:
                self.close_connection = True
                self._send(413, {"ok": False})
                return
            raw = self.rfile.read(length)
            if path != "/k":
                self._send(404, {"ok": False})
                return
            if not self._authorised():
                return
            try:
                events = json.loads(raw.decode("utf-8"))["e"]
                clean = []
                for name, action in events:
                    if name not in KEYMAP or action not in ("t", "d", "u"):
                        raise ValueError(name)
                    clean.append((name, action))
            except Exception:
                self._send(400, {"ok": False, "error": "bad request"})
                return
            for name, action in clean:
                state.typist.submit(name, action)
            self._send(200, {"ok": True})

    return Handler


# ---------------------------------------------------------------------------
# Start up
# ---------------------------------------------------------------------------
def load_pin():
    """A six digit PIN, kept between runs so the iPad only asks once."""
    path = os.path.expanduser("~/.stars_keyboard_pin")
    try:
        with open(path) as f:
            pin = f.read().strip()
        if len(pin) == 6 and pin.isdigit():
            return pin
    except OSError:
        pass
    pin = "%06d" % secrets.randbelow(1000000)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(pin + "\n")
    except OSError:
        pass
    return pin


def lan_ip():
    """This computer's address on the home network. No data is sent."""
    for probe in (("8.8.8.8", 80), ("10.255.255.255", 1)):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(probe)
            ip = s.getsockname()[0]
            if ip and not ip.startswith("127."):
                return ip
        except OSError:
            pass
        finally:
            s.close()
    return "127.0.0.1"


def local_name():
    """The Mac's Bonjour name, which survives a change of IP address."""
    if sys.platform != "darwin":
        return None
    try:
        out = subprocess.run(["scutil", "--get", "LocalHostName"],
                             capture_output=True, text=True, timeout=3).stdout.strip()
        if out:
            return out + ".local"
    except Exception:
        pass
    return None


def main():
    ap = argparse.ArgumentParser(description="STARS keyboard helper for CRC")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--system", action="store_true",
                    help="type into whatever app is in front, without checking it is CRC")
    ap.add_argument("--app", default="crc", help="program to send keys to")
    ap.add_argument("--dry-run", action="store_true", help="print keys, do not type")
    ap.add_argument("--verbose", action="store_true", help="print every key")
    args = ap.parse_args()

    validate_keymap()

    if args.dry_run or sys.platform != "win32":
        if not args.dry_run:
            print("CRC needs Windows: keys will be printed, not typed.")
        backend = LogBackend()
    else:
        backend = WindowsBackend(app_name=args.app, system_wide=args.system)

    typist = Typist(backend, verbose=args.verbose or args.dry_run)
    typist.start()
    pin = load_pin()
    state = State(typist, backend, pin)

    try:
        server = ThreadingHTTPServer(("0.0.0.0", args.port), make_handler(state))
    except OSError as e:
        print("Could not start on port %d: %s" % (args.port, e))
        print("Try another one, for example: --port 8766")
        return 1
    server.daemon_threads = True

    name = local_name()
    print()
    print("STARS keyboard helper %s" % VERSION)
    print()
    print("  On the iPad, open Safari and go to:")
    if name:
        print("      http://%s:%d" % (name, args.port))
        print("  or  http://%s:%d" % (lan_ip(), args.port))
    else:
        print("      http://%s:%d" % (lan_ip(), args.port))
    print()
    print("  PIN: %s" % pin)
    print()
    if backend.name == "dry":
        print("  Keys: printed only (dry run)")
    elif args.system:
        print("  Keys: typed like a normal keyboard. Keep CRC in front.")
    else:
        print("  Keys: typed only while the %s window is in front." % args.app)
        print("  If Windows asks about the firewall, allow it on private networks.")
    print()
    print("  Leave this window open while you play. Ctrl+C quits.")
    print()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        typist.release_all()
        server.server_close()
    print("\nStopped.")
    return 0


# ---------------------------------------------------------------------------
# Windows app: main window and settings
# ---------------------------------------------------------------------------
SETTINGS_PATH = os.path.expanduser("~/.stars_keyboard_settings.json")
PIN_PATH = os.path.expanduser("~/.stars_keyboard_pin")
DEFAULTS = {"v": 2, "ptt_vk": 0xA3, "ptt_ext": True, "ptt_label": "Right Ctrl",
            "app": "crc", "any_window": False, "port": DEFAULT_PORT, "max_hold": 60}
PTT_ID = 200   # internal id for the user's chosen push to talk key
KEYCODES.setdefault("rctrl", 201)
WIN_VK["rctrl"] = (0xA3, True)
PRETTY["rctrl"] = "Right Ctrl"

CRC_KEYS = dict(KEYMAP)
# Taken from vice's stars/commands.go. CORE, SIGN_ON and MODE have no key there.
VICE_KEYS = dict(CRC_KEYS, **{
    "CNTR": "ctrl+f2", "MAPS": "ctrl+f3", "WX": "ctrl+f4", "BRITE": "ctrl+f5",
    "LDR": "ctrl+f6", "CHAR_SIZE": "ctrl+f7", "SHIFT": "ctrl+f8", "DCB": "ctrl+f9",
    "RNG_RING": "ctrl+f10", "RANGE": "ctrl+f11", "PREF_SET": "ctrl+f12", "SITE": "ctrl+f13",
    "INIT_CNTL": "f1", "TRK_RPOS": "f2", "TRK_SUSP": "f3", "TERM_CNTL": "f4",
    "HND_OFF": "f5", "FLT_DATA": "f6", "MULTI_FUNC": "f7", "F8": "f8", "F9": "f9",
    "F10": "f10", "CA": "f11", "F12": "f12", "F13": "f13", "TGT_GEN": "tab",
    "F16": "shift+f4", "BEACON": "ctrl+f1",
})


def load_settings():
    s = dict(DEFAULTS)
    try:
        with open(SETTINGS_PATH) as f:
            saved = json.load(f)
        # Settings from the first version still hold the old default PTT.
        if "v" not in saved and saved.get("ptt_vk") == 0x22 and not saved.get("ptt_ext"):
            saved = {k: v for k, v in saved.items() if not k.startswith("ptt_")}
        s.update({k: v for k, v in saved.items() if k in DEFAULTS})
    except (OSError, ValueError, AttributeError):
        pass
    return s


def apply_keys(s):
    global MAX_HOLD
    KEYMAP.update(VICE_KEYS if s["app"].lower().startswith("vice") else CRC_KEYS)
    KEYCODES["ptt_custom"] = PTT_ID
    WIN_VK["ptt_custom"] = (int(s["ptt_vk"]), bool(s["ptt_ext"]))
    PRETTY["ptt_custom"] = s["ptt_label"]
    KEYMAP["PTT"] = "ptt_custom"
    MAX_HOLD = float(s["max_hold"])


class Server(ThreadingHTTPServer):
    daemon_threads = True
    # Windows would otherwise let two copies share one port.
    allow_reuse_address = sys.platform != "win32"


class Engine:
    def __init__(self):
        self.server = self.typist = self.backend = None

    def start(self, s):
        self.stop()
        apply_keys(s)
        if sys.platform == "win32":
            self.backend = WindowsBackend(app_name=s["app"], system_wide=s["any_window"])
        else:
            self.backend = LogBackend(echo=False)
        self.typist = Typist(self.backend)
        state = State(self.typist, self.backend, load_pin())
        self.server = Server(("0.0.0.0", int(s["port"])), make_handler(state))
        self.typist.start()
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return state.pin

    def stop(self):
        if self.server:
            self.server.shutdown()
            self.server.server_close()
            self.server = None
        if self.typist:
            self.typist.release_all()


def run_app():
    import tkinter as tk
    from tkinter import ttk, messagebox

    s, engine = load_settings(), Engine()
    root = tk.Tk()
    root.title("STARS Keyboard")
    root.resizable(False, False)
    url, pin, status, hint = (tk.StringVar() for _ in range(4))

    def start():
        try:
            pin.set(engine.start(s))
        except (OSError, OverflowError) as e:
            url.set("Not running")
            pin.set("------")
            status.set("Could not start on port %s. Is the app already open? "
                       "If not, change the port in Settings.\n%s" % (s["port"], e))
            return
        url.set("http://%s:%s" % (lan_ip(), s["port"]))
        status.set("Running. Leave this app open while you play.")
        where = "any window in front" if s["any_window"] else "%s only, when it is in front" % s["app"]
        hint.set("Keys go to: %s\nPTT key: %s" % (where, s["ptt_label"]))

    def copy(var):
        root.clipboard_clear()
        root.clipboard_append(var.get())

    main = ttk.Frame(root, padding=20)
    main.grid()
    for row, (title, var) in enumerate((("1. On the iPad, open Safari and go to", url),
                                        ("2. Enter this PIN", pin))):
        ttk.Label(main, text=title).grid(row=row * 2, column=0, sticky="w")
        ttk.Label(main, textvariable=var, font=("Consolas", 20, "bold")).grid(
            row=row * 2 + 1, column=0, sticky="w", pady=(0, 12), padx=(0, 16))
        ttk.Button(main, text="Copy", command=lambda v=var: copy(v)).grid(row=row * 2 + 1, column=1)
    for row, var in ((4, status), (5, hint)):
        ttk.Label(main, textvariable=var, wraplength=380).grid(
            row=row, column=0, columnspan=2, sticky="w", pady=4)

    def settings():
        win = tk.Toplevel(root, padx=20, pady=16)
        win.title("Settings")
        win.resizable(False, False)
        win.transient(root)
        win.grab_set()
        key = {k: s[k] for k in ("ptt_vk", "ptt_ext", "ptt_label")}
        app = tk.StringVar(value=s["app"])
        any_window = tk.BooleanVar(value=s["any_window"])
        port = tk.StringVar(value=str(s["port"]))
        hold = tk.StringVar(value=str(s["max_hold"]))

        ttk.Label(win, text="Push to talk key").grid(row=0, column=0, sticky="w")
        ptt = ttk.Button(win, text=key["ptt_label"], width=22)
        ptt.grid(row=0, column=1, pady=4)

        def captured(e):
            sides = {"Control_L": (0xA2, False, "Left Ctrl"), "Control_R": (0xA3, True, "Right Ctrl"),
                     "Shift_L": (0xA0, False, "Left Shift"), "Shift_R": (0xA1, False, "Right Shift"),
                     "Alt_L": (0xA4, False, "Left Alt"), "Alt_R": (0xA5, True, "Right Alt")}
            vk, ext, label = sides.get(e.keysym, (e.keycode, bool(e.state & 0x40000), e.keysym))
            if label in ("Next", "Prior"):
                name = "PgDn" if label == "Next" else "PgUp"
                label = name if ext else "Num " + name
            key.update(ptt_vk=vk, ptt_ext=ext, ptt_label=label)
            ptt.config(text=label)
            win.unbind("<KeyPress>")
            return "break"

        def capture():
            ptt.config(text="Press a key now...")
            win.focus_set()
            win.bind("<KeyPress>", captured)

        ptt.config(command=capture)
        for row, (title, var) in enumerate((("Send keys to program", app), ("Port", port),
                                            ("Release held PTT after (seconds)", hold)), 1):
            ttk.Label(win, text=title).grid(row=row, column=0, sticky="w", padx=(0, 12))
            if var is app:
                box = ttk.Combobox(win, textvariable=var, values=("crc", "vice"), width=22)
            else:
                box = ttk.Entry(win, textvariable=var, width=25)
            box.grid(row=row, column=1, pady=4)
        ttk.Checkbutton(win, text="Type into any window (less safe)", variable=any_window).grid(
            row=4, column=0, columnspan=2, sticky="w", pady=4)

        def new_pin():
            if messagebox.askyesno("New PIN", "Make a new PIN? The iPad will have to enter it again.",
                                   parent=win):
                try:
                    os.remove(PIN_PATH)
                except OSError:
                    pass
                start()

        def save():
            try:
                p, h = int(port.get()), int(hold.get())
                if not (1024 <= p <= 65535 and 5 <= h <= 600) or not app.get().strip():
                    raise ValueError
            except ValueError:
                messagebox.showerror("Settings", "Port must be 1024 to 65535, seconds 5 to 600, "
                                     "and the program name cannot be empty.", parent=win)
                return
            s.update(key, app=app.get().strip(), any_window=any_window.get(), port=p, max_hold=h)
            try:
                with open(SETTINGS_PATH, "w") as f:
                    json.dump(s, f)
            except OSError as e:
                messagebox.showwarning("Settings", "Could not save: %s" % e, parent=win)
            win.destroy()
            start()

        ttk.Button(win, text="New PIN", command=new_pin).grid(row=5, column=0, sticky="w", pady=(10, 0))
        ttk.Button(win, text="Save", command=save).grid(row=5, column=1, sticky="e", pady=(10, 0))

    ttk.Button(main, text="Settings", command=settings).grid(row=6, column=0, sticky="w", pady=(10, 0))

    def close():
        engine.stop()
        root.destroy()

    root.protocol("WM_DELETE_WINDOW", close)
    start()
    root.mainloop()


if __name__ == "__main__":
    if len(sys.argv) > 1:
        sys.exit(main())     # old command line options still work
    run_app()
