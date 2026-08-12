"""Desktop control that works on native Wayland — clicks, typing, keys, screenshots.

Most automation tooling (xdotool, pyautogui, XTEST) is dead on a pure Wayland
session: a client cannot read another window's pixels or deliver synthetic
events to it. This module takes the paths that do work.

Linux (Wayland, tested on KDE Plasma 6):
    input       xdg-desktop-portal RemoteDesktop. The consent dialog appears
                once; after that a restore_token keeps the session.
    keyboard    keysyms, not scancodes — so **non-ASCII text actually types**.
                See char_keysym(): the portals' universal Unicode rule
                (0x01000000 | codepoint) covers Cyrillic, Greek, CJK and the
                rest. ydotool types US-ASCII only; several MCP servers drop
                non-ASCII characters silently and report success.
    pointer     absolute coordinates via a ScreenCast stream, with optional
                human-like glide instead of teleporting the cursor.
    windows     focus and enumeration through KWin scripting over D-Bus
                (loadScript / run / unloadScript).
    screenshot  Spectacle with a hard timeout, because a hung compositor
                otherwise blocks the call forever.

Windows: pyautogui.

From code:
    from wayland_computer_use import Computer
    c = Computer()
    await c.click(100, 200)
    await c.type_text("你好")       # this is the part that usually breaks

From the shell — designed to be driven by an LLM agent:
    wayland-computer screenshot [path.png]
    wayland-computer click X Y [left|right|middle|double]
    wayland-computer move X Y
    wayland-computer type "text"
    wayland-computer key "ctrl+alt+t"
    wayland-computer scroll -120
    wayland-computer focus "chromium"

Exit codes: 0 done, 2 bad arguments, 3 not found (find/clickon/focus),
1 anything else. Errors print as a SINGLE line on stderr. That output is read
by a model, not a human, and a 1400-character Python traceback full of
absolute paths costs it a whole turn for nothing.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import random
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

# State lives under $WCU_HOME (default ~/.wayland-computer-use):
#   portal-restore-token  keeps the RemoteDesktop session so the consent
#                         dialog is shown once, not on every call
#   shots/                screenshots, 0700, last ~20 kept
#   pointer-pos           where the cursor ended up last time — the portal
#                         will not tell us, and each CLI call is a new process
STATE_DIR = Path(os.environ.get("WCU_HOME", Path.home() / ".wayland-computer-use"))
TOKEN_FILE = STATE_DIR / "portal-restore-token"
SHOT_DIR = STATE_DIR / "shots"
POS_FILE = STATE_DIR / "pointer-pos"

# Screenshots: how many attempts, how long to wait, how long to sleep between.
# See Computer.screenshot — Spectacle is single-instance, and the collision is
# short-lived.
SHOT_TRIES = 3
SHOT_TIMEOUT = 20.0
SHOT_RETRY_PAUSE = 0.8


# ---------------------------------------------------------------------------
# Human-paced input: the cursor travels along an arc, typing has a live
# rhythm. Two reasons this is not decoration. First, a teleporting cursor and
# instant text are unwatchable in a demo — you cannot tell what the agent did.
# Second, some UI toolkits only fire hover state on real motion events.
# Set WCU_INPUT_STYLE=instant to get the immediate mode back.
# ---------------------------------------------------------------------------
def _human_mode() -> bool:
    return os.environ.get("WCU_INPUT_STYLE", "human").lower() != "instant"


def _last_pos() -> tuple[float, float] | None:
    """Where to glide from: the position left by the PREVIOUS action (every
    wayland-computer run is a separate process, and the portal will not tell
    us where the cursor currently is)."""
    try:
        x, y = POS_FILE.read_text().split()
        return float(x), float(y)
    except (OSError, ValueError):
        return None


def _save_pos(x: float, y: float) -> None:
    try:
        POS_FILE.parent.mkdir(parents=True, exist_ok=True)
        POS_FILE.write_text(f"{x:.0f} {y:.0f}")
    except OSError:
        pass  # cosmetic: with no file the first glide just starts as a jump


def _glide_points(x0: float, y0: float, x1: float, y1: float, rnd=random.random):
    """Cursor path points: ease-in-out (speed up, slow down), a sideways arc,
    a slight tremor. The last point is exactly the target.
    [(x, y, pause_after)]."""
    d = math.hypot(x1 - x0, y1 - y0)
    if d < 3:
        return [(x1, y1, 0.0)]
    dur = min(0.9, 0.25 + d / 2200.0)
    steps = max(8, int(dur * 90))
    amp = min(40.0, d * 0.08) * (1.0 if rnd() < 0.5 else -1.0)
    nx, ny = -(y1 - y0) / d, (x1 - x0) / d  # perpendicular to the line
    pts = []
    for i in range(1, steps + 1):
        t = i / steps
        e = t * t * (3.0 - 2.0 * t)  # smoothstep
        arc = math.sin(math.pi * t) * amp
        jx = (rnd() - 0.5) * 2.0 if i < steps else 0.0
        jy = (rnd() - 0.5) * 2.0 if i < steps else 0.0
        pts.append((
            x0 + (x1 - x0) * e + nx * arc + jx,
            y0 + (y1 - y0) * e + ny * arc + jy,
            dur / steps,
        ))
    return pts


def _type_delays(text: str, rnd=random.random):
    """Pause BEFORE each character: a live rhythm — slower after spaces and
    punctuation, with an occasional "thinking" beat. No typos, though: this
    types into real commands and real forms."""
    delays = []
    since_pause = 0
    for ch in text:
        base = 0.04 + rnd() * 0.07
        if ch in " \n":
            base += 0.03 + rnd() * 0.06
        elif ch in ".,!?;:":
            base += 0.02 + rnd() * 0.05
        since_pause += 1
        if since_pause > 12 and rnd() < 0.07:
            base += 0.2 + rnd() * 0.3
            since_pause = 0
        delays.append(base)
    return delays


def _shot_path(path: str | None) -> str:
    """Where the shot goes: private directory, unique name, old ones purged.

    /tmp will not do: full-screen PNGs with mode 0644 in a shared directory,
    and a name accurate to the second clobbered two shots taken in the same
    second.
    """
    if path:
        return path
    SHOT_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(SHOT_DIR.parent, 0o700)
    os.chmod(SHOT_DIR, 0o700)
    shots = []
    for p in SHOT_DIR.glob("*.png"):
        try:
            shots.append((p.stat().st_mtime, p))
        except OSError:
            continue
    shots.sort()
    for _, old in shots[:-19]:  # keep the last ~20 shots
        try:
            old.unlink()
        except OSError:
            pass
    stamp = time.strftime("%Y%m%d-%H%M%S")
    return str(SHOT_DIR / f"shot-{stamp}-{uuid.uuid4().hex[:6]}.png")

# evdev mouse button codes (linux/input-event-codes.h)
BTN = {"left": 0x110, "right": 0x111, "middle": 0x112}

# keysyms for modifiers and special keys (X11 keysymdef)
KEYSYM = {
    "ctrl": 0xFFE3, "control": 0xFFE3,
    "alt": 0xFFE9, "shift": 0xFFE1,
    "super": 0xFFEB, "meta": 0xFFEB, "win": 0xFFEB,
    "enter": 0xFF0D, "return": 0xFF0D,
    "tab": 0xFF09, "esc": 0xFF1B, "escape": 0xFF1B,
    "space": 0x020, "backspace": 0xFF08, "delete": 0xFFFF,
    "up": 0xFF52, "down": 0xFF54, "left": 0xFF51, "right": 0xFF53,
    "home": 0xFF50, "end": 0xFF57, "pageup": 0xFF55, "pagedown": 0xFF56,
    **{f"f{i}": 0xFFBE + i - 1 for i in range(1, 13)},
}


# ---------------------------------------------------------------------------
# Window switching.
#
# WHY this was needed at all. The agent would open a browser, go to type the
# query — and Telegram still held focus, so the query sailed off into a chat.
# Then it spent forty seconds hunting for the window blind: `wmctrl` and
# `xdotool` are not installed here (the agent got exit 127), and on Wayland
# they are blind anyway — the compositor hands other windows to nobody but
# itself.
#
# The only door is KWin scripts over qdbus6. The script's answer is read FROM
# THE COMPOSITOR'S JOURNAL: print() inside a KWin script goes to journald, not
# to qdbus's stdout, and the script has no other channel to the outside.
# ---------------------------------------------------------------------------
KWIN_UNIT = "plasma-kwin_wayland"
FOCUS_SETTLE = 0.4      # let activation land before we read the journal


def _js_str(s: str) -> str:
    """Python string → safe JavaScript literal.

    Through json, not by hand-wrapping in quotes: the window description comes
    from the MODEL, i.e. it is untrusted input, which would otherwise close the
    string and append its own code to the compositor's script.
    """
    return json.dumps(s, ensure_ascii=False)


def _focus_script(needle: str, marker: str) -> str:
    """KWin script: find a window by substring and make it active.

    We match on both the caption and the application class: the model names a
    window in human words ("chromium", "telegram"), a window's class is stable
    while its caption changes from tab to tab — together they cover both cases.

    `keepAbove` is deliberately NOT touched: a window pinned above everything
    covers Claude Code, and the owner stops seeing permission prompts. That
    happened once already, and he asked for it to be put back.
    """
    return """
var needle = %s;
var marker = %s;
var list = workspace.windowList();
var found = null;
var names = [];
for (var i = 0; i < list.length; i++) {
    var w = list[i];
    if (!w.normalWindow) { continue; }
    names.push(w.resourceClass || "?");
    var hay = ((w.caption || "") + " " + (w.resourceClass || "")).toLowerCase();
    if (found === null && hay.indexOf(needle) !== -1) { found = w; }
}
if (found !== null) {
    found.minimized = false;
    workspace.activeWindow = found;
    print(marker + " OK " + (found.caption || found.resourceClass));
} else {
    print(marker + " MISS " + names.join(", "));
}
""" % (_js_str(needle.strip().lower()), _js_str(marker))


def _focus_answer(journal: str, marker: str) -> tuple[str, str] | None:
    """Script answer from the journal → ("OK"|"MISS", detail). None if absent.

    We walk from the end: the journal also holds answers from earlier calls,
    and while the marker is unique, taking the freshest match is cheaper than
    relying on that.
    """
    for line in reversed(journal.splitlines()):
        if marker in line:
            rest = line.split(marker, 1)[1].strip()
            verdict, _, detail = rest.partition(" ")
            return verdict, detail.strip()
    return None


def char_keysym(ch: str) -> int:
    cp = ord(ch)
    if 0x20 <= cp <= 0x7E:  # basic Latin matches the keysym one-to-one
        return cp
    return 0x01000000 | cp  # the portals' universal Unicode rule


# ---------------------------------------------------------------------------
# Linux: xdg-desktop-portal RemoteDesktop + ScreenCast (for absolute coordinates)
# ---------------------------------------------------------------------------
class PortalInput:
    def __init__(self) -> None:
        self.bus = None
        self.rd = None  # RemoteDesktop interface
        self.session = None
        self.stream_id = None
        self._counter = 0

    async def _request(self, call, *args, options: dict):
        """Call a portal method and wait for its Request object's Response."""
        from dbus_fast import Variant
        from dbus_fast.constants import MessageType

        token = f"jarvis{uuid.uuid4().hex[:12]}"
        options = dict(options)
        options["handle_token"] = Variant("s", token)

        sender = self.bus.unique_name[1:].replace(".", "_")
        request_path = f"/org/freedesktop/portal/desktop/request/{sender}/{token}"

        fut = asyncio.get_running_loop().create_future()

        def handler(msg):
            if (
                msg.message_type == MessageType.SIGNAL
                and msg.path == request_path
                and msg.member == "Response"
                and not fut.done()
            ):
                code, results = msg.body
                fut.set_result((code, results))

        self.bus.add_message_handler(handler)
        await call(*args, options)
        try:
            code, results = await asyncio.wait_for(fut, timeout=120)
        finally:
            self.bus.remove_message_handler(handler)
        if code != 0:
            raise RuntimeError(
                f"portal refused (code {code}) — permission not granted?")
        return results

    async def connect(self) -> None:
        # restore_token is single-use: every Start burns the old one and issues
        # a new one. Without a lock, parallel wayland-computer runs raced and
        # burned each other's tokens — and KDE popped the consent dialog in the
        # middle of automation.
        import fcntl

        lock_path = TOKEN_FILE.with_suffix(".lock")
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        await asyncio.to_thread(fcntl.flock, lock_fd, fcntl.LOCK_EX)
        try:
            await self._connect_locked()
        finally:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
            os.close(lock_fd)

    async def _connect_locked(self) -> None:
        from dbus_fast import Variant
        from dbus_fast.aio import MessageBus

        self.bus = await MessageBus().connect()
        intro = await self.bus.introspect(
            "org.freedesktop.portal.Desktop", "/org/freedesktop/portal/desktop"
        )
        proxy = self.bus.get_proxy_object(
            "org.freedesktop.portal.Desktop", "/org/freedesktop/portal/desktop", intro
        )
        self.rd = proxy.get_interface("org.freedesktop.portal.RemoteDesktop")
        self.sc = proxy.get_interface("org.freedesktop.portal.ScreenCast")

        results = await self._request(
            self.rd.call_create_session,
            options={"session_handle_token": Variant("s", f"jarvis{uuid.uuid4().hex[:8]}")},
        )
        self.session = results["session_handle"].value

        select_opts = {
            "types": Variant("u", 3),  # 1 keyboard | 2 pointer
            "persist_mode": Variant("u", 2),  # remember forever
        }
        if TOKEN_FILE.exists():
            select_opts["restore_token"] = Variant("s", TOKEN_FILE.read_text().strip())
        await self._request(self.rd.call_select_devices, self.session, options=select_opts)

        # the portal needs a screen stream for absolute pointer coordinates
        await self._request(
            self.sc.call_select_sources,
            self.session,
            options={"types": Variant("u", 1), "cursor_mode": Variant("u", 1)},
        )

        results = await self._request(self.rd.call_start, self.session, "", options={})
        token = results.get("restore_token")
        if token is not None:
            TOKEN_FILE.parent.mkdir(exist_ok=True)
            os.chmod(TOKEN_FILE.parent, 0o700)
            # the key to silent keyboard/mouse input — owner only
            fd = os.open(TOKEN_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as f:
                f.write(token.value)
            os.chmod(TOKEN_FILE, 0o600)  # the file may have existed with 0644
        streams = results.get("streams")
        if streams is not None and streams.value:
            self.stream_id = streams.value[0][0]

    # --- primitives ---------------------------------------------------------
    async def move(self, x: float, y: float) -> None:
        await self.rd.call_notify_pointer_motion_absolute(
            self.session, {}, self.stream_id, float(x), float(y)
        )

    async def button(self, name: str, pressed: bool) -> None:
        await self.rd.call_notify_pointer_button(
            self.session, {}, BTN[name], 1 if pressed else 0
        )

    async def keysym(self, sym: int, pressed: bool) -> None:
        await self.rd.call_notify_keyboard_keysym(
            self.session, {}, sym, 1 if pressed else 0
        )

    async def scroll(self, dy: float) -> None:
        await self.rd.call_notify_pointer_axis(self.session, {}, 0.0, float(dy))


class LinuxComputer:
    """High-level actions on top of PortalInput + Spectacle."""

    def __init__(self) -> None:
        self._portal: PortalInput | None = None
        self._portal_lock = asyncio.Lock()

    async def _input(self) -> PortalInput:
        # publish ONLY a live portal: a connect() that blew up must not leave a
        # half-corpse in the singleton (inside a long-lived bridge process it
        # would sit there forever), and parallel calls must never see a
        # half-connected object
        if self._portal is not None:
            return self._portal
        async with self._portal_lock:
            if self._portal is None:
                p = PortalInput()
                await p.connect()
                self._portal = p
        return self._portal

    def invalidate_input(self) -> None:
        """Drop the portal (the session died: suspend, xdg-portal restart) —
        the next call reconnects from scratch."""
        self._portal = None

    async def screenshot(self, path: str | None = None) -> str:
        """Screenshot via Spectacle. With retries — and that is not paranoia.

        Spectacle is SINGLE-INSTANCE: while another copy of it is alive (a
        screen recording is running, a dialog is open, a previous instance
        hung), the new one silently defers to the first, returns CODE 0 and
        writes no file. One such miss was enough to take down an entire
        `clickon` call with a traceback: the agent was left with no aim, went
        off to aim blind, typed into the wrong window — a 17-second task turned
        into seventy. Retrying after a pause makes the collision invisible,
        because that busy spell is a short one.

        We wait with a timeout: a hung spectacle would otherwise hold the call
        forever.
        """
        out = _shot_path(path)
        last = ""
        for attempt in range(SHOT_TRIES):
            # an old file at the same path would pass itself off as a fresh
            # shot — the model would be analysing the previous screen
            Path(out).unlink(missing_ok=True)
            proc = await asyncio.create_subprocess_exec(
                # -p: cursor in the shot — the model sees where the click
                # actually landed and corrects, instead of hammering the same
                # spot again
                "spectacle", "-f", "-b", "-n", "-p", "-o", out,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            try:
                await asyncio.wait_for(proc.wait(), SHOT_TIMEOUT)
            except TimeoutError:
                proc.kill()
                last = f"spectacle did not answer within {SHOT_TIMEOUT}s"
            else:
                if proc.returncode != 0:
                    last = f"spectacle exited with code {proc.returncode}"
                elif not Path(out).exists():
                    last = "spectacle wrote no file — another copy has it busy"
                else:
                    return out
            if attempt + 1 < SHOT_TRIES:
                await asyncio.sleep(SHOT_RETRY_PAUSE)
        raise RuntimeError(f"no screenshot after {SHOT_TRIES} tries: {last}")

    async def _glide(self, p: PortalInput, x: int, y: int) -> None:
        """Take the cursor to the target: human-like (arc+tremor) or instant."""
        start = _last_pos()
        if not _human_mode() or start is None:
            # instant mode, or the very first run (no previous position, so
            # nowhere to glide from): jump, and glide from then on
            await p.move(x, y)
        else:
            for px, py, dt in _glide_points(start[0], start[1], x, y):
                await p.move(px, py)
                await asyncio.sleep(dt)
        _save_pos(x, y)

    async def move(self, x: int, y: int) -> None:
        p = await self._input()
        await self._glide(p, x, y)

    async def click(self, x: int, y: int, button: str = "left") -> None:
        p = await self._input()
        await self._glide(p, x, y)
        # "taking aim": a short human pause before the press
        await asyncio.sleep(0.12 + random.random() * 0.13 if _human_mode() else 0.05)
        times = 2 if button == "double" else 1
        btn = "left" if button == "double" else button
        for _ in range(times):
            await p.button(btn, True)
            await asyncio.sleep(0.03 + random.random() * 0.05)
            await p.button(btn, False)
            await asyncio.sleep(0.08)

    async def type_text(self, text: str) -> str:
        # long text typed letter by letter would drag on for half a minute: put
        # it on the clipboard (Klipper DBus — wl-copy may not be installed on
        # KDE) and paste it in one go
        if len(text) > 120 and await self._paste(text):
            return "pasted"
        p = await self._input()
        delays = _type_delays(text) if _human_mode() else [0.012] * len(text)
        for ch, delay in zip(text, delays):
            await asyncio.sleep(delay)
            if ch == "\n":
                sym = KEYSYM["enter"]
            else:
                sym = char_keysym(ch)
            await p.keysym(sym, True)
            await asyncio.sleep(0.02)
            await p.keysym(sym, False)
        return "typed"

    @staticmethod
    async def _klipper(method: str, *args: str) -> tuple[int, str]:
        try:
            proc = await asyncio.create_subprocess_exec(
                "qdbus6", "org.kde.klipper", "/klipper",
                f"org.kde.klipper.klipper.{method}", *args,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            out, _ = await proc.communicate()
            return proc.returncode or 0, out.decode(errors="replace")
        except (FileNotFoundError, OSError):
            # not KDE / no qdbus6: an honest refusal, not a traceback
            return 1, ""

    async def _paste(self, text: str) -> bool:
        """Text to the system clipboard → ctrl+v → put the old clipboard back
        (what we pasted must not sit in Klipper's history and keep turning up
        on the owner's next Ctrl+V).
        False — the clipboard is unavailable, the caller types it out instead.
        An honest limitation: ctrl+v only pastes into GUI fields; in a terminal
        or vim the gesture is a different one — the model is told to check with
        a screenshot after pasting."""
        _, prev = await self._klipper("getClipboardContents")
        code, _ = await self._klipper("setClipboardContents", text)
        if code != 0:
            return False
        await asyncio.sleep(0.15)  # let the clipboard settle
        await self.key("ctrl+v")
        await asyncio.sleep(0.25)  # the target must have time to read it
        await self._klipper("setClipboardContents", prev.rstrip("\n"))
        return True

    async def key(self, combo: str) -> None:
        p = await self._input()
        parts = [s.strip().lower() for s in combo.split("+") if s.strip()]
        syms = []
        for part in parts:
            if part in KEYSYM:
                syms.append(KEYSYM[part])
            elif len(part) == 1:
                syms.append(char_keysym(part))
            else:
                raise ValueError(f"unknown key: {part}")
        for sym in syms:
            await p.keysym(sym, True)
            await asyncio.sleep(0.015)
        for sym in reversed(syms):
            await p.keysym(sym, False)
            await asyncio.sleep(0.015)

    async def scroll(self, dy: int) -> None:
        p = await self._input()
        if not _human_mode():
            await p.scroll(dy)
            return
        # a human turns the wheel in notches, not in one yank
        step = 120.0 if dy > 0 else -120.0
        left = float(dy)
        while abs(left) > 1:
            notch = step if abs(left) >= 120 else left
            await p.scroll(notch)
            left -= notch
            await asyncio.sleep(0.05 + random.random() * 0.07)

    @staticmethod
    async def _exec(*args: str) -> tuple[int, str]:
        """External command → (code, stdout). No binary means code 1, not a
        traceback: on a non-KDE machine that is a legitimate outcome, not a
        breakage."""
        try:
            proc = await asyncio.create_subprocess_exec(
                *args,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            out, _ = await proc.communicate()
            return proc.returncode or 0, out.decode(errors="replace").strip()
        except (FileNotFoundError, OSError):
            return 1, ""

    async def focus(self, needle: str) -> tuple[bool, str]:
        """Activate the window whose name contains needle.

        Returns (found, detail): the window caption on success, the list of
        open windows on a miss. That list is handed back ON PURPOSE: the model
        asked for "Chromium browser window", missed, and with no hint it would
        go guessing synonyms — this way it sees straight away what is actually
        open.
        """
        if not needle.strip():
            raise ValueError("focus needs a non-empty window description")
        marker = f"JARVISFOCUS{uuid.uuid4().hex[:12]}"
        name = f"jarvisfocus{os.getpid()}"
        fd, path = tempfile.mkstemp(prefix="jarvis-focus-", suffix=".js")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(_focus_script(needle, marker))
            code, out = await self._exec(
                "qdbus6", "org.kde.KWin", "/Scripting",
                "org.kde.kwin.Scripting.loadScript", path, name)
            if code != 0:
                raise RuntimeError(
                    "KWin refused the script — KDE Wayland with qdbus6?")
            # loadScript returns the script's NUMBER: with other scripts
            # already loaded, /Scripting/Script0 would point at someone else's
            sid = out.strip() or "0"
            await self._exec("qdbus6", "org.kde.KWin", f"/Scripting/Script{sid}",
                             "org.kde.kwin.Script.run")
            await asyncio.sleep(FOCUS_SETTLE)
            await self._exec("qdbus6", "org.kde.KWin", "/Scripting",
                             "org.kde.kwin.Scripting.unloadScript", name)
            _, journal = await self._exec(
                "journalctl", "--user", "-u", KWIN_UNIT,
                "--since", "-40 seconds", "-o", "cat", "--no-pager")
        finally:
            Path(path).unlink(missing_ok=True)
        answer = _focus_answer(journal, marker)
        if answer is None:
            raise RuntimeError("KWin ran the script, but the journal is silent")
        verdict, detail = answer
        return verdict == "OK", detail


class WindowsComputer:
    """pyautogui: on Windows everything is available without portals."""

    async def screenshot(self, path: str | None = None) -> str:
        import pyautogui

        out = _shot_path(path)
        await asyncio.to_thread(lambda: pyautogui.screenshot(out))
        return out

    @staticmethod
    def _dur(x: int, y: int) -> float:
        """Glide duration as on Linux; pyautogui can do the tweening itself."""
        if not _human_mode():
            return 0.0
        pos = _last_pos() or (x, y)
        d = math.hypot(x - pos[0], y - pos[1])
        return min(0.9, 0.25 + d / 2200.0) if d >= 3 else 0.0

    async def move(self, x: int, y: int) -> None:
        import pyautogui

        await asyncio.to_thread(pyautogui.moveTo, x, y, self._dur(x, y))
        _save_pos(x, y)

    async def click(self, x: int, y: int, button: str = "left") -> None:
        import pyautogui

        await asyncio.to_thread(pyautogui.moveTo, x, y, self._dur(x, y))
        _save_pos(x, y)
        if _human_mode():
            await asyncio.sleep(0.12 + random.random() * 0.13)
        if button == "double":
            await asyncio.to_thread(pyautogui.doubleClick, x, y)
        else:
            await asyncio.to_thread(pyautogui.click, x, y, button=button)

    async def type_text(self, text: str) -> str:
        import pyautogui

        interval = 0.06 if _human_mode() else 0.02
        await asyncio.to_thread(pyautogui.typewrite, text, interval)
        return "typed"

    async def focus(self, needle: str) -> tuple[bool, str]:
        """No window switching on Windows yet. The refusal is HONEST and one
        line long: a silent "done" would send the model typing into the wrong
        window and then working out where its text went."""
        raise RuntimeError(
            "focus is not implemented on Windows — switch windows yourself")

    async def key(self, combo: str) -> None:
        import pyautogui

        keys = [s.strip().lower() for s in combo.split("+") if s.strip()]
        await asyncio.to_thread(pyautogui.hotkey, *keys)

    async def scroll(self, dy: int) -> None:
        import pyautogui

        await asyncio.to_thread(pyautogui.scroll, -dy)


def Computer():
    if sys.platform == "win32":
        return WindowsComputer()
    return LinuxComputer()


def _load_aimer():
    """Resolve WCU_AIMER='module:function' into a callable, or None.

    Kept deliberately dumb: no plugin registry, no entry points. Whatever
    vision model you run locally, you already have a function that takes a
    PNG path and a description and returns coordinates — just name it here.
    """
    spec = os.environ.get("WCU_AIMER")
    if not spec or ":" not in spec:
        return None
    mod_name, _, func_name = spec.partition(":")
    try:
        import importlib
        return getattr(importlib.import_module(mod_name), func_name)
    except (ImportError, AttributeError):
        return None


# ---------------------------------------------------------------------------
# CLI — meant to be called by an agent, one line of output per command
# ---------------------------------------------------------------------------
def cli() -> None:
    parser = argparse.ArgumentParser(
        prog="wayland-computer",
        description="Desktop control on native Wayland: click, type (Unicode "
                    "included), press keys, focus windows, capture the screen.",
        epilog="Exit codes: 0 done, 2 bad arguments, 3 not found, 1 other.\n"
               "Env: WCU_HOME, WCU_INPUT_STYLE=instant, WCU_AIMER=module:func",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("screenshot", help="capture the screen")
    p.add_argument("path", nargs="?", default=None)

    p = sub.add_parser("click", help="click at coordinates")
    p.add_argument("x", type=int)
    p.add_argument("y", type=int)
    p.add_argument("button", nargs="?", default="left",
                   choices=["left", "right", "middle", "double"])

    p = sub.add_parser("move", help="move the cursor")
    p.add_argument("x", type=int)
    p.add_argument("y", type=int)

    p = sub.add_parser("type", help="type text (Unicode works)")
    p.add_argument("text")

    p = sub.add_parser("key", help="press a combo, e.g. ctrl+alt+t")
    p.add_argument("combo")

    p = sub.add_parser("scroll", help="scroll (negative scrolls up)")
    p.add_argument("dy", type=int)

    p = sub.add_parser("focus", help="focus a window by substring of its name")
    p.add_argument("window")

    p = sub.add_parser("find", help="locate an element on screen (needs an aimer plugin)")
    p.add_argument("target")

    p = sub.add_parser("clickon", help="locate an element by description and click it")
    p.add_argument("target")
    p.add_argument("button", nargs="?", default="left",
                   choices=["left", "right", "middle", "double"])

    args = parser.parse_args()

    async def run() -> None:
        c = Computer()
        if args.cmd == "screenshot":
            print(await c.screenshot(args.path))
        elif args.cmd == "click":
            await c.click(args.x, args.y, args.button)
            print(f"click {args.button} @ {args.x},{args.y}")
        elif args.cmd == "move":
            await c.move(args.x, args.y)
            print(f"move @ {args.x},{args.y}")
        elif args.cmd == "type":
            mode = await c.type_text(args.text)
            # honest report: "pasted" = came in via the clipboard (in a
            # terminal or vim it may not have worked — the model checks with a
            # screenshot)
            print(f"{mode or 'typed'} {len(args.text)} chars")
        elif args.cmd == "key":
            await c.key(args.combo)
            print(f"key {args.combo}")
        elif args.cmd == "scroll":
            await c.scroll(args.dy)
            print(f"scroll {args.dy}")
        elif args.cmd == "focus":
            hit, detail = await c.focus(args.window)
            if not hit:
                # Exit 3 is the same "not found" that clickon returns, so an
                # agent only has to learn one code. The list of open windows
                # goes on the SAME line, so the second attempt can be informed
                # instead of guessing words.
                print(f"no window matching '{args.window}'. Open: {detail or 'none'}")
                sys.exit(3)
            print(f"focus '{detail}'")
        elif args.cmd in ("find", "clickon"):
            # Aiming: fresh screenshot -> a vision model locates the element.
            # The aimer is a plugin, because everyone runs a different model.
            # Point WCU_AIMER at "module:function"; it gets (image_path, target)
            # and returns (x, y) or None. Not configured or no hit -> exit 3,
            # and the caller falls back to aiming by itself.
            aimer = _load_aimer()
            if aimer is None:
                print("no aimer configured — set WCU_AIMER='module:function'",
                      file=sys.stderr)
                sys.exit(3)

            shot = await c.screenshot()
            xy = await asyncio.to_thread(aimer, shot, args.target)
            if xy is None:
                print("not found (or the aimer is unavailable)")
                sys.exit(3)
            if args.cmd == "find":
                print(f"{xy[0]} {xy[1]}")
            else:
                await c.click(xy[0], xy[1], args.button)
                print(f"click {args.button} @ {xy[0]},{xy[1]} — '{args.target}'")

    try:
        asyncio.run(run())
    except SystemExit:
        raise                      # exit 3 from find/clickon/focus is contract
    except ValueError as e:
        print(f"{args.cmd}: {e}", file=sys.stderr)
        sys.exit(2)
    except Exception as e:         # noqa: BLE001 — exit code beats the stack
        # ONE line instead of a traceback. This output is read by a MODEL, not
        # a human: 1400 characters of Python stack full of absolute paths it
        # has to read in full, can understand nothing from, and spends a turn
        # on. That is exactly what happened on a live run: `spectacle wrote no
        # screenshot` arrived as a stack, and the agent dropped its aim and
        # went off poking blind.
        print(f"{args.cmd}: {type(e).__name__}: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    cli()
