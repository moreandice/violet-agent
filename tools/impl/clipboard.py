"""剪贴板工具：clipboard_reader（L1）/ clipboard_writer（L2，告知）。

为什么这样分级（面试可讲）：
- 读剪贴板没有副作用，属于 L1，直接执行；
- 写剪贴板会覆盖用户原来的内容，属于 L2「可撤销写」：不需要 L3 那样的模态确认，
  但 Agent 循环会在执行前通过 ``on_notice`` 发一条告知；用户看到后可以重新复制覆盖回来。
- 真正碰 Windows API 的代码全部收在 ``WindowsClipboardBackend`` 里，工具只依赖
  ``read_text() / write_text()`` 两个方法。单测注入内存假后端，不碰用户真实剪贴板。

Windows 实现用 ctypes 直接调 Win32（user32 / kernel32），不引入 pyperclip 等额外依赖：
    OpenClipboard → GetClipboardData(CF_UNICODETEXT) / EmptyClipboard + SetClipboardData
剪贴板同一时刻只能被一个进程打开，所以 OpenClipboard 失败时会短暂重试；
所有错误统一转成 ``ClipboardError``，由 ``run()`` 返回带人话的 ``ToolResult(ok=False)``。
"""

from __future__ import annotations

import ctypes
import sys
import time
from typing import Protocol

from pydantic import BaseModel, Field, field_validator

from tools.base import BaseTool, ToolResult, clip

_MAX_READ_CHARS = 6000
_MAX_WRITE_CHARS = 100_000

_CF_UNICODETEXT = 13
_GMEM_MOVEABLE = 0x0002
_OPEN_RETRIES = 5
_OPEN_RETRY_DELAY = 0.05


class ClipboardError(RuntimeError):
    """可预期的剪贴板错误；消息会原样回给模型/用户。"""


class ClipboardBackend(Protocol):
    """剪贴板后端协议：工具只依赖这两个方法，测试可注入内存实现。"""

    def read_text(self) -> str: ...

    def write_text(self, text: str) -> None: ...


def _to_lf(text: str) -> str:
    """Windows 剪贴板文本通常是 CRLF；工具内部统一成 LF，方便模型和后续处理。"""
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _to_crlf(text: str) -> str:
    """写回 Windows 剪贴板前恢复成 CRLF（记事本/Office 等更认这个格式）。"""
    return _to_lf(text).replace("\n", "\r\n")


class WindowsClipboardBackend:
    """Win32 剪贴板的纯文本读写实现（零第三方依赖，可在工作线程调用）。"""

    def __init__(self) -> None:
        if sys.platform != "win32":
            raise ClipboardError("剪贴板工具目前只支持 Windows。")
        try:
            self._user32 = ctypes.WinDLL("user32", use_last_error=True)
            self._kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        except (AttributeError, OSError) as err:
            raise ClipboardError(f"无法加载 Windows 剪贴板接口：{err}") from err
        self._bind_signatures()

    def _bind_signatures(self) -> None:
        """显式声明 ctypes 参数/返回类型；64 位下不写 argtypes 容易把句柄截断。"""
        u, k = self._user32, self._kernel32
        u.OpenClipboard.argtypes = [ctypes.c_void_p]
        u.OpenClipboard.restype = ctypes.c_int
        u.CloseClipboard.argtypes = []
        u.CloseClipboard.restype = ctypes.c_int
        u.EmptyClipboard.argtypes = []
        u.EmptyClipboard.restype = ctypes.c_int
        u.IsClipboardFormatAvailable.argtypes = [ctypes.c_uint]
        u.IsClipboardFormatAvailable.restype = ctypes.c_int
        u.GetClipboardData.argtypes = [ctypes.c_uint]
        u.GetClipboardData.restype = ctypes.c_void_p
        u.SetClipboardData.argtypes = [ctypes.c_uint, ctypes.c_void_p]
        u.SetClipboardData.restype = ctypes.c_void_p

        k.GlobalAlloc.argtypes = [ctypes.c_uint, ctypes.c_size_t]
        k.GlobalAlloc.restype = ctypes.c_void_p
        k.GlobalLock.argtypes = [ctypes.c_void_p]
        k.GlobalLock.restype = ctypes.c_void_p
        k.GlobalUnlock.argtypes = [ctypes.c_void_p]
        k.GlobalUnlock.restype = ctypes.c_int
        k.GlobalFree.argtypes = [ctypes.c_void_p]
        k.GlobalFree.restype = ctypes.c_void_p

    def _open(self) -> None:
        last_error = 0
        for attempt in range(_OPEN_RETRIES):
            if self._user32.OpenClipboard(None):
                return
            last_error = ctypes.get_last_error()
            if attempt + 1 < _OPEN_RETRIES:
                time.sleep(_OPEN_RETRY_DELAY)
        raise ClipboardError(
            f"剪贴板正被其他程序占用，打开失败（Windows 错误码 {last_error}）。请稍后重试。"
        )

    def read_text(self) -> str:
        self._open()
        try:
            if not self._user32.IsClipboardFormatAvailable(_CF_UNICODETEXT):
                return ""
            handle = self._user32.GetClipboardData(_CF_UNICODETEXT)
            if not handle:
                raise ClipboardError(
                    f"读取剪贴板失败（Windows 错误码 {ctypes.get_last_error()}）。请稍后重试。"
                )
            ptr = self._kernel32.GlobalLock(handle)
            if not ptr:
                raise ClipboardError(
                    f"锁定剪贴板内容失败（Windows 错误码 {ctypes.get_last_error()}）。请稍后重试。"
                )
            try:
                raw = ctypes.wstring_at(ptr)
            finally:
                self._kernel32.GlobalUnlock(handle)
            return _to_lf(raw)
        finally:
            self._user32.CloseClipboard()

    def write_text(self, text: str) -> None:
        # 先把内存块准备好，再打开剪贴板：这样分配失败不会先把用户原内容清空
        payload = (_to_crlf(text) + "\x00").encode("utf-16-le")
        handle = self._kernel32.GlobalAlloc(_GMEM_MOVEABLE, len(payload))
        if not handle:
            raise ClipboardError(
                f"为剪贴板分配内存失败（Windows 错误码 {ctypes.get_last_error()}）。"
            )
        try:
            ptr = self._kernel32.GlobalLock(handle)
            if not ptr:
                raise ClipboardError(
                    f"锁定剪贴板内存失败（Windows 错误码 {ctypes.get_last_error()}）。"
                )
            try:
                ctypes.memmove(ptr, payload, len(payload))
            finally:
                self._kernel32.GlobalUnlock(handle)

            self._open()
            try:
                if not self._user32.EmptyClipboard():
                    raise ClipboardError(
                        f"清空剪贴板失败（Windows 错误码 {ctypes.get_last_error()}）。"
                    )
                if not self._user32.SetClipboardData(_CF_UNICODETEXT, handle):
                    raise ClipboardError(
                        f"写入剪贴板失败（Windows 错误码 {ctypes.get_last_error()}）。"
                    )
                # SetClipboardData 成功后内存所有权归系统，不能再 GlobalFree
                handle = 0
            finally:
                self._user32.CloseClipboard()
        finally:
            if handle:
                self._kernel32.GlobalFree(handle)


class _ClipboardTool(BaseTool):
    """公共部分：后端可注入；不传时第一次调用才创建真实 Windows 后端。"""

    def __init__(self, backend: ClipboardBackend | None = None) -> None:
        self._backend = backend

    def _get_backend(self) -> ClipboardBackend:
        if self._backend is None:
            self._backend = WindowsClipboardBackend()
        return self._backend


# ------------------------------------------------------------ 读（L1）


class ClipboardReaderArgs(BaseModel):
    """无参数工具：模型调用时传 {}。"""


class ClipboardReaderTool(_ClipboardTool):
    name = "clipboard_reader"
    description = (
        "读取系统剪贴板里当前的纯文本内容。"
        "当用户说“看看我剪贴板里是什么 / 把我刚复制的内容整理一下 / 总结剪贴板里的文字”时使用。"
        "限制：只能读纯文本（图片、文件列表等非文本格式读不到）；"
        f"最多返回 {_MAX_READ_CHARS} 字，超长会头尾截断；只读，无需确认。"
    )
    args_schema = ClipboardReaderArgs
    permission = "L1"
    timeout = 5.0

    def run(self) -> ToolResult:
        try:
            text = self._get_backend().read_text()
        except ClipboardError as err:
            return ToolResult(False, error=str(err))

        if not text:
            return ToolResult(
                True,
                output="剪贴板里当前没有纯文本内容（可能是空的，或只包含图片/文件等非文本格式）。",
            )

        header = f"剪贴板纯文本（共 {len(text)} 字）："
        if len(text) > _MAX_READ_CHARS:
            header += f"\n（超过 {_MAX_READ_CHARS} 字，以下是头尾节选）"
        return ToolResult(True, output=f"{header}\n{clip(text, _MAX_READ_CHARS)}")


# ------------------------------------------------------------ 写（L2）


class ClipboardWriterArgs(BaseModel):
    text: str = Field(
        min_length=1,
        max_length=_MAX_WRITE_CHARS,
        description="要写入剪贴板的纯文本。会覆盖剪贴板原有内容。",
    )

    @field_validator("text")
    @classmethod
    def _must_not_be_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("text 不能只有空白字符")
        return value


class ClipboardWriterTool(_ClipboardTool):
    name = "clipboard_writer"
    description = (
        "把指定纯文本写入系统剪贴板（会覆盖剪贴板原有内容）。"
        "当用户说“复制到剪贴板 / 帮我拷贝这段文字 / 把结果放到剪贴板”时使用。"
        f"限制：只支持纯文本；单次最多 {_MAX_WRITE_CHARS} 字；"
        "这是 L2 可撤销写操作，执行前系统会告知用户。"
    )
    args_schema = ClipboardWriterArgs
    permission = "L2"
    timeout = 5.0

    def run(self, text: str) -> ToolResult:
        try:
            self._get_backend().write_text(text)
        except ClipboardError as err:
            return ToolResult(False, error=str(err))

        preview = " ".join(text.split())
        if len(preview) > 80:
            preview = preview[:80] + "…"
        return ToolResult(
            True,
            output=f"已写入剪贴板（{len(text)} 字，覆盖了原有内容）：{preview}",
        )


__all__ = [
    "ClipboardBackend",
    "ClipboardError",
    "WindowsClipboardBackend",
    "ClipboardReaderArgs",
    "ClipboardReaderTool",
    "ClipboardWriterArgs",
    "ClipboardWriterTool",
]
