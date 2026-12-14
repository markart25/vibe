"""Tests for vibe. Run with:  python3 -m unittest discover tests
(or pytest). They use temp dirs for config / state / Claude settings, never
your real ones, and stub out the sleep lock except in the integration tests."""

from __future__ import annotations

import http.server
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
VIBE = os.path.join(os.path.dirname(HERE), "vibe.py")
sys.path.insert(0, os.path.dirname(HERE))

import vibe  # noqa: E402


class FakeInhibitor:
    available = True
    mac = False
    missing = ""
    blocks = ""

    def __init__(self) -> None:
        self.on = False
        self.fail = False
        self.error = ""
        self.screen = False

    def start(self) -> bool:
        if self.fail:
            self.error = "refused"
            return False
        self.on = True
        return True

    def stop(self) -> None:
        self.on = False

    def restart(self) -> bool:
        self.stop()
        return self.start()

    def alive(self) -> bool:
        return self.on

    def died_error(self):
        return None


class FakeWatcher(vibe.Watcher):
    label = "fake"
    until = "fake is done"
    done = "fake is done"
    gone = "No fake running"
    poll = 0

    def __init__(self, n: int = 1, grace: float = 0.0) -> None:
        self.n = n
        self.grace = grace

    def count(self) -> int:
        return self.n


class Isolated(unittest.TestCase):
    """Every test gets its own runtime / config / Claude dirs, no battery,
    and no desktop notifications."""

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="vibe-test-")
        env = {"XDG_RUNTIME_DIR": os.path.join(self.tmp, "run"),
               "XDG_CONFIG_HOME": os.path.join(self.tmp, "config"),
               "CLAUDE_CONFIG_DIR": os.path.join(self.tmp, "claude")}
        for d in env.values():
            os.makedirs(d)
        patches = [mock.patch.dict(os.environ, env),
                   mock.patch.object(vibe, "read_battery", lambda: None),
                   mock.patch.object(vibe, "notify", lambda *a, **k: None)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.log: list[str] = []

    def session(self, cfg: vibe.Config | None = None, interactive: bool = False) -> vibe.Session:
        cfg = cfg or vibe.Config()
        s = vibe.Session(FakeInhibitor(), cfg, interactive=interactive)
        s.emit = lambda text, kind="accent", secs=0, sticky=False: self.log.append(text)
        return s


# --------------------------------------------------------------------------- #
# parsing and formatting
# --------------------------------------------------------------------------- #

class TestParsing(unittest.TestCase):
    def test_durations(self):
        cases = {"2h": 7200, "90m": 5400, "1h30m": 5400, "45s": 45, "1:30": 5400,
                 "3": 10800, "0.5": 1800, " 2 h ": 7200}
        for text, secs in cases.items():
            self.assertEqual(vibe.parse_duration(text), secs, text)
        self.assertEqual(vibe.parse_duration("inf"), vibe.INFINITE)

    def test_bad_durations(self):
        for text in ("", "abc", "0", "0m", "100h", "1:75", "-1h"):
            with self.assertRaises(vibe.argparse.ArgumentTypeError, msg=text):
                vibe.parse_duration(text)

    def test_clock_times(self):
        base = datetime(2026, 12, 14, 17, 0)
        cases = {"@18:30": (18, 30, 14), "at 18:30": (18, 30, 14), "until 6pm": (18, 0, 14),
                 "6:30pm": (18, 30, 14), "@9": (9, 0, 15), "@16:59": (16, 59, 15),
                 "12am": (0, 0, 15), "12pm": (12, 0, 15), "@17:00": (17, 0, 15)}
        for text, (h, m, day) in cases.items():
            when = vibe.parse_clock(text, base)
            self.assertEqual((when.hour, when.minute, when.day), (h, m, day), text)

    def test_clock_leaves_durations_alone(self):
        for text in ("1:30", "2h", "18", "inf"):
            self.assertIsNone(vibe.parse_clock(text), text)
        for text in ("@25:00", "13pm", "@9:60"):
            with self.assertRaises(vibe.argparse.ArgumentTypeError, msg=text):
                vibe.parse_clock(text)

    def test_target(self):
        self.assertEqual(vibe.parse_target("claude"), "claude")
        self.assertIsInstance(vibe.parse_target("@18:30"), datetime)
        self.assertEqual(vibe.parse_target("2h"), 7200)
        with self.assertRaisesRegex(vibe.argparse.ArgumentTypeError, "@18:30"):
            vibe.parse_target("soon")

    def test_formatting(self):
        self.assertEqual(vibe.human(5400), "1h 30m")
        self.assertEqual(vibe.human(45), "45s")
        self.assertEqual(vibe.human(0), "0s")
        self.assertEqual(vibe.compact(5400), "1h30m")
        self.assertEqual(vibe.compact(0), "0")
        self.assertEqual(vibe.hms(3725), "01:02:05")

    def test_small_parsers(self):
        self.assertEqual(vibe.parse_percent("15%"), 15)
        self.assertEqual(vibe.parse_percent("off"), 0)
        self.assertEqual(vibe.parse_end_action("suspend"), "sleep")
        self.assertTrue(vibe.parse_bool("yes"))
        self.assertEqual(vibe.parse_span("off", allow_zero=True), 0)
        self.assertEqual(vibe.parse_push_url(" https://ntfy.sh/x "), "https://ntfy.sh/x")
        for fn, bad in ((vibe.parse_percent, "120"), (vibe.parse_end_action, "explode"),
                        (vibe.parse_bool, "maybe"), (vibe.parse_push_url, "ntfy.sh/x")):
            with self.assertRaises(vibe.argparse.ArgumentTypeError):
                fn(bad)


# --------------------------------------------------------------------------- #
# config
# --------------------------------------------------------------------------- #

class TestConfig(Isolated):
    def test_defaults_when_missing(self):
        cfg, problems = vibe.load_config()
        self.assertEqual(problems, [])
        self.assertEqual(cfg.start, vibe.INFINITE)
        self.assertEqual(cfg.battery, 15)

    def test_round_trip(self):
        cfg = vibe.Config()
        cfg.start, cfg.step, cfg.warn, cfg.claude_idle = 5400.0, 600.0, 0.0, 300.0
        cfg.screen, cfg.battery, cfg.on_end, cfg.push = True, 30, "lock", "https://ntfy.sh/t"
        vibe.save_config(cfg)
        back, problems = vibe.load_config()
        self.assertEqual(problems, [])
        for key in ("start", "step", "warn", "claude_idle", "screen", "battery", "on_end", "push"):
            self.assertEqual(getattr(back, key), getattr(cfg, key), key)

    def test_claude_start_and_problems(self):
        path = vibe.config_path()
        os.makedirs(os.path.dirname(path))
        with open(path, "w") as f:
            f.write("[vibe]\nstart = claude  # comment\nbattery = 200\nnonsense\nwhat = 1\n")
        cfg, problems = vibe.load_config()
        self.assertEqual(cfg.start, "claude")
        self.assertEqual(cfg.battery, 15)            # bad value skipped
        self.assertEqual(len(problems), 3)


# --------------------------------------------------------------------------- #
# the session
# --------------------------------------------------------------------------- #

class TestSession(Isolated):
    def test_timer_runs_out(self):
        s = self.session()
        s.preset(60.0)
        self.assertTrue(s.start())
        self.assertTrue(s.inh.on)
        s.end_at = vibe.now() - 0.1
        s.tick()
        self.assertFalse(s.running)
        self.assertFalse(s.inh.on)
        self.assertEqual(s.remaining, 0)
        self.assertIn("Time's up", self.log[-1])

    def test_empty_timer_wont_start(self):
        s = self.session()
        s.preset(60.0)
        s.remaining = 0
        self.assertFalse(s.start())

    def test_lock_refused(self):
        s = self.session()
        s.inh.fail = True
        self.assertFalse(s.start())
        self.assertIn("Couldn't block sleep", self.log[-1])

    def test_minus_stops_at_a_minute(self):
        s = self.session()
        s.preset(600.0)
        s.start()
        s.adjust(-3600)
        self.assertAlmostEqual(s.remaining_now(), 60, delta=1)
        s.adjust(-900)
        self.assertIn("Under a minute", self.log[-1])
        self.assertTrue(s.running)

    def test_plus_on_infinite_switches_to_timer(self):
        s = self.session()
        s.start()
        s.adjust(900)
        self.assertEqual(s.mode, "timer")
        self.assertAlmostEqual(s.remaining_now(), 900, delta=1)

    def test_warning_once_and_rearmed(self):
        cfg = vibe.Config()
        cfg.warn = 300
        s = self.session(cfg)
        s.preset(3600.0)
        s.start()
        self.assertFalse(s.warned)
        s.end_at = vibe.now() + 200
        s.tick()
        self.assertTrue(s.warned)
        self.assertIn("left on the timer", self.log[-1])
        n = len(self.log)
        s.tick()
        self.assertEqual(len(self.log), n)          # only once
        s.adjust(3600)
        self.assertFalse(s.warned)                  # more time: warn again later

    def test_short_timer_no_warning(self):
        cfg = vibe.Config()
        cfg.warn = 300
        s = self.session(cfg)
        s.preset(120.0)
        s.start()
        self.assertTrue(s.warned)

    def test_until_time_of_day(self):
        s = self.session()
        s.set_until(datetime.now() + timedelta(minutes=30))
        self.assertAlmostEqual(s.remaining_now(), 1800, delta=2)
        self.assertTrue(s.start())
        self.assertAlmostEqual(s.remaining_now(), 1800, delta=2)
        self.assertIsNone(s.target_wall)

    def test_until_a_time_that_passed(self):
        s = self.session()
        s.preset(datetime.now() - timedelta(seconds=1))
        self.assertFalse(s.start())
        self.assertIn("already passed", self.log[-1])

    def test_battery_guard(self):
        with mock.patch.object(vibe, "read_battery", lambda: (10, True)):
            s = self.session()
            self.assertFalse(s.start())
            self.assertIn("Battery is at 10%", self.log[-1])
        with mock.patch.object(vibe, "read_battery", lambda: (10, False)):
            self.assertTrue(s.start())              # plugged in: fine
        with mock.patch.object(vibe, "read_battery", lambda: (9, True)):
            s.next_battery = 0
            s.tick()
            self.assertFalse(s.running)
            self.assertIn("Battery at 9%", self.log[-1])

    def test_battery_limit_off(self):
        cfg = vibe.Config()
        cfg.battery = 0
        with mock.patch.object(vibe, "read_battery", lambda: (3, True)):
            self.assertTrue(self.session(cfg).start())

    def test_end_action_runs_after_countdown(self):
        cfg = vibe.Config()
        cfg.on_end = "sleep"
        s = self.session(cfg)
        s.preset(60.0)
        s.start()
        with mock.patch.object(vibe, "end_action_command", lambda a, mac=False: ["true"]):
            s.end_at = vibe.now() - 0.1
            s.tick()
            self.assertIsNotNone(s.pending)
            s.pending = ("sleep", vibe.now() - 0.1)
            s.tick()
            self.assertIsNone(s.pending)
            s.action_proc.wait()
            s.tick()
        self.assertFalse(s.busy)
        self.assertIn("Going to sleep", " ".join(self.log))

    def test_end_action_cancel(self):
        cfg = vibe.Config()
        cfg.on_end = "lock"
        s = self.session(cfg)
        s.finish("Done")
        self.assertEqual(s.pending[0], "lock")
        s.cancel_pending()
        self.assertIsNone(s.pending)
        self.assertIn("Cancelled", self.log[-1])

    def test_manual_stop_has_no_end_action(self):
        cfg = vibe.Config()
        cfg.on_end = "sleep"
        s = self.session(cfg)
        s.start()
        s.toggle()
        self.assertIsNone(s.pending)

    def test_watch_grace(self):
        w = FakeWatcher(n=1, grace=60)
        s = self.session()
        s.preset(w)
        s.start()
        s.tick()
        self.assertTrue(s.running)
        w.n = 0
        s.tick()
        self.assertTrue(s.running)
        self.assertIsNotNone(s.grace_left())
        w.n = 1
        s.tick()
        self.assertIsNone(s.grace_left())
        self.assertIn("is back", self.log[-1])
        w.n = 0
        s.tick()
        s.gone_since -= 61
        s.tick()
        self.assertFalse(s.running)
        self.assertIn("fake is done", self.log[-1])

    def test_watch_no_grace_ends_at_once(self):
        w = FakeWatcher(n=0)
        s = self.session()
        s.preset(w)
        s.start()
        s.tick()
        self.assertFalse(s.running)

    def test_reset(self):
        s = self.session()
        s.preset(FakeWatcher())
        s.start()
        s.reset()
        self.assertEqual((s.running, s.mode, s.watcher), (False, "inf", None))


# --------------------------------------------------------------------------- #
# Claude: process detection, hooks, activity
# --------------------------------------------------------------------------- #

class TestClaude(Isolated):
    def test_is_claude(self):
        self.assertTrue(vibe.is_claude("claude", ["claude"]))
        self.assertTrue(vibe.is_claude("node", ["/usr/bin/claude", "--resume"]))
        self.assertTrue(vibe.is_claude("node", ["node", "/x/node_modules/@anthropic-ai/claude-code/cli.js"]))
        self.assertFalse(vibe.is_claude("claude-desktop", ["/usr/lib/claude-desktop/claude-desktop"]))
        self.assertFalse(vibe.is_claude("python3", ["python3", "vibe.py", "claude"]))

    def fake_claudes(self, pids):
        procs = [(pid, "claude", ["claude"]) for pid in pids] + [(1, "systemd", ["/sbin/init"])]
        return mock.patch.object(vibe, "list_processes", lambda: procs)

    def test_without_hooks_every_claude_counts(self):
        with self.fake_claudes([os.getpid(), os.getppid()]):
            w = vibe.ClaudeWatcher(120, 600)
            self.assertEqual(w.count(), 2)
            self.assertFalse(w.hooked)
            self.assertEqual(w.grace, 600)
            self.assertIn("2 Claude Code sessions running", w.describe(2))

    def test_hooks_split_working_and_waiting(self):
        me, parent = os.getpid(), os.getppid()
        vibe.record_hook_event("UserPromptSubmit", {"cwd": "/a"}, me)
        vibe.record_hook_event("Stop", {"cwd": "/b"}, parent)
        with self.fake_claudes([me, parent]):
            w = vibe.ClaudeWatcher(120, 600)
            self.assertEqual(w.count(), 1)
            self.assertEqual(w.describe(1), "Claude Code: 1 working · 1 waiting for you")
        vibe.record_hook_event("Stop", {}, me)
        with self.fake_claudes([me, parent]):
            self.assertEqual(w.count(), 0)
            self.assertEqual(w.gone, "Claude Code is waiting for you")
            self.assertEqual(w.grace, 600)           # idle grace, not exit grace
        with self.fake_claudes([]):
            self.assertEqual(w.count(), 0)
            self.assertEqual(w.grace, 120)
            self.assertEqual(w.done, "Claude Code is done")

    def test_session_end_and_stale_files(self):
        me = os.getpid()
        vibe.record_hook_event("SessionStart", {}, me)
        self.assertIn(me, vibe.read_claude_activity())
        vibe.record_hook_event("SessionEnd", {}, me)
        self.assertNotIn(me, vibe.read_claude_activity())
        dead = subprocess.Popen(["true"])
        dead.wait()
        vibe.record_hook_event("Stop", {}, dead.pid)
        self.assertNotIn(dead.pid, vibe.read_claude_activity())
        self.assertEqual([n for n in os.listdir(vibe.activity_dir()) if n.endswith(".json")],
                         [])                                      # cleaned up

    def test_claude_sessions_table(self):
        me, parent = os.getpid(), os.getppid()
        vibe.record_hook_event("UserPromptSubmit", {"cwd": "/proj"}, me)
        with self.fake_claudes([parent, me]):
            rows = vibe.claude_sessions()
        self.assertEqual([r["pid"] for r in rows], sorted([me, parent]))
        by_pid = {r["pid"]: r for r in rows}
        self.assertEqual((by_pid[me]["state"], by_pid[me]["cwd"]), ("working", "/proj"))
        self.assertEqual(by_pid[parent]["state"], "unknown")
        self.assertIsNone(by_pid[parent]["since"])

    def state(self, pid=None):
        return vibe.read_claude_activity().get(pid or os.getpid())

    def test_compaction_does_not_mean_waiting(self):
        # the bug: auto-compaction mid-turn fires SessionStart(source=compact)
        me = os.getpid()
        vibe.record_hook_event("UserPromptSubmit", {}, me, at=100)
        vibe.record_hook_event("SessionStart", {"source": "compact"}, me, at=200)
        self.assertTrue(self.state()["working"])
        vibe.record_hook_event("Stop", {}, me, at=300)
        vibe.record_hook_event("SessionStart", {"source": "compact"}, me, at=400)  # /compact
        self.assertFalse(self.state()["working"])
        for source in ("startup", "resume", "clear", "fork"):
            vibe.record_hook_event("UserPromptSubmit", {}, me, at=500)
            vibe.record_hook_event("SessionStart", {"source": source}, me, at=600)
            self.assertFalse(self.state()["working"], source)
            vibe.record_hook_event("SessionEnd", {}, me)

    def test_interrupt_means_waiting(self):
        me = os.getpid()
        vibe.record_hook_event("UserPromptSubmit", {}, me, at=1)
        vibe.record_hook_event("Interrupt", {}, me, at=2)
        self.assertFalse(self.state()["working"])

    def test_tool_events_mean_working(self):
        # a turn Claude started without a prompt event still shows up
        me = os.getpid()
        vibe.record_hook_event("Stop", {}, me, at=1)
        vibe.record_hook_event("PreToolUse", {}, me, at=2)
        self.assertTrue(self.state()["working"])

    def test_late_async_hook_does_not_overwrite_newer_state(self):
        me = os.getpid()
        vibe.record_hook_event("Stop", {}, me, at=200)
        vibe.record_hook_event("PostToolUse", {}, me, at=150)  # started earlier, landed later
        self.assertFalse(self.state()["working"])
        self.assertEqual(self.state()["event"], "Stop")

    def test_concurrent_hooks(self):
        # many hook processes at once: the file is always valid, newest wins
        me = os.getpid()
        procs = [subprocess.Popen([sys.executable, "-c",
                                   "import sys, vibe; vibe.record_hook_event("
                                   f"'PreToolUse' if {i} % 2 else 'Stop', {{}}, {me}, at={i})"],
                                  cwd=os.path.dirname(VIBE)) for i in range(20)]
        for p in procs:
            p.wait()
        st = self.state()
        self.assertEqual((st["at"], st["event"]), (19, "PreToolUse"))

    def test_unknown_events_ignored(self):
        vibe.record_hook_event("Notification", {}, os.getpid())
        self.assertEqual(vibe.read_claude_activity(), {})

    def test_hook_command(self):
        payload = json.dumps({"hook_event_name": "UserPromptSubmit", "session_id": "s1",
                              "cwd": "/w"})
        with mock.patch.object(vibe, "find_claude_ancestor", lambda: os.getpid()), \
                mock.patch.object(sys, "stdin", io.StringIO(payload)):
            self.assertEqual(vibe.cmd_hook(), 0)
        st = vibe.read_claude_activity()[os.getpid()]
        self.assertEqual((st["working"], st["session"], st["cwd"]), (True, "s1", "/w"))

    def test_hook_command_never_fails(self):
        with mock.patch.object(sys, "stdin", io.StringIO("{not json")):
            self.assertEqual(vibe.cmd_hook(), 0)
        with mock.patch.object(vibe, "find_claude_ancestor", side_effect=RuntimeError), \
                mock.patch.object(sys, "stdin", io.StringIO('{"hook_event_name": "Stop"}')):
            self.assertEqual(vibe.cmd_hook(), 0)

    def test_find_claude_ancestor(self):
        tree = {50: (40, "bash", ["bash"]), 40: (30, "sh", ["sh", "-c", "vibe hook"]),
                30: (1, "claude", ["claude"])}
        with mock.patch.object(vibe, "process_info", lambda p: tree[p][1:] if p in tree else ("", [])), \
                mock.patch.object(vibe, "parent_pid", lambda p: tree[p][0] if p in tree else None):
            self.assertEqual(vibe.find_claude_ancestor(50), 30)
            self.assertIsNone(vibe.find_claude_ancestor(99))


class TestClaudeSettings(Isolated):
    def settings(self) -> dict:
        with open(vibe.claude_settings_path()) as f:
            return json.load(f)

    def write(self, data: dict) -> None:
        with open(vibe.claude_settings_path(), "w") as f:
            json.dump(data, f)

    def quiet(self):
        return mock.patch("sys.stdout", io.StringIO())

    def test_install_keeps_everything_else(self):
        other = {"hooks": [{"type": "command", "command": "my-thing"}]}
        self.write({"theme": "dark", "hooks": {"Stop": [other], "Notification": [other]}})
        with self.quiet():
            self.assertEqual(vibe.cmd_hooks(["install"]), 0)
            self.assertEqual(vibe.cmd_hooks(["install"]), 0)     # twice: no duplicates
        data = self.settings()
        self.assertEqual(data["theme"], "dark")
        self.assertEqual(data["hooks"]["Notification"], [other])
        self.assertEqual(len(data["hooks"]["Stop"]), 2)
        self.assertEqual(data["hooks"]["Stop"][0], other)
        self.assertEqual(vibe.hooks_installed(data), list(vibe.HOOK_EVENTS))
        for ev in vibe.HOOK_EVENTS:
            mine = [h for g in data["hooks"][ev] for h in g["hooks"] if "vibe" in h["command"]]
            self.assertEqual(mine[0].get("async", False), ev in vibe.ASYNC_HOOK_EVENTS, ev)
        self.assertTrue(os.path.exists(vibe.claude_settings_path() + ".vibe-backup"))

        with self.quiet():
            self.assertEqual(vibe.cmd_hooks(["uninstall"]), 0)
        data = self.settings()
        self.assertEqual(data["hooks"], {"Stop": [other], "Notification": [other]})

    def test_old_install_counts_as_partial_and_upgrades(self):
        old = {ev: [{"hooks": [{"type": "command", "command": f"{VIBE} hook"}]}]
               for ev in ("SessionStart", "UserPromptSubmit", "Stop", "SessionEnd")}
        self.write({"hooks": old})
        self.assertEqual(vibe.integration_status()[0], False)   # TUI asks to press H
        vibe.set_hooks(True)
        data = self.settings()
        self.assertEqual(vibe.integration_status()[0], True)
        self.assertEqual(len(data["hooks"]["Stop"]), 1)          # replaced, not doubled

    def test_uninstall_drops_empty_hooks(self):
        with self.quiet():
            vibe.cmd_hooks(["install"])
            vibe.cmd_hooks(["uninstall"])
        self.assertNotIn("hooks", self.settings())

    def test_bad_settings_untouched(self):
        with open(vibe.claude_settings_path(), "w") as f:
            f.write("{oops")
        with mock.patch("sys.stderr", io.StringIO()):
            self.assertEqual(vibe.cmd_hooks(["install"]), 1)
        with open(vibe.claude_settings_path()) as f:
            self.assertEqual(f.read(), "{oops")

    def test_statusline_install(self):
        with self.quiet():
            self.assertEqual(vibe.cmd_statusline(["install"]), 0)
        line = self.settings()["statusLine"]
        self.assertTrue(line["command"].endswith("statusline"))
        self.assertEqual(line["refreshInterval"], vibe.STATUSLINE_REFRESH)  # stays current
        self.assertEqual(vibe.integration_status(), (False, "vibe"))
        with self.quiet():
            self.assertEqual(vibe.cmd_statusline(["uninstall"]), 0)
        self.assertNotIn("statusLine", self.settings())

    def test_integration_status(self):
        self.assertEqual(vibe.integration_status(), (False, "none"))
        vibe.set_hooks(True)
        self.assertEqual(vibe.integration_status(), (True, "none"))
        self.write({"statusLine": {"type": "command", "command": "mine.sh"}})
        self.assertEqual(vibe.integration_status(), (False, "other"))
        with self.assertRaisesRegex(ValueError, "already have a status line"):
            vibe.set_statusline(True)

    def test_statusline_leaves_yours_alone(self):
        mine = {"type": "command", "command": "~/my-status.sh"}
        self.write({"statusLine": mine})
        with self.quiet():
            self.assertEqual(vibe.cmd_statusline(["install"]), 1)
        self.assertEqual(self.settings()["statusLine"], mine)

    def test_statusline_text(self):
        self.assertIn("vibe off", vibe.statusline_text([]))
        timer = {"running": True, "mode": "timer", "ends": time.time() + 3600 + 90}
        text = vibe.statusline_text([timer])
        self.assertIn("1h 2m left · until", text)     # whole minutes, rounded up
        self.assertEqual(vibe.minutes(30), "1m")
        self.assertEqual(vibe.minutes(3600), "1h")
        claude = {"running": True, "mode": "watch", "claude": True}
        self.assertIn("◆ claude +1", vibe.statusline_text([claude, timer]))
        self.assertIn("∞", vibe.statusline_text([{"running": True, "mode": "inf"}]))


# --------------------------------------------------------------------------- #
# phone push
# --------------------------------------------------------------------------- #

class Catcher(http.server.BaseHTTPRequestHandler):
    got: list = []

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"])).decode()
        Catcher.got.append((self.path, self.headers.get("Title"), body))
        self.send_response(200 if self.path != "/missing" else 404)
        self.end_headers()

    def log_message(self, *args):
        pass


class TestPush(Isolated):
    def setUp(self):
        super().setUp()
        Catcher.got = []
        self.server = http.server.HTTPServer(("127.0.0.1", 0), Catcher)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def test_push(self):
        self.assertIsNone(vibe.push(self.url + "/topic", "vibe", "hello — there"))
        self.assertEqual(Catcher.got, [("/topic", "vibe", "hello — there")])

    def test_push_errors(self):
        self.assertIn("404", vibe.push(self.url + "/missing", "vibe", "x"))
        self.assertIsNotNone(vibe.push("http://127.0.0.1:1/x", "vibe", "x", timeout=2))

    def test_session_pushes_on_finish_not_on_warning(self):
        cfg = vibe.Config()
        cfg.push = self.url + "/t"
        cfg.warn = 300
        s = self.session(cfg)
        s.preset(3600.0)
        s.start()
        s.end_at = vibe.now() + 100
        s.tick()                                   # warning: desktop only
        s.end_at = vibe.now() - 1
        s.tick()                                   # finished: pushed
        s.flush_pushes()
        self.assertEqual(len(Catcher.got), 1)
        self.assertIn("Time's up", Catcher.got[0][2])

    def test_failed_push_is_reported(self):
        cfg = vibe.Config()
        cfg.push = self.url + "/missing"
        s = self.session(cfg)
        s.alert("x")
        s.flush_pushes()
        s.tick()
        self.assertIn("Phone push failed", self.log[-1])


# --------------------------------------------------------------------------- #
# integration: real processes, a real lock
# --------------------------------------------------------------------------- #

HAVE_LOCK = vibe.Inhibitor().available


class TestCommandLine(Isolated):
    def run_vibe(self, *args, **kw):
        return subprocess.run([sys.executable, VIBE, *args], capture_output=True, text=True,
                              timeout=60, **kw)

    def test_help_and_bad_args(self):
        self.assertEqual(self.run_vibe("--help").returncode, 0)
        r = self.run_vibe("soon")
        self.assertEqual(r.returncode, 2)
        self.assertIn("@18:30", r.stderr)
        self.assertEqual(self.run_vibe("2h", "--pid", "1").returncode, 2)

    def test_config_command_creates_file(self):
        r = self.run_vibe("config")
        self.assertEqual(r.returncode, 0)
        self.assertTrue(os.path.exists(vibe.config_path()))
        self.assertIn("claude_idle", r.stdout)

    def test_status_when_nothing_runs(self):
        r = self.run_vibe("status")
        self.assertEqual(r.returncode, 1)
        self.assertIn("nothing running", r.stdout)

    @unittest.skipUnless(HAVE_LOCK, "no systemd-inhibit / caffeinate")
    def test_wrap_returns_exit_code(self):
        r = self.run_vibe("--", sys.executable, "-c", "import sys; sys.exit(3)")
        self.assertEqual(r.returncode, 3)
        self.assertIn("finished", r.stderr)

    @unittest.skipUnless(HAVE_LOCK, "no systemd-inhibit / caffeinate")
    def test_headless_timer(self):
        r = self.run_vibe("2s", "--headless", "--warn", "0")
        self.assertEqual(r.returncode, 0)
        self.assertIn("Time's up", r.stdout)

    @unittest.skipUnless(HAVE_LOCK, "no systemd-inhibit / caffeinate")
    def test_status_and_stop(self):
        p = subprocess.Popen([sys.executable, VIBE, "inf", "--headless"], stdout=subprocess.PIPE,
                             text=True)
        try:
            for _ in range(50):
                if os.path.isdir(vibe.state_dir()) and os.listdir(vibe.state_dir()):
                    break
                time.sleep(0.1)
            r = self.run_vibe("status")
            self.assertEqual(r.returncode, 0, r.stdout)
            self.assertIn("awake · until stopped", r.stdout)
            st = vibe.list_states()[0]
            self.assertIn("☕ awake · ∞", vibe.statusline_text([st]))
            self.assertEqual(self.run_vibe("stop").returncode, 0)
            self.assertEqual(p.wait(timeout=10), 0)
            self.assertEqual(self.run_vibe("status").returncode, 1)
        finally:
            if p.poll() is None:
                p.kill()
            p.stdout.close()

    @unittest.skipUnless(HAVE_LOCK, "no systemd-inhibit / caffeinate")
    def test_pid_watch(self):
        sleeper = subprocess.Popen(["sleep", "1"])
        r = self.run_vibe("--pid", str(sleeper.pid), "--headless")
        sleeper.wait()
        self.assertEqual(r.returncode, 0)
        self.assertIn("exited", r.stdout)


if __name__ == "__main__":
    unittest.main()
