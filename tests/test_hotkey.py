"""Windows 全局热键：解析、失败降级、后台消息线程与信号发射。"""

from __future__ import annotations

import ctypes
import threading
from ctypes import wintypes

import pytest
from PyQt6.QtCore import Qt

import ui.hotkey as hotkey_mod
from ui.hotkey import (
    MOD_ALT,
    MOD_CONTROL,
    MOD_NOREPEAT,
    MOD_SHIFT,
    MOD_WIN,
    GlobalHotkey,
    HotkeyError,
    parse_hotkey,
)


@pytest.mark.parametrize(
    ("spec", "expected_mods", "expected_vk"),
    [
        ("ctrl+alt+s", MOD_CONTROL | MOD_ALT, ord("S")),
        ("Shift + Ctrl + F8", MOD_SHIFT | MOD_CONTROL, 0x77),
        ("win+alt+0", MOD_WIN | MOD_ALT, ord("0")),
        ("control+shift+f24", MOD_CONTROL | MOD_SHIFT, 0x87),
    ],
)
def test_parse_hotkey(spec, expected_mods, expected_vk):
    modifiers, vk = parse_hotkey(spec)
    assert modifiers == expected_mods | MOD_NOREPEAT
    assert vk == expected_vk


@pytest.mark.parametrize(
    ("spec", "needle"),
    [
        ("", "不能为空"),
        ("ctrl+", "写法不合法"),
        ("s", "至少需要一个修饰键"),
        ("ctrl+alt", "缺少最后的普通按键"),
        ("ctrl+s+x", "只能有一个普通按键"),
        ("ctrl+alt+ctrl+s", "重复"),
        ("ctrl+alt+space", "不支持的按键"),
    ],
)
def test_parse_hotkey_errors_are_readable(spec, needle):
    with pytest.raises(HotkeyError, match=needle):
        parse_hotkey(spec)


def test_start_degrades_cleanly_on_non_windows(monkeypatch):
    monkeypatch.setattr(hotkey_mod, "_platform_supported", lambda: False)
    hotkey = GlobalHotkey("ctrl+alt+s")
    ok, reason = hotkey.start()
    assert ok is False
    assert "只支持 Windows" in reason


class _FakeFunc:
    def __init__(self, fn):
        self.fn = fn
        self.argtypes = None
        self.restype = None

    def __call__(self, *args):
        return self.fn(*args)


class _FakeKernel32:
    def __init__(self):
        self.GetCurrentThreadId = _FakeFunc(lambda: 4321)


class _FakeUser32:
    def __init__(self, register_ok: bool = True):
        self.register_ok = register_ok
        self.register_calls: list[tuple] = []
        self.unregister_calls: list[tuple] = []
        self.posted: list[tuple] = []
        self.message_sent = False
        self.stop_gate = threading.Event()
        self.RegisterHotKey = _FakeFunc(self._register)
        self.UnregisterHotKey = _FakeFunc(self._unregister)
        self.GetMessageW = _FakeFunc(self._get_message)
        self.PostThreadMessageW = _FakeFunc(self._post)

    def _register(self, hwnd, hotkey_id, modifiers, vk):
        self.register_calls.append((hwnd, hotkey_id, modifiers, vk))
        return 1 if self.register_ok else 0

    def _unregister(self, hwnd, hotkey_id):
        self.unregister_calls.append((hwnd, hotkey_id))
        return 1

    def _get_message(self, ptr, hwnd, low, high):
        message = ctypes.cast(ptr, ctypes.POINTER(wintypes.MSG)).contents
        if not self.message_sent:
            self.message_sent = True
            message.message = hotkey_mod.WM_HOTKEY
            message.wParam = hotkey_mod.HOTKEY_ID
            return 1
        self.stop_gate.wait(2.0)
        return 0

    def _post(self, thread_id, message, wparam, lparam):
        self.posted.append((thread_id, message, wparam, lparam))
        if message == hotkey_mod.WM_QUIT:
            self.stop_gate.set()
        return 1


def test_global_hotkey_runs_message_loop_emits_and_unregisters(monkeypatch):
    user32 = _FakeUser32()
    kernel32 = _FakeKernel32()
    monkeypatch.setattr(hotkey_mod, "_platform_supported", lambda: True)
    monkeypatch.setattr(hotkey_mod, "_win32_modules", lambda: (user32, kernel32))
    hotkey = GlobalHotkey("ctrl+alt+s")
    fired = threading.Event()
    hotkey.activated.connect(lambda: fired.set(), Qt.ConnectionType.DirectConnection)

    ok, reason = hotkey.start()
    assert ok is True and reason == ""
    assert fired.wait(2.0)
    assert user32.register_calls == [(None, hotkey_mod.HOTKEY_ID, MOD_CONTROL | MOD_ALT | MOD_NOREPEAT, ord("S"))]

    hotkey.stop()
    assert user32.posted == [(4321, hotkey_mod.WM_QUIT, 0, 0)]
    assert user32.unregister_calls == [(None, hotkey_mod.HOTKEY_ID)]
    assert hotkey.is_registered is False


def test_global_hotkey_reports_conflict_without_raising(monkeypatch):
    user32 = _FakeUser32(register_ok=False)
    kernel32 = _FakeKernel32()
    monkeypatch.setattr(hotkey_mod, "_platform_supported", lambda: True)
    monkeypatch.setattr(hotkey_mod, "_win32_modules", lambda: (user32, kernel32))
    monkeypatch.setattr(hotkey_mod.ctypes, "get_last_error", lambda: 1409)

    ok, reason = GlobalHotkey("ctrl+alt+s").start()

    assert ok is False
    assert "已被其它程序占用" in reason
    assert "SCREENSHOT_HOTKEY" in reason
