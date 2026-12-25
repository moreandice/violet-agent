"""Windows 全局热键（M4-1）：不依赖第三方库，ctypes 调 Win32 ``RegisterHotKey``。

为什么不是 ``keyboard`` / 纯 Qt ``QShortcut``：
- Qt 的快捷键只在助手窗口有焦点时生效；用户正在看报错窗口时按热键，焦点不在助手这边；
- ``keyboard`` 需要装包、常需管理员权限、容易和杀软/其它键盘钩子打架；
- Win32 ``RegisterHotKey`` 由系统把组合键送到本线程的消息队列，应用不需要在前台、也不需要键盘钩子。

线程模型（面试常问）
--------------------
``RegisterHotKey`` 注册的热键属于**调用它的线程**，``GetMessageW`` 也要在同一个线程收 ``WM_HOTKEY``；
因此这里用一个小后台线程做「注册 → 阻塞消息循环 → 注销」，收到热键后只发一个 Qt 信号。
``GlobalHotkey`` 这个 QObject 仍在主线程，主线程槽（例如截图）由 Qt 排队回到 GUI 线程执行，
后台线程绝不直接碰 QWidget / QScreen。

本模块目前只支持 Windows；其它平台 ``start()`` 返回可读的失败原因，调用方降级为“无热键”而不崩。
"""

from __future__ import annotations

import ctypes
import re
import sys
import threading
from ctypes import wintypes
from typing import Any

from PyQt6.QtCore import QObject, pyqtSignal

from core.logging_setup import logger

__all__ = [
    "HotkeyError",
    "GlobalHotkey",
    "parse_hotkey",
    "MOD_ALT",
    "MOD_CONTROL",
    "MOD_SHIFT",
    "MOD_WIN",
    "MOD_NOREPEAT",
]

# RegisterHotKey 的修饰键位（WinUser.h）
MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_WIN = 0x0008
MOD_NOREPEAT = 0x4000  # 按住不放时不连续触发；Win7+

WM_HOTKEY = 0x0312
WM_QUIT = 0x0012
HOTKEY_ID = 0xB001  # 一个线程内唯一即可；固定值方便排查

_MODIFIERS = {
    "ctrl": MOD_CONTROL,
    "control": MOD_CONTROL,
    "alt": MOD_ALT,
    "shift": MOD_SHIFT,
    "win": MOD_WIN,
    "windows": MOD_WIN,
    "meta": MOD_WIN,
}


class HotkeyError(ValueError):
    """热键写法不合法。消息是给用户看的，会写进侧栏日志。"""


def _key_to_vk(key: str) -> int:
    """把 ctrl+alt+s 里的普通键转成 Win32 虚拟键码。只支持字母/数字/F1-F24。"""
    if len(key) == 1 and key.isascii() and key.isalnum():
        # Windows 虚拟键码：A-Z 就是 ord(大写)，0-9 就是 ord(数字)
        return ord(key.upper())
    matched = re.fullmatch(r"f([1-9]|1[0-9]|2[0-4])", key)
    if matched:
        return 0x70 + int(matched.group(1)) - 1  # VK_F1 = 0x70
    raise HotkeyError(
        f"不支持的按键 {key!r}：只支持一个字母、数字或 F1-F24（例如 ctrl+alt+s、ctrl+shift+F8）。"
    )


def parse_hotkey(spec: str) -> tuple[int, int]:
    """解析 ``ctrl+alt+s`` → ``(modifier_mask, virtual_key)``；不合法抛 ``HotkeyError``。

    要求至少一个修饰键 + 恰好一个普通键。强制修饰键是为了不把裸字母注册成全局热键，
    否则会在任何程序里抢走按键。
    """
    if not isinstance(spec, str) or not spec.strip():
        raise HotkeyError("热键不能为空，应写成 ctrl+alt+s 这种形式。")
    parts = [part.strip().lower() for part in spec.split("+")]
    if any(not part for part in parts):
        raise HotkeyError(f"热键写法不合法：{spec!r}（多写或少写了 +？示例：ctrl+alt+s）。")

    modifiers = 0
    seen_modifiers: set[int] = set()
    key: str | None = None
    for part in parts:
        modifier = _MODIFIERS.get(part)
        if modifier is not None:
            if modifier in seen_modifiers:
                raise HotkeyError(f"热键里修饰键重复了：{spec!r}。")
            seen_modifiers.add(modifier)
            modifiers |= modifier
            continue
        if key is not None:
            raise HotkeyError(f"热键只能有一个普通按键：{spec!r}（例如 ctrl+alt+s）。")
        key = part

    if modifiers == 0:
        raise HotkeyError(f"热键至少需要一个修饰键（ctrl / alt / shift / win）：{spec!r}。")
    if key is None:
        raise HotkeyError(f"热键缺少最后的普通按键：{spec!r}（例如 ctrl+alt+s）。")
    # MOD_NOREPEAT：按住热键不放时只触发一次，避免连拍几十张截图
    return modifiers | MOD_NOREPEAT, _key_to_vk(key)


def _registration_error_message(spec: str, code: int) -> str:
    """把 GetLastError 翻成人话；1409 是最常见的“被别的程序占了”。"""
    if code == 1409:  # ERROR_HOTKEY_ALREADY_REGISTERED
        return f"全局热键 {spec} 已被其它程序占用：请在 config.env 换一个 SCREENSHOT_HOTKEY。"
    if code == 1400:  # ERROR_INVALID_WINDOW_HANDLE，极少见
        return f"注册全局热键 {spec} 失败：窗口句柄无效（错误码 {code}）。"
    return f"注册全局热键 {spec} 失败（Windows 错误码 {code}）。"


def _platform_supported() -> bool:
    return sys.platform == "win32"


def _win32_modules() -> tuple[Any, Any]:
    """单独抽出便于离线测试注入假模块；正常运行时是 Windows 的 user32 / kernel32。"""
    return (
        ctypes.WinDLL("user32", use_last_error=True),
        ctypes.WinDLL("kernel32", use_last_error=True),
    )


class GlobalHotkey(QObject):
    """系统级热键 → ``activated`` Qt 信号。

    用法::

        hotkey = GlobalHotkey("ctrl+alt+s", parent=window)
        hotkey.activated.connect(window.trigger_screenshot)  # 主线程槽
        ok, reason = hotkey.start()
        ...
        hotkey.stop()  # 窗口关闭时调用，后台线程会注销并退出
    """

    activated = pyqtSignal()

    def __init__(self, spec: str = "ctrl+alt+s", parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.spec = str(spec or "").strip()
        self._thread: threading.Thread | None = None
        self._thread_id: int | None = None
        self._registered = False
        self._ready = threading.Event()
        self._registration_error = ""
        self._lock = threading.Lock()

    def start(self) -> tuple[bool, str]:
        """启动后台消息线程并等待注册结果；返回 ``(是否成功, 给人看的原因)``。"""
        try:
            modifiers, virtual_key = parse_hotkey(self.spec)
        except HotkeyError as err:
            return False, str(err)
        if not _platform_supported():
            return False, "全局截图热键目前只支持 Windows（当前不是 win32 平台），可手动调用 trigger_screenshot()。"

        with self._lock:
            if self._thread is not None and self._thread.is_alive() and self._registered:
                return True, ""
            self._ready.clear()
            self._registration_error = ""
            self._registered = False
            self._thread_id = None
            thread = threading.Thread(
                target=self._run,
                args=(modifiers, virtual_key),
                name="global-hotkey",
                daemon=True,
            )
            self._thread = thread
            thread.start()

        # RegisterHotKey 是本地 API，正常几毫秒返回；2 秒还没结果只能是系统异常，不能让 UI 卡死
        if not self._ready.wait(timeout=2.0):
            return False, f"注册全局热键 {self.spec} 超时：请关闭占用热键的程序，或在 config.env 换一个组合键。"
        if self._registration_error:
            thread.join(timeout=0.5)
            return False, self._registration_error
        return True, ""

    def _run(self, modifiers: int, virtual_key: int) -> None:
        """后台线程主体：注册 → GetMessageW 循环 → 收到热键发信号 → 退出时注销。"""
        user32, kernel32 = _win32_modules()
        kernel32.GetCurrentThreadId.restype = wintypes.DWORD
        self._thread_id = int(kernel32.GetCurrentThreadId())

        register = user32.RegisterHotKey
        register.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT]
        register.restype = wintypes.BOOL

        # 传 hwnd=None 时，热键消息投递到本线程的消息队列，所以下面必须在本线程 GetMessageW
        if not register(None, HOTKEY_ID, modifiers, virtual_key):
            code = int(ctypes.get_last_error())
            self._registration_error = _registration_error_message(self.spec, code)
            self._ready.set()
            return

        self._registered = True
        self._ready.set()

        get_message = user32.GetMessageW
        get_message.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
        get_message.restype = ctypes.c_int  # 必须保留 -1：GetMessageW 用 -1 表示错误，0 表示 WM_QUIT

        msg = wintypes.MSG()
        try:
            while True:
                result = get_message(ctypes.byref(msg), None, 0, 0)
                if result == 0:  # 收到 WM_QUIT
                    break
                if result == -1:
                    code = int(ctypes.get_last_error())
                    logger.warning(f"[hotkey] GetMessageW 出错（错误码 {code}），热键循环退出")
                    break
                if int(msg.message) == WM_HOTKEY and int(msg.wParam) == HOTKEY_ID:
                    # 信号从后台线程 emit；Qt 的 AutoConnection 会把主线程接收者的槽排队到 GUI 线程
                    self.activated.emit()
        finally:
            unregister = user32.UnregisterHotKey
            unregister.argtypes = [wintypes.HWND, ctypes.c_int]
            unregister.restype = wintypes.BOOL
            try:
                unregister(None, HOTKEY_ID)
            finally:
                self._registered = False

    def stop(self, timeout: float = 2.0) -> None:
        """注销热键并结束消息线程；可重复调用，窗口关闭时用。"""
        with self._lock:
            thread = self._thread
            thread_id = self._thread_id
        if thread is None or not thread.is_alive():
            return
        if thread_id is not None:
            try:
                user32, _ = _win32_modules()
                post = user32.PostThreadMessageW
                post.argtypes = [wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
                post.restype = wintypes.BOOL
                # PostThreadMessageW 投一个 WM_QUIT，让阻塞的 GetMessageW 返回 0，线程自己注销热键后退出
                post(int(thread_id), WM_QUIT, 0, 0)
            except Exception as err:  # 进程退出阶段的极端情况：只记日志，不阻止窗口关闭
                logger.warning(f"[hotkey] 发送 WM_QUIT 失败：{err}")
        thread.join(timeout=timeout)
        if thread.is_alive():
            logger.warning(f"[hotkey] 后台线程未在 {timeout:.1f}s 内退出")
        with self._lock:
            if self._thread is thread and not thread.is_alive():
                self._thread = None
                self._thread_id = None

    @property
    def is_registered(self) -> bool:
        return self._registered
