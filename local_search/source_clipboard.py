"""Clipboard formatting for source links."""
import ctypes
import os
from html import escape


def html_payload(link):
    fragment = f'<a href="{escape(link.url, quote=True)}">{escape(link.label)}</a>'.encode()
    prefix = b"<html><body><!--StartFragment-->"
    suffix = b"<!--EndFragment--></body></html>"
    template = (
        "Version:1.0\r\nStartHTML:{:010d}\r\nEndHTML:{:010d}\r\n"
        "StartFragment:{:010d}\r\nEndFragment:{:010d}\r\n"
    )
    start = len(template.format(0, 0, 0, 0))
    begin = start + len(prefix)
    end = begin + len(fragment)
    return template.format(start, end + len(suffix), begin, end).encode() + prefix + fragment + suffix


def copy_to_clipboard(root, link):
    plain = f"{link.label} — {link.url}"
    if os.name != "nt":
        root.clipboard_clear()
        root.clipboard_append(plain)
        return

    from ctypes import wintypes

    user = ctypes.windll.user32
    kernel = ctypes.windll.kernel32
    user.OpenClipboard.argtypes = [wintypes.HWND]
    user.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    user.SetClipboardData.restype = wintypes.HANDLE
    kernel.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    kernel.GlobalAlloc.restype = wintypes.HGLOBAL
    kernel.GlobalLock.argtypes = [wintypes.HGLOBAL]
    kernel.GlobalLock.restype = ctypes.c_void_p
    kernel.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    kernel.GlobalFree.argtypes = [wintypes.HGLOBAL]
    kernel.GlobalFree.restype = wintypes.HGLOBAL

    html_format = user.RegisterClipboardFormatW("HTML Format")
    window = int(root.wm_frame(), 0)
    if not user.OpenClipboard(window):
        root.clipboard_clear()
        root.clipboard_append(plain)
        return
    try:
        if not user.EmptyClipboard():
            raise OSError("Could not clear the Windows clipboard")
        formats = [(13, plain.encode("utf-16-le") + b"\0\0")]
        if html_format:
            formats.append((html_format, html_payload(link) + b"\0"))
        for fmt, data in formats:
            handle = kernel.GlobalAlloc(2, len(data))
            if not handle:
                raise MemoryError("Could not allocate clipboard data")
            try:
                address = kernel.GlobalLock(handle)
                if not address:
                    raise OSError("Could not access clipboard data")
                try:
                    ctypes.memmove(address, data, len(data))
                finally:
                    kernel.GlobalUnlock(handle)
                if not user.SetClipboardData(fmt, handle):
                    raise OSError("Could not write clipboard data")
                handle = None  # Windows owns the allocation after a successful write.
            finally:
                if handle:
                    kernel.GlobalFree(handle)
    finally:
        user.CloseClipboard()
