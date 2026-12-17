#!/usr/bin/env python3
"""
vibe - keep your machine awake while Claude Code cooks.

A curses TUI (or a headless run) that blocks sleep while a session runs: on a
timer, on infinite, until Claude Code is done, until a process exits, or for
as long as a wrapped command runs. The OS is detected automatically:

  Linux  systemd-inhibit --what=sleep:handle-lid-switch[:idle]
         The inhibitor's child reads from a pipe held open by this process.
  macOS  caffeinate -i -s [-d] -w <vibe's pid>
         caffeinate watches vibe's pid and exits with it.

Either way the lock dies with vibe, even on SIGKILL, so nothing can be left
behind keeping your machine awake.
"""

from __future__ import annotations

import time as _time

STARTED_AT = _time.time()   # as early as possible: orders hook events (see record_hook_event)

import argparse
import contextlib
import curses
import fcntl
import json
import locale
import math
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta

__version__ = "1.2.0"

APP_NAME = "vibe"
INHIBIT_WHAT = "sleep:handle-lid-switch"      # + ":idle" when the screen stays on
INHIBIT_WHY = "vibe: keeping Claude Code alive"
MAX_SECONDS = 99 * 3600 + 59 * 60 + 59
INFINITE = math.inf

FRAME_MS = 100          # redraw / input poll interval
ANIM_STEP = 0.12        # seconds per animation frame
MSG_SECONDS = 4.0       # how long status messages stay up
QUIT_CONFIRM = 3.0      # window for the "press q again" confirmation
WATCH_POLL = 2.0        # how often to look for watched processes
BATTERY_POLL = 30.0     # how often to read the battery
END_ACTION_DELAY = 10   # seconds to cancel a sleep / lock at the end
PROMPT_MAX = 40
STATUSLINE_REFRESH = 5  # seconds: Claude Code re-runs `vibe statusline` this often
CLAUDE_TABLE_ROWS = 4   # Claude Code sessions listed in the main TUI view

END_ACTIONS = ("nothing", "sleep", "lock")
END_ACTION_VERB = {"sleep": "Going to sleep", "lock": "Locking the screen"}
END_ACTION_DESC = {"nothing": "do nothing", "sleep": "put the machine to sleep",
                   "lock": "lock the screen"}
BATTERY_STEPS = (0, 5, 10, 15, 20, 30, 50)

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

HINTS = [("enter", "press"), ("s", "start/stop"), ("t", "type a time"), ("c", "claude"),
         ("p", "process"), ("a", "claudes"), ("g", "log"), ("?", "all keys"), ("q", "quit")]
PROMPT_HINTS = [("enter", "ok"), ("esc", "cancel"), ("ctrl-u", "clear")]


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #

IS_MAC = sys.platform == "darwin"
HAS_PROC = not IS_MAC and os.path.isdir("/proc")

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


def push(url: str, title: str, body: str, timeout: float = 10.0) -> str | None:
    """POST a plain-text alert (ntfy style). Returns an error, or None if sent."""
    req = urllib.request.Request(
        url, data=body.encode(), method="POST",
        headers={"Title": title, "Tags": "coffee", "User-Agent": f"{APP_NAME}/{__version__}",
                 "Content-Type": "text/plain; charset=utf-8"})
    try:
        with urllib.request.urlopen(req, timeout=timeout):
            return None
    except urllib.error.HTTPError as e:
        e.close()
        return f"HTTP {e.code} {e.reason}"
    except (urllib.error.URLError, OSError, ValueError) as e:
        return str(getattr(e, "reason", e))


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


def compact(secs: float) -> str:
    """Duration the way you'd type it: 1h30m, 15m, 45s, 0."""
    s = max(0, int(round(secs)))
    h, rem = divmod(s, 3600)
    m, s = divmod(rem, 60)
    out = (f"{h}h" if h else "") + (f"{m}m" if m else "") + (f"{s}s" if s else "")
    return out or "0"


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


def tilde(path: str) -> str:
    home = os.path.expanduser("~")
    return "~" + path[len(home):] if path.startswith(home + os.sep) else path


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


def parse_span(text: str, allow_zero: bool = False) -> float:
    """A finite duration; with allow_zero, '0' / 'off' mean zero."""
    t = text.strip().lower()
    if allow_zero and t in ("0", "off", "no", "none", "never"):
        return 0.0
    secs = parse_duration(t)
    if secs == INFINITE:
        raise argparse.ArgumentTypeError("can't be infinite")
    return secs


def parse_bool(text: str) -> bool:
    t = text.strip().lower()
    if t in ("yes", "y", "true", "on", "1"):
        return True
    if t in ("no", "n", "false", "off", "0"):
        return False
    raise argparse.ArgumentTypeError(f"expected yes or no, not {text!r}")


def parse_percent(text: str) -> int:
    t = text.strip().lower().rstrip("%").strip()
    if t in ("off", "no", "none"):
        return 0
    if not t.isdigit() or int(t) > 99:
        raise argparse.ArgumentTypeError(f"expected a percent from 0 to 99, not {text!r}")
    return int(t)


def parse_end_action(text: str) -> str:
    t = {"none": "nothing", "off": "nothing", "suspend": "sleep"}.get(
        text.strip().lower(), text.strip().lower())
    if t not in END_ACTIONS:
        raise argparse.ArgumentTypeError(f"expected nothing, sleep or lock, not {text!r}")
    return t


_CLOCK_PREFIXES = ("@", "at ", "until ", "till ", "til ")


def parse_clock(text: str, base: datetime | None = None) -> datetime | None:
    """A time of day: '@18:30', 'at 6pm', 'until 6:30pm', '6:30pm', '@9'.
    Returns the next moment it happens, or None if `text` isn't one.
    (A bare '1:30' stays a duration: 1 hour 30 minutes.)"""
    t = text.strip().lower()
    explicit = False
    for prefix in _CLOCK_PREFIXES:
        if t.startswith(prefix):
            t, explicit = t[len(prefix):].strip(), True
            break
    m = re.fullmatch(r"(\d{1,2})(?:[:.](\d{2}))?\s*(am|pm)?", t)
    if not m or not (explicit or m[3]):
        return None
    hour, minute = int(m[1]), int(m[2] or 0)
    if m[3]:
        if not 1 <= hour <= 12:
            raise argparse.ArgumentTypeError(f"{text!r} isn't a time of day")
        hour = hour % 12 + (12 if m[3] == "pm" else 0)
    if hour > 23 or minute > 59:
        raise argparse.ArgumentTypeError(f"{text!r} isn't a time of day")
    base = base or datetime.now()
    when = base.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if when <= base:
        when += timedelta(days=1)
    return when


def parse_push_url(text: str) -> str:
    t = text.strip()
    if t and not re.match(r"https?://[^\s/]+", t):
        raise argparse.ArgumentTypeError(f"expected an http(s) URL, not {text!r}")
    return t


def parse_target(text: str) -> float | str | datetime:
    """What to stay awake for: a duration, 'inf', 'claude', or a time of day."""
    if text.strip().lower() == "claude":
        return "claude"
    when = parse_clock(text)
    if when is not None:
        return when
    try:
        return parse_duration(text)
    except argparse.ArgumentTypeError as e:
        if "can't read" in str(e):
            raise argparse.ArgumentTypeError(
                f"can't read {text!r} — try 2h, 90m, 1:30, inf, claude or @18:30") from None
        raise


# --------------------------------------------------------------------------- #
# config file
# --------------------------------------------------------------------------- #

CONFIG_TEMPLATE = """\
# vibe settings. Command-line flags override these.
# Durations look like 2h, 90m, 1h30m, 1:30 or 45s (a bare number means hours).

[vibe]
# What's selected when the TUI opens: inf, claude, or a duration like 2h.
start = {start}

# How much + and - (and their buttons) add or remove.
step = {step}

# Notify this long before a timer runs out (0 = never).
warn = {warn}

# Claude mode: stay awake this long after the last Claude Code process exits,
# in case another one starts.
claude_grace = {claude_grace}

# Claude mode with hooks installed (`vibe hooks install`): stay awake this long
# after Claude finishes and waits for you, in case you answer.
claude_idle = {claude_idle}

# Keep the screen on too, not just the machine (yes / no).
screen = {screen}

# On battery power, stop keeping the machine awake below this percent (0 = off).
battery = {battery}

# When a session ends by itself (timer, Claude done, process exited):
# nothing, sleep or lock. You get a {delay} second countdown to cancel.
on_end = {on_end}

# When a session ends: beep, and show a desktop notification (yes / no).
beep = {beep}
notify = {notify}

# Also send session-end and battery alerts to your phone: an ntfy topic URL such
# as https://ntfy.sh/some-long-secret-name (any URL that takes a plain-text
# POST works). Empty = off. Try it with `vibe test-push`.
push = {push}

# With push set: also send a message to your phone each time a Claude finishes
# or stops at a permission prompt or question (needs `vibe hooks install`).
# Turn them all off with the "phone" button (n) while you're at the computer, or
# mute single chats in the list of Claudes (a).
claude_push = {claude_push}
"""


class Config:
    def __init__(self) -> None:
        self.start: float | str = INFINITE   # seconds, INFINITE or "claude"
        self.step = 900.0
        self.warn = 300.0
        self.claude_grace = 120.0
        self.claude_idle = 600.0
        self.screen = False
        self.battery = 15
        self.on_end = "nothing"
        self.beep = True
        self.notify = True
        self.push = ""
        self.claude_push = True

    def render(self) -> str:
        if self.start == "claude":
            start = "claude"
        elif self.start == INFINITE:
            start = "inf"
        else:
            start = compact(float(self.start))
        yn = {True: "yes", False: "no"}
        return CONFIG_TEMPLATE.format(
            start=start, step=compact(self.step), warn=compact(self.warn),
            claude_grace=compact(self.claude_grace), claude_idle=compact(self.claude_idle),
            screen=yn[self.screen], push=self.push,
            battery=self.battery, on_end=self.on_end, delay=END_ACTION_DELAY,
            beep=yn[self.beep], notify=yn[self.notify], claude_push=yn[self.claude_push])


def config_path() -> str:
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    return os.path.join(base, APP_NAME, "config")


def apply_setting(cfg: Config, key: str, val: str) -> None:
    if key == "start":
        cfg.start = "claude" if val.strip().lower() == "claude" else parse_duration(val)
    elif key == "step":
        cfg.step = parse_span(val)
    elif key == "warn":
        cfg.warn = parse_span(val, allow_zero=True)
    elif key in ("claude_grace", "grace"):
        cfg.claude_grace = parse_span(val, allow_zero=True)
    elif key == "claude_idle":
        cfg.claude_idle = parse_span(val, allow_zero=True)
    elif key == "push":
        cfg.push = parse_push_url(val)
    elif key == "screen":
        cfg.screen = parse_bool(val)
    elif key == "battery":
        cfg.battery = parse_percent(val)
    elif key in ("on_end", "at_end"):
        cfg.on_end = parse_end_action(val)
    elif key == "beep":
        cfg.beep = parse_bool(val)
    elif key == "notify":
        cfg.notify = parse_bool(val)
    elif key == "claude_push":
        cfg.claude_push = parse_bool(val)
    else:
        raise argparse.ArgumentTypeError("unknown setting")


def load_config(path: str | None = None) -> tuple[Config, list[str]]:
    """Read the config file. Returns (config, problems); bad lines are skipped."""
    cfg, problems = Config(), []
    path = path or config_path()
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
    except FileNotFoundError:
        return cfg, problems
    except OSError as e:
        return cfg, [f"can't read {tilde(path)}: {e.strerror}"]
    for n, raw in enumerate(text.splitlines(), 1):
        line = re.split(r"[#;]", raw, maxsplit=1)[0].strip()
        if not line or (line.startswith("[") and line.endswith("]")):
            continue
        key, sep, val = line.partition("=")
        if not sep:
            problems.append(f"line {n}: expected key = value")
            continue
        key = key.strip().lower().replace("-", "_")
        try:
            apply_setting(cfg, key, val.strip())
        except (ValueError, argparse.ArgumentTypeError) as e:
            problems.append(f"line {n}, {key}: {e}")
    return cfg, problems


def save_config(cfg: Config, path: str | None = None) -> str:
    path = path or config_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(cfg.render())
    os.replace(tmp, path)
    return path


# --------------------------------------------------------------------------- #
# processes, battery, end actions
# --------------------------------------------------------------------------- #

def _read(path: str) -> str | None:
    try:
        with open(path, "rb") as f:
            return f.read().decode(errors="replace").strip()
    except OSError:
        return None


def _ps(field: str) -> dict[int, str]:
    out = subprocess.run(["ps", "-axww", "-o", f"pid=,{field}="], capture_output=True,
                         text=True, timeout=5).stdout
    result = {}
    for line in out.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) == 2 and parts[0].isdigit():
            result[int(parts[0])] = parts[1]
    return result


def list_processes() -> list[tuple[int, str, list[str]]]:
    """(pid, name, argv) for every process we can see, except vibe itself.
    Zombies and kernel threads are left out (they have no command line)."""
    me = os.getpid()
    procs: list[tuple[int, str, list[str]]] = []
    if HAS_PROC:
        for d in os.listdir("/proc"):
            if not d.isdigit() or int(d) == me:
                continue
            try:
                with open(f"/proc/{d}/cmdline", "rb") as f:
                    argv = [a.decode(errors="replace") for a in f.read().split(b"\0") if a]
                with open(f"/proc/{d}/comm", "rb") as f:
                    name = f.read().decode(errors="replace").strip()
            except OSError:
                continue
            if argv:
                procs.append((int(d), name, argv))
        return procs
    try:
        names, args = _ps("comm"), _ps("args")
    except (OSError, subprocess.SubprocessError):
        return procs
    for pid, comm in names.items():
        if pid != me and pid in args:
            procs.append((pid, os.path.basename(comm), args[pid].split()))
    return procs


def _proc_stat(pid: int) -> tuple[str, str] | None:
    """Linux: (state, start time) of a pid, or None if it doesn't exist."""
    raw = _read(f"/proc/{pid}/stat")
    if not raw or ")" not in raw:
        return None
    fields = raw.rsplit(")", 1)[1].split()
    return (fields[0], fields[19]) if len(fields) > 19 else None


def process_stopped(pid: int) -> bool:
    """Is the process suspended (Ctrl-Z / SIGSTOP)? It can't do anything then."""
    if HAS_PROC:
        st = _proc_stat(pid)
        return st is not None and st[0] in ("T", "t")
    try:
        out = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True,
                             text=True, timeout=5).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return False
    return out.startswith("T")


def proc_ident(pid: int) -> str | None:
    """Something that changes if the pid gets reused (Linux only)."""
    st = _proc_stat(pid) if HAS_PROC else None
    return st[1] if st else None


def pid_alive(pid: int, ident: str | None = None) -> bool:
    if HAS_PROC:
        st = _proc_stat(pid)
        return st is not None and st[0] not in ("Z", "X") and (ident is None or st[1] == ident)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def parent_pid(pid: int) -> int | None:
    if HAS_PROC:
        raw = _read(f"/proc/{pid}/stat")
        if not raw or ")" not in raw:
            return None
        fields = raw.rsplit(")", 1)[1].split()
        return int(fields[1]) if len(fields) > 1 else None
    try:
        out = subprocess.run(["ps", "-p", str(pid), "-o", "ppid="], capture_output=True,
                             text=True, timeout=5).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    return int(out) if out.isdigit() else None


def process_info(pid: int) -> tuple[str, list[str]]:
    """(name, argv) of one process; ('', []) if it's gone."""
    if HAS_PROC:
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                argv = [a.decode(errors="replace") for a in f.read().split(b"\0") if a]
        except OSError:
            return "", []
        return _read(f"/proc/{pid}/comm") or "", argv
    try:
        comm = subprocess.run(["ps", "-p", str(pid), "-o", "comm="], capture_output=True,
                              text=True, timeout=5).stdout.strip()
        args = subprocess.run(["ps", "-ww", "-p", str(pid), "-o", "args="], capture_output=True,
                              text=True, timeout=5).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return "", []
    return os.path.basename(comm), args.split()


def find_claude_ancestor(start: int | None = None) -> int | None:
    """The Claude Code process this one was started from (a hook's parent)."""
    pid = start if start is not None else os.getppid()
    for _ in range(10):
        if pid is None or pid <= 1:
            return None
        name, argv = process_info(pid)
        if is_claude(name, argv):
            return pid
        pid = parent_pid(pid)
    return None


def process_name(pid: int) -> str:
    if HAS_PROC:
        return _read(f"/proc/{pid}/comm") or "?"
    try:
        out = subprocess.run(["ps", "-p", str(pid), "-o", "comm="], capture_output=True,
                             text=True, timeout=5).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        out = ""
    return os.path.basename(out) or "?"


def is_claude(name: str, argv: list[str]) -> bool:
    """Claude Code's CLI: the native `claude` binary, or node running the npm
    package. Not the desktop app (claude-desktop / Claude.app)."""
    if name == "claude" or (argv and os.path.basename(argv[0]) == "claude"):
        return True
    head = " ".join(argv[:3])
    return "@anthropic-ai/claude-code" in head


def read_battery() -> tuple[int, bool] | None:
    """(percent, running on battery), or None when there's no battery."""
    if IS_MAC:
        exe = shutil.which("pmset")
        if not exe:
            return None
        try:
            out = subprocess.run([exe, "-g", "batt"], capture_output=True, text=True,
                                 timeout=5).stdout
        except (OSError, subprocess.SubprocessError):
            return None
        m = re.search(r"InternalBattery.*?(\d+)%", out)
        return (int(m[1]), "Battery Power" in out) if m else None
    base = "/sys/class/power_supply"
    try:
        names = os.listdir(base)
    except OSError:
        return None
    caps, discharging = [], False
    for n in names:
        d = os.path.join(base, n)
        # scope=Device means a mouse or headset battery, not the machine's
        if _read(os.path.join(d, "type")) != "Battery" or _read(os.path.join(d, "scope")) == "Device":
            continue
        cap = _read(os.path.join(d, "capacity"))
        if not cap or not cap.isdigit():
            continue
        caps.append(int(cap))
        discharging |= _read(os.path.join(d, "status")) == "Discharging"
    if not caps:
        return None
    return round(sum(caps) / len(caps)), discharging


def end_action_command(action: str, mac: bool = IS_MAC) -> list[str] | None:
    table = {("sleep", True): ["pmset", "sleepnow"],
             ("lock", True): ["pmset", "displaysleepnow"],
             ("sleep", False): ["systemctl", "suspend"],
             ("lock", False): ["loginctl", "lock-session"]}
    cmd = table.get((action, mac))
    if not cmd:
        return None
    exe = shutil.which(cmd[0])
    return [exe, *cmd[1:]] if exe else None


# --------------------------------------------------------------------------- #
# watchers: what a "watch" session stays awake for
# --------------------------------------------------------------------------- #

# Claude Code hooks (`vibe hooks install`) report, per Claude process, whether
# it's working on a prompt or waiting for you. One small JSON file per process.

# UserPromptSubmit also fires on turns Claude starts by itself. The tool events
# are a backstop that catches any turn we'd otherwise miss; they run async, so
# Claude never waits on them.
HOOK_EVENTS = ("SessionStart", "UserPromptSubmit", "PreToolUse", "PostToolUse", "Stop",
               "StopFailure", "Interrupt", "Notification", "SessionEnd")
ASYNC_HOOK_EVENTS = ("PreToolUse", "PostToolUse")
WORKING_EVENTS = ("UserPromptSubmit", "PreToolUse", "PostToolUse")
IDLE_EVENTS = ("SessionStart", "Stop", "StopFailure", "Interrupt")
# Notification types that mean Claude is stuck until you answer. A permission
# prompt left alone counts like any other wait: the machine sleeps after
# claude_idle. Approving it runs the tool, and PostToolUse flips it back.
WAITING_NOTIFICATIONS = {"permission_prompt": "permission", "elicitation_dialog": "question",
                         "idle_prompt": None}


def activity_dir() -> str:
    return os.path.join(state_dir(), "claude")


def read_claude_activity() -> dict[int, dict]:
    """pid -> {working, event, at, cwd, ...} for live Claude processes."""
    d = activity_dir()
    try:
        names = os.listdir(d)
    except OSError:
        return {}
    out: dict[int, dict] = {}
    for n in names:
        if not n.endswith(".json"):
            continue
        path = os.path.join(d, n)
        try:
            with open(path, encoding="utf-8") as f:
                st = json.load(f)
            pid = int(st["pid"])
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if not pid_alive(pid, st.get("ident")):
            try:
                os.unlink(path)       # that Claude is gone without a SessionEnd
            except OSError:
                pass
            continue
        out[pid] = st
    return out


@contextlib.contextmanager
def _activity_lock():
    os.makedirs(activity_dir(), mode=0o700, exist_ok=True)
    with open(os.path.join(activity_dir(), ".lock"), "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def record_hook_event(event: str, data: dict, claude_pid: int, at: float | None = None) -> None:
    """Note what a Claude process is doing. `at` is when the hook started:
    async hooks can finish out of order, so an older event never overwrites
    a newer one."""
    if event == "SessionStart" and data.get("source") == "compact":
        return      # a compaction, often mid-turn: Claude's state hasn't changed
    reason = None
    if event == "Notification":
        kind = data.get("notification_type")
        if kind not in WAITING_NOTIFICATIONS:
            return
        working, reason = False, WAITING_NOTIFICATIONS[kind]
    elif event in WORKING_EVENTS:
        working = True
    elif event in IDLE_EVENTS:
        working = False
    elif event != "SessionEnd":
        return
    at = STARTED_AT if at is None else at
    path = os.path.join(activity_dir(), f"{claude_pid}.json")
    with _activity_lock():
        if event == "SessionEnd":
            with contextlib.suppress(OSError):
                os.unlink(path)
            return
        try:
            with open(path, encoding="utf-8") as f:
                if float(json.load(f).get("at", 0)) > at:
                    return
        except (OSError, ValueError, TypeError, AttributeError):
            pass
        st = {"pid": claude_pid, "ident": proc_ident(claude_pid), "working": working,
              "event": event, "at": at, "session": data.get("session_id"),
              "cwd": data.get("cwd"), "reason": reason}
        tmp = f"{path}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(st, f)
        os.replace(tmp, path)


class Watcher:
    poll = WATCH_POLL
    grace = 0.0
    label = ""       # "Claude Code", "cargo", "PID 1234 (cargo)"
    until = ""       # "Staying awake until <until>"
    done = ""        # "<done> — your machine can sleep again"
    gone = ""        # "<gone> — releasing in 2m"
    show_count = True  # is describe() worth showing next to `until`?

    @property
    def back(self) -> str:
        return f"{self.label} is back"

    def count(self) -> int:
        raise NotImplementedError

    def describe(self, n: int) -> str:
        return f"{self.label} running"


class ClaudeWatcher(Watcher):
    """Counts Claude Code processes that are working. Without hooks every
    running one counts; with hooks, ones waiting at the prompt don't."""
    label = "Claude Code"
    until = "Claude Code is done"

    def __init__(self, grace: float, idle_grace: float = 600.0) -> None:
        self.exit_grace = grace
        self.idle_grace = idle_grace
        self.total = 0          # Claude processes running
        self.waiting = 0        # ... of which the hooks say are waiting for you
        self.hooked = False     # do we have hook data for any of them?
        self.sessions: list[dict] = []
        self.last_seen: list[dict] = []     # for "done": who was running before
        self.suspended = 0                  # stopped with Ctrl-Z: not counted

    @property
    def grace(self) -> float:
        return self.idle_grace if self.total else self.exit_grace

    @staticmethod
    def who(sessions: list[dict]) -> str:
        """'Claude “Fix nav” in ~/coding/x', or 'All 2 Claude sessions (x: Fix nav, y)'."""
        if len(sessions) == 1:
            return claude_who(sessions[0])
        names = []
        for c in sessions[:3]:
            path = tilde(c.get("cwd") or "") or "?"
            folder = os.path.basename(path.rstrip("/")) or path
            names.append(f"{folder}: {c['name']}" if c.get("name") else folder)
        more = "…" if len(sessions) > 3 else ""
        return f"All {len(sessions)} Claude sessions ({', '.join(names)}{more})"

    def _waiting_text(self) -> str:
        waiting = [c for c in self.sessions if c["state"] == "waiting"] or self.sessions
        if len(waiting) == 1:
            verb = {"permission": "needs your permission",
                    "question": "has a question for you"}.get(waiting[0].get("reason") or "",
                                                              "is waiting for you")
            return f"{self.who(waiting)} {verb}"
        return f"{self.who(waiting)} are waiting for you"

    @property
    def gone(self) -> str:
        if self.total:
            return self._waiting_text()
        return "Claude Code is suspended (Ctrl-Z)" if self.suspended else "No Claude Code running"

    @property
    def done(self) -> str:
        if self.total:
            return self._waiting_text()
        if self.last_seen:
            return f"Claude Code is done ({', '.join(claude_where(c) for c in self.last_seen[:3])})"
        return "Claude Code is done"

    @property
    def back(self) -> str:
        working = [c for c in self.sessions if c["state"] in ("working", "unknown")]
        return f"{self.who(working)} is working again" if len(working) == 1 else \
            "Claude Code is working again"

    def count(self) -> int:
        everything = claude_sessions()
        # a suspended Claude (Ctrl-Z) can't work or answer: leave it out
        sessions = [c for c in everything if c["state"] != "suspended"]
        self.suspended = len(everything) - len(sessions)
        self.sessions = sessions
        if sessions:
            self.last_seen = sessions
        self.total = len(sessions)
        self.hooked = any(c["state"] != "unknown" for c in sessions)
        # no hook data for a process (started before the hooks): assume working
        self.waiting = sum(1 for c in sessions if c["state"] == "waiting")
        return self.total - self.waiting

    def describe(self, n: int) -> str:
        frozen = f"{self.suspended} suspended (Ctrl-Z)" if self.suspended else ""
        if self.total == 0:
            return f"Claude Code: {frozen}" if frozen else "no Claude Code running"
        if not self.hooked:
            text = "1 Claude Code running" if n == 1 else f"{n} Claude Code sessions running"
            return f"{text} · {frozen}" if frozen else text
        asking = sum(1 for c in self.sessions if c.get("reason"))
        parts = ([f"{n} working"] if n else []) + \
                ([f"{self.waiting - asking} waiting for you"] if self.waiting - asking else []) + \
                ([f"{asking} needs your OK" if asking == 1 else f"{asking} need your OK"]
                 if asking else []) + ([frozen] if frozen else [])
        return "Claude Code: " + " · ".join(parts)


class NameWatcher(Watcher):
    def __init__(self, name: str) -> None:
        self.name = name
        self.label = name
        self.until = f"every {name} process exits"
        self.done = f"{name} exited"
        self.gone = f"No {name} running"

    def count(self) -> int:
        return sum(1 for _, name, argv in list_processes()
                   if self.name in (name, os.path.basename(argv[0])))

    def describe(self, n: int) -> str:
        return f"{n} {self.name} running" if n else f"no {self.name} running"


class PidWatcher(Watcher):
    def __init__(self, targets: list[tuple[int, str | None, str]]) -> None:
        self.targets = targets
        self.show_count = len(targets) > 1
        if len(targets) == 1:
            pid, _, name = targets[0]
            self.label = f"PID {pid} ({name})"
        else:
            self.label = f"{len(targets)} processes"
        self.until = f"{self.label} exits" if len(targets) == 1 else f"{self.label} exit"
        self.done = f"{self.label} exited"
        self.gone = self.done

    def count(self) -> int:
        return sum(1 for pid, ident, _ in self.targets if pid_alive(pid, ident))

    def describe(self, n: int) -> str:
        if len(self.targets) == 1:
            return f"{self.label} running" if n else f"{self.label} exited"
        return f"{n} of {len(self.targets)} processes running"


class ChildWatcher(Watcher):
    poll = 0.1
    show_count = False

    def __init__(self, proc: subprocess.Popen, cmd: list[str]) -> None:
        self.proc = proc
        text = shlex.join(cmd)
        self.label = "`" + (text if len(text) <= 40 else text[:39] + "…") + "`"
        self.until = f"{self.label} finishes"
        self.done = f"{self.label} finished"
        self.gone = self.done

    def count(self) -> int:
        return 1 if self.proc.poll() is None else 0

    def describe(self, n: int) -> str:
        return f"running {self.label}"


def make_watcher(text: str, cfg: Config) -> Watcher:
    """From what the user typed: 'claude', a PID (or several), or a process name."""
    t = text.strip()
    if not t:
        raise ValueError("type a PID or a process name")
    if t.lower() == "claude":
        return ClaudeWatcher(cfg.claude_grace, cfg.claude_idle)
    parts = [p for p in re.split(r"[,\s]+", t) if p]
    if all(p.isdigit() for p in parts):
        targets = []
        for p in parts:
            pid = int(p)
            if pid == os.getpid():
                raise ValueError("that's vibe itself")
            if not pid_alive(pid):
                raise ValueError(f"no process with PID {pid}")
            targets.append((pid, proc_ident(pid), process_name(pid)))
        return PidWatcher(targets)
    if len(parts) > 1:
        raise ValueError("one process name at a time (or several PIDs)")
    w = NameWatcher(t)
    if w.count() == 0:
        raise ValueError(f"no running process named {t}")
    return w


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
        self.screen = False
        self.tool = "caffeinate" if self.mac else "systemd-inhibit"
        self.exe = shutil.which(self.tool) if (self.mac or self.linux) else None
        # GNOME ignores logind's idle lock for the screen; it has its own
        self.gnome = shutil.which("gnome-session-inhibit") if self.linux else None
        if self.mac or self.linux:
            self.missing = f"{self.tool} not found"
        else:
            self.missing = f"{self.platform} isn't supported (Linux or macOS only)"

    @property
    def available(self) -> bool:
        return self.exe is not None

    @property
    def blocks(self) -> str:
        screen = " · screen on" if self.screen else ""
        if self.mac:
            # caffeinate can't stop lid-close sleep on battery; macOS forces it
            return f"sleep · idle blocked{screen} · keep the lid open"
        return f"sleep · lid-close blocked{screen}"

    def command(self) -> list[str]:
        if self.mac:
            # -i: no idle sleep, -s: no system sleep (on AC power), -d: no
            # display sleep, -w: exit as soon as vibe's process exits.
            flags = ["-i", "-s"] + (["-d"] if self.screen else [])
            return [self.exe, *flags, "-w", str(os.getpid())]
        # `cat` blocks on our pipe. If we die in any way the pipe closes,
        # cat exits, systemd-inhibit exits and the lock goes with it.
        what = INHIBIT_WHAT + (":idle" if self.screen else "")
        holder = ["cat"]
        if self.screen and self.gnome:
            holder = ["sh", "-c", f"{shlex.quote(self.gnome)} --inhibit idle --inhibit-only "
                                  ">/dev/null 2>&1 & p=$!; cat; kill $p 2>/dev/null"]
        return [self.exe, f"--what={what}", f"--who={APP_NAME}",
                f"--why={INHIBIT_WHY}", "--mode=block", *holder]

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

    def restart(self) -> bool:
        self.stop()
        return self.start()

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
# history: one JSON line per session (`vibe log`)
# --------------------------------------------------------------------------- #

LOG_KEEP = 1000          # sessions kept in the history file


def log_path() -> str:
    base = os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local",
                                                            "state")
    return os.path.join(base, APP_NAME, "history.jsonl")


def append_log(entry: dict) -> None:
    path = log_path()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        if os.path.getsize(path) > 400 * LOG_KEEP:      # trim now and then
            with open(path, encoding="utf-8") as f:
                lines = f.readlines()[-LOG_KEEP:]
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.writelines(lines)
            os.replace(tmp, path)
    except OSError:
        pass


def read_log() -> list[dict]:
    try:
        with open(log_path(), encoding="utf-8") as f:
            raw = f.readlines()
    except OSError:
        return []
    out = []
    for line in raw:
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if isinstance(e, dict) and isinstance(e.get("start"), (int, float)):
            out.append(e)
    return out


# --------------------------------------------------------------------------- #
# a session: the state shared by the TUI and the headless runner
# --------------------------------------------------------------------------- #

class Session:
    """Modes: 'inf' (until stopped), 'timer', 'watch' (until a Watcher's
    processes are gone). Messages go to `emit(text, kind, secs, sticky)`."""

    def __init__(self, inhibitor: Inhibitor, cfg: Config, interactive: bool = True) -> None:
        self.inh = inhibitor
        self.cfg = cfg
        self.interactive = interactive
        self.kind = "tui"           # for the history: tui | headless | wrap
        self.held_log: dict | None = None   # ended, waiting to see if the sleep / lock ran
        self.emit = lambda text, kind="accent", secs=MSG_SECONDS, sticky=False: None
        self.bell = lambda: None
        inhibitor.screen = cfg.screen

        self.running = False
        self.mode = "inf"
        self.remaining = 0.0        # configured / paused seconds (timer mode)
        self.target_wall: datetime | None = None   # "until 18:30", not started yet
        self.end_at: float | None = None
        self.total = 0.0            # for the progress bar
        self.started_at: float | None = None
        self.awake_total = 0.0      # summed over all sessions, for the exit summary
        self.warned = False

        self.watcher: Watcher | None = None
        self.watch_count = 0
        self.next_watch = 0.0
        self.gone_since: float | None = None

        self.battery: tuple[int, bool] | None = None
        self.next_battery = 0.0

        self.pending: tuple[str, float] | None = None   # (end action, when)
        self.action_proc: subprocess.Popen | None = None
        self.action = ""
        self.children: list[subprocess.Popen] = []
        self.push_threads: list[threading.Thread] = []
        self.push_errors: list[str] = []
        # per-Claude phone messages: {pid: hook time} seen on the last look
        self.claude_seen: dict[int, float | None] | None = None
        self.claude_push_since = time.time()
        self.next_claude_poll = 0.0

    # ---- small helpers --------------------------------------------------- #

    def say(self, text: str, kind: str = "accent", secs: float = MSG_SECONDS,
            sticky: bool = False) -> None:
        self.emit(text, kind, secs, sticky)

    def alert(self, body: str, push_too: bool = True) -> None:
        """Desktop notification, and a phone push if one is configured."""
        if self.cfg.notify:
            child = notify(APP_NAME, body, mac=self.inh.mac)
            if child is not None:
                self.children.append(child)
        if push_too:
            self.send_push(body)

    def send_push(self, body: str) -> None:
        if self.cfg.push:
            t = threading.Thread(target=self._push, args=(body,), daemon=True)
            t.start()
            self.push_threads.append(t)

    def _push(self, body: str) -> None:
        err = push(self.cfg.push, APP_NAME, body)
        if err:
            self.push_errors.append(err)

    def flush_pushes(self, timeout: float = 8.0) -> None:
        """Give pushes still in flight a moment to go out before exiting."""
        deadline = time.monotonic() + timeout
        for t in self.push_threads:
            t.join(max(0.0, deadline - time.monotonic()))
        self.push_threads = [t for t in self.push_threads if t.is_alive()]

    def remaining_now(self) -> float:
        if self.running and self.mode == "timer" and self.end_at is not None:
            return max(0.0, self.end_at - now())
        if self.mode == "timer" and self.target_wall is not None:
            return max(0.0, (self.target_wall - datetime.now()).total_seconds())
        return self.remaining

    def elapsed(self) -> float:
        return now() - self.started_at if self.running and self.started_at is not None else 0.0

    def grace_left(self) -> float | None:
        """Watch mode, nothing running: seconds until the lock is released."""
        if self.running and self.mode == "watch" and self.gone_since is not None and self.watcher:
            return max(0.0, self.watcher.grace - (now() - self.gone_since))
        return None

    def battery_low(self) -> bool:
        b = self.battery
        return bool(self.cfg.battery and b and b[1] and b[0] < self.cfg.battery)

    @property
    def is_claude(self) -> bool:
        return self.mode == "watch" and isinstance(self.watcher, ClaudeWatcher)

    # ---- polling --------------------------------------------------------- #

    def poll_battery(self, force: bool = False) -> None:
        t = now()
        if force or t >= self.next_battery:
            self.next_battery = t + BATTERY_POLL
            self.battery = read_battery()

    def poll_watch(self, force: bool = False) -> None:
        t = now()
        if self.watcher and (force or t >= self.next_watch):
            self.next_watch = t + self.watcher.poll
            self.watch_count = self.watcher.count()

    # ---- start / stop ---------------------------------------------------- #

    def start(self) -> bool:
        if self.running:
            return True
        step = "+" + compact(self.cfg.step)
        if self.mode == "timer" and self.target_wall is not None:
            when, self.target_wall = self.target_wall, None
            self.remaining = float(math.ceil(max(0.0, (when - datetime.now()).total_seconds())))
            if self.remaining <= 0:
                self.say(f"{when:%H:%M} has already passed — pick another time", "warn")
                return False
        if self.mode == "timer" and self.remaining <= 0:
            self.say(f"Add some time first ({step}, +1h, +5h) or pick ∞", "warn")
            return False
        self.poll_battery(force=True)
        if self.battery_low():
            self.say(f"Battery is at {self.battery[0]}%, under the {self.cfg.battery}% limit — "
                     "plug in or lower the limit", "bad", secs=10)
            return False
        if not self.inh.start():
            self.say(f"Couldn't block sleep: {self.inh.error}", "bad", secs=10)
            return False
        self.cancel_pending(quiet=True)
        t = now()
        self.running = True
        self.started_at = t
        if self.mode == "inf":
            self.end_at = None
            self.say("Staying awake until you stop it", "good")
        elif self.mode == "timer":
            self.end_at = t + self.remaining
            self.total = self.remaining
            self.warned = self.remaining <= self.cfg.warn
            self.say(f"Staying awake for {human(self.remaining)} (until {ends_at(self.remaining)})",
                     "good")
        else:
            self.end_at = None
            self.gone_since = None
            self.poll_watch(force=True)
            self.say(f"Staying awake until {self.watcher.until}", "good")
        return True

    def stop(self, why: str = "stopped by you", how: str = "stopped") -> float:
        """Release the lock. Returns time that was left on the timer."""
        if not self.running:
            return self.remaining
        left = self.remaining_now()
        self.inh.stop()
        self._halt(left, why, how)
        return left

    def target_label(self) -> str:
        if self.mode == "inf":
            return "∞"
        if self.mode == "timer":
            return f"timer {human(self.total)}"
        return self.watcher.label if self.watcher else "?"

    def _halt(self, left: float, why: str, how: str) -> None:
        awake = self.elapsed()
        entry = {"start": round(time.time() - awake, 1), "end": round(time.time(), 1),
                 "awake": round(awake, 1), "mode": self.mode, "what": self.target_label(),
                 "ended": why, "how": how, "kind": self.kind}
        if how == "done" and END_ACTION_VERB.get(self.cfg.on_end):
            self.held_log = entry       # written once we know if the sleep / lock ran
        else:
            append_log(entry)
        self.awake_total += awake
        self.running = False
        self.started_at = None
        self.end_at = None
        self.gone_since = None
        if self.mode == "timer":
            self.remaining = left

    def _lost(self, err: str) -> None:
        self._halt(self.remaining_now(), f"sleep lock lost: {err}", "lost")
        self.say(f"Sleep lock was lost: {err}", "bad", sticky=True)
        self.alert(f"Sleep lock was lost ({err}) — your machine may sleep.")

    def toggle(self) -> None:
        if not self.running:
            self.start()
            return
        left = self.stop()
        extra = f" · {human(left)} left on the timer" if self.mode == "timer" and left >= 1 else ""
        self.say(f"Stopped — your PC can sleep normally{extra}", "warn")

    def reset(self) -> None:
        self.stop("reset")
        self.cancel_pending(quiet=True)
        self.mode = "inf"
        self.watcher = None
        self.remaining = 0.0
        self.target_wall = None
        self.total = 0.0
        self.say("Reset — back to ∞, not running", "accent")

    # ---- modes ----------------------------------------------------------- #

    def preset(self, target: float | datetime | Watcher) -> None:
        """Pick the mode before anything runs, without messages."""
        if isinstance(target, datetime):
            self.mode = "timer"
            self.target_wall = target
        elif isinstance(target, Watcher):
            self.mode = "watch"
            self.watcher = target
            self.poll_watch(force=True)
        elif target == INFINITE:
            self.mode = "inf"
        else:
            self.mode = "timer"
            self.remaining = float(target)

    def set_infinite(self) -> None:
        if self.mode == "inf":
            return
        self.mode = "inf"
        self.watcher = None
        self.target_wall = None
        if self.running:
            self.end_at = None
            self.remaining = 0.0
            self.gone_since = None
            self.say("∞ Infinite — staying awake until you stop it", "pink")
        else:
            self.say("∞ Infinite selected — press START", "pink")

    def toggle_infinite(self) -> None:
        if self.mode != "inf":
            self.set_infinite()
        elif self.running:
            self.say("Already infinite — press +time to switch to a timer, or STOP", "warn")
        else:
            self.mode = "timer"
            if self.remaining > 0:
                self.say(f"Timer mode: {human(self.remaining)}", "accent")
            else:
                self.say("Timer mode — add some time with the + buttons", "accent")

    def set_until(self, when: datetime) -> None:
        """Stay awake until a time of day."""
        secs = float(math.ceil((when - datetime.now()).total_seconds()))
        if self.running:
            self.set_timer(secs)
            return
        self.mode = "timer"
        self.watcher = None
        self.gone_since = None
        self.target_wall = when
        self.say(f"Until {ends_at(secs)} ({human(secs)} from now) — press START", "accent")

    def set_timer(self, secs: float) -> None:
        self.mode = "timer"
        self.watcher = None
        self.target_wall = None
        self.gone_since = None
        if self.running:
            self.end_at = now() + secs
            self.total = secs
            self.warned = secs <= self.cfg.warn
            self.say(f"Timer set: {human(secs)} from now (until {ends_at(secs)})", "accent")
        else:
            self.remaining = secs
            self.say(f"Timer set: {human(secs)} — press START", "accent")

    def set_watch(self, watcher: Watcher) -> None:
        self.mode = "watch"
        self.watcher = watcher
        self.target_wall = None
        self.gone_since = None
        self.poll_watch(force=True)
        if self.running:
            self.end_at = None
            self.say(f"Now staying awake until {watcher.until}", "pink")
        else:
            self.say(f"Until {watcher.until} · {watcher.describe(self.watch_count)} — press START",
                     "pink")

    def adjust(self, delta: float) -> None:
        if self.mode != "timer":
            if delta < 0:
                what = "∞" if self.mode == "inf" else f"Waiting for {self.watcher.label}"
                self.say(f"{what} has no timer to shorten — press + to switch to a timer", "warn")
                return
            self.set_timer(delta)
            return

        cur = self.remaining_now()
        new = min(max(cur + delta, 0.0), float(MAX_SECONDS))
        if delta > 0 and cur >= MAX_SECONDS - 1:
            self.say("Maxed out at 99h 59m — try ∞ instead", "warn")
            return
        if delta < 0 and cur <= 0:
            self.say("Timer is already at zero", "warn")
            return

        if self.running:
            # never end a live session by accident: minus stops at 1 minute left
            if new < 60:
                if cur <= 60:
                    self.say("Under a minute left — press STOP to end now", "warn")
                    return
                new = 60.0
            self.end_at = now() + new
            self.total = max(self.total + delta, new)
            if new > self.cfg.warn:
                self.warned = False
        else:
            self.remaining = new
            self.target_wall = None

        sign = "+" if delta > 0 else "−"
        note = "  (capped at 99h 59m)" if cur + delta > MAX_SECONDS else ""
        self.say(f"{sign}{human(abs(delta))} → {human(new)} on the timer{note}", "accent")

    # ---- options --------------------------------------------------------- #

    def set_screen(self, on: bool) -> None:
        self.cfg.screen = on
        self.inh.screen = on
        if self.running and not self.inh.restart():
            self._lost(self.inh.error or "couldn't restart the lock")
            return
        if on:
            self.say("The screen stays on while awake", "good")
        else:
            self.say("The screen can turn off — the machine still stays awake", "accent")

    def push_ready(self) -> bool:
        if not self.cfg.push:
            self.say("Set push = <your ntfy topic URL> in the config first "
                     "(`vibe config`, then `vibe test-push`)", "warn", secs=10)
        return bool(self.cfg.push)

    def toggle_mute(self, c: dict) -> None:
        """Phone messages on / off for one chat (a row of claude_sessions())."""
        if not self.push_ready():
            return
        mute = not c["muted"]
        try:
            set_muted(c["chat"], mute)
        except OSError as e:
            self.say(f"Couldn't save that: {e.strerror}", "bad", secs=8)
            return
        c["muted"] = mute
        if mute:
            self.say(f"No phone messages from {claude_who(c)}", "accent")
        elif self.cfg.claude_push:
            self.say(f"Phone messages on for {claude_who(c)}", "good")
        else:
            self.say("Unmuted, but phone messages are off for every chat — press n", "warn")

    def toggle_claude_push(self) -> None:
        if not self.push_ready():
            return
        self.cfg.claude_push = not self.cfg.claude_push
        if self.cfg.claude_push:
            self.claude_seen = None
            self.claude_push_since = time.time()
            self.say("Your phone gets a message when a Claude finishes or needs your OK (mute one: a)", "good")
        else:
            self.say("No phone messages from any Claude — you're at the computer", "accent")

    def poll_claude_push(self) -> None:
        """Phone message when a Claude finishes a turn or stops at a
        permission prompt or question."""
        if not (self.cfg.claude_push and self.cfg.push):
            self.claude_seen = None
            return
        t = now()
        if t < self.next_claude_poll:
            return
        self.next_claude_poll = t + CLAUDE_PUSH_POLL
        sessions = claude_sessions()
        before = self.claude_seen
        self.claude_seen = {c["pid"]: c["since"] for c in sessions}
        if before is None:                          # first look: only remember
            return
        for c in sessions:
            at = c["since"]
            if (c["state"] != "waiting" or c.get("event") not in CLAUDE_PUSH_EVENTS
                    or at is None or at < self.claude_push_since
                    or before.get(c["pid"]) == at):
                continue
            if c["event"] == "Notification" and not c.get("reason"):
                continue                            # "still idle" reminders etc.
            if c["muted"]:
                continue
            text = claude_push_text(c)
            self.send_push(text)
            self.say(f"Sent to your phone: {text}", "accent", secs=15)

    def cycle_battery(self) -> None:
        cur = self.cfg.battery
        bigger = [s for s in BATTERY_STEPS if s > cur]
        self.cfg.battery = bigger[0] if bigger else 0
        if self.cfg.battery:
            self.say(f"On battery, stop below {self.cfg.battery}% so the machine can sleep",
                     "accent")
        else:
            self.say("Battery limit off — stays awake down to 0%", "warn")

    def cycle_end_action(self) -> None:
        i = END_ACTIONS.index(self.cfg.on_end)
        self.cfg.on_end = END_ACTIONS[(i + 1) % len(END_ACTIONS)]
        self.say(f"When a session ends by itself: {END_ACTION_DESC[self.cfg.on_end]}",
                 "warn" if self.cfg.on_end != "nothing" else "accent")

    # ---- ending ---------------------------------------------------------- #

    def finish(self, what: str) -> None:
        """A session ended by itself (timer, Claude done, process exited)."""
        self.stop(what, "done")
        if self.mode == "timer":
            self.remaining = 0.0
        self.say(f"{what} — your machine can sleep again", "good", secs=30)
        if self.cfg.beep:
            self.bell()
        action = self.cfg.on_end
        verb = END_ACTION_VERB.get(action)
        self.alert(f"{what} — your machine can sleep again."
                               + (f" {verb} in {END_ACTION_DELAY}s." if verb else ""))
        if verb:
            self.pending = (action, now() + END_ACTION_DELAY)
            if not self.interactive:
                self.say(f"{verb} in {END_ACTION_DELAY}s — Ctrl-C to cancel", "warn")

    def flush_log(self, then: str | None = None) -> None:
        """Write a session that was waiting on its end-of-session sleep / lock."""
        if self.held_log is not None:
            if then:
                self.held_log["then"] = then
            append_log(self.held_log)
            self.held_log = None

    def cancel_pending(self, quiet: bool = False) -> None:
        if self.pending:
            action = self.pending[0]
            self.pending = None
            self.flush_log(f"{'sleep' if action == 'sleep' else 'lock'} cancelled")
            if not quiet:
                self.say(f"Cancelled — not going to {'sleep' if action == 'sleep' else 'lock'}",
                         "accent")

    def run_pending(self) -> None:
        action, _ = self.pending
        self.pending = None
        cmd = end_action_command(action, mac=self.inh.mac)
        if cmd is None:
            self.say(f"Can't {action}: no tool for it on this system", "bad", secs=10)
            self.flush_log(f"couldn't {action}")
            return
        try:
            self.action_proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL,
                                                stdout=subprocess.DEVNULL,
                                                stderr=subprocess.PIPE, start_new_session=True)
        except OSError as e:
            self.say(f"Can't {action}: {e}", "bad", secs=10)
            self.flush_log(f"couldn't {action}")
            return
        self.action = action
        self.flush_log("slept" if action == "sleep" else "locked the screen")
        self.say(f"{END_ACTION_VERB[action]}…", "accent")

    def check_action(self) -> None:
        p = self.action_proc
        if p is None or p.poll() is None:
            return
        self.action_proc = None
        err = ""
        try:
            err = p.stderr.read().decode(errors="replace").strip() if p.stderr else ""
            if p.stderr:
                p.stderr.close()
        except (OSError, ValueError):
            pass
        if p.returncode != 0:
            lines = [ln for ln in err.splitlines() if ln.strip()]
            why = lines[-1] if lines else f"exit code {p.returncode}"
            self.say(f"Couldn't {self.action}: {why}", "bad", secs=15)

    # ---- the clock ------------------------------------------------------- #

    def tick(self) -> None:
        t = now()
        if self.running:
            err = self.inh.died_error()
            if err is not None:
                self._lost(err)

        self.poll_battery()
        self.poll_claude_push()
        if self.running and self.battery_low():
            pct = self.battery[0]
            self.stop(f"battery at {pct}%", "battery")
            self.say(f"Battery at {pct}% — stopped so your machine can sleep "
                     f"(limit {self.cfg.battery}%)", "bad", sticky=True)
            self.alert(f"Battery at {pct}% — vibe stopped keeping your machine awake.")

        if self.mode == "watch":
            self.poll_watch()

        if self.running and self.mode == "timer" and self.end_at is not None:
            left = self.end_at - t
            if left <= 0:
                self.finish("Time's up")
            elif self.cfg.warn and not self.warned and left <= self.cfg.warn:
                self.warned = True
                hint = " — press + to add time" if self.interactive else ""
                self.say(f"{human(left)} left on the timer{hint}", "warn", secs=20)
                self.alert(f"{human(left)} left — vibe lets your machine sleep at {ends_at(left)}.",
                           push_too=False)
        elif self.running and self.mode == "watch" and self.watcher:
            w = self.watcher
            if self.watch_count > 0:
                if self.gone_since is not None:
                    self.gone_since = None
                    self.say(f"{w.back} — staying awake", "good")
            else:
                if self.gone_since is None:
                    self.gone_since = t
                    if w.grace > 0:
                        self.say(f"{w.gone} — releasing in {human(w.grace)} unless it starts again",
                                 "warn", secs=w.grace)
                if t - self.gone_since >= w.grace:
                    self.finish(w.done)

        if self.pending and t >= self.pending[1]:
            self.run_pending()
        self.check_action()
        self.children = [p for p in self.children if p.poll() is None]
        while self.push_errors:
            self.say(f"Phone push failed: {self.push_errors.pop(0)}", "bad", secs=10)

    @property
    def busy(self) -> bool:
        """Anything still to do: a session, a countdown, a sleep command."""
        return self.running or self.pending is not None or self.action_proc is not None


# --------------------------------------------------------------------------- #
# vibe status / vibe stop: one small JSON file per running vibe
# --------------------------------------------------------------------------- #

def state_dir() -> str:
    run = os.environ.get("XDG_RUNTIME_DIR")
    if run and os.path.isdir(run):
        return os.path.join(run, APP_NAME)
    return os.path.join(tempfile.gettempdir(), f"{APP_NAME}-{os.getuid()}")


class StateFile:
    def __init__(self, kind: str) -> None:
        self.kind = kind          # tui | headless | wrap
        self.path = os.path.join(state_dir(), f"{os.getpid()}.json")
        self.key: tuple | None = None

    def update(self, s: Session) -> None:
        label = s.watcher.until if s.watcher else ""
        key = (s.running, s.mode, round(s.end_at or 0), label, round(s.remaining))
        if key == self.key:
            return
        self.key = key
        data = {"pid": os.getpid(), "kind": self.kind, "running": s.running, "mode": s.mode,
                "watching": label, "label": s.watcher.label if s.watcher else "",
                "claude": s.is_claude, "started": time.time() - s.elapsed() if s.running else None,
                "ends": time.time() + s.remaining_now() if s.running and s.mode == "timer" else None}
        try:
            os.makedirs(os.path.dirname(self.path), mode=0o700, exist_ok=True)
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f)
            os.replace(tmp, self.path)
        except OSError:
            pass

    def remove(self) -> None:
        try:
            os.unlink(self.path)
        except OSError:
            pass


def is_vibe(pid: int) -> bool:
    if not pid_alive(pid):
        return False
    if HAS_PROC:
        return APP_NAME in (_read(f"/proc/{pid}/cmdline") or "")
    return True


def list_states() -> list[dict]:
    d = state_dir()
    try:
        names = sorted(os.listdir(d))
    except OSError:
        return []
    states = []
    for n in names:
        if not n.endswith(".json"):
            continue
        path = os.path.join(d, n)
        try:
            with open(path, encoding="utf-8") as f:
                st = json.load(f)
            pid = int(st["pid"])
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if pid == os.getpid():
            continue
        if not is_vibe(pid):
            try:
                os.unlink(path)       # left behind by a vibe that was killed
            except OSError:
                pass
            continue
        states.append(st)
    return states


def describe_state(st: dict) -> str:
    if not st.get("running"):
        return "idle — not keeping anything awake"
    if st.get("mode") == "timer" and st.get("ends"):
        left = st["ends"] - time.time()
        return f"awake · {human(left)} left (until {ends_at(left)})"
    if st.get("mode") == "watch":
        return f"awake · until {st.get('watching')}"
    return "awake · until stopped"


def cmd_status() -> int:
    states = list_states()
    if not states:
        print("vibe: nothing running")
        return 1
    for st in states:
        print(f"vibe {st['pid']:<8} {st.get('kind', '?'):<9} {describe_state(st)}")
    return 0 if any(st.get("running") for st in states) else 1


def cmd_stop() -> int:
    stopped = 0
    for st in list_states():
        if not st.get("running"):
            continue
        try:
            os.kill(int(st["pid"]), signal.SIGUSR1)
        except OSError as e:
            print(f"vibe {st['pid']}: couldn't stop it: {e.strerror}", file=sys.stderr)
            continue
        stopped += 1
        extra = " (the command keeps running)" if st.get("kind") == "wrap" else ""
        print(f"vibe {st['pid']}: stopped — your machine can sleep{extra}")
    if not stopped:
        print("vibe: nothing is keeping the machine awake")
        return 1
    return 0


def cmd_config() -> int:
    path = config_path()
    if not os.path.exists(path):
        try:
            save_config(Config(), path)
        except OSError as e:
            print(f"vibe: can't write {path}: {e.strerror}", file=sys.stderr)
            return 1
        print(f"# created {path} with the defaults")
    else:
        print(f"# {path}")
    print()
    with open(path, encoding="utf-8") as f:
        sys.stdout.write(f.read())
    for p in load_config(path)[1]:
        print(f"vibe: config {p}", file=sys.stderr)
    return 0


# ---- Claude Code integration: hooks and the status line ------------------ #

def claude_settings_path() -> str:
    base = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(os.path.expanduser("~"), ".claude")
    return os.path.join(base, "settings.json")


def vibe_command() -> str:
    """How Claude Code should run vibe: the `vibe` on PATH if it's this file."""
    me = os.path.realpath(__file__)
    exe = shutil.which(APP_NAME)
    return shlex.quote(exe if exe and os.path.realpath(exe) == me else me)


def is_vibe_command(cmd: str, sub: str) -> bool:
    try:
        parts = shlex.split(cmd)
    except ValueError:
        return False
    return (len(parts) >= 2 and parts[-1] == sub
            and os.path.basename(parts[-2]).startswith(APP_NAME))


def load_claude_settings(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict):
        raise ValueError("it isn't a JSON object")
    return data


def write_claude_settings(path: str, data: dict) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if os.path.exists(path):
        shutil.copy2(path, path + ".vibe-backup")
    tmp = path + ".vibe-tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
        f.write("\n")
    os.replace(tmp, path)


def strip_vibe_hooks(groups: list, sub: str = "hook") -> list:
    """Hook groups with vibe's own commands taken out (and emptied groups dropped)."""
    out = []
    for g in groups if isinstance(groups, list) else []:
        if not isinstance(g, dict):
            out.append(g)
            continue
        inner = [h for h in g.get("hooks", [])
                 if not (isinstance(h, dict) and is_vibe_command(str(h.get("command", "")), sub))]
        if inner:
            out.append({**g, "hooks": inner})
    return out


def hooks_installed(data: dict) -> list[str]:
    hooks = data.get("hooks") if isinstance(data.get("hooks"), dict) else {}
    return [ev for ev in HOOK_EVENTS
            if strip_vibe_hooks(hooks.get(ev, [])) != (hooks.get(ev) or [])]


def statusline_owner(data: dict) -> str:
    """'vibe', 'other' (someone else's status line) or 'none'."""
    current = data.get("statusLine")
    if not current:
        return "none"
    if isinstance(current, dict) and is_vibe_command(str(current.get("command", "")), "statusline"):
        return "vibe"
    return "other"


def integration_status() -> tuple[bool, str]:
    """(are vibe's Claude hooks installed, who owns the status line)."""
    try:
        data = load_claude_settings(claude_settings_path())
    except (OSError, ValueError):
        return False, "none"
    return len(hooks_installed(data)) == len(HOOK_EVENTS), statusline_owner(data)


def set_hooks(install: bool) -> str:
    """Add or remove vibe's hooks in Claude Code's settings. Returns what was
    done; raises OSError / ValueError when the settings can't be read or written."""
    path = claude_settings_path()
    data = load_claude_settings(path)
    hooks = data.get("hooks") if isinstance(data.get("hooks"), dict) else {}
    for ev in HOOK_EVENTS:
        groups = strip_vibe_hooks(hooks.get(ev, []))
        if install:
            hook = {"type": "command", "command": f"{vibe_command()} hook", "timeout": 10}
            if ev in ASYNC_HOOK_EVENTS:
                hook["async"] = True
            groups.append({"hooks": [hook]})
        if groups:
            hooks[ev] = groups
        else:
            hooks.pop(ev, None)
    if hooks:
        data["hooks"] = hooks
    else:
        data.pop("hooks", None)
    write_claude_settings(path, data)
    if install:
        return (f"Hooks added to {tilde(path)} — restart open Claude Code sessions so they "
                "report when they're working")
    return f"Hooks removed from {tilde(path)}"


def set_statusline(install: bool) -> str:
    """Point Claude Code's status line at vibe (or take it away). Raises
    ValueError when there's someone else's status line to leave alone."""
    path = claude_settings_path()
    data = load_claude_settings(path)
    owner = statusline_owner(data)
    if install:
        if owner == "other":
            current = data["statusLine"]
            cmd = current.get("command") if isinstance(current, dict) else current
            raise ValueError(f"you already have a status line ({cmd}); to add vibe to it, have "
                             f"it also print the output of `{vibe_command()} statusline`")
        data["statusLine"] = {"type": "command", "command": f"{vibe_command()} statusline",
                              "refreshInterval": STATUSLINE_REFRESH}
    elif owner == "vibe":
        del data["statusLine"]
    else:
        return "The status line isn't vibe's — nothing to remove"
    write_claude_settings(path, data)
    return f"Status line {'set' if install else 'removed'} in {tilde(path)}"


def process_cwd(pid: int) -> str:
    if HAS_PROC:
        try:
            return os.readlink(f"/proc/{pid}/cwd")
        except OSError:
            return ""
    return ""


def claude_chat(pid: int) -> tuple[str, str]:
    """(session id, chat name) of a running Claude, from the file Claude Code
    keeps per process. Either is '' if it isn't known."""
    path = os.path.join(os.path.dirname(claude_settings_path()), "sessions", f"{pid}.json")
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return "", ""
    if not isinstance(data, dict):
        return "", ""
    started, ident = str(data.get("procStart") or ""), proc_ident(pid)
    if ident and started.isdigit() and started != ident:
        return "", ""           # left behind by an older process with this PID
    session, name = data.get("sessionId"), data.get("name")
    name = " ".join(name.split()) if isinstance(name, str) else ""
    name = "".join(ch for ch in name if ch.isprintable())
    if len(name) > CHAT_NAME_MAX:
        name = name[:CHAT_NAME_MAX - 1] + "…"
    return (session if isinstance(session, str) else ""), name


# Chats whose phone messages are off. Kept by session id, so a chat stays muted
# when you resume it, and shared by every running vibe.

def muted_path() -> str:
    return os.path.join(os.path.dirname(log_path()), "muted.json")


def read_muted() -> list[str]:
    try:
        with open(muted_path(), encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return []
    return [k for k in data if isinstance(k, str)] if isinstance(data, list) else []


def set_muted(chat: str, on: bool) -> None:
    """Raises OSError if it can't be saved."""
    path = muted_path()
    keep = [k for k in read_muted() if k != chat] + ([chat] if on else [])
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(keep[-MUTED_KEEP:], f)
    os.replace(tmp, path)


def claude_sessions() -> list[dict]:
    """Every running Claude Code: pid, state (working / waiting / suspended / unknown),
    since (epoch of the last hook event, or None), its folder, its chat name
    and whether that chat's phone messages are muted."""
    activity = read_claude_activity()
    muted = set(read_muted())
    out = []
    for pid, name, argv in list_processes():
        if not is_claude(name, argv):
            continue
        st = activity.get(pid)
        if st is None:
            state, since = "unknown", None
        else:
            state, since = ("working" if st.get("working") else "waiting"), st.get("at")
        if process_stopped(pid):
            # Ctrl-Z fires no hook: whatever it was doing, it's frozen now
            state = "suspended"
        cwd = (st or {}).get("cwd") or process_cwd(pid)
        reason = st.get("reason") if st and state == "waiting" else None
        session, chat_name = claude_chat(pid)
        # no session id (old Claude Code, no hooks): mute just this process
        chat = session or (st or {}).get("session") or f"pid-{pid}-{proc_ident(pid)}"
        out.append({"pid": pid, "state": state, "since": since, "cwd": cwd, "reason": reason,
                    "event": (st or {}).get("event"), "chat": chat, "name": chat_name,
                    "muted": chat in muted})
    return sorted(out, key=lambda d: d["pid"])


CLAUDE_STATE_TEXT = {"working": "● working", "waiting": "○ waiting for you",
                     "suspended": "⏸ suspended", "unknown": "? no hook data"}
CLAUDE_REASON_TEXT = {"permission": "○ needs your OK", "question": "○ has a question"}


CLAUDE_PUSH_POLL = 2.0          # seconds between looks for a Claude that stopped
CLAUDE_PUSH_EVENTS = ("Stop", "StopFailure", "Notification")
CHAT_NAME_MAX = 60
MUTED_KEEP = 500                # muted chats remembered


def claude_where(c: dict) -> str:
    """'“Fix nav” in ~/coding/x', or just the folder if the chat has no name yet."""
    folder = tilde(c.get("cwd") or "") or "?"
    return f"“{c['name']}” in {folder}" if c.get("name") else folder


def claude_who(c: dict) -> str:
    return f"Claude {claude_where(c)}" if c.get("name") else f"Claude in {claude_where(c)}"


def claude_push_text(c: dict) -> str:
    who = claude_who(c)
    if c.get("reason") == "permission":
        return f"{who} needs your permission"
    if c.get("reason") == "question":
        return f"{who} has a question for you"
    if c.get("event") == "StopFailure":
        return f"{who} stopped with an error"
    return f"{who} is done — waiting for you"


def claude_state_text(c: dict) -> str:
    return CLAUDE_REASON_TEXT.get(c.get("reason") or "", CLAUDE_STATE_TEXT[c["state"]])


def cmd_hook() -> int:
    """Run by Claude Code on each hook event. Never fails, never prints."""
    try:
        raw = "" if sys.stdin.isatty() else sys.stdin.read(1_000_000)
        data = json.loads(raw) if raw.strip() else {}
        if not isinstance(data, dict):
            data = {}
        event = str(data.get("hook_event_name", ""))
        pid = find_claude_ancestor()
        if event and pid is not None:
            record_hook_event(event, data, pid)
    except Exception:   # a hook must never get in Claude's way
        pass
    return 0


def cmd_hooks(args: list[str]) -> int:
    action = args[0] if args else "status"
    if action not in ("install", "uninstall", "status") or len(args) > 1:
        print("usage: vibe hooks [install | uninstall | status]", file=sys.stderr)
        return 2
    if action != "status":
        try:
            print("vibe: " + set_hooks(action == "install"))
        except (OSError, ValueError) as e:
            print(f"vibe: can't update {tilde(claude_settings_path())}: {e}", file=sys.stderr)
            return 1
        return 0
    path = claude_settings_path()
    try:
        have = hooks_installed(load_claude_settings(path))
    except (OSError, ValueError) as e:
        print(f"vibe: can't read {tilde(path)}: {e}", file=sys.stderr)
        return 1
    if len(have) == len(HOOK_EVENTS):
        print(f"hooks: installed in {tilde(path)}")
    elif have:
        print(f"hooks: partly installed ({', '.join(have)}) — run `vibe hooks install`")
    else:
        print("hooks: not installed — run `vibe hooks install` so claude mode can tell "
              "working from waiting")
    for c in claude_sessions():
        since = f"for {human(time.time() - c['since'])}" if c["since"] else ""
        print(f"claude {c['pid']:<8} {claude_state_text(c):<18} {since:<12} "
              f"{tilde(c['cwd'])}")
    return 0


def minutes(secs: float) -> str:
    """Whole minutes, rounded up: '1h 12m', '7m'."""
    h, m = divmod(max(1, math.ceil(secs / 60)), 60)
    return f"{h}h {m}m" if h and m else f"{h}h" if h else f"{m}m"


def statusline_text(states: list[dict]) -> str:
    running = [st for st in states if st.get("running")]
    if not running:
        return "\x1b[2mvibe off\x1b[0m"
    st = running[0]
    if st.get("mode") == "timer" and st.get("ends"):
        until = datetime.fromtimestamp(st["ends"]).strftime("%H:%M")
        what = f"{minutes(st['ends'] - time.time())} left · until {until}"
    elif st.get("mode") == "watch":
        what = "◆ claude" if st.get("claude") else f"⌖ {st.get('label') or 'process'}"
    else:
        what = "∞"
    more = f" +{len(running) - 1}" if len(running) > 1 else ""
    return f"\x1b[32m☕ awake · {what}{more}\x1b[0m"


def cmd_statusline(args: list[str]) -> int:
    action = args[0] if args else "print"
    if action not in ("install", "uninstall", "print") or len(args) > 1:
        print("usage: vibe statusline [install | uninstall]", file=sys.stderr)
        return 2
    if action == "print":
        print(statusline_text(list_states()))
        return 0
    try:
        print("vibe: " + set_statusline(action == "install"))
    except (OSError, ValueError) as e:
        print(f"vibe: {e}", file=sys.stderr)
        return 1
    return 0


LOG_STYLE = {"done": "good", "stopped": "dim", "quit": "dim", "battery": "bad", "lost": "bad"}


def log_lines(entries: list[dict], width: int = 100) -> list[tuple[str, str]]:
    """The history as (text, style) lines, newest day first. Styles: day,
    total, good, dim, bad."""
    lines: list[tuple[str, str]] = []
    days: dict = {}
    for e in entries:
        days.setdefault(datetime.fromtimestamp(e["start"]).date(), []).append(e)
    what_w = 22
    for day in sorted(days, reverse=True):
        rows = sorted(days[day], key=lambda e: e["start"], reverse=True)
        total = sum(float(e.get("awake") or 0) for e in rows)
        title = "today" if day == datetime.now().date() else day.strftime("%a %d %b")
        lines.append((f"{title:<{width - 18}}awake {human(total):>6}"[:width], "day"))
        for e in rows:
            start = datetime.fromtimestamp(e["start"]).strftime("%H:%M")
            end = datetime.fromtimestamp(e.get("end") or e["start"]).strftime("%H:%M")
            what = str(e.get("what") or "")
            what = what if len(what) <= what_w else what[:what_w - 1] + "…"
            ended = str(e.get("ended") or "")
            if e.get("then"):
                ended += f" · {e['then']}"
            text = f"  {start} → {end}  {human(float(e.get('awake') or 0)):>7}  {what:<{what_w}}  {ended}"
            if len(text) > width:
                text = text[:width - 1] + "…"
            lines.append((text, LOG_STYLE.get(str(e.get("how")), "dim")))
        lines.append(("", "dim"))
    return lines[:-1]


def cmd_log(args: list[str]) -> int:
    if len(args) > 1 or (args and args[0] != "all" and not args[0].isdigit()):
        print("usage: vibe log [N | all]   (default: the last 20 sessions)", file=sys.stderr)
        return 2
    entries = read_log()
    if not entries:
        print(f"vibe: no sessions yet (the history lives in {tilde(log_path())})")
        return 0
    if not args or args[0] != "all":
        entries = entries[-(int(args[0]) if args else 20):]
    color = sys.stdout.isatty()
    ansi = {"day": "\x1b[1;35m", "good": "\x1b[32m", "bad": "\x1b[31m", "dim": "\x1b[2m"}
    width = shutil.get_terminal_size((100, 24)).columns
    for text, style in log_lines(entries, width):
        print(f"{ansi[style]}{text}\x1b[0m" if color and text else text)
    return 0


def cmd_test_push(args: list[str]) -> int:
    url = args[0] if args else load_config()[0].push
    if not url:
        print("vibe: no push URL — set `push = https://ntfy.sh/<topic>` in the config "
              "(`vibe config`), or run `vibe test-push URL`", file=sys.stderr)
        return 1
    try:
        url = parse_push_url(url)
    except argparse.ArgumentTypeError as e:
        print(f"vibe: {e}", file=sys.stderr)
        return 1
    err = push(url, APP_NAME, "Test from vibe — phone alerts work.")
    if err:
        print(f"vibe: push to {url} failed: {err}", file=sys.stderr)
        return 1
    print(f"vibe: sent a test alert to {url}")
    return 0


class Signals:
    """Set from signal handlers, acted on by the main loops."""
    stop = False        # SIGUSR1, from `vibe stop`
    interrupt = False   # SIGINT in headless mode


def _on_usr1(_signum, _frame) -> None:
    Signals.stop = True


# --------------------------------------------------------------------------- #
# the TUI
# --------------------------------------------------------------------------- #

class Prompt:
    def __init__(self, label: str, submit) -> None:
        self.label = label
        self.submit = submit      # text -> error message or None
        self.text = ""
        self.error = ""


HELP = [
    ("s / enter", "start or stop (enter presses the focused button)"),
    ("←→↑↓ hjkl tab", "move between buttons"),
    ("1–9", "add that many hours"),
    ("+ / -", "add / remove {step}"),
    ("t", "type a time: 2h, 90m, 1:30, inf, or @18:30 / 6pm"),
    ("i", "∞ infinite: until you stop it"),
    ("c", "until Claude Code is done"),
    ("p", "until a process exits (PID or name)"),
    ("d", "keep the screen on too"),
    ("b", "battery limit"),
    ("e", "what happens when a session ends"),
    ("n", "phone messages from your Claudes: all on / off"),
    ("w", "save these settings as defaults"),
    ("a", "all running Claudes, and phone messages per chat"),
    ("g", "history: past sessions and how they ended"),
    ("H / L", "install the Claude hooks / status line"),
    ("r", "reset"),
    ("q / esc", "quit (asks twice while awake)"),
]


class App:
    def __init__(self, scr, session: Session, autostart: bool, notes: list[str]) -> None:
        self.scr = scr
        self.s = session
        self.inh = session.inh
        self.cfg = session.cfg

        # ui state
        self.focus = [2, 0]         # START
        self.msg = ("", 0, 0.0)     # text, attr, expires_at (inf = sticky)
        self.quit_armed_until = 0.0
        self.hitboxes: list[tuple[int, int, int, int, int, int]] = []
        self.row_centers: list[list[int]] = []
        self.phase = 0
        self.last_anim = now()
        self.prompt: Prompt | None = None
        self.show_help = False
        self.show_claudes = False
        self.show_log = False
        self.claudes: list[dict] = []
        self.claude_sel: int | None = None   # selected PID in the claudes view
        self.claude_hits: dict[int, int] = {}    # screen line -> PID, for clicks
        self.integ = (True, "vibe")          # hooks installed, status line owner
        self.next_claudes = 0.0

        self._setup_curses()
        self._init_colors()
        session.emit = self.on_emit
        session.bell = self.beep

        if not self.inh.available:
            self.say(f"{self.inh.missing} — vibe can't block sleep here",
                     self.c["bad"], sticky=True)
        elif autostart:
            session.start()
        self.refresh_claudes()
        if notes:
            more = f" (+{len(notes) - 1} more, run `vibe config`)" if len(notes) > 1 else ""
            self.say(f"config {notes[0]}{more}", self.c["bad"], secs=10)
        elif not self.integ[0]:
            self.say("Claude hooks aren't installed — press H so claude mode can tell "
                     "working from waiting", self.c["warn"], secs=12)
        elif self.integ[1] == "none":
            self.say("Press L to show vibe in Claude Code's status line", self.c["accent"],
                     secs=8)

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
            # Ask for every event and ignore the ones we don't use (releases,
            # the wheel). Events left out of the mask make ncurses wait for
            # more input, ignoring our timeout, which freezes the screen.
            curses.mousemask(curses.ALL_MOUSE_EVENTS)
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

    # ---- messages -------------------------------------------------------- #

    def say(self, text: str, attr: int = 0, secs: float = MSG_SECONDS, sticky: bool = False) -> None:
        self.msg = (text, attr, math.inf if sticky else now() + secs)

    def on_emit(self, text: str, kind: str = "accent", secs: float = MSG_SECONDS,
                sticky: bool = False) -> None:
        self.say(text, self.c.get(kind, self.c["text"]), secs, sticky)

    @staticmethod
    def beep() -> None:
        try:
            curses.beep()
        except curses.error:
            pass

    # ---- buttons --------------------------------------------------------- #

    def buttons(self) -> list[list[tuple[str, str]]]:
        step = compact(self.cfg.step)
        bat = f"battery {self.cfg.battery}%" if self.cfg.battery else "battery off"
        return [
            [("sub1h", "−1h"), ("sub", f"−{step}"), ("add", f"+{step}"),
             ("add1h", "+1h"), ("add5h", "+5h"), ("set", "✎ SET")],
            [("inf", "∞ INFINITE"), ("claude", "◆ CLAUDE"), ("proc", "⌖ PROCESS")],
            [("toggle", "■ STOP" if self.s.running else "▶ START"),
             ("reset", "↺ RESET"), ("quit", "✕ QUIT")],
            [("screen", f"screen {'on' if self.cfg.screen else 'off'}"), ("battery", bat),
             ("end", f"at end: {self.cfg.on_end}"), ("phone", self.phone_label()),
             ("save", "✓ SAVE")],
        ]

    def phone_label(self) -> str:
        if not self.cfg.push:
            return "phone: not set"
        return f"phone: {'on' if self.cfg.claude_push else 'off'}"

    def activate(self, action: str) -> bool:
        """Run a button action. Returns True when the app should quit."""
        s = self.s
        adjust = {"sub1h": -3600, "sub": -self.cfg.step, "add": self.cfg.step,
                  "add1h": 3600, "add5h": 5 * 3600}
        if action in adjust:
            s.adjust(adjust[action])
        elif action == "set":
            self.prompt = Prompt("Time (2h, 90m, inf, @18:30):", self.submit_time)
        elif action == "inf":
            s.toggle_infinite()
        elif action == "claude":
            if s.is_claude:
                s.say("Already waiting for Claude Code", "pink")
            else:
                s.set_watch(ClaudeWatcher(self.cfg.claude_grace, self.cfg.claude_idle))
        elif action == "proc":
            self.prompt = Prompt("Watch PID or process name:", self.submit_process)
        elif action == "toggle":
            s.toggle()
        elif action == "reset":
            s.reset()
        elif action == "screen":
            s.set_screen(not self.cfg.screen)
        elif action == "battery":
            s.cycle_battery()
        elif action == "end":
            s.cycle_end_action()
        elif action == "phone":
            s.toggle_claude_push()
        elif action == "save":
            self.save()
        elif action == "quit":
            return self.request_quit()
        return False

    def submit_time(self, text: str) -> str | None:
        try:
            target = parse_target(text)
        except argparse.ArgumentTypeError as e:
            return str(e)
        if target == "claude":
            self.activate("claude")
        elif isinstance(target, datetime):
            self.s.set_until(target)
        elif target == INFINITE:
            self.s.set_infinite()
        else:
            self.s.set_timer(target)
        return None

    def submit_process(self, text: str) -> str | None:
        try:
            w = make_watcher(text, self.cfg)
        except ValueError as e:
            return str(e)
        self.s.set_watch(w)
        return None

    def save(self) -> None:
        s, cfg = self.s, self.cfg
        if s.mode == "inf":
            cfg.start = INFINITE
        elif s.is_claude:
            cfg.start = "claude"
        elif s.mode == "timer":
            length = s.total if s.running else s.remaining_now()
            if length > 0:
                cfg.start = length
        try:
            path = save_config(cfg)
        except OSError as e:
            self.say(f"Couldn't save: {e.strerror}", self.c["bad"], secs=8)
            return
        self.say(f"Saved as defaults in {tilde(path)}", self.c["good"])

    def request_quit(self) -> bool:
        if not self.s.running or now() < self.quit_armed_until:
            return True
        self.quit_armed_until = now() + QUIT_CONFIRM
        self.say("Press q again to quit — your PC will be allowed to sleep", self.c["warn"],
                 secs=QUIT_CONFIRM)
        return False

    def refresh_claudes(self) -> None:
        self.next_claudes = now() + WATCH_POLL
        # suspended ones last, so the table shows the ones that matter
        self.claudes = sorted(claude_sessions(), key=lambda c: c["state"] == "suspended")
        self.integ = integration_status()

    def install(self, what: str) -> None:
        try:
            if what == "hooks":
                msg = set_hooks(True)
            else:
                msg = set_statusline(True)
        except (OSError, ValueError) as e:
            self.say(f"Couldn't install the {what}: {e}", self.c["bad"], secs=12)
            return
        self.say(msg, self.c["good"], secs=10)
        self.refresh_claudes()

    def tick(self) -> None:
        if now() >= self.next_claudes:
            self.refresh_claudes()
        if Signals.stop:
            Signals.stop = False
            if self.s.running:
                self.s.stop("stopped with `vibe stop`")
                self.s.say("Stopped by `vibe stop` — your PC can sleep normally", "warn", secs=10)
        self.s.tick()
        t = now()
        if t - self.last_anim >= ANIM_STEP:
            self.phase += 1
            self.last_anim = t

    # ---- input ----------------------------------------------------------- #

    def move(self, dr: int, dc: int) -> None:
        rows = self.buttons()
        r, c = self.focus
        if dc:
            flat = [(ri, ci) for ri, row in enumerate(rows) for ci in range(len(row))]
            i = (flat.index((r, c)) + dc) % len(flat)
            self.focus = list(flat[i])
            return
        r2 = (r + dr) % len(rows)
        if len(self.row_centers) == len(rows) and self.row_centers[r]:
            cx = self.row_centers[r][c]
            c2 = min(range(len(self.row_centers[r2])), key=lambda j: abs(self.row_centers[r2][j] - cx))
        else:
            c2 = min(c, len(rows[r2]) - 1)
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

    def _drain_mouse(self) -> None:
        try:
            curses.getmouse()
        except curses.error:
            pass

    def handle_key(self, ch: int) -> bool:
        if ch == 27:
            ch = self.read_escape()
            if ch is None:
                return False
        if ch == curses.KEY_RESIZE:
            return False
        if self.s.pending:                      # any key cancels a sleep / lock
            if ch == curses.KEY_MOUSE:
                self._drain_mouse()
            self.s.cancel_pending()
            return False
        if ch in (ord("H"), ord("L")) and not self.prompt:
            self.install("hooks" if ch == ord("H") else "status line")
            return False
        if self.show_claudes:
            self.claudes_key(ch)
            return False
        if self.show_help or self.show_log:
            if ch == curses.KEY_MOUSE:
                self._drain_mouse()
            self.show_help = self.show_log = False
            return False
        if self.prompt:
            self.prompt_key(ch)
            return False
        if ch == curses.KEY_MOUSE:
            return self.handle_mouse()
        keys = {ord("s"): "toggle", ord("i"): "inf", ord("c"): "claude", ord("p"): "proc",
                ord("t"): "set", ord("d"): "screen", ord("b"): "battery", ord("e"): "end",
                ord("w"): "save", ord("r"): "reset", ord("n"): "phone"}
        if 0 <= ch < 256 and chr(ch).isalpha() and ord(chr(ch).lower()) in keys:
            return self.activate(keys[ord(chr(ch).lower())])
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
            return self.activate(self.buttons()[r][c][0])
        elif ch in (ord("q"), ord("Q"), 27):                  # 27 = Esc
            return self.request_quit()
        elif ord("1") <= ch <= ord("9"):
            self.s.adjust((ch - ord("0")) * 3600)
        elif ch in (ord("+"), ord("=")):
            self.s.adjust(self.cfg.step)
        elif ch in (ord("-"), ord("_")):
            self.s.adjust(-self.cfg.step)
        elif ch == ord("?"):
            self.show_help = True
        elif ch in (ord("a"), ord("A")):
            self.show_claudes = True
        elif ch in (ord("g"), ord("G")):
            self.show_log = True
        elif ch == 12:                                         # Ctrl-L
            self.scr.clear()
        return False

    def selected_claude(self) -> int:
        """Index of the selected row in the claudes view."""
        pids = [c["pid"] for c in self.claudes]
        return pids.index(self.claude_sel) if self.claude_sel in pids else 0

    def claudes_key(self, ch: int) -> None:
        """Keys in the claudes view: pick a chat, mute it. Anything else closes it."""
        i = self.selected_claude()
        if ch == curses.KEY_MOUSE:
            try:
                _, _, my, _, bstate = curses.getmouse()
            except curses.error:
                return
            if not bstate & (curses.BUTTON1_PRESSED | curses.BUTTON1_CLICKED):
                return                              # a release or the wheel
            pid = self.claude_hits.get(my)
            if pid is None:
                self.show_claudes = False
                return
            self.claude_sel = pid
            for c in self.claudes:
                if c["pid"] == pid:
                    self.s.toggle_mute(c)
        elif ch in (ord("n"), ord("N")):
            self.s.toggle_claude_push()
        elif self.claudes and ch in (curses.KEY_UP, ord("k"), curses.KEY_DOWN, ord("j")):
            step = -1 if ch in (curses.KEY_UP, ord("k")) else 1
            self.claude_sel = self.claudes[(i + step) % len(self.claudes)]["pid"]
        elif self.claudes and ch in (10, 13, 32, curses.KEY_ENTER):
            self.claude_sel = self.claudes[i]["pid"]
            self.s.toggle_mute(self.claudes[i])
        else:
            self.show_claudes = False

    def prompt_key(self, ch: int) -> None:
        p = self.prompt
        if ch == 27:
            self.prompt = None
        elif ch == curses.KEY_MOUSE:
            self._drain_mouse()
        elif ch in (10, 13, curses.KEY_ENTER):
            err = p.submit(p.text.strip())
            if err:
                p.error = err
            else:
                self.prompt = None
        elif ch in (curses.KEY_BACKSPACE, 127, 8):
            p.text, p.error = p.text[:-1], ""
        elif ch == 21:                                         # Ctrl-U
            p.text, p.error = "", ""
        elif 32 <= ch < 127 and len(p.text) < PROMPT_MAX:
            p.text, p.error = p.text + chr(ch), ""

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
                return self.activate(self.buttons()[r][c][0])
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
        s = self.s
        if s.mode == "inf":
            return "∞"
        if s.mode == "timer":
            return hms(math.ceil(s.remaining_now()))
        grace = s.grace_left()
        return hms(math.ceil(grace)) if grace is not None else hms(s.elapsed())

    def clock_attr(self) -> int:
        s = self.s
        if s.running:
            if s.mode == "inf":
                return self.c["pink"]
            if s.mode == "watch":
                return self.c["warn"] if s.grace_left() is not None else self.c["pink"]
            return self.c["warn"] if s.remaining_now() < 60 else self.c["good"]
        if s.mode != "timer" or s.remaining_now() > 0:
            return self.c["accent"]
        return self.c["dim"]

    def status_segments(self) -> list[tuple[str, int]]:
        if not self.inh.available:
            return [(" ! UNAVAILABLE ", self.c["bad"] | curses.A_REVERSE),
                    (f"  {self.inh.missing}", self.c["dim"])]
        bat: list[tuple[str, int]] = []
        b = self.s.battery
        if b and b[1]:
            near = self.cfg.battery and b[0] < self.cfg.battery + 10
            bat = [(f" · on battery {b[0]}%", self.c["warn"] if near else self.c["dim"])]
        if self.s.running:
            spin = SPINNER[self.phase % len(SPINNER)]
            return [(f"{spin} ", self.c["good"]),
                    (" ● AWAKE ", self.c["good"] | curses.A_REVERSE),
                    (f"  {self.inh.blocks}", self.c["dim"])] + bat
        return [(" ○ OFF ", self.c["dim"] | curses.A_REVERSE),
                ("  your PC can sleep normally", self.c["dim"])] + bat

    def subline(self) -> str:
        s = self.s
        if s.mode == "watch" and s.watcher:
            w = s.watcher
            count = f" · {w.describe(s.watch_count)}" if w.show_count else ""
            if not s.running:
                return f"press START to stay awake until {w.until}{count}"
            grace = s.grace_left()
            if grace is not None:
                return f"{w.gone} · releasing in {human(grace)} unless it's back"
            now_ = w.describe(s.watch_count) if w.show_count else f"waiting for {w.label}"
            return f"{now_} · awake for {hms(s.elapsed())}"
        if s.running and s.mode == "inf":
            return f"awake for {hms(s.elapsed())} · until you stop it"
        if s.running:
            rem = s.remaining_now()
            return f"ends at {ends_at(rem)} · awake for {hms(s.elapsed())}"
        if s.mode == "inf":
            return "press START to stay awake until you stop it"
        if s.target_wall is not None:
            return f"press START to stay awake until {ends_at(s.remaining_now())}"
        if s.remaining > 0:
            return f"press START to stay awake for {human(s.remaining)}"
        return "add time with the + buttons, or choose ∞"

    def button_attr(self, action: str) -> int:
        s, c = self.s, self.c
        if action == "toggle":
            return c["bad"] if s.running else c["good"]
        if action == "inf":
            return c["pink"] if s.mode == "inf" else c["text"]
        if action == "claude":
            return c["pink"] if s.is_claude else c["text"]
        if action == "proc":
            return c["pink"] if s.mode == "watch" and not s.is_claude else c["text"]
        if action in ("sub1h", "sub") and (s.mode != "timer" or s.remaining_now() <= 0):
            return c["dim"]
        if action == "screen":
            return c["good"] if self.cfg.screen else c["text"]
        if action == "battery":
            return c["good"] if self.cfg.battery else c["dim"]
        if action == "end":
            return c["warn"] if self.cfg.on_end != "nothing" else c["text"]
        if action == "phone":
            return c["good"] if self.cfg.push and self.cfg.claude_push else c["dim"]
        return c["text"]

    # ---- layout ---------------------------------------------------------- #

    def layout_buttons(self, w: int, boxed: bool):
        """Pick the roomiest button style that fits. Returns (boxed, rows)
        where rows is a list of [(inner_label, inner_width, x)] per row."""
        labels = [[lbl for _, lbl in row] for row in self.buttons()]
        styles = ([(True, 2, True), (True, 1, True), (True, 1, False)] if boxed else []) + \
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
                "gaps": True, "big": w >= big_w + 2, "boxed": True, "progress": True,
                "claudes": w >= 60}

        def build():
            boxed, rows = self.layout_buttons(w, opts["boxed"])
            n = len(rows)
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
            s.append(("buttons", 3 * n if boxed else (2 * n - 1 if opts["gaps"] else n)))
            if opts["claudes"]:
                s.append(("gap", 1))
                s.append(("claudes", 2 + CLAUDE_TABLE_ROWS))
            return s, boxed, rows

        def fits(s) -> bool:
            return sum(hh for _, hh in s) <= h

        secs, boxed, rows = build()
        dropped: list[str] = []
        for key in ("claudes", "subtitle", "gaps", "logo", "boxed", "big", "progress"):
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
        if self.show_help:
            self.draw_help(h, w)
            self.scr.refresh()
            return
        if self.show_claudes:
            self.draw_claudes_view(h, w)
            self.scr.refresh()
            return
        if self.show_log:
            self.draw_log_view(h, w)
            self.scr.refresh()
            return
        if h < 14 or w < 40:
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
            elif name == "claudes":
                self.draw_claude_table(y, w, CLAUDE_TABLE_ROWS, compact_view=True)
            y += hh

        self.draw_message(h - 2)
        self.draw_hints(h - 1, w)
        self.scr.refresh()

    def draw_logo(self, y: int) -> None:
        for i, line in enumerate(LOGO):
            if self.s.running:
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
        s = self.s
        bw = min(len(render_big("00:00:00")[0]), w - 4)
        x = (w - bw) // 2
        self.put(y, x, "━" * bw, self.c["dim"])
        if not s.running:
            return
        grace = s.grace_left()
        if s.mode == "timer" or grace is not None:
            if grace is not None:
                frac = grace / s.watcher.grace if s.watcher.grace > 0 else 0.0
            else:
                frac = s.remaining_now() / s.total if s.total > 0 else 0.0
            filled = max(0, min(bw, round(frac * bw)))
            low = grace is not None or s.remaining_now() < 60
            self.put(y, x, "━" * filled, self.c["warn"] if low else self.c["accent"])
        else:
            seg = 8
            pos = self.phase % (bw + seg) - seg
            a, b = max(0, pos), min(bw, pos + seg)
            if b > a:
                self.put(y, x + a, "━" * (b - a), self.c["pink"])

    def draw_buttons(self, y: int, boxed: bool, rows, gaps: bool) -> None:
        self.row_centers = []
        actions = self.buttons()
        row_h = 3 if boxed else 1
        step = row_h + (0 if boxed else (1 if gaps else 0))
        for r, items in enumerate(rows):
            ry = y + r * step
            centers = []
            for c, (label, iw, x) in enumerate(items):
                action = actions[r][c][0]
                focused = self.focus == [r, c] and not self.prompt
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

    def prompt_segments(self) -> list[tuple[str, int]]:
        p = self.prompt
        field = p.text[-24:]
        cursor = "▏" if self.phase % 8 < 5 else " "
        segs = [(p.label + " ", self.c["accent"]),
                (" " + field, self.c["text"] | curses.A_REVERSE),
                (cursor, self.c["accent"] | curses.A_REVERSE),
                (" " * (24 - len(field)), self.c["text"] | curses.A_REVERSE)]
        return segs

    def draw_message(self, y: int) -> None:
        if self.prompt:
            self.center_segments(y, self.prompt_segments())
            return
        if self.s.pending:
            action, at = self.s.pending
            left = max(0, math.ceil(at - now()))
            self.center(y, f"{END_ACTION_VERB[action]} in {left}s — press any key to cancel",
                        self.c["warn"])
            return
        text, attr, until = self.msg
        if text and now() < until:
            self.center(y, text, attr)

    def draw_hints(self, y: int, w: int) -> None:
        if self.prompt and self.prompt.error:
            self.center(y, "✗ " + self.prompt.error, self.c["bad"])
            return
        segs: list[tuple[str, int]] = []
        used = 0
        for key, desc in (PROMPT_HINTS if self.prompt else HINTS):
            piece = len(key) + 1 + len(desc) + (2 if segs else 0)
            if used + piece > w - 2:
                break
            if segs:
                segs.append(("  ", 0))
            segs += [(key, self.c["accent"]), (" " + desc, self.c["dim"])]
            used += piece
        self.center_segments(y, segs)

    def put_segments(self, y: int, x: int, segs: list[tuple[str, int]]) -> None:
        for text, attr in segs:
            self.put(y, x, text, attr)
            x += len(text)

    def integration_segments(self) -> list[tuple[str, int]]:
        hooks, line = self.integ
        segs = [("hooks ✓", self.c["dim"]) if hooks else ("hooks ✗ press H", self.c["warn"])]
        if line == "vibe":
            segs += [("  ", 0), ("status line ✓", self.c["dim"])]
        elif line == "none":
            segs += [("  ", 0), ("status line ✗ press L", self.c["warn"])]
        return segs

    def draw_claude_table(self, y: int, w: int, max_rows: int, compact_view: bool) -> int:
        """Title, header and one row per Claude Code session. Returns lines used."""
        tw = min(w - 4, 110)
        x = (w - tw) // 2
        n = len(self.claudes)
        title = [("CLAUDE CODE", self.c["pink"]),
                 (f"  {n} running" if n else "  none running", self.c["dim"])]
        right = self.integration_segments()
        self.put_segments(y, x, title)
        self.put_segments(y, x + tw - sum(len(t) for t, _ in right), right)
        cols = (9, 18, 9, 7)
        rest = tw - sum(cols)
        chat_w = rest // 2 if rest >= 28 else 0         # too narrow: only the folder
        folder_w = max(8, rest - chat_w)
        self.put(y + 1, x, "PID".ljust(cols[0]) + "STATE".ljust(cols[1]) + "FOR".ljust(cols[2])
                 + "PHONE".ljust(cols[3]) + ("CHAT".ljust(chat_w) if chat_w else "") + "FOLDER",
                 self.c["dim"])
        rows = self.claudes
        sel = -1 if compact_view else self.selected_claude()
        fit = len(rows) if len(rows) <= max_rows else max(1, max_rows - 1)
        first = max(0, sel - fit + 1)                   # scroll to the selected row
        shown = rows[first:first + fit]
        state_attr = {"working": self.c["good"], "waiting": self.c["warn"],
                      "suspended": self.c["dim"], "unknown": self.c["dim"]}
        pushing = bool(self.cfg.push and self.cfg.claude_push)
        self.claude_hits = {}
        for i, c in enumerate(shown):
            ry = y + 2 + i
            self.claude_hits[ry] = c["pid"]
            since = human(time.time() - c["since"]) if c["since"] else "—"
            folder = tilde(c["cwd"]) or "?"
            if len(folder) > folder_w:
                folder = "…" + folder[-(folder_w - 1):]
            chat = c["name"] or "—"
            if len(chat) > chat_w - 2:
                chat = chat[:max(0, chat_w - 3)] + "…"
            phone = "muted" if c["muted"] else "on" if pushing else "off"
            phone_attr = self.c["good"] if phone == "on" else self.c["dim"]
            if first + i == sel:
                self.put(ry, x - 2, "▸", self.c["accent"])
            self.put_segments(ry, x, [(str(c["pid"]).ljust(cols[0]), self.c["text"]),
                                      (claude_state_text(c).ljust(cols[1]),
                                       state_attr[c["state"]]),
                                      (since.ljust(cols[2]), self.c["dim"]),
                                      (phone.ljust(cols[3]), phone_attr),
                                      (chat.ljust(chat_w) if chat_w else "", self.c["text"]),
                                      (folder, self.c["text"])])
        if not rows:
            self.put(y + 2, x, "no Claude Code running", self.c["dim"])
        elif len(shown) < len(rows):
            more = len(rows) - len(shown)
            hint = " — press a to see all" if compact_view else ""
            self.put(y + 2 + len(shown), x, f"+{more} more{hint}", self.c["dim"])
        return 2 + max(1, min(len(rows), max_rows))

    def draw_claudes_view(self, h: int, w: int) -> None:
        notes: list[tuple[str, int]] = []
        hooks, line = self.integ
        if not hooks:
            notes.append(("Hooks aren't installed, so vibe can't tell a Claude that's working "
                          "from one waiting for you. Press H to install them.", self.c["warn"]))
        elif any(c["state"] == "unknown" for c in self.claudes):
            notes.append(("? = started before the hooks were installed. Restart it to see "
                          "whether it's working.", self.c["dim"]))
        if line == "none":
            notes.append(("Press L to show vibe in Claude Code's status line.", self.c["warn"]))
        elif line == "other":
            notes.append(("You have your own status line: have it also print "
                          "`vibe statusline` to show vibe in it.", self.c["dim"]))
        rows = max(1, min(len(self.claudes), h - 6 - len(notes)))
        top = max(0, (h - (2 + rows + 2 + len(notes) + 2)) // 2)
        used = self.draw_claude_table(top, w, rows, compact_view=False)
        y = top + used + 1
        for text, attr in notes:
            self.center(y, text, attr)
            y += 1
        hint = ("↑↓ pick · enter mute / unmute this chat · n phone messages for all · "
                "any other key goes back") if self.claudes else "press any key to go back"
        if len(hint) > w - 2:
            hint = "↑↓ pick · enter mute · n all · other keys: back"
        self.center(y + 1, hint, self.c["dim"])
        self.draw_message(h - 1)

    def draw_log_view(self, h: int, w: int) -> None:
        tw = min(w - 4, 100)
        x = (w - tw) // 2
        lines = log_lines(read_log(), tw)
        if not lines:
            lines = [("no sessions yet", "dim")]
        room = max(1, h - 5)
        cut = len(lines) > room
        lines = lines[:room - 1] if cut else lines
        top = max(0, (h - len(lines) - 4) // 2)
        self.put(top, x, "HISTORY", self.c["pink"])
        self.put(top, x + 9, "newest first · `vibe log all` for everything", self.c["dim"])
        attr = {"day": self.c["accent"], "good": self.c["good"], "bad": self.c["bad"],
                "dim": self.c["dim"]}
        for i, (text, style) in enumerate(lines):
            self.put(top + 2 + i, x, text, attr[style])
        if cut:
            self.put(top + 2 + len(lines), x, "…", self.c["dim"])
        self.center(top + len(lines) + 3 + cut, "press any key to go back", self.c["dim"])

    def draw_help(self, h: int, w: int) -> None:
        step = compact(self.cfg.step)
        rows = [(k, d.format(step=step)) for k, d in HELP]
        kw = max(len(k) for k, _ in rows)
        bw = kw + 3 + max(len(d) for _, d in rows)
        x = max(0, (w - bw) // 2)
        y = max(0, (h - len(rows) - 4) // 2)
        self.center(y, "keys", self.c["pink"])
        for i, (k, d) in enumerate(rows):
            self.put(y + 2 + i, x, k.rjust(kw), self.c["accent"])
            self.put(y + 2 + i, x + kw + 3, d, self.c["dim"])
        self.center(y + len(rows) + 3, "press any key to go back", self.c["dim"])

    def draw_tiny(self, h: int, w: int) -> None:
        self.row_centers = []
        clock = self.clock_text()
        lines: list[tuple[str, int] | list[tuple[str, int]]] = [
            ("VIBE", self.c["pink"]),
            self.status_segments(),
            ("∞  infinite" if clock == "∞" else clock, self.clock_attr()),
            (self.subline(), self.c["dim"]),
            ("s start/stop · t time · c claude · ? keys · q quit", self.c["dim"]),
        ]
        if self.prompt:
            lines.append(self.prompt_segments())
            if self.prompt.error:
                lines.append(("✗ " + self.prompt.error, self.c["bad"]))
        else:
            text, attr, until = self.msg
            if self.s.pending:
                left = max(0, math.ceil(self.s.pending[1] - now()))
                lines.append((f"{END_ACTION_VERB[self.s.pending[0]]} in {left}s — any key cancels",
                              self.c["warn"]))
            elif text and now() < until:
                lines.append((text, attr))
        y = max(0, (h - len(lines)) // 2)
        for i, item in enumerate(lines):
            if isinstance(item, list):
                self.center_segments(y + i, item)
            else:
                self.center(y + i, *item)

    # ---- main loop ------------------------------------------------------- #

    def run(self, state: StateFile) -> None:
        try:
            while True:
                self.tick()
                state.update(self.s)
                self.draw()
                ch = self.scr.getch()
                if ch != -1 and self.handle_key(ch):
                    break
        except KeyboardInterrupt:
            pass
        self.s.stop("vibe closed", "quit")


# --------------------------------------------------------------------------- #
# headless and wrapped runs
# --------------------------------------------------------------------------- #

def printer(stream, stamp: bool):
    def emit(text: str, kind: str = "accent", secs: float = 0, sticky: bool = False) -> None:
        prefix = f"vibe {datetime.now():%H:%M}  " if stamp else "vibe: "
        try:
            stream.write(prefix + text + "\n")
            stream.flush()
        except (OSError, ValueError):
            pass
    return emit


def run_headless(s: Session, state: StateFile, child: subprocess.Popen | None = None) -> None:
    """Run the session without a UI until it's over. With a child, until the
    child has exited too. Ctrl-C cancels a pending sleep, otherwise stops
    (for a wrapped command, the command gets the Ctrl-C itself)."""
    def on_int(_signum, _frame):
        Signals.interrupt = True

    signal.signal(signal.SIGINT, on_int)
    while True:
        if Signals.stop:
            Signals.stop = False
            if s.running:
                s.stop("stopped with `vibe stop`")
                s.say("stopped by `vibe stop` — your machine can sleep normally", "warn")
        if Signals.interrupt:
            Signals.interrupt = False
            if s.pending:
                s.cancel_pending()
            elif child is None or child.poll() is not None:
                if s.running:
                    s.stop("stopped with Ctrl-C")
                    s.say("stopped — your machine can sleep normally", "warn")
                break
        s.tick()
        state.update(s)
        if not s.busy and (child is None or child.poll() is not None):
            break
        time.sleep(0.1 if child is not None else 0.25)
    s.stop("vibe closed", "quit")


def run_wrapped(cmd: list[str], s: Session, state: StateFile,
                children: list[subprocess.Popen]) -> int:
    if s.inh.available:
        s.inh.start()             # lock first, so the whole command is covered
    try:
        child = subprocess.Popen(cmd)
    except OSError as e:
        print(f"vibe: can't run {cmd[0]}: {e.strerror}", file=sys.stderr)
        return 127
    children.append(child)        # so SIGTERM / SIGHUP get passed on to it
    s.preset(ChildWatcher(child, cmd))
    if not s.inh.available:
        s.say(f"{s.inh.missing} — running it without keeping the machine awake", "bad")
    else:
        s.start()
    run_headless(s, state, child)
    rc = child.wait()
    return 128 - rc if rc < 0 else rc


# --------------------------------------------------------------------------- #
# entry point
# --------------------------------------------------------------------------- #

EPILOG = """\
examples:
  vibe                open the TUI (what's preselected comes from the config)
  vibe 2h             start a 2 hour timer right away
  vibe 1h30m          also: 90m, 1:30, 45s, or a bare number of hours
  vibe inf            start on infinite right away
  vibe claude         stay awake until Claude Code is done
  vibe --pid 4242     stay awake until PID 4242 exits (or --pid cargo, by name)
  vibe -- make build  run a command and stay awake until it finishes
  vibe @18:30         stay awake until 18:30 (also: 6pm, 6:30pm)
  vibe 2h --headless  no TUI: print what happens, exit when it's over

other commands:
  vibe status            list running vibes (exit code 0 if one keeps the machine awake)
  vibe stop              release every running vibe's lock
  vibe config            show the config file, creating it with the defaults
  vibe hooks install     let claude mode tell a working Claude from one waiting for you
  vibe hooks             show whether the hooks are installed, and what each Claude is doing
  vibe statusline install  show vibe's state in Claude Code's status line
  vibe test-push [URL]   send a test alert to your phone (ntfy)
  vibe log [N | all]     past sessions: when, how long, and how each one ended
"""


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog=APP_NAME,
        usage="%(prog)s [duration | inf | claude] [options] [-- command ...]",
        description="Keep your machine awake while Claude Code works. Opens a TUI. "
                    "Uses systemd-inhibit on Linux and caffeinate on macOS. Settings "
                    f"come from {tilde(config_path())}; flags override them.",
        epilog=EPILOG, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("target", nargs="?", type=parse_target, metavar="duration",
                   help="start right away: a duration, 'inf', 'claude', or a time like @18:30")
    p.add_argument("--pid", metavar="PID|NAME",
                   help="start right away, until this process exits (PIDs or a process name)")
    p.add_argument("--headless", "-q", action="store_true",
                   help="no TUI; print events and exit when the session ends")
    p.add_argument("--screen", action=argparse.BooleanOptionalAction, default=None,
                   help="keep the screen on too")
    p.add_argument("--battery", type=parse_percent, metavar="PCT",
                   help="on battery, stop below this percent (0 = off)")
    p.add_argument("--at-end", type=parse_end_action, metavar="ACTION", dest="on_end",
                   help="when a session ends by itself: nothing, sleep or lock")
    p.add_argument("--warn", type=lambda t: parse_span(t, allow_zero=True), metavar="DUR",
                   help="notify this long before a timer ends (0 = off)")
    p.add_argument("--grace", type=lambda t: parse_span(t, allow_zero=True), metavar="DUR",
                   help="claude mode: wait this long after the last Claude Code exits")
    p.add_argument("--push", type=parse_push_url, metavar="URL",
                   help="also send end / battery alerts to this ntfy topic URL")
    p.add_argument("-V", "--version", action="version", version=f"{APP_NAME} {__version__}")
    return p


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    cmd: list[str] | None = None
    if "--" in argv:
        i = argv.index("--")
        argv, cmd = argv[:i], argv[i + 1:]

    simple = {"status": cmd_status, "stop": cmd_stop, "config": cmd_config, "hook": cmd_hook}
    with_args = {"hooks": cmd_hooks, "statusline": cmd_statusline, "test-push": cmd_test_push,
                 "log": cmd_log}
    if argv[:1] and cmd is None:
        if argv[0] in simple:
            if len(argv) > 1:
                print(f"vibe {argv[0]}: takes no arguments", file=sys.stderr)
                return 2
            return simple[argv[0]]()
        if argv[0] in with_args:
            return with_args[argv[0]](argv[1:])

    parser = build_parser()
    args = parser.parse_args(argv)

    cfg, problems = load_config()
    for name in ("screen", "battery", "on_end", "warn", "push"):
        if getattr(args, name) is not None:
            setattr(cfg, name, getattr(args, name))
    if args.grace is not None:
        cfg.claude_grace = args.grace

    if cmd is not None and not cmd:
        parser.error("nothing to run after --")
    if cmd is not None and (args.target is not None or args.pid):
        parser.error("with -- command, vibe stays awake until it finishes: "
                     "drop the duration / --pid")
    if args.target is not None and args.pid:
        parser.error("pick one: a duration, 'claude', or --pid")

    # what the session should do, and whether to start it right away
    target: float | datetime | Watcher
    autostart = True
    if args.pid:
        try:
            target = make_watcher(args.pid, cfg)
        except ValueError as e:
            parser.error(f"--pid: {e}")
    elif args.target is not None:
        target = args.target
    else:
        target = cfg.start
        autostart = args.headless
    if target == "claude":
        target = ClaudeWatcher(cfg.claude_grace, cfg.claude_idle)

    headless = args.headless or cmd is not None
    if not headless and not (sys.stdin.isatty() and sys.stdout.isatty()):
        print("vibe: needs an interactive terminal (or use --headless)", file=sys.stderr)
        return 1

    locale.setlocale(locale.LC_ALL, "")
    os.environ.setdefault("ESCDELAY", "25")

    wrapped: list[subprocess.Popen] = []

    def on_signal(signum, _frame):
        for p in wrapped:            # pass a terminate on to a wrapped command
            if p.poll() is None:
                try:
                    p.send_signal(signum)
                except OSError:
                    pass
        raise SystemExit(128 + signum)

    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, on_signal)
    signal.signal(signal.SIGUSR1, _on_usr1)

    inhibitor = Inhibitor()
    session = Session(inhibitor, cfg, interactive=not headless)
    state = StateFile("wrap" if cmd is not None else "headless" if headless else "tui")
    session.kind = state.kind
    rc = 0
    try:
        if cmd is not None:
            session.emit = printer(sys.stderr, stamp=False)
            for p in problems:
                session.say(f"config {p}", "bad")
            rc = run_wrapped(cmd, session, state, wrapped)
        elif headless:
            session.emit = printer(sys.stdout, stamp=True)
            for p in problems:
                session.say(f"config {p}", "bad")
            if not inhibitor.available:
                session.say(f"{inhibitor.missing} — can't block sleep here", "bad")
                return 1
            session.preset(target)
            if not session.start():
                return 1
            run_headless(session, state)
        else:
            session.preset(target)
            curses.wrapper(lambda scr: App(scr, session, autostart, problems).run(state))
    except KeyboardInterrupt:
        pass
    finally:
        session.stop("vibe closed", "quit")
        session.flush_log()
        inhibitor.stop()
        state.remove()
        session.flush_pushes()

    awake = session.awake_total
    if awake >= 1:
        out = sys.stderr if cmd is not None else sys.stdout
        print(f"vibe: kept your machine awake for {human(awake)}. sleep is allowed again.",
              file=out)
    return rc


if __name__ == "__main__":
    sys.exit(main())
