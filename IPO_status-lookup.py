#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
IPO Status Lookup - interactive CLI for IPO allotment status on the
MUFG Intime India (formerly Link Intime) registrar site:
https://in.mpms.mufg.com/Initial_Offer/public-issues.html

Runs on Windows, Linux and Android (Termux) using ONLY the Python standard
library - no pip installs and no compiled packages.

    python IPO_status-lookup.py                  # uses dp_ids.json next to this file
    python IPO_status-lookup.py -f family.json   # use another accounts file
    python IPO_status-lookup.py --no-color       # plain output
    python IPO_status-lookup.py --ascii          # no unicode symbols

Keys:  Up/Down (or j/k) move  -  Space toggle  -  A select all/none
       Enter confirm  -  Esc/B back  -  Q quit  -  number keys jump
       N (or Space/Enter on "[+] Add New Member") add a member
       D (or Delete) delete the highlighted member - asks Y to confirm

Members can be added from inside the program: DP ID first (16 digits; NSDL
IN + 14 digits), then a name (blank = "Member 1", "Member 2", ...). They are
saved to the JSON immediately. A missing JSON file is created automatically.

Which DP IDs are ticked is remembered: when you start a check, each account's
tick state is saved as "selected": true/false in the JSON and used next time.
"""
from __future__ import annotations

import argparse
import base64
import gzip
import http.cookiejar
import json
import os
import re
import shutil
import socket
import sys
import textwrap
import threading
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path

VERSION = "1.0.0"
BASE_URL = "https://in.mpms.mufg.com/Initial_Offer/"
PAGE_URL = BASE_URL + "public-issues.html"
DEFAULT_ACCOUNTS_FILE = "dp_ids.json"

# The site encrypts the number returned by generateToken with AES-128-CBC,
# key = iv = this string (see encVal() in public-issues.html).
TOKEN_KEY = b"8080808080808080"

USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

IS_WINDOWS = os.name == "nt"


# =============================================================================
#  Terminal capabilities
# =============================================================================

def _enable_windows_vt() -> bool:
    """Turn on ANSI escape processing in the Windows console."""
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
        mode = wintypes.DWORD()
        if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return False
        ENABLE_VIRTUAL_TERMINAL_PROCESSING = 0x0004
        if mode.value & ENABLE_VIRTUAL_TERMINAL_PROCESSING:
            return True
        return bool(kernel32.SetConsoleMode(handle, mode.value | ENABLE_VIRTUAL_TERMINAL_PROCESSING))
    except Exception:
        return False


def _key_reader_available() -> bool:
    try:
        if IS_WINDOWS:
            import msvcrt  # noqa: F401
        else:
            import select  # noqa: F401
            import termios  # noqa: F401
            import tty  # noqa: F401
        return True
    except ImportError:
        return False


class Term:
    def __init__(self, no_color: bool = False, ascii_only: bool = False):
        for stream in (sys.stdout, sys.stderr):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
        self.tty_out = sys.stdout.isatty()
        self.tty_in = sys.stdin.isatty()
        vt_ok = _enable_windows_vt() if (IS_WINDOWS and self.tty_out) else True
        force = bool(os.environ.get("FORCE_COLOR"))
        self.ansi = self.tty_out and vt_ok and os.environ.get("TERM") != "dumb"
        self.color = (self.ansi or force) and not no_color and "NO_COLOR" not in os.environ
        enc = (getattr(sys.stdout, "encoding", "") or "").lower()
        self.unicode = ("utf" in enc) and not ascii_only and not os.environ.get("IPO_ASCII")
        self.interactive = self.ansi and self.tty_in and self.tty_out and _key_reader_available()


T: Term = None  # type: ignore[assignment]  # set in main()

PALETTE = {
    "accent": "38;5;39",    # sky blue
    "accent2": "38;5;213",  # pink
    "ok": "38;5;48",        # green
    "warn": "38;5;220",     # yellow
    "err": "38;5;203",      # red
    "gold": "38;5;214",     # orange-gold
    "white": "38;5;255",
    "dim": "38;5;250",
    "muted": "38;5;242",
    "bold": "1",
    "italic": "3",
    "on_ok": "48;5;22",
}

SYM_UNICODE = dict(
    ok="✔", no="✘", dot="●", star="★", arrow="❯", sep="·", ell="…", rupee="₹",
    warn="!", on="✔", h="─", v="│", tl="╭", tr="╮", bl="╰", br="╯",
    bar="█", bar_bg="░", spin="⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏", times="×", dash="—", gt="›",
    updown="↑↓", enter="⏎",
)
SYM_ASCII = dict(
    ok="+", no="x", dot="*", star="*", arrow=">", sep="|", ell="~", rupee="Rs.",
    warn="!", on="x", h="-", v="|", tl="+", tr="+", bl="+", br="+",
    bar="#", bar_bg=".", spin="|/-\\", times="x", dash="-", gt=">",
    updown="Up/Dn", enter="Enter",
)
SYM: dict = SYM_UNICODE

BANNER_ART = [
    "██╗██████╗  ██████╗ ",
    "██║██╔══██╗██╔═══██╗",
    "██║██████╔╝██║   ██║",
    "██║██╔═══╝ ██║   ██║",
    "██║██║     ╚██████╔╝",
    "╚═╝╚═╝      ╚═════╝ ",
]
BANNER_ART_ASCII = [
    " ___ ____   ___  ",
    "|_ _|  _ \\ / _ \\ ",
    " | || |_) | | | |",
    " | ||  __/| |_| |",
    "|___|_|    \\___/ ",
    "                 ",
]
BANNER_GRADIENT = ["38;5;213", "38;5;177", "38;5;141", "38;5;105", "38;5;69", "38;5;39"]


def st(text: str, *styles: str) -> str:
    """Wrap text in ANSI styles (no-op when colours are off)."""
    if not T.color or not styles or not text:
        return text
    codes = ";".join(PALETTE.get(s, s) for s in styles)
    return f"\x1b[{codes}m{text}\x1b[0m"


def seg(*parts) -> tuple[str, str]:
    """Build (plain, styled) from str or (text, *styles) parts - lets boxes pad correctly."""
    plain, styled = [], []
    for p in parts:
        if isinstance(p, str):
            plain.append(p)
            styled.append(p)
        else:
            plain.append(p[0])
            styled.append(st(p[0], *p[1:]))
    return "".join(plain), "".join(styled)


def term_size() -> tuple[int, int]:
    size = shutil.get_terminal_size((80, 24))
    return max(size.columns, 30), max(size.lines, 10)


def ui_width() -> int:
    cols, _ = term_size()
    return max(30, min(cols - 1, 78))


def clip(text: str, width: int) -> str:
    if width <= 0:
        return ""
    if len(text) <= width:
        return text
    return text[: max(0, width - len(SYM["ell"]))] + SYM["ell"]


def write(s: str) -> None:
    sys.stdout.write(s)
    sys.stdout.flush()


def hide_cursor() -> None:
    if T and T.ansi:
        write("\x1b[?25l")


def show_cursor() -> None:
    if T and T.ansi:
        write("\x1b[?25h")


def clear_screen() -> None:
    if T.ansi:
        write("\x1b[2J\x1b[H")


def set_title(title: str) -> None:
    if T.ansi:
        write(f"\x1b]0;{title}\x07")


def platform_name() -> str:
    if "TERMUX_VERSION" in os.environ or "com.termux" in os.environ.get("PREFIX", ""):
        return "Termux"
    if IS_WINDOWS:
        return "Windows"
    if sys.platform == "darwin":
        return "macOS"
    return "Linux"


def inr(amount: float) -> str:
    """Indian digit grouping: 1234567 -> Rs 12,34,567."""
    n = int(round(amount))
    digits = str(abs(n))
    if len(digits) > 3:
        head, tail = digits[:-3], digits[-3:]
        head = re.sub(r"(\d)(?=(\d{2})+$)", r"\1,", head)
        digits = f"{head},{tail}"
    return ("-" if n < 0 else "") + SYM["rupee"] + digits


def price_str(price: float) -> str:
    return SYM["rupee"] + (str(int(price)) if float(price).is_integer() else f"{price:g}")


# =============================================================================
#  Keyboard input (Windows: msvcrt, Linux/Termux: termios)
# =============================================================================

def _map_char(ch: str) -> str:
    if ch == "\x03":
        raise KeyboardInterrupt
    if ch in ("\r", "\n"):
        return "enter"
    if ch == " ":
        return "space"
    if ch == "\x1b":
        return "esc"
    if ch in ("\x7f", "\x08"):
        return "backspace"
    return ch.lower()


def _read_key_windows() -> str:
    import msvcrt

    ch = msvcrt.getwch()
    if ch in ("\x00", "\xe0"):
        code = msvcrt.getwch()
        return {"H": "up", "P": "down", "K": "left", "M": "right", "G": "home",
                "O": "end", "I": "pgup", "Q": "pgdn", "S": "del"}.get(code, "")
    return _map_char(ch)


def _read_key_posix() -> str:
    import select
    import termios
    import tty

    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    try:
        tty.setcbreak(fd)  # keeps Ctrl+C as SIGINT and normal output processing
        b = os.read(fd, 1)
        if b == b"\x1b":
            if not select.select([fd], [], [], 0.05)[0]:
                return "esc"
            intro = os.read(fd, 1)
            if intro not in (b"[", b"O"):
                return "esc"
            seq = b""
            while select.select([fd], [], [], 0.05)[0]:
                c = os.read(fd, 1)
                seq += c
                if intro == b"O" or 0x40 <= c[0] <= 0x7E:
                    break
            return {b"A": "up", b"B": "down", b"C": "right", b"D": "left",
                    b"H": "home", b"F": "end", b"1~": "home", b"4~": "end",
                    b"7~": "home", b"8~": "end", b"5~": "pgup", b"6~": "pgdn",
                    b"3~": "del"}.get(seq, "")
        if b and b[0] >= 0xC0:  # multi-byte UTF-8 character
            while select.select([fd], [], [], 0.01)[0]:
                b += os.read(fd, 1)
                try:
                    b.decode("utf-8")
                    break
                except UnicodeDecodeError:
                    continue
        return _map_char(b.decode("utf-8", errors="ignore"))
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)


def read_key() -> str:
    return _read_key_windows() if IS_WINDOWS else _read_key_posix()


# =============================================================================
#  Interactive widgets
# =============================================================================

class LiveBlock:
    """A block of lines that can be redrawn in place."""

    def __init__(self) -> None:
        self.height = 0

    def draw(self, lines: list[str]) -> None:
        buf = []
        if self.height:
            buf.append(f"\r\x1b[{self.height}A")
        buf.append("\x1b[J")
        buf.append("\n".join(lines) + "\n")
        write("".join(buf))
        self.height = len(lines)

    def clear(self) -> None:
        if self.height:
            write(f"\r\x1b[{self.height}A\x1b[J")
            self.height = 0


class Spinner:
    """Animated 'working...' line; silent when the output isn't a terminal."""

    def __init__(self, text: str, indent: int = 8) -> None:
        self.text = text
        self.indent = " " * indent
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def _run(self) -> None:
        frames = SYM["spin"]
        i = 0
        while not self._stop.is_set():
            frame = st(frames[i % len(frames)], "accent", "bold")
            write(f"\r{self.indent}{frame} {st(self.text, 'muted')}\x1b[K")
            i += 1
            self._stop.wait(0.08)

    def __enter__(self) -> "Spinner":
        if T.ansi:
            hide_cursor()
            self._thread = threading.Thread(target=self._run, daemon=True)
            self._thread.start()
        return self

    def __exit__(self, *exc) -> None:
        if self._thread:
            self._stop.set()
            self._thread.join()
            write("\r\x1b[K")
            show_cursor()


@dataclass
class Choice:
    label: str
    tag: str = ""
    tag_style: tuple = ("muted",)


def _footer_lines(pairs: list[tuple[str, str]], width: int) -> list[str]:
    """Key hints packed into as many lines as the screen width needs."""
    sep = f" {SYM['sep']} "
    lines, plain_len, cur = [], 0, []
    for key, text in pairs:
        item_len = len(key) + 1 + len(text)
        if cur and 2 + plain_len + len(sep) + item_len > width:
            lines.append("  " + st(sep, "muted").join(cur))
            plain_len, cur = 0, []
        plain_len += (len(sep) if cur else 0) + item_len
        cur.append(st(key, "white", "bold") + " " + st(text, "muted"))
    if cur:
        lines.append("  " + st(sep, "muted").join(cur))
    return lines


def _done_line(title: str, value: str) -> str:
    value = clip(value, ui_width() - len(title) - 5)
    return f" {st(SYM['ok'], 'ok', 'bold')} {st(title, 'bold')} {st(SYM['gt'], 'muted')} {st(value, 'accent')}"


def _jump(buffer: str, key: str, count: int) -> tuple[str, int | None]:
    """Number-key jumping; supports multi-digit numbers for long lists."""
    cand = buffer + key
    if cand.isdigit() and 1 <= int(cand) <= count:
        return (cand if int(cand) * 10 <= count else ""), int(cand) - 1
    if key.isdigit() and 1 <= int(key) <= count:
        return (key if int(key) * 10 <= count else ""), int(key) - 1
    return "", None


def select_one(title: str, choices: list[Choice], *, done_title: str = "",
               actions: dict | None = None, default: int = 0,
               footer: list | None = None) -> tuple[str, int | None]:
    """Arrow-key single choice. Returns ("select", index) or (action, None)."""
    actions = actions or {}
    if not T.interactive:
        return _select_one_plain(title, choices, actions)

    idx = max(0, min(default, len(choices) - 1))
    top, numbuf = 0, ""
    block = LiveBlock()
    hide_cursor()
    try:
        while True:
            cols, rows = term_size()
            width = min(cols - 1, 78)
            footer_lines = _footer_lines(footer or [(SYM["updown"], "move"), (SYM["enter"], "select")], width)
            visible = min(len(choices), max(1, rows - 3 - len(footer_lines)))
            if idx < top:
                top = idx
            elif idx >= top + visible:
                top = idx - visible + 1

            numw = len(str(len(choices)))
            tagw = max((len(c.tag) for c in choices), default=0)
            labw = max(6, width - 4 - numw - 1 - (tagw + 2 if tagw else 0))
            labw = min(labw, max(len(c.label) for c in choices) + 2)

            lines = [f" {st('?', 'accent', 'bold')} {st(clip(title, width - 3), 'bold')}"]
            for i in range(top, top + visible):
                c = choices[i]
                num = str(i + 1).rjust(numw)
                label = clip(c.label, labw).ljust(labw)
                if i == idx:
                    line = f"  {st(SYM['arrow'], 'accent', 'bold')} {st(num, 'accent')} {st(label, 'accent', 'bold')}"
                else:
                    line = f"    {st(num, 'muted')} {st(label, 'white')}"
                if tagw:
                    line += "  " + st(c.tag.ljust(tagw), *c.tag_style)
                lines.append(line)
            if len(choices) > visible:
                lines.append(st(f"    {SYM['updown']} {top + 1}-{top + visible} of {len(choices)}", "muted"))
            lines += footer_lines
            block.draw(lines)

            key = read_key()
            if key in ("up", "k"):
                idx = (idx - 1) % len(choices)
            elif key in ("down", "j"):
                idx = (idx + 1) % len(choices)
            elif key == "home":
                idx = 0
            elif key == "end":
                idx = len(choices) - 1
            elif key == "pgup":
                idx = max(0, idx - visible)
            elif key == "pgdn":
                idx = min(len(choices) - 1, idx + visible)
            elif key == "enter":
                block.draw([_done_line(done_title or title, choices[idx].label)])
                return "select", idx
            elif key in actions:
                block.clear()
                return actions[key], None
            elif key.isdigit():
                numbuf, jump = _jump(numbuf, key, len(choices))
                if jump is not None:
                    idx = jump
                continue
            numbuf = ""
    finally:
        show_cursor()


def select_many(title: str, items: list[Choice], *, done_title: str = "",
                preselected: list[bool] | None = None, add_label: str = "",
                allow_delete: bool = False, cursor: int = 0) -> tuple[str, object]:
    """Checkbox list, optionally ending in an "add" row.

    Returns ("select", [picked indices]), ("back", None), ("quit", None),
    ("add", [tick state of every item]) when the add row is activated, or
    ("delete", (index, [tick state of every item])) once a delete is confirmed.
    """
    chosen = list(preselected) if preselected is not None else [True] * len(items)
    if not T.interactive:
        return _select_many_plain(title, items, chosen, add_label, allow_delete)

    n_items = len(items)
    total = n_items + (1 if add_label else 0)
    if total == 0:
        return "back", None
    add_row = n_items if add_label else -1
    idx, top, numbuf, flash = max(0, min(cursor, total - 1)), 0, "", ""
    pending: int | None = None  # row waiting for delete confirmation
    pairs = [(SYM["updown"], "move"), ("Space", "toggle"), ("A", "all/none")]
    if add_label:
        pairs.append(("N", "add member"))
    if allow_delete and n_items:
        pairs.append(("D", "delete"))
    pairs += [(SYM["enter"], "start check"), ("Esc", "back"), ("Q", "quit")]
    block = LiveBlock()
    hide_cursor()
    try:
        while True:
            cols, rows = term_size()
            width = min(cols - 1, 78)
            footer_lines = _footer_lines(pairs, width)
            notice = 1 if (flash or pending is not None) else 0
            visible = min(total, max(1, rows - 3 - len(footer_lines) - notice))
            if idx < top:
                top = idx
            elif idx >= top + visible:
                top = idx - visible + 1

            count = sum(chosen)
            numw = len(str(max(n_items, 1)))
            tagw = max((len(c.tag) for c in items), default=0)
            show_tag = bool(tagw) and width - 4 - numw - 5 - (tagw + 2) >= 10
            labw = max(6, width - 4 - numw - 5 - (tagw + 2 if show_tag else 0))
            labw = min(labw, max([len(c.label) for c in items] + [len(add_label)]) + 2)

            head = f" {st('?', 'accent', 'bold')} {st(clip(title, width - 18), 'bold')}  "
            if n_items:
                head += st(f"{count}/{n_items} selected", "ok" if count else "err")
            else:
                head += st("no members yet", "warn")
            lines = [head]
            for i in range(top, top + visible):
                here = i == idx
                mark = st(SYM["arrow"], "accent", "bold") if here else " "
                if i == add_row:
                    line = f"  {mark} {' ' * numw} {st('[+]', 'ok', 'bold')} {st(add_label, 'ok', 'bold')}"
                    hint = f"  Space/{SYM['enter']} to add"
                    if here and 4 + numw + 5 + len(add_label) + len(hint) <= width:
                        line += st(hint, "muted")
                    lines.append(line)
                    continue
                c = items[i]
                num = str(i + 1).rjust(numw)
                box = st(f"[{SYM['on']}]", "ok", "bold") if chosen[i] else st("[ ]", "muted")
                label = clip(c.label, labw).ljust(labw)
                if i == pending:
                    line = f"  {st(SYM['no'], 'err', 'bold')} {st(num, 'err')} {box} {st(label, 'err', 'bold')}"
                elif here:
                    line = f"  {mark} {st(num, 'accent')} {box} {st(label, 'accent', 'bold')}"
                else:
                    line = f"  {mark} {st(num, 'muted')} {box} {st(label, 'white' if chosen[i] else 'muted')}"
                if show_tag:
                    line += "  " + st(c.tag.ljust(tagw), *c.tag_style)
                lines.append(line)
            if total > visible:
                lines.append(st(f"    {SYM['updown']} {top + 1}-{top + visible} of {total}", "muted"))
            if pending is not None:
                hint = "  Y = delete, any other key = cancel"
                ask = f"Delete {items[pending].label} ({items[pending].tag})?"
                if len(ask) + len(hint) > width - 2:
                    hint = "  Y/N"
                lines.append("  " + st(clip(ask, width - 2 - len(hint)), "err", "bold") + st(hint, "muted"))
            elif flash:
                lines.append("  " + st(clip(f"{SYM['warn']} {flash}", width - 2), "err", "bold"))
            lines += footer_lines
            block.draw(lines)
            flash = ""

            key = read_key()
            if pending is not None:  # answering "Delete ...?"
                target, pending = pending, None
                if key == "y":
                    block.clear()
                    return "delete", (target, chosen)
                continue
            on_add = idx == add_row
            if key in ("d", "del") and allow_delete and n_items and not on_add:
                pending = idx
                continue
            if key in ("up", "k"):
                idx = (idx - 1) % total
            elif key in ("down", "j"):
                idx = (idx + 1) % total
            elif key == "home":
                idx = 0
            elif key == "end":
                idx = total - 1
            elif key == "pgup":
                idx = max(0, idx - visible)
            elif key == "pgdn":
                idx = min(total - 1, idx + visible)
            elif (key in ("space", "enter") and on_add) or (add_label and key in ("n", "+")):
                block.clear()
                return "add", chosen
            elif key in ("space", "right", "left", "x"):
                if not on_add:
                    chosen[idx] = not chosen[idx]
            elif key == "a" and n_items:
                state = not all(chosen)
                chosen = [state] * n_items
            elif key == "enter":
                picked = [i for i, on in enumerate(chosen) if on]
                if not picked:
                    flash = ("Add a member first" if not n_items else
                             "Select at least one account (Space to toggle, A for all)")
                    continue
                block.draw([_done_line(done_title or title, f"{len(picked)} of {n_items} selected")])
                return "select", picked
            elif key in ("esc", "b", "backspace"):
                block.clear()
                return "back", None
            elif key == "q":
                block.clear()
                return "quit", None
            elif key.isdigit() and n_items:
                numbuf, jump = _jump(numbuf, key, n_items)
                if jump is not None:
                    idx = jump
                    if n_items < 10:  # small lists: number toggles straight away
                        chosen[idx] = not chosen[idx]
                continue
            numbuf = ""
    finally:
        show_cursor()


# ---- numbered-prompt fallbacks (pipes, IDEs, Git-Bash/mintty, dumb terminals) ----

def _ask(prompt: str) -> str:
    try:
        return input(prompt)
    except EOFError:
        return "q"


def _select_one_plain(title: str, choices: list[Choice], actions: dict) -> tuple[str, int | None]:
    print(f" ? {st(title, 'bold')}")
    for i, c in enumerate(choices, 1):
        tag = f"  [{c.tag}]" if c.tag else ""
        print(f"   {st(str(i).rjust(2), 'accent')}. {c.label}{st(tag, *c.tag_style)}")
    extra = ", ".join(f"{k}={v}" for k, v in actions.items() if len(k) == 1)
    while True:
        ans = _ask(f"   Choose 1-{len(choices)}" + (f" ({extra})" if extra else "") + ": ").strip().lower()
        if ans in actions:
            return actions[ans], None
        if ans.isdigit() and 1 <= int(ans) <= len(choices):
            return "select", int(ans) - 1
        print(st("   Invalid choice, try again.", "err"))


def _select_many_plain(title: str, items: list[Choice], chosen: list[bool],
                       add_label: str = "", allow_delete: bool = False) -> tuple[str, object]:
    status = f"{sum(chosen)}/{len(items)} selected" if items else "no members yet"
    print(f" ? {st(title, 'bold')}  ({status})")
    for i, c in enumerate(items, 1):
        tag = f"  {c.tag}" if c.tag else ""
        box = f"[{SYM['on']}]" if chosen[i - 1] else "[ ]"
        print(f"   {st(str(i).rjust(2), 'accent')}. {box} {c.label}{st(tag, 'muted')}")
    if add_label:
        print(f"   {st(' n', 'ok', 'bold')}. {st('[+] ' + add_label, 'ok', 'bold')}")
    hints = ["Enter = as ticked", "a = ALL", "1,3 = only these", "-2,4 = all except these"] if items else []
    hints += (["n = add new member"] if add_label else [])
    hints += (["d2 = delete member 2"] if allow_delete and items else []) + ["b = back", "q = quit"]
    print(st("   " + "  |  ".join(hints), "muted"))
    while True:
        ans = _ask("   Selection: ").strip().lower()
        if add_label and ans in ("n", "+", "new", "add"):
            return "add", chosen
        wanted = re.fullmatch(r"d(?:el(?:ete)?)?\s*(\d+)", ans) if allow_delete else None
        if wanted:
            target = int(wanted.group(1)) - 1
            if not 0 <= target < len(items):
                print(st(f"   No member number {target + 1}.", "err"))
                continue
            sure = _ask(f"   Delete {items[target].label} ({items[target].tag})? [y/N]: ").strip().lower()
            if sure in ("y", "yes"):
                return "delete", (target, chosen)
            print(st("   Not deleted.", "muted"))
            continue
        if ans == "" and any(chosen):
            return "select", [i for i, on in enumerate(chosen) if on]
        if ans in ("a", "all") and items:
            return "select", list(range(len(items)))
        if ans in ("b", "back"):
            return "back", None
        if ans in ("q", "quit"):
            return "quit", None
        exclude = ans.startswith("-")
        nums = re.findall(r"\d+", ans)
        picked = {int(n) - 1 for n in nums if 1 <= int(n) <= len(items)}
        if nums and len(picked) == len(set(nums)):
            if exclude:
                picked = set(range(len(items))) - picked
            if picked:
                return "select", sorted(picked)
        print(st("   Invalid selection, try again.", "err"))


# =============================================================================
#  AES-128-CBC (encrypt only) - pure Python, so no compiled crypto packages
# =============================================================================

def _rotl8(x: int, s: int) -> int:
    return ((x << s) | (x >> (8 - s))) & 0xFF


def _xtime(a: int) -> int:
    return ((a << 1) ^ 0x1B) & 0xFF if a & 0x80 else a << 1


def _build_sbox() -> list[int]:
    sbox = [0] * 256
    p = q = 1
    while True:
        p = p ^ ((p << 1) & 0xFF) ^ (0x1B if p & 0x80 else 0)   # p *= 3 in GF(2^8)
        q ^= q << 1
        q ^= q << 2
        q ^= q << 4
        q &= 0xFF
        if q & 0x80:                                          # q /= 3
            q ^= 0x09
        sbox[p] = q ^ _rotl8(q, 1) ^ _rotl8(q, 2) ^ _rotl8(q, 3) ^ _rotl8(q, 4) ^ 0x63
        if p == 1:
            break
    sbox[0] = 0x63
    return sbox


_SBOX = _build_sbox()


def _expand_key(key: bytes) -> list[list[int]]:
    words = [list(key[i:i + 4]) for i in range(0, 16, 4)]
    rcon = 1
    for i in range(4, 44):
        t = list(words[i - 1])
        if i % 4 == 0:
            t = [_SBOX[b] for b in t[1:] + t[:1]]
            t[0] ^= rcon
            rcon = _xtime(rcon)
        words.append([a ^ b for a, b in zip(words[i - 4], t)])
    return [sum(words[r * 4:(r + 1) * 4], []) for r in range(11)]


def _encrypt_block(block: bytes, round_keys: list[list[int]]) -> bytes:
    s = [b ^ k for b, k in zip(block, round_keys[0])]
    for rnd in range(1, 11):
        s = [_SBOX[b] for b in s]                                  # SubBytes
        s = [s[(i + 4 * (i % 4)) % 16] for i in range(16)]         # ShiftRows
        if rnd != 10:                                              # MixColumns
            mixed = []
            for c in range(4):
                col = s[c * 4:c * 4 + 4]
                t = col[0] ^ col[1] ^ col[2] ^ col[3]
                mixed += [col[i] ^ t ^ _xtime(col[i] ^ col[(i + 1) % 4]) for i in range(4)]
            s = mixed
        s = [b ^ k for b, k in zip(s, round_keys[rnd])]            # AddRoundKey
    return bytes(s)


def aes_cbc_encrypt_b64(text: str, key: bytes = TOKEN_KEY, iv: bytes = TOKEN_KEY) -> str:
    data = text.encode("utf-8")
    pad = 16 - len(data) % 16
    data += bytes([pad]) * pad                                     # PKCS#7
    round_keys = _expand_key(key)
    prev, out = iv, b""
    for i in range(0, len(data), 16):
        prev = _encrypt_block(bytes(a ^ b for a, b in zip(data[i:i + 16], prev)), round_keys)
        out += prev
    return base64.b64encode(out).decode("ascii")


# =============================================================================
#  Registrar API client
# =============================================================================

class RegistrarError(Exception):
    pass


@dataclass
class Ipo:
    company_id: str
    raw_name: str
    name: str
    kind: str      # e.g. "IPO", "SME IPO"
    tag: str       # short badge: MAIN / SME / FPO ...

    @property
    def full_name(self) -> str:
        return f"{self.name} {self.kind}".strip()


@dataclass
class Account:
    name: str
    dp_id: str
    selected: bool = True   # remembered tick state (saved in the JSON)


@dataclass
class Application:
    applicant: str
    category: str
    applied: int
    allotted: int
    price: float
    amount_adjusted: float


@dataclass
class CheckResult:
    account: Account
    status: str                        # allotted | not_allotted | not_applied | error
    apps: list[Application] = field(default_factory=list)
    message: str = ""

    @property
    def allotted(self) -> int:
        return sum(a.allotted for a in self.apps)

    @property
    def applied(self) -> int:
        return sum(a.applied for a in self.apps)

    @property
    def value(self) -> float:
        return sum(a.allotted * a.price for a in self.apps)


def _num(text: str | None) -> float:
    try:
        return float((text or "0").replace(",", "").strip() or 0)
    except ValueError:
        return 0.0


def parse_company(company_id: str, raw: str) -> Ipo:
    raw = " ".join(raw.split())
    name, kind = raw, ""
    if " - " in raw:
        name, kind = (part.strip() for part in raw.rsplit(" - ", 1))
    upper = kind.upper()
    if "SME" in upper:
        tag = "SME"
    elif upper == "IPO":
        tag = "MAIN"
    else:
        tag = upper[:6] or "IPO"
    return Ipo(company_id, raw, name, kind, tag)


class MufgClient:
    def __init__(self, timeout: float = 20.0, retries: int = 3) -> None:
        self.timeout = timeout
        self.retries = retries
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        self._warmed = False

    def _warm_up(self) -> None:
        """Open the public page once, like a browser would (picks up any cookies)."""
        if self._warmed:
            return
        self._warmed = True
        try:
            req = urllib.request.Request(PAGE_URL, headers={"User-Agent": USER_AGENT})
            with self.opener.open(req, timeout=self.timeout) as resp:
                resp.read()
        except Exception:
            pass  # not fatal: the API itself is what matters

    def _post(self, method: str, payload: dict | None = None) -> str:
        self._warm_up()
        body = json.dumps(payload).encode("utf-8") if payload is not None else b""
        headers = {
            "User-Agent": USER_AGENT,
            "Accept": "application/json, text/javascript, */*; q=0.01",
            "Content-Type": "application/json; charset=UTF-8",
            "X-Requested-With": "XMLHttpRequest",
            "Origin": "https://in.mpms.mufg.com",
            "Referer": PAGE_URL,
        }
        last_error: Exception | None = None
        for attempt in range(self.retries):
            try:
                req = urllib.request.Request(BASE_URL + "IPO.aspx/" + method,
                                             data=body, headers=headers, method="POST")
                with self.opener.open(req, timeout=self.timeout) as resp:
                    raw = resp.read()
                if raw[:2] == b"\x1f\x8b":
                    raw = gzip.decompress(raw)
                return json.loads(raw.decode("utf-8")).get("d") or ""
            except urllib.error.HTTPError as exc:
                last_error = exc
                if exc.code < 500 and exc.code != 429:
                    break
            except (urllib.error.URLError, OSError, ValueError) as exc:
                last_error = exc
            if attempt < self.retries - 1:
                time.sleep(1.5 * (attempt + 1))
        raise RegistrarError(_describe_error(last_error))

    @staticmethod
    def _parse_xml(text: str) -> ET.Element:
        try:
            return ET.fromstring(text)
        except ET.ParseError as exc:
            raise RegistrarError(f"Unexpected reply from registrar ({exc})") from None

    def list_ipos(self) -> list[Ipo]:
        root = self._parse_xml(self._post("GetDetails"))
        ipos = []
        for table in root.findall("Table"):
            cid = (table.findtext("company_id") or "").strip()
            name = (table.findtext("companyname") or "").strip()
            if cid and name:
                ipos.append(parse_company(cid, name))
        return ipos

    def _token(self) -> str:
        return aes_cbc_encrypt_b64(self._post("generateToken").strip())

    def check(self, ipo: Ipo, account: Account) -> CheckResult:
        message = ""
        for _ in range(2):  # one retry with a fresh token if the server complains
            try:
                payload = {"clientid": ipo.company_id, "PAN": account.dp_id, "IFSC": "",
                           "CHKVAL": "3", "token": self._token()}
                root = self._parse_xml(self._post("SearchOnPan", payload))
            except RegistrarError as exc:
                return CheckResult(account, "error", message=str(exc))

            msgs = [m.findtext("Msg") or "" for m in root.findall("Table1")]
            if msgs:
                message = " ".join(m.strip() for m in msgs if m.strip()) or "Request rejected by registrar"
                time.sleep(1.0)
                continue

            apps = [Application(
                applicant=(t.findtext("NAME1") or "").strip(),
                category=(t.findtext("PEMNDG") or "").strip(),
                applied=int(_num(t.findtext("SHARES"))),
                allotted=int(_num(t.findtext("ALLOT"))),
                price=_num(t.findtext("offer_price")),
                amount_adjusted=_num(t.findtext("AMTADJ")),
            ) for t in root.findall("Table")]
            if not apps:
                return CheckResult(account, "not_applied")
            status = "allotted" if any(a.allotted > 0 for a in apps) else "not_allotted"
            return CheckResult(account, status, apps)
        return CheckResult(account, "error", message=message)


def _describe_error(exc: Exception | None) -> str:
    if isinstance(exc, urllib.error.HTTPError):
        return f"Registrar returned HTTP {exc.code} {exc.reason}"
    if isinstance(exc, urllib.error.URLError):
        reason = exc.reason
        if isinstance(reason, TimeoutError) or "timed out" in str(reason):
            return "Registrar did not respond (timeout)"
        if isinstance(reason, socket.gaierror):
            return "No internet connection (could not reach in.mpms.mufg.com)"
        return f"Network error: {reason}"
    if isinstance(exc, TimeoutError):
        return "Registrar did not respond (timeout)"
    if isinstance(exc, ValueError):
        return "Registrar sent an unreadable reply"
    return f"Network error: {exc}" if exc else "Unknown error"


# =============================================================================
#  Accounts file
# =============================================================================

DP_RULE = "16 digits (e.g. 1234567890123456) - NSDL IDs: IN + 14 digits"
TEMPLATE_ENTRY = {"name": "", "dp_id": "", "selected": True}  # blank row in a new file


def _is_blank_row(entry) -> bool:
    return isinstance(entry, dict) and not str(entry.get("name", "")).strip() \
        and not str(entry.get("dp_id", "")).strip()


def _normalize_dp(value) -> str:
    return re.sub(r"[\s-]", "", str(value or "")).upper()


def is_valid_dp(dp: str) -> bool:
    """CDSL: 16 digits.  NSDL: 'IN' + 14 digits."""
    return bool(re.fullmatch(r"\d{16}|IN\d{14}", dp))


def _is_selected(entry: dict) -> bool:
    """Missing "selected" means ticked; false / "false" / 0 / "no" mean unticked."""
    return str(entry.get("selected", True)).strip().lower() not in ("false", "0", "no", "off")


def _read_accounts_json(path: Path):
    """Return (data, entries); for a dict file, entries IS data["accounts"] (edits stick)."""
    text = path.read_text(encoding="utf-8-sig") if path.exists() else ""
    if not text.strip():
        data: dict | list = {"accounts": []}
    else:
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise SystemExit(f"\n  {path.name} is not valid JSON (line {exc.lineno}, col {exc.colno}): {exc.msg}\n")
    entries = data.setdefault("accounts", []) if isinstance(data, dict) else data
    if not isinstance(entries, list):
        raise SystemExit(f"\n  {path.name}: expected an \"accounts\" list.\n")
    return data, entries


def _write_accounts_json(path: Path, data, entries: list) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(_format_accounts_json(data, entries), encoding="utf-8")
    os.replace(tmp, path)  # atomic: never leaves a half-written file


def ensure_accounts_file(path: Path) -> bool:
    """Create an accounts file with one blank template row if there is none. True when created."""
    if path.exists():
        return False
    entries = [dict(TEMPLATE_ENTRY)]
    _write_accounts_json(path, {"accounts": entries}, entries)
    return True


def add_account_to_file(path: Path, account: Account) -> None:
    """Append a member to the JSON (re-reads first so hand edits are kept)."""
    data, entries = _read_accounts_json(path)
    entries[:] = [e for e in entries if not _is_blank_row(e)]  # drop the blank template row
    for entry in entries:
        if isinstance(entry, dict) and _normalize_dp(entry.get("dp_id")) == account.dp_id:
            entry["selected"] = True  # already in the file (e.g. added by hand meanwhile)
            break
    else:
        entries.append({"name": account.name, "dp_id": account.dp_id, "selected": True})
    _write_accounts_json(path, data, entries)


def delete_account_from_file(path: Path, account: Account) -> None:
    """Remove a member's row from the JSON (re-reads first so hand edits are kept)."""
    data, entries = _read_accounts_json(path)
    for i, entry in enumerate(entries):
        # the loaded account is the FIRST row with this DP ID (later duplicates are skipped)
        if isinstance(entry, dict) and _normalize_dp(entry.get("dp_id")) == account.dp_id:
            del entries[i]
            break
    _write_accounts_json(path, data, entries)


def _format_accounts_json(data, entries: list) -> str:
    """Pretty JSON with one account per line and aligned columns (easy to hand-edit)."""
    def cells(entry: dict) -> list[str]:
        items = list(entry.items())
        return [f"{json.dumps(k, ensure_ascii=False)}: {json.dumps(v, ensure_ascii=False)}"
                + ("," if i < len(items) - 1 else "") for i, (k, v) in enumerate(items)]

    rows = [cells(e) if isinstance(e, dict) else None for e in entries]
    widths: dict[int, int] = {}
    for r in rows:
        for i, c in enumerate((r or [])[:-1]):          # last cell needs no padding
            widths[i] = max(widths.get(i, 0), len(c))
    lines = []
    for e, r in zip(entries, rows):
        if r is None:
            lines.append(json.dumps(e, ensure_ascii=False))
        else:
            body = " ".join(c.ljust(widths[i]) if i in widths and i < len(r) - 1 else c
                            for i, c in enumerate(r))
            lines.append("{ " + body + " }")

    def block(indent: str) -> str:
        if not lines:
            return "[]"
        return "[\n" + ",\n".join(f"{indent}  {l}" for l in lines) + f"\n{indent}]"

    if not isinstance(data, dict):
        return block("") + "\n"
    parts = [f"  {json.dumps(key)}: " + (block("  ") if key == "accounts" else json.dumps(value, ensure_ascii=False))
             for key, value in data.items()]
    return "{\n" + ",\n".join(parts) + "\n}\n"


def save_selection(path: Path, selected: dict[str, bool]) -> None:
    """Write the tick state of each DP ID back into the JSON (other fields untouched)."""
    data, entries = _read_accounts_json(path)   # re-read: keep any edits made while running
    for entry in entries:
        if isinstance(entry, dict):
            dp = _normalize_dp(entry.get("dp_id"))
            if dp in selected:
                entry["selected"] = selected[dp]
    _write_accounts_json(path, data, entries)


def load_accounts(path: Path) -> tuple[list[Account], list[str]]:
    """Return (accounts, warnings). Accepts {"accounts": [...]} or a bare list."""
    _, entries = _read_accounts_json(path)
    accounts, warnings, seen = [], [], {}
    for n, entry in enumerate(entries, 1):
        if not isinstance(entry, dict):
            warnings.append(f"entry #{n} skipped (not an object)")
            continue
        if _is_blank_row(entry):
            continue  # blank template row - ignore quietly
        raw_name = " ".join(str(entry.get("name", "")).split())
        dp = _normalize_dp(entry.get("dp_id"))
        name = raw_name or f"Account {n}"
        if not is_valid_dp(dp):
            warnings.append(f"{name}: DP ID '{dp or 'empty'}' is invalid, must be {DP_RULE} - skipped")
            continue
        if dp in seen:
            warnings.append(f"{name}: DP ID {dp} is the same as {seen[dp]} - skipped")
            continue
        seen[dp] = name
        accounts.append(Account(name, dp, _is_selected(entry)))
    return accounts, warnings


def next_member_name(accounts: list[Account]) -> str:
    """First free 'Member N' name: Member 1, Member 2, ..."""
    taken = {a.name.lower() for a in accounts}
    n = 1
    while f"member {n}" in taken:
        n += 1
    return f"Member {n}"


def _dialog_input(prompt: str) -> str | None:
    """input() for the add-member dialog; Ctrl+C or end-of-input cancels (None)."""
    show_cursor()
    try:
        return input(prompt)
    except (EOFError, KeyboardInterrupt):
        print()
        return None


def prompt_new_member(accounts: list[Account]) -> Account | None:
    """Ask for DP ID (validated, no duplicates) and then a name. None = cancelled."""
    label = lambda text: "   " + st(text.ljust(16), "white", "bold") + st(": ", "muted")  # noqa: E731
    cancelled = lambda: print(f"   {st('Cancelled - nothing added.', 'muted')}")  # noqa: E731
    print()
    print(f" {st('[+]', 'ok', 'bold')} {st('Add New Member', 'bold')}  "
          f"{st('(leave empty or Ctrl+C to cancel)', 'muted')}")
    while True:
        raw = _dialog_input(label("DP / Client ID"))
        if raw is None or not raw.strip():
            cancelled()
            return None
        dp = _normalize_dp(raw)
        if not is_valid_dp(dp):
            digits = sum(ch.isdigit() for ch in dp)
            say(f"{SYM['no']} Invalid DP ID ({len(dp)} characters, {digits} digits). It must be {DP_RULE}.",
                "err", indent=5)
            continue
        existing = next((a for a in accounts if a.dp_id == dp), None)
        if existing:
            say(f"{SYM['no']} {dp} is already saved as \"{existing.name}\". Enter a different DP ID.",
                "err", indent=5)
            continue
        break
    default = next_member_name(accounts)
    raw = _dialog_input(label("Name") + st(f"[{default}] ", "muted"))
    if raw is None:
        cancelled()
        return None
    return Account(" ".join(raw.split()) or default, dp, True)


# =============================================================================
#  Output / rendering
# =============================================================================

IND = " " * 8


def banner() -> None:
    art = BANNER_ART if T.unicode else BANNER_ART_ASCII
    cols, _ = term_size()
    info = [
        "",
        st("ALLOTMENT STATUS LOOKUP", "white", "bold"),
        st(f"Registrar {SYM['sep']} MUFG Intime India", "dim"),
        st("check every DP ID in one go", "muted", "italic"),
        st(f"v{VERSION} {SYM['sep']} {platform_name()}", "muted"),
        "",
    ]
    print()
    side_by_side = cols >= len(art[0]) + 32
    for i, row in enumerate(art):
        line = "  " + (st(row, BANNER_GRADIENT[i], "bold") if T.color else row)
        if side_by_side:
            line += "   " + info[i]
        print(line)
    if not side_by_side:
        for text in info[1:5]:
            print("  " + text)
    print()


def rule(title: str = "", style: str = "accent") -> None:
    w = ui_width()
    if not title:
        print(st(SYM["h"] * w, style))
        return
    label = f" {title} "
    right = max(2, w - 3 - len(label))
    print(st(SYM["h"] * 3, style) + st(label, style, "bold") + st(SYM["h"] * right, style))


def draw_box(rows: list[tuple[str, str]], style: str = "accent", indent: int = 2,
             width: int | None = None, title: str = "") -> None:
    w = width or (ui_width() - indent)
    inner = w - 4
    pad = " " * indent
    if title and len(title) + 6 <= w:
        top = (st(SYM["tl"] + SYM["h"], style) + st(f" {title} ", style, "bold")
               + st(SYM["h"] * (w - 5 - len(title)) + SYM["tr"], style))
    else:
        top = st(SYM["tl"] + SYM["h"] * (w - 2) + SYM["tr"], style)
    print(pad + top)
    for plain, styled in rows:
        if len(plain) > inner:  # safety: never break the frame
            plain = styled = clip(plain, inner)
        print(pad + st(SYM["v"], style) + " " + styled + " " * (inner - len(plain)) + " " + st(SYM["v"], style))
    print(pad + st(SYM["bl"] + SYM["h"] * (w - 2) + SYM["br"], style))


def bar(fraction: float, width: int, style: str) -> str:
    fraction = max(0.0, min(1.0, fraction))
    filled = int(round(fraction * width))
    return st(SYM["bar"] * filled, style) + st(SYM["bar_bg"] * (width - filled), "muted")


def print_check_header(i: int, total: int, account: Account) -> None:
    w = ui_width()
    counter = f"[{i}/{total}]".rjust(len(str(total)) * 2 + 3)
    left_len = 2 + len(counter) + 1 + len(account.name)
    gap = w - left_len - len(account.dp_id) - 2
    line = f"  {st(counter, 'muted')} {st(account.name, 'white', 'bold')}"
    if gap >= 3:
        print(line + " " + st(SYM["sep"] * gap if T.unicode else "." * gap, "muted") + " " + st(account.dp_id, "dim"))
    else:
        print(line)
        print(IND + st(account.dp_id, "dim"))


def say(text: str, *styles: str, indent: int = 2) -> None:
    """Print text word-wrapped to the screen width."""
    for line in textwrap.wrap(text, max(12, ui_width() - indent)) or [""]:
        print(" " * indent + st(line, *styles))


def print_status(text: str, styles: tuple, note: str = "") -> None:
    """Status line + optional muted note; the note moves to its own line on narrow screens."""
    avail = ui_width() - len(IND)
    suffix = f"  {SYM['sep']} {note}" if note else ""
    if len(text) + len(suffix) <= avail:
        print(IND + st(text, *styles) + st(suffix, "muted"))
        return
    print(IND + st(text, *styles))
    for line in textwrap.wrap(note, max(12, avail - 2)):
        print(IND + "  " + st(line, "muted"))


def print_application(app: Application, show_category: bool) -> None:
    keyw = 12
    avail = ui_width() - len(IND) - keyw
    key = lambda s: st(s.ljust(keyw), "dim")  # noqa: E731
    if show_category and app.category:
        print(IND + st(f"{SYM['gt']} {app.category}", "accent"))

    who = app.applicant or SYM["dash"]
    line = IND + key("Applicant") + st(clip(who, avail), "white", "bold")
    category = f"  {SYM['sep']} {app.category}" if app.category and not show_category else ""
    if category and len(who) + len(category) <= avail:
        line += st(category, "dim")
    elif category:
        print(line)
        line = IND + key("Category") + st(app.category, "dim")
    print(line)

    applied = f"{app.applied} shares"
    price = f" @ {price_str(app.price)}" if app.price else ""
    total = f"  = {inr(app.applied * app.price)}" if app.price else ""
    line = IND + key("Applied") + st(applied, "white")
    if len(applied + price) <= avail:
        line += st(price, "dim")
        if len(applied + price + total) <= avail:
            line += st(total, "muted")
    print(line)

    allotted = str(app.allotted)
    adjusted = f"  {SYM['sep']}  amount adjusted {inr(app.amount_adjusted)}"
    line = IND + key("Allotted") + st(allotted, *(("ok", "bold") if app.allotted else ("warn", "bold")))
    if len(allotted + adjusted) <= avail:
        print(line + st(adjusted, "muted"))
    else:
        print(line)
        print(IND + key("Amount adj.") + st(inr(app.amount_adjusted), "muted"))


def print_result(res: CheckResult, ipo: Ipo) -> None:
    multi = len(res.apps) > 1
    if res.status == "not_applied":
        print_status(f"{SYM['no']} No Record Found", ("err", "bold"), "not applied for this IPO")
    elif res.status == "error":
        print_status(f"{SYM['warn']} Could not check", ("accent2", "bold"), res.message)
    elif res.status == "not_allotted":
        print_status(f"{SYM['dot']} Applied {SYM['sep']} Not Allotted", ("warn", "bold"))
        for app in res.apps:
            print_application(app, multi)
    else:  # allotted
        width = min(ui_width() - len(IND), 64)
        inner = width - 4
        star = SYM["star"]
        headline = f"{star} CONGRATULATIONS {res.account.name.upper()}! {star}"
        if len(headline) <= inner:
            rows = [seg((headline, "gold", "bold"))]
        else:  # narrow screen: name on its own line(s)
            rows = [seg((f"{star} CONGRATULATIONS! {star}", "gold", "bold"))]
            rows += [seg((line, "gold", "bold")) for line in textwrap.wrap(res.account.name.upper(), inner)]
        rows.append(seg(""))
        message = f"You got {ipo.full_name} allotted for {res.allotted} shares"
        rows += [seg((line, "ok", "bold")) for line in textwrap.wrap(message, inner)]
        if res.value:
            prices = {a.price for a in res.apps}
            worth = f"Worth {inr(res.value)}"
            if len(prices) == 1:
                worth += f"  ({res.allotted} {SYM['times']} {price_str(prices.pop())})"
            rows.append(seg((worth, "dim")))
        draw_box(rows, style="ok", indent=len(IND), width=width)
        for app in res.apps:
            print_application(app, multi)
    print()


def status_cell(res: CheckResult) -> tuple[str, str]:
    if res.status == "allotted":
        return seg((f"{SYM['star']} Allotted", "ok", "bold"))
    if res.status == "not_allotted":
        return seg((f"{SYM['dot']} Not allotted", "warn"))
    if res.status == "not_applied":
        return seg((f"{SYM['no']} Not applied", "err"))
    return seg((f"{SYM['warn']} Error", "accent2"))


def print_summary(ipo: Ipo, results: list[CheckResult], elapsed: float, interrupted: bool) -> None:
    applied = [r for r in results if r.status in ("allotted", "not_allotted")]
    allotted = [r for r in results if r.status == "allotted"]
    not_allotted = [r for r in results if r.status == "not_allotted"]
    not_applied = [r for r in results if r.status == "not_applied"]
    errors = [r for r in results if r.status == "error"]
    total = len(results)
    shares = sum(r.allotted for r in allotted)
    value = sum(r.value for r in allotted)

    w = ui_width() - 2
    inner = w - 4
    barw = max(6, min(20, inner - 42))

    def stat(label, n, style, frac=None, extra=""):
        plain, styled = seg(("  " + label.ljust(16), "dim"), (str(n).rjust(3), style, "bold"))
        if frac is not None and inner >= 40:
            pct = f" {int(round(frac * 100)):>3}%"
            plain += "  " + SYM["bar"] * barw + pct
            styled += "  " + bar(frac, barw, style) + st(pct, "muted")
        if extra and frac is not None and inner >= 40 and len(plain) + len(extra) <= inner:
            plain, styled = plain + extra, styled + st(extra, "muted")
        return plain, styled

    rows = [seg((clip(ipo.full_name, inner), "white", "bold")), seg("")]
    rows.append(stat("Checked", total, "accent"))
    rows.append(stat("IPO applied", len(applied), "accent", len(applied) / total if total else 0))
    rows.append(stat("IPO not applied", len(not_applied), "err"))
    rows.append(stat("IPO allotted", len(allotted), "ok",
                     len(allotted) / len(applied) if applied else 0.0, "  of applied"))
    rows.append(stat("Not allotted", len(not_allotted), "warn"))
    if errors:
        rows.append(stat("Errors", len(errors), "accent2"))
    if shares:
        rows.append(seg(""))
        rows.append(seg(("  Shares allotted".ljust(18), "dim"), (str(shares), "ok", "bold"),
                        (f"   worth {inr(value)}" if value else "", "gold", "bold")))
    rows.append(seg(""))
    tail = f"  {total} checked in {elapsed:.1f}s"
    if interrupted:
        tail += " (stopped early)"
    rows.append(seg((tail, "muted")))
    print()
    draw_box(rows, style="accent", title="SUMMARY")

    # --- per-account table ---
    show_dp = w >= 66
    status_w = 14
    shares_w = max([6] + [len(f"{r.allotted}/{r.applied}") for r in results if r.apps])
    num_w = len(str(total)) + 1
    name_w = max(6, w - 2 - num_w - status_w - shares_w - (18 if show_dp else 0) - 4)
    header = "  " + "#".rjust(num_w) + " " + "Name".ljust(name_w) + " "
    if show_dp:
        header += "DP / Client ID".ljust(17) + " "
    header += "Status".ljust(status_w) + " " + "Shares".rjust(shares_w)
    print()
    print(st(header, "muted", "bold"))
    print("  " + st(SYM["h"] * (len(header) - 2), "muted"))
    for i, r in enumerate(results, 1):
        plain, styled = status_cell(r)
        if r.apps:
            shares_txt = f"{r.allotted}/{r.applied}"
        else:
            shares_txt = SYM["dash"]
        name_style = ("ok", "bold") if r.status == "allotted" else ("white",)
        line = "  " + st(str(i).rjust(num_w), "muted") + " " + st(clip(r.account.name, name_w).ljust(name_w), *name_style) + " "
        if show_dp:
            line += st(r.account.dp_id.ljust(17), "dim") + " "
        line += styled + " " * max(1, status_w - len(plain) + 1)
        line += st(shares_txt.rjust(shares_w), "ok" if r.allotted else "muted")
        print(line)
    print()

    # --- closing message ---
    if allotted:
        names = ", ".join(r.account.name for r in allotted)
        say(f"{SYM['star']} {len(allotted)} of {len(applied)} application(s) got allotment!", "gold", "bold")
        say(f"Congratulations {names}!", "ok", "bold")
    elif applied:
        say(f"No allotment this time for {len(applied)} application(s). Better luck next IPO!", "warn")
    elif not_applied and not errors:
        say("None of the selected accounts applied for this IPO.", "dim")
    if errors:
        say(f"{SYM['warn']} {len(errors)} account(s) could not be checked - choose 'Re-check' to try again.", "accent2")
    print()


# =============================================================================
#  Application flow
# =============================================================================

class App:
    def __init__(self, accounts_path: Path, delay: float) -> None:
        self.accounts_path = accounts_path
        self.delay = delay
        self.client = MufgClient()
        self.ipos: list[Ipo] | None = None
        self.accounts: list[Account] = []

    def header(self) -> None:
        clear_screen()
        banner()
        try:
            created = ensure_accounts_file(self.accounts_path)
        except OSError as exc:
            raise SystemExit(f"\n  Could not create {self.accounts_path}: {exc}\n")
        self.accounts, warnings = load_accounts(self.accounts_path)
        fname = st(self.accounts_path.name, "accent")
        if created:
            say(f"{SYM['ok']} Created an empty {self.accounts_path}", "ok", indent=1)
        for w in warnings:
            say(f"{SYM['warn']} {w}", "warn", indent=2)
        if not self.accounts:
            say(f"{SYM['warn']} No members in {self.accounts_path.name} yet - pick an IPO, "
                f"then choose [+] Add New Member", "warn", indent=1)
            return
        ticked = sum(a.selected for a in self.accounts)
        note = f" {SYM['sep']} {ticked} ticked" if ticked != len(self.accounts) else ""
        source = f" from {self.accounts_path.name}"
        if 3 + len(str(len(self.accounts))) + len(" account(s) loaded") + len(source) + len(note) > ui_width():
            source = ""  # narrow screen: keep it on one line
        print(f" {st(SYM['ok'], 'ok', 'bold')} {st(str(len(self.accounts)), 'white', 'bold')} "
              f"account(s) loaded{(' from ' + fname) if source else ''}{st(note, 'muted')}")

    def fetch_ipos(self) -> bool:
        while True:
            try:
                with Spinner("fetching live IPOs from registrar...", indent=1):
                    ipos = self.client.list_ipos()
            except RegistrarError as exc:
                print(f" {st(SYM['no'], 'err', 'bold')} {st(str(exc), 'err')}")
                action, idx = select_one("Could not load IPO list", [Choice("Retry"), Choice("Quit")],
                                         done_title="Action")
                if action == "select" and idx == 0:
                    continue
                return False
            if not ipos:
                print(f" {st(SYM['warn'], 'warn', 'bold')} {st('The registrar lists no open IPOs right now.', 'warn')}")
                action, idx = select_one("What next?", [Choice("Retry"), Choice("Quit")], done_title="Action")
                if action == "select" and idx == 0:
                    continue
                return False
            self.ipos = ipos
            print(f" {st(SYM['ok'], 'ok', 'bold')} {st(str(len(ipos)), 'white', 'bold')} live issue(s) from registrar")
            return True

    def choose_ipo(self) -> Ipo | str:
        tag_styles = {"SME": ("accent2", "bold"), "MAIN": ("accent", "bold")}
        choices = [Choice(ipo.name, ipo.tag, tag_styles.get(ipo.tag, ("gold", "bold"))) for ipo in self.ipos]
        print()
        action, idx = select_one(
            "Select an IPO to check", choices, done_title="IPO",
            actions={"q": "quit", "esc": "quit", "r": "refresh"},
            footer=[(SYM["updown"], "move"), (SYM["enter"], "select"), ("R", "refresh"), ("Q", "quit")])
        if action != "select":
            return action
        return self.ipos[idx]

    def choose_accounts(self) -> list[Account] | str:
        chosen = [a.selected for a in self.accounts]
        cursor = 0
        while True:
            items = [Choice(a.name, a.dp_id, ("muted",)) for a in self.accounts]
            action, result = select_many("Select DP IDs to check", items, done_title="Accounts",
                                         preselected=chosen, add_label="Add New Member",
                                         allow_delete=True, cursor=cursor)
            if action == "delete":
                index, chosen = result
                if self.delete_member(self.accounts[index]):
                    del chosen[index]
                cursor = min(index, len(self.accounts))  # next member (or the add row)
                print()
                continue
            if action == "add":
                chosen = result  # keep ticks changed before pressing add
                cursor = len(self.accounts)  # back on the add row if cancelled
                member = prompt_new_member(self.accounts)
                if member and self.add_member(member):
                    chosen.append(True)
                    cursor = len(self.accounts) - 1  # land on the new member
                print()
                continue
            if action != "select":
                return action
            self.remember_selection(set(result))
            return [self.accounts[i] for i in result]

    def add_member(self, member: Account) -> bool:
        """Save a new member to the JSON straight away; True on success."""
        try:
            add_account_to_file(self.accounts_path, member)
        except (OSError, SystemExit) as exc:
            say(f"{SYM['warn']} Could not save to {self.accounts_path.name}: {str(exc).strip()}", "err", indent=3)
            return False
        self.accounts.append(member)
        print(f" {st(SYM['ok'], 'ok', 'bold')} Added {st(member.name, 'white', 'bold')} "
              f"{st(member.dp_id, 'dim')} {st(SYM['gt'], 'muted')} saved to "
              f"{st(self.accounts_path.name, 'accent')}")
        return True

    def delete_member(self, member: Account) -> bool:
        """Remove a member from the JSON straight away; True on success."""
        try:
            delete_account_from_file(self.accounts_path, member)
        except (OSError, SystemExit) as exc:
            say(f"{SYM['warn']} Could not update {self.accounts_path.name}: {str(exc).strip()}", "err", indent=3)
            return False
        self.accounts.remove(member)
        print(f" {st(SYM['ok'], 'ok', 'bold')} Deleted {st(member.name, 'white', 'bold')} "
              f"{st(member.dp_id, 'dim')} {st(SYM['gt'], 'muted')} removed from "
              f"{st(self.accounts_path.name, 'accent')}")
        return True

    def remember_selection(self, picked: set[int]) -> None:
        """Save tick states to the JSON so the next run starts with the same selection."""
        new_state = {a.dp_id: (i in picked) for i, a in enumerate(self.accounts)}
        if all(a.selected == new_state[a.dp_id] for a in self.accounts):
            return  # nothing changed - don't touch the file
        try:
            save_selection(self.accounts_path, new_state)
        except (OSError, SystemExit) as exc:
            print(f" {st(SYM['warn'], 'warn', 'bold')} {st(f'Could not save selection: {exc}'.strip(), 'warn')}")
            return
        for a in self.accounts:
            a.selected = new_state[a.dp_id]
        print(f" {st(SYM['ok'], 'ok', 'bold')} Selection saved to {st(self.accounts_path.name, 'accent')}")

    def run_checks(self, ipo: Ipo, accounts: list[Account]) -> tuple[list[CheckResult], float, bool]:
        print()
        rule(f"Checking {clip(ipo.name, ui_width() - 20)}")
        print()
        results: list[CheckResult] = []
        start = time.time()
        interrupted = False
        try:
            for i, account in enumerate(accounts, 1):
                print_check_header(i, len(accounts), account)
                with Spinner("asking the registrar..."):
                    res = self.client.check(ipo, account)
                print_result(res, ipo)
                results.append(res)
                if i < len(accounts) and self.delay > 0:
                    time.sleep(self.delay)
        except KeyboardInterrupt:
            interrupted = True
            show_cursor()
            print("\n" + IND + st("Stopped - showing results so far.", "warn"))
        return results, time.time() - start, interrupted

    def run(self) -> None:
        set_title("IPO Status Lookup")
        while True:
            self.header()
            if self.ipos is None:
                if not self.fetch_ipos():
                    return
            else:
                print(f" {st(SYM['ok'], 'ok', 'bold')} {st(str(len(self.ipos)), 'white', 'bold')} live issue(s) from registrar")

            ipo = self.choose_ipo()
            if ipo == "quit":
                return
            if ipo == "refresh":
                self.ipos = None
                continue

            accounts = self.choose_accounts()
            if accounts == "quit":
                return
            if accounts == "back":
                continue

            while True:
                results, elapsed, interrupted = self.run_checks(ipo, accounts)
                if results:
                    print_summary(ipo, results, elapsed, interrupted)
                action, idx = select_one(
                    "What next?",
                    [Choice("Check another IPO"), Choice("Re-check this IPO"), Choice("Quit")],
                    done_title="Next", actions={"q": "quit", "esc": "quit"})
                if action != "select" or idx == 2:
                    return
                if idx == 0:
                    break
                print()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Interactive IPO allotment status checker (MUFG Intime India registrar).")
    parser.add_argument("-f", "--file", help=f"accounts JSON file (default: {DEFAULT_ACCOUNTS_FILE} next to this script)")
    parser.add_argument("-d", "--delay", type=float, default=0.5,
                        help="pause in seconds between accounts (default: 0.5)")
    parser.add_argument("--no-color", action="store_true", help="disable colours")
    parser.add_argument("--ascii", action="store_true", help="use plain ASCII symbols only")
    parser.add_argument("-V", "--version", action="version", version=f"%(prog)s {VERSION}")
    return parser.parse_args()


def main() -> int:
    global T, SYM
    args = parse_args()
    T = Term(no_color=args.no_color, ascii_only=args.ascii)
    SYM = SYM_UNICODE if T.unicode else SYM_ASCII
    path = Path(args.file).expanduser() if args.file else Path(__file__).resolve().parent / DEFAULT_ACCOUNTS_FILE
    try:
        App(path, max(0.0, args.delay)).run()
        print(st("  Bye! Happy investing.", "accent"))
        return 0
    except KeyboardInterrupt:
        show_cursor()
        print("\n" + st("  Bye!", "accent"))
        return 130
    finally:
        show_cursor()


if __name__ == "__main__":
    sys.exit(main())
