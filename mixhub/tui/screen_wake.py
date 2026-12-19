#!/usr/bin/env python3
"""`mixhub.tui.screen_wake`: Repaint the outer terminal once the Mac's screen is back (display on and unlocked).

Terminal.app on macOS 26 can come back from display sleep / the lock screen with most rows unpainted. tmux
believes they are on screen, so only rows that change later reappear. One forced full repaint fixes it.
"""
from __future__ import annotations

import ctypes
import sys
import time

_CG = "/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics"
_CF = "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation"
_libs = None


def _load():
    global _libs
    if _libs is None:
        _libs = False
        if sys.platform == "darwin":
            try:
                cg = ctypes.cdll.LoadLibrary(_CG)
                cf = ctypes.cdll.LoadLibrary(_CF)
                cg.CGMainDisplayID.restype = ctypes.c_uint32
                cg.CGDisplayIsAsleep.argtypes = [ctypes.c_uint32]
                cg.CGDisplayIsAsleep.restype = ctypes.c_bool
                cg.CGSessionCopyCurrentDictionary.restype = ctypes.c_void_p
                cf.CFStringCreateWithCString.restype = ctypes.c_void_p
                cf.CFStringCreateWithCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32]
                cf.CFDictionaryGetValue.restype = ctypes.c_void_p
                cf.CFDictionaryGetValue.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
                cf.CFBooleanGetValue.restype = ctypes.c_bool
                cf.CFBooleanGetValue.argtypes = [ctypes.c_void_p]
                cf.CFRelease.argtypes = [ctypes.c_void_p]
                locked_key = cf.CFStringCreateWithCString(None, b"CGSSessionScreenIsLocked", 0x08000100)
                if locked_key:
                    _libs = (cg, cf, locked_key)
            except (OSError, AttributeError):
                _libs = False
    return _libs


def screen_away() -> bool | None:
    """True while the main display sleeps or the screen is locked; None where it can't be read (not a Mac, ssh)."""
    libs = _load()
    if not libs:
        return None
    cg, cf, locked_key = libs
    try:
        if cg.CGDisplayIsAsleep(cg.CGMainDisplayID()):
            return True
        session = cg.CGSessionCopyCurrentDictionary()
        if not session:
            return None
        try:
            locked = cf.CFDictionaryGetValue(session, locked_key)
            return bool(locked) and bool(cf.CFBooleanGetValue(locked))
        finally:
            cf.CFRelease(session)
    except Exception:
        return None


class ScreenWakeRepaint:
    """Call `tick()` from the sidebar loop (it turns at least every 2 s); `repaint` runs shortly after the screen is back."""

    POLL_S = 2.0
    DELAYS_S = (1.0, 4.0)  # a second pass in case Terminal was still settling

    def __init__(self, repaint, away=screen_away, clock=time.monotonic):
        self._repaint = repaint
        self._away = away
        self._clock = clock
        self._was_away = False
        self._next_poll = 0.0
        self._due: list[float] = []

    def tick(self) -> bool:
        now = self._clock()
        if now >= self._next_poll:
            self._next_poll = now + self.POLL_S
            away = self._away()
            if away:
                self._was_away = True
                self._due = []
            elif away is False and self._was_away:
                self._was_away = False
                self._due = [now + d for d in self.DELAYS_S]
        if self._due and now >= self._due[0]:
            self._due.pop(0)
            self._repaint()
            return True
        return False
