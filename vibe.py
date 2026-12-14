#!/usr/bin/env python3
"""
vibe - keep your machine awake while Claude Code cooks.

A curses TUI that blocks sleep while a session runs, with a timer or on
infinite. The OS is detected automatically:

  Linux  systemd-inhibit --what=sleep:idle:handle-lid-switch
         The inhibitor's child reads from a pipe held open by this process.
  macOS  caffeinate -i -s -w <vibe's pid>
         caffeinate watches vibe's pid and exits with it.

Either way the lock dies with vibe, even on SIGKILL, so nothing can be left
behind keeping your machine awake.
"""

from __future__ import annotations

import argparse
import curses
import locale
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from datetime import datetime, timedelta

__version__ = "1.0.0"

APP_NAME = "vibe"
INHIBIT_WHAT = "sleep:idle:handle-lid-switch"
INHIBIT_WHY = "vibe: keeping Claude Code alive"
MAX_SECONDS = 99 * 3600 + 59 * 60 + 59
INFINITE = math.inf

FRAME_MS = 100          # redraw / input poll interval
ANIM_STEP = 0.12        # seconds per animation frame
MSG_SECONDS = 4.0       # how long status messages stay up
QUIT_CONFIRM = 3.0      # window for the "press q again" confirmation

LOGO = [
    "██╗   ██╗██╗██████╗ ███████╗",
    "██║   ██║██║██╔══██╗██╔════╝",
    "██║   ██║██║██████╔╝█████╗  ",
    "╚██╗ ██╔╝██║██╔══██╗██╔══╝  ",
    " ╚████╔╝ ██║██████╔╝███████╗",
    "  ╚═══╝  ╚═╝╚═════╝ ╚══════╝",
]
SUBTITLE = "keep your machine awake while claude cooks"
SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"

# 3x5 pixel font for the big clock; each pixel is drawn two cells wide.
FONT = {
    "0": ["###", "#.#", "#.#", "#.#", "###"],
    "1": [".#.", "##.", ".#.", ".#.", "###"],
    "2": ["###", "..#", "###", "#..", "###"],
    "3": ["###", "..#", ".##", "..#", "###"],
    "4": ["#.#", "#.#", "###", "..#", "..#"],
    "5": ["###", "#..", "###", "..#", "###"],
    "6": ["###", "#..", "###", "#.#", "###"],
    "7": ["###", "..#", "..#", "..#", "..#"],
    "8": ["###", "#.#", "###", "#.#", "###"],
    "9": ["###", "#.#", "###", "..#", "###"],
    ":": [".", "#", ".", "#", "."],
    "∞": [".##...##.", "#..#.#..#", "#...#...#", "#..#.#..#", ".##...##."],
}
BIG_H = 5

# (action, label). The toggle label is filled in at draw time.
BUTTON_ROWS = [
    [("sub1h", "−1h"), ("sub15", "−15m"), ("add15", "+15m"),
     ("add1h", "+1h"), ("add5h", "+5h"), ("inf", "∞")],
    [("toggle", ""), ("reset", "↺ RESET"), ("quit", "✕ QUIT")],
]
ADJUST = {"sub1h": -3600, "sub15": -900, "add15": 900, "add1h": 3600, "add5h": 5 * 3600}

HINTS = [("←→↑↓", "move"), ("enter", "press"), ("s", "start/stop"), ("i", "∞"),
         ("1-9", "+hours"), ("+/-", "15m"), ("r", "reset"), ("q", "quit")]


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #

IS_MAC = sys.platform == "darwin"

# A monotonic clock that keeps counting while the machine is asleep, so a timer
# still ends on time if the machine suspends anyway (e.g. a Mac lid closed on
# battery). Linux: CLOCK_BOOTTIME. macOS: CLOCK_MONOTONIC (counts sleep there).
if hasattr(time, "CLOCK_BOOTTIME"):
    _CLOCK = time.CLOCK_BOOTTIME
elif IS_MAC and hasattr(time, "CLOCK_MONOTONIC"):
    _CLOCK = time.CLOCK_MONOTONIC
else:
    _CLOCK = None


def now() -> float:
    if _CLOCK is not None:
        try:
            return time.clock_gettime(_CLOCK)
        except OSError:
            pass
    return time.monotonic()


def notify(title: str, body: str, mac: bool = IS_MAC) -> subprocess.Popen | None:
    """Fire-and-forget desktop notification. Returns the child to reap."""
    if mac:
        exe = shutil.which("osascript")
        cmd = [exe, "-e", f"display notification {applescript_str(body)} "
                          f"with title {applescript_str(title)}"] if exe else None
    else:
        exe = shutil.which("notify-send")
        cmd = [exe, "-a", APP_NAME, title, body] if exe else None
    if not cmd:
        return None
    try:
        return subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError:
        return None


def applescript_str(text: str) -> str:
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def hms(secs: float) -> str:
    s = max(0, int(secs))
    h, rem = divmod(s, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


def human(secs: float) -> str:
    s = max(0, int(math.ceil(secs)))
    h, rem = divmod(s, 3600)
    m, s = divmod(rem, 60)
    parts = []
    if h:
        parts.append(f"{h}h")
    if m:
        parts.append(f"{m}m")
    if s and not h:
        parts.append(f"{s}s")
    return " ".join(parts) or "0s"


def render_big(text: str) -> list[str]:
    rows = [""] * BIG_H
    for i, ch in enumerate(text):
        glyph = FONT[ch]
        for r in range(BIG_H):
            if i:
                rows[r] += " "
            rows[r] += glyph[r].replace("#", "██").replace(".", "  ")
    return rows


def ends_at(secs: float) -> str:
    when = datetime.now() + timedelta(seconds=secs)
    today = datetime.now().date()
    if when.date() == today:
        return when.strftime("%H:%M")
    if when.date() == today + timedelta(days=1):
        return when.strftime("tomorrow %H:%M")
    return when.strftime("%a %H:%M")


_UNIT_RE = re.compile(r"(?:(?P<h>\d+(?:\.\d+)?)h)?(?:(?P<m>\d+)m)?(?:(?P<s>\d+)s)?")


def parse_duration(text: str) -> float:
    """'2h', '90m', '1h30m', '45s', '1:30', '3' (= hours), 'inf'."""
    t = text.strip().lower().replace(" ", "")
    if t in ("inf", "infinite", "infinity", "forever", "∞"):
        return INFINITE
    secs: float | None = None
    if re.fullmatch(r"\d+(?:\.\d+)?", t):
        secs = float(t) * 3600
    elif m := re.fullmatch(r"(\d+):([0-5]?\d)", t):
        secs = int(m[1]) * 3600 + int(m[2]) * 60
    elif t and (m := _UNIT_RE.fullmatch(t)):
        secs = float(m["h"] or 0) * 3600 + int(m["m"] or 0) * 60 + int(m["s"] or 0)
    if secs is None:
        raise argparse.ArgumentTypeError(
            f"can't read {text!r} — try 2h, 90m, 1h30m, 1:30, 3 or inf")
    secs = round(secs)
    if secs <= 0:
        raise argparse.ArgumentTypeError("duration must be more than zero")
    if secs > MAX_SECONDS:
        raise argparse.ArgumentTypeError("max is 99h 59m — use 'inf' for longer")
    return float(secs)


# --------------------------------------------------------------------------- #
# the sleep inhibitor
# --------------------------------------------------------------------------- #

class Inhibitor:
    """Blocks sleep for as long as its child process is alive.

    Linux uses systemd-inhibit, macOS uses caffeinate. On anything else
    `available` is False and the UI says so.
    """

    def __init__(self, platform: str | None = None) -> None:
        self.platform = platform or sys.platform
        self.mac = self.platform == "darwin"
        self.linux = self.platform.startswith("linux")
        self.proc: subprocess.Popen | None = None
        self.error = ""
        if self.mac:
            self.tool = "caffeinate"
            # caffeinate can't stop lid-close sleep on battery; macOS forces it
            self.blocks = "sleep · idle blocked · keep the lid open"
        else:
            self.tool = "systemd-inhibit"
            self.blocks = "sleep · idle · lid-close blocked"
        self.exe = shutil.which(self.tool) if (self.mac or self.linux) else None
        if self.mac or self.linux:
            self.missing = f"{self.tool} not found"
        else:
            self.missing = f"{self.platform} isn't supported (Linux or macOS only)"

    @property
    def available(self) -> bool:
        return self.exe is not None

    def command(self) -> list[str]:
        if self.mac:
            # -i: no idle sleep, -s: no system sleep (on AC power),
            # -w: exit as soon as vibe's process exits, however it dies.
            return [self.exe, "-i", "-s", "-w", str(os.getpid())]
        # `cat` blocks on our pipe. If we die in any way the pipe closes,
        # cat exits, systemd-inhibit exits and the lock goes with it.
        return [self.exe, f"--what={INHIBIT_WHAT}", f"--who={APP_NAME}",
                f"--why={INHIBIT_WHY}", "--mode=block", "cat"]

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def start(self) -> bool:
        if self.alive():
            return True
        self.error = ""
        if not self.exe:
            self.error = self.missing
            return False
        try:
            self.proc = subprocess.Popen(
                self.command(),
                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE, start_new_session=True,
            )
        except OSError as e:
            self.proc = None
            self.error = str(e)
            return False
        try:
            self.proc.wait(timeout=0.3)   # fail fast if it's refused
        except subprocess.TimeoutExpired:
            return True
        self.error = self._reap()
        return False

    def died_error(self) -> str | None:
        """If the lock was lost behind our back, return why (once)."""
        if self.proc is not None and self.proc.poll() is not None:
            return self._reap()
        return None

    def _reap(self) -> str:
        p, self.proc = self.proc, None
        if p is None:
            return ""
        err = ""
        try:
            if p.stderr:
                err = p.stderr.read().decode(errors="replace").strip()
        except (OSError, ValueError):
            pass
        self._close(p)
        lines = [ln for ln in err.splitlines() if ln.strip()]
        return lines[-1] if lines else f"{self.tool} exited with code {p.returncode}"

    def stop(self) -> None:
        p, self.proc = self.proc, None
        if p is None:
            return
        try:
            if p.stdin:
                p.stdin.close()            # Linux: EOF -> cat exits -> lock released
        except OSError:
            pass
        if self.mac:                       # caffeinate ignores stdin: ask it to quit
            try:
                p.terminate()
            except OSError:
                pass
        try:
            p.wait(timeout=1.0)
        except subprocess.TimeoutExpired:
            for sig in (signal.SIGTERM, signal.SIGKILL):
                try:
                    os.killpg(p.pid, sig)
                except (ProcessLookupError, PermissionError):
                    break
                try:
                    p.wait(timeout=1.0)
                    break
                except subprocess.TimeoutExpired:
                    continue
        self._close(p)

    @staticmethod
    def _close(p: subprocess.Popen) -> None:
        for f in (p.stdin, p.stderr):
            try:
                if f:
                    f.close()
            except OSError:
                pass


# --------------------------------------------------------------------------- #
# the app
# --------------------------------------------------------------------------- #

class App:
    def __init__(self, scr, inhibitor: Inhibitor, autostart: float | None) -> None:
        self.scr = scr
        self.inh = inhibitor

        # session state
        self.running = False
        self.infinite = True        # default: behave like the old alias
        self.remaining = 0.0        # configured / paused seconds (timer mode)
        self.end_at: float | None = None
        self.total = 0.0            # for the progress bar
        self.started_at: float | None = None
        self.awake_total = 0.0      # summed over all sessions, for the exit summary

        # ui state
        self.focus = [1, 0]         # START
        self.msg = ("", 0, 0.0)     # text, attr, expires_at (inf = sticky)
        self.quit_armed_until = 0.0
        self.hitboxes: list[tuple[int, int, int, int, int, int]] = []
        self.row_centers: list[list[int]] = []
        self.phase = 0
        self.last_anim = now()
        self.children: list[subprocess.Popen] = []

        self._setup_curses()
        self._init_colors()

        if not self.inh.available:
            self.say(f"{self.inh.missing} — vibe can't block sleep here",
                     self.c["bad"], sticky=True)
        elif autostart is not None:
            if autostart == INFINITE:
                self.infinite = True
            else:
                self.infinite = False
                self.remaining = autostart
            self.start()

    # ---- setup ----------------------------------------------------------- #

    def _setup_curses(self) -> None:
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        try:
            curses.set_escdelay(25)
        except (AttributeError, curses.error):
            pass
        self.scr.keypad(True)
        self.scr.timeout(FRAME_MS)
        try:
            curses.mousemask(curses.BUTTON1_PRESSED | curses.BUTTON1_CLICKED)
            curses.mouseinterval(0)
        except curses.error:
            pass

    def _init_colors(self) -> None:
        B = curses.A_BOLD
        self.c = {"accent": B, "good": B, "warn": B, "bad": B,
                  "pink": B, "dim": curses.A_DIM, "text": 0}
        self.grad = [B]
        self.grad_static = [B] * len(LOGO)
        if not curses.has_colors():
            return
        curses.start_color()
        try:
            curses.use_default_colors()
            bg = -1
        except curses.error:
            bg = curses.COLOR_BLACK
        rich = curses.COLORS >= 256

        n = 0

        def pair(fg: int) -> int:
            nonlocal n
            n += 1
            curses.init_pair(n, fg, bg)
            return curses.color_pair(n)

        if rich:
            self.c.update(accent=pair(81) | B, good=pair(84) | B, warn=pair(221) | B,
                          bad=pair(203) | B, pink=pair(213) | B, dim=pair(244))
            ramp = [201, 165, 129, 93, 99, 105, 111, 117, 123, 51]
        else:
            self.c.update(accent=pair(curses.COLOR_CYAN) | B, good=pair(curses.COLOR_GREEN) | B,
                          warn=pair(curses.COLOR_YELLOW) | B, bad=pair(curses.COLOR_RED) | B,
                          pink=pair(curses.COLOR_MAGENTA) | B,
                          dim=pair(curses.COLOR_WHITE) | curses.A_DIM)
            ramp = [curses.COLOR_MAGENTA, curses.COLOR_MAGENTA, curses.COLOR_BLUE,
                    curses.COLOR_BLUE, curses.COLOR_CYAN, curses.COLOR_CYAN]
        ramp_attrs = [pair(col) | B for col in ramp]
        # pink -> cyan for the idle logo, and a looping wave when awake
        last = len(ramp_attrs) - 1
        self.grad_static = [ramp_attrs[round(i * last / (len(LOGO) - 1))] for i in range(len(LOGO))]
        self.grad = ramp_attrs + ramp_attrs[-2:0:-1]

    # ---- state ----------------------------------------------------------- #

    def say(self, text: str, attr: int = 0, secs: float = MSG_SECONDS, sticky: bool = False) -> None:
        self.msg = (text, attr, math.inf if sticky else now() + secs)

    def remaining_now(self) -> float:
        if self.running and not self.infinite and self.end_at is not None:
            return max(0.0, self.end_at - now())
        return self.remaining

    def elapsed(self) -> float:
        return now() - self.started_at if self.running and self.started_at is not None else 0.0

    def start(self) -> None:
        if self.running:
            return
        if not self.infinite and self.remaining <= 0:
            self.say("Add some time first (+15m, +1h, +5h) or pick ∞", self.c["warn"])
            return
        if not self.inh.start():
            self.say(f"Couldn't block sleep: {self.inh.error}", self.c["bad"], secs=10)
            return
        t = now()
        self.running = True
        self.started_at = t
        self.quit_armed_until = 0.0
        if self.infinite:
            self.end_at = None
            self.say("Staying awake until you stop it", self.c["good"])
        else:
            self.end_at = t + self.remaining
            self.total = self.remaining
            self.say(f"Staying awake for {human(self.remaining)}", self.c["good"])

    def stop(self) -> float:
        """Release the lock. Returns time that was left on the timer."""
        if not self.running:
            return self.remaining
        left = self.remaining_now()
        self.inh.stop()
        self.awake_total += self.elapsed()
        self.running = False
        self.started_at = None
        self.end_at = None
        self.quit_armed_until = 0.0
        if not self.infinite:
            self.remaining = left
        return left

    def toggle(self) -> None:
        if not self.running:
            self.start()
            return
        left = self.stop()
        extra = f" · {human(left)} left on the timer" if not self.infinite and left >= 1 else ""
        self.say(f"Stopped — your PC can sleep normally{extra}", self.c["warn"])

    def reset(self) -> None:
        self.stop()
        self.infinite = True
        self.remaining = 0.0
        self.total = 0.0
        self.say("Reset — back to ∞, not running", self.c["accent"])

    def toggle_infinite(self) -> None:
        if not self.infinite:
            self.infinite = True
            if self.running:
                self.end_at = None
                self.remaining = 0.0
                self.say("∞ Infinite — staying awake until you stop it", self.c["pink"])
            else:
                self.say("∞ Infinite selected — press START", self.c["pink"])
        elif self.running:
            self.say("Already infinite — press +time to switch to a timer, or STOP", self.c["warn"])
        else:
            self.infinite = False
            if self.remaining > 0:
                self.say(f"Timer mode: {human(self.remaining)}", self.c["accent"])
            else:
                self.say("Timer mode — add some time with the + buttons", self.c["accent"])

    def adjust(self, delta: float) -> None:
        if self.infinite:
            if delta < 0:
                self.say("∞ has no timer to shorten — press + to switch to a timer", self.c["warn"])
                return
            self.infinite = False
            if self.running:
                self.end_at = now() + delta
                self.total = delta
                self.say(f"Switched to a timer: {human(delta)} from now", self.c["accent"])
            else:
                self.remaining = delta
                self.say(f"Timer mode: {human(delta)}", self.c["accent"])
            return

        cur = self.remaining_now()
        new = min(max(cur + delta, 0.0), float(MAX_SECONDS))
        if delta > 0 and cur >= MAX_SECONDS - 1:
            self.say("Maxed out at 99h 59m — try ∞ instead", self.c["warn"])
            return
        if delta < 0 and cur <= 0:
            self.say("Timer is already at zero", self.c["warn"])
            return

        if self.running:
            # never end a live session by accident: minus stops at 1 minute left
            if new < 60:
                if cur <= 60:
                    self.say("Under a minute left — press STOP to end now", self.c["warn"])
                    return
                new = 60.0
            self.end_at = now() + new
            self.total = max(self.total + delta, new)
        else:
            self.remaining = new

        sign = "+" if delta > 0 else "−"
        note = "  (capped at 99h 59m)" if cur + delta > MAX_SECONDS else ""
        self.say(f"{sign}{human(abs(delta))} → {human(new)} on the timer{note}", self.c["accent"])

    def finish(self) -> None:
        self.stop()
        self.remaining = 0.0
        self.say("Time's up — your PC can sleep again", self.c["good"], secs=30)
        try:
            curses.beep()
        except curses.error:
            pass
        child = notify("vibe", "Time's up — your machine can sleep again.", mac=self.inh.mac)
        if child is not None:
            self.children.append(child)

    def tick(self) -> None:
        t = now()
        if self.running:
            err = self.inh.died_error()
            if err is not None:
                self.awake_total += self.elapsed()
                left = self.remaining_now()
                self.running = False
                self.started_at = None
                self.end_at = None
                if not self.infinite:
                    self.remaining = left
                self.say(f"Sleep lock was lost: {err}", self.c["bad"], sticky=True)
            elif not self.infinite and self.end_at is not None and t >= self.end_at:
                self.finish()
        if t - self.last_anim >= ANIM_STEP:
            self.phase += 1
            self.last_anim = t
        self.children = [p for p in self.children if p.poll() is None]

    # ---- input ----------------------------------------------------------- #

    def activate(self, action: str) -> bool:
        """Run a button action. Returns True when the app should quit."""
        if action in ADJUST:
            self.adjust(ADJUST[action])
        elif action == "inf":
            self.toggle_infinite()
        elif action == "toggle":
            self.toggle()
        elif action == "reset":
            self.reset()
        elif action == "quit":
            return self.request_quit()
        return False

    def request_quit(self) -> bool:
        if not self.running or now() < self.quit_armed_until:
            return True
        self.quit_armed_until = now() + QUIT_CONFIRM
        self.say("Press q again to quit — your PC will be allowed to sleep", self.c["warn"],
                 secs=QUIT_CONFIRM)
        return False

    def move(self, dr: int, dc: int) -> None:
        r, c = self.focus
        if dc:
            flat = [(ri, ci) for ri, row in enumerate(BUTTON_ROWS) for ci in range(len(row))]
            i = (flat.index((r, c)) + dc) % len(flat)
            self.focus = list(flat[i])
            return
        r2 = (r + dr) % len(BUTTON_ROWS)
        if len(self.row_centers) == len(BUTTON_ROWS) and self.row_centers[r]:
            cx = self.row_centers[r][c]
            c2 = min(range(len(self.row_centers[r2])), key=lambda j: abs(self.row_centers[r2][j] - cx))
        else:
            c2 = min(c, len(BUTTON_ROWS[r2]) - 1)
        self.focus = [r2, c2]

    def read_escape(self) -> int | None:
        """After a bare ESC: decode a raw arrow sequence ncurses didn't catch.
        Returns a KEY_* code, 27 for a lone Esc press, or None to ignore."""
        arrows = {ord("A"): curses.KEY_UP, ord("B"): curses.KEY_DOWN,
                  ord("C"): curses.KEY_RIGHT, ord("D"): curses.KEY_LEFT,
                  ord("Z"): curses.KEY_BTAB}
        self.scr.nodelay(True)
        try:
            nxt = self.scr.getch()
            if nxt == -1:
                return 27
            if nxt not in (ord("["), ord("O")):
                return None                       # Alt+key: ignore
            seq = []
            for _ in range(16):                   # CSI params ... final byte
                c = self.scr.getch()
                if c == -1:
                    break
                seq.append(c)
                if 0x40 <= c <= 0x7E:
                    break
            return arrows.get(seq[-1]) if seq else None
        finally:
            self.scr.nodelay(False)
            self.scr.timeout(FRAME_MS)

    def handle_key(self, ch: int) -> bool:
        if ch == 27:
            ch = self.read_escape()
            if ch is None:
                return False
        if ch == curses.KEY_RESIZE:
            return False
        if ch == curses.KEY_MOUSE:
            return self.handle_mouse()
        if ch in (curses.KEY_LEFT, ord("h")):
            self.move(0, -1)
        elif ch in (curses.KEY_RIGHT, ord("l"), 9):          # 9 = Tab
            self.move(0, 1)
        elif ch == curses.KEY_BTAB:
            self.move(0, -1)
        elif ch in (curses.KEY_UP, ord("k")):
            self.move(-1, 0)
        elif ch in (curses.KEY_DOWN, ord("j")):
            self.move(1, 0)
        elif ch in (10, 13, 32, curses.KEY_ENTER):
            r, c = self.focus
            return self.activate(BUTTON_ROWS[r][c][0])
        elif ch in (ord("s"), ord("S")):
            self.toggle()
        elif ch in (ord("i"), ord("I")):
            self.toggle_infinite()
        elif ch in (ord("r"), ord("R")):
            self.reset()
        elif ch in (ord("q"), ord("Q"), 27):                  # 27 = Esc
            return self.request_quit()
        elif ord("1") <= ch <= ord("9"):
            self.adjust((ch - ord("0")) * 3600)
        elif ch in (ord("+"), ord("=")):
            self.adjust(900)
        elif ch in (ord("-"), ord("_")):
            self.adjust(-900)
        elif ch == 12:                                         # Ctrl-L
            self.scr.clear()
        return False

    def handle_mouse(self) -> bool:
        try:
            _, mx, my, _, bstate = curses.getmouse()
        except curses.error:
            return False
        if not bstate & (curses.BUTTON1_PRESSED | curses.BUTTON1_CLICKED):
            return False
        for y, x, hh, ww, r, c in self.hitboxes:
            if y <= my < y + hh and x <= mx < x + ww:
                self.focus = [r, c]
                return self.activate(BUTTON_ROWS[r][c][0])
        return False

    # ---- drawing primitives --------------------------------------------- #

    def put(self, y: int, x: int, text: str, attr: int = 0) -> None:
        h, w = self.scr.getmaxyx()
        if y < 0 or y >= h or x >= w or not text:
            return
        if x < 0:
            text, x = text[-x:], 0
        text = text[: w - x]
        if not text:
            return
        try:
            self.scr.addstr(y, x, text, attr)
        except curses.error:
            pass   # writing the bottom-right cell raises after succeeding

    def center(self, y: int, text: str, attr: int = 0) -> None:
        w = self.scr.getmaxyx()[1]
        if len(text) > w:
            text = text[: max(0, w - 1)] + "…"
        self.put(y, max(0, (w - len(text)) // 2), text, attr)

    def center_segments(self, y: int, segs: list[tuple[str, int]]) -> None:
        w = self.scr.getmaxyx()[1]
        x = max(0, (w - sum(len(t) for t, _ in segs)) // 2)
        for text, attr in segs:
            self.put(y, x, text, attr)
            x += len(text)

    # ---- view model ------------------------------------------------------ #

    def clock_text(self) -> str:
        return "∞" if self.infinite else hms(math.ceil(self.remaining_now()))

    def clock_attr(self) -> int:
        if self.running:
            if self.infinite:
                return self.c["pink"]
            return self.c["warn"] if self.remaining_now() < 60 else self.c["good"]
        if self.infinite or self.remaining > 0:
            return self.c["accent"]
        return self.c["dim"]

    def status_segments(self) -> list[tuple[str, int]]:
        if not self.inh.available:
            return [(" ! UNAVAILABLE ", self.c["bad"] | curses.A_REVERSE),
                    (f"  {self.inh.missing}", self.c["dim"])]
        if self.running:
            spin = SPINNER[self.phase % len(SPINNER)]
            return [(f"{spin} ", self.c["good"]),
                    (" ● AWAKE ", self.c["good"] | curses.A_REVERSE),
                    (f"  {self.inh.blocks}", self.c["dim"])]
        return [(" ○ OFF ", self.c["dim"] | curses.A_REVERSE),
                ("  your PC can sleep normally", self.c["dim"])]

    def subline(self) -> str:
        if self.running and self.infinite:
            return f"awake for {hms(self.elapsed())} · until you stop it"
        if self.running:
            rem = self.remaining_now()
            return f"ends at {ends_at(rem)} · awake for {hms(self.elapsed())}"
        if self.infinite:
            return "press START to stay awake until you stop it"
        if self.remaining > 0:
            return f"press START to stay awake for {human(self.remaining)}"
        return "add time with the + buttons, or choose ∞"

    def labels(self) -> list[list[str]]:
        toggle = "■ STOP" if self.running else "▶ START"
        return [[toggle if a == "toggle" else lbl for a, lbl in row] for row in BUTTON_ROWS]

    def button_attr(self, action: str) -> int:
        if action == "toggle":
            return self.c["bad"] if self.running else self.c["good"]
        if action == "inf":
            return self.c["pink"] if self.infinite else self.c["text"]
        if action in ("sub1h", "sub15") and (self.infinite or self.remaining_now() <= 0):
            return self.c["dim"]
        return self.c["text"]

    # ---- layout ---------------------------------------------------------- #

    def layout_buttons(self, w: int, boxed: bool):
        """Pick the roomiest button style that fits. Returns (boxed, pad, rows)
        where rows is a list of [(inner_label, inner_width, x)] per row."""
        labels = self.labels()
        styles = ([(True, 2, True), (True, 1, True)] if boxed else []) + \
                 [(False, 1, True), (False, 0, True), (False, 0, False)]
        for is_box, pad, uniform in styles:
            gap = 2 if is_box else 1
            rows = []
            fits = True
            for row in labels:
                lw = max(len(s) for s in row)
                widths = [(lw if uniform else len(s)) + 2 * pad for s in row]
                total = sum(w_ + 2 for w_ in widths) + gap * (len(row) - 1)
                if total > w - 2:
                    fits = False
                x = (w - total) // 2
                items = []
                for s, iw in zip(row, widths):
                    left = (iw - len(s)) // 2
                    items.append(((" " * left + s).ljust(iw), iw, x))
                    x += iw + 2 + gap
                rows.append(items)
            if fits or (is_box, pad, uniform) == styles[-1]:
                return is_box, rows
        raise AssertionError("unreachable")

    def plan(self, h: int, w: int):
        big_w = len(render_big("00:00:00")[0])
        opts = {"logo": w >= len(LOGO[0]) + 2, "subtitle": w >= len(SUBTITLE) + 2,
                "gaps": True, "big": w >= big_w + 2, "boxed": True, "progress": True}

        def build():
            boxed, rows = self.layout_buttons(w, opts["boxed"])
            s: list[tuple[str, int]] = []
            if opts["logo"]:
                s.append(("logo", len(LOGO)))
                if opts["subtitle"]:
                    s.append(("subtitle", 1))
                s.append(("gap", 1))
            s.append(("status", 1))
            if opts["gaps"]:
                s.append(("gap", 1))
            s.append(("clock", BIG_H if opts["big"] else 1))
            s.append(("sub", 1))
            if opts["progress"]:
                s.append(("progress", 1))
            s.append(("gap", 1))
            s.append(("buttons", 6 if boxed else (3 if opts["gaps"] else 2)))
            return s, boxed, rows

        def fits(s) -> bool:
            return sum(hh for _, hh in s) <= h

        secs, boxed, rows = build()
        dropped: list[str] = []
        for key in ("subtitle", "gaps", "boxed", "big", "logo", "progress"):
            if fits(secs):
                break
            if opts[key]:
                opts[key] = False
                dropped.append(key)
                secs, boxed, rows = build()
        # dropping something big (e.g. the logo) may free room for earlier drops
        for key in reversed(dropped[:-1]):
            opts[key] = True
            trial = build()
            if fits(trial[0]):
                secs, boxed, rows = trial
            else:
                opts[key] = False
        return secs, opts, boxed, rows

    # ---- drawing --------------------------------------------------------- #

    def draw(self) -> None:
        self.scr.erase()
        h, w = self.scr.getmaxyx()
        self.hitboxes = []
        if h < 12 or w < 40:
            self.draw_tiny(h, w)
            self.scr.refresh()
            return

        avail = h - 2   # message + hints at the bottom
        secs, opts, boxed, rows = self.plan(avail, w)
        y = max(0, (avail - sum(hh for _, hh in secs)) // 2)
        for name, hh in secs:
            if name == "logo":
                self.draw_logo(y)
            elif name == "subtitle":
                self.center(y, SUBTITLE, self.c["dim"])
            elif name == "status":
                self.center_segments(y, self.status_segments())
            elif name == "clock":
                self.draw_clock(y, opts["big"])
            elif name == "sub":
                self.center(y, self.subline(), self.c["dim"])
            elif name == "progress":
                self.draw_progress(y, w)
            elif name == "buttons":
                self.draw_buttons(y, boxed, rows, opts["gaps"])
            y += hh

        self.draw_message(h - 2)
        self.draw_hints(h - 1, w)
        self.scr.refresh()

    def draw_logo(self, y: int) -> None:
        for i, line in enumerate(LOGO):
            if self.running:
                attr = self.grad[(i + self.phase // 2) % len(self.grad)]
            else:
                attr = self.grad_static[i]
            self.center(y + i, line, attr)

    def draw_clock(self, y: int, big: bool) -> None:
        text, attr = self.clock_text(), self.clock_attr()
        if not big:
            self.center(y, "∞  infinite" if text == "∞" else text, attr)
            return
        for i, row in enumerate(render_big(text)):
            self.center(y + i, row, attr)

    def draw_progress(self, y: int, w: int) -> None:
        bw = min(len(render_big("00:00:00")[0]), w - 4)
        x = (w - bw) // 2
        self.put(y, x, "━" * bw, self.c["dim"])
        if not self.running:
            return
        if self.infinite:
            seg = 8
            pos = self.phase % (bw + seg) - seg
            a, b = max(0, pos), min(bw, pos + seg)
            if b > a:
                self.put(y, x + a, "━" * (b - a), self.c["pink"])
        else:
            frac = self.remaining_now() / self.total if self.total > 0 else 0.0
            filled = max(0, min(bw, round(frac * bw)))
            attr = self.c["warn"] if self.remaining_now() < 60 else self.c["accent"]
            self.put(y, x, "━" * filled, attr)

    def draw_buttons(self, y: int, boxed: bool, rows, gaps: bool) -> None:
        self.row_centers = []
        row_h = 3 if boxed else 1
        step = row_h + (0 if boxed else (1 if gaps else 0))
        for r, items in enumerate(rows):
            ry = y + r * step
            centers = []
            for c, (label, iw, x) in enumerate(items):
                action = BUTTON_ROWS[r][c][0]
                focused = self.focus == [r, c]
                lattr = self.button_attr(action)
                battr = self.c["accent"] if focused else self.c["dim"]
                if focused:
                    lattr = (lattr & ~curses.A_DIM) | curses.A_REVERSE | curses.A_BOLD
                if boxed:
                    self.put(ry, x, "╭" + "─" * iw + "╮", battr)
                    self.put(ry + 1, x, "│", battr)
                    self.put(ry + 1, x + 1, label, lattr)
                    self.put(ry + 1, x + 1 + iw, "│", battr)
                    self.put(ry + 2, x, "╰" + "─" * iw + "╯", battr)
                else:
                    self.put(ry, x, "[", battr)
                    self.put(ry, x + 1, label, lattr)
                    self.put(ry, x + 1 + iw, "]", battr)
                self.hitboxes.append((ry, x, row_h, iw + 2, r, c))
                centers.append(x + (iw + 2) // 2)
            self.row_centers.append(centers)

    def draw_message(self, y: int) -> None:
        text, attr, until = self.msg
        if text and now() < until:
            self.center(y, text, attr)

    def draw_hints(self, y: int, w: int) -> None:
        segs: list[tuple[str, int]] = []
        used = 0
        for key, desc in HINTS:
            piece = len(key) + 1 + len(desc) + (2 if segs else 0)
            if used + piece > w - 2:
                break
            if segs:
                segs.append(("  ", 0))
            segs += [(key, self.c["accent"]), (" " + desc, self.c["dim"])]
            used += piece
        self.center_segments(y, segs)

    def draw_tiny(self, h: int, w: int) -> None:
        self.row_centers = []
        clock = self.clock_text()
        lines: list[tuple[str, int] | list[tuple[str, int]]] = [
            ("VIBE", self.c["pink"]),
            self.status_segments(),
            ("∞  infinite" if clock == "∞" else clock, self.clock_attr()),
            (self.subline(), self.c["dim"]),
            ("s start/stop · i ∞ · 1-9 +h · r reset · q quit", self.c["dim"]),
        ]
        text, attr, until = self.msg
        if text and now() < until:
            lines.append((text, attr))
        y = max(0, (h - len(lines)) // 2)
        for i, item in enumerate(lines):
            if isinstance(item, list):
                self.center_segments(y + i, item)
            else:
                self.center(y + i, *item)

    # ---- main loop ------------------------------------------------------- #

    def run(self) -> float:
        try:
            while True:
                self.tick()
                self.draw()
                ch = self.scr.getch()
                if ch != -1 and self.handle_key(ch):
                    break
        except KeyboardInterrupt:
            pass
        self.stop()
        return self.awake_total


# --------------------------------------------------------------------------- #
# entry point
# --------------------------------------------------------------------------- #

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog=APP_NAME,
        description="Keep your machine awake while Claude Code works. Opens a TUI. "
                    "Uses systemd-inhibit on Linux (blocks sleep, idle and lid-close "
                    "suspend) and caffeinate on macOS (blocks sleep and idle; closing "
                    "the lid still sleeps on battery).",
        epilog="examples:\n"
               "  vibe          open the TUI (∞ preselected, press enter to start)\n"
               "  vibe 2h       start a 2 hour timer right away\n"
               "  vibe 1h30m    also: 90m, 1:30, 45s, or a bare number of hours\n"
               "  vibe inf      start on infinite right away",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("duration", nargs="?", type=parse_duration,
                        help="start immediately for this long (or 'inf')")
    parser.add_argument("-V", "--version", action="version", version=f"{APP_NAME} {__version__}")
    args = parser.parse_args(argv)

    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        print("vibe: needs an interactive terminal", file=sys.stderr)
        return 1

    locale.setlocale(locale.LC_ALL, "")
    os.environ.setdefault("ESCDELAY", "25")

    def on_signal(signum, _frame):
        raise SystemExit(128 + signum)

    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, on_signal)

    inhibitor = Inhibitor()
    awake = 0.0
    try:
        awake = curses.wrapper(lambda scr: App(scr, inhibitor, args.duration).run())
    except KeyboardInterrupt:
        pass
    finally:
        inhibitor.stop()

    if awake >= 1:
        print(f"vibe: kept your machine awake for {human(awake)}. sleep is allowed again.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
