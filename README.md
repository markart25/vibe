# vibe

Keeps your machine awake while Claude Code works. It's a terminal UI (or a
headless command) that stays awake on a timer, forever, until Claude Code is
done, until a process exits, or for as long as a command runs. It works on
Linux and macOS and detects the OS by itself:

| OS    | uses                                            | while a session runs                                      |
|-------|-------------------------------------------------|-----------------------------------------------------------|
| Linux | `systemd-inhibit --what=sleep:handle-lid-switch` | no sleep, no idle-suspend, no suspend when the lid closes |
| macOS | `caffeinate -i -s` (built in)                    | no sleep, no idle sleep, while on power                   |

The screen is allowed to dim, blank and lock as usual; the machine just won't
suspend. Turn on **screen** (`d`, or `--screen`) to keep the display on too. That
adds `idle` to the Linux lock (honoured by hypridle, KDE and most idle daemons,
plus `gnome-session-inhibit` on GNOME) and `-d` to `caffeinate`.

**macOS and the lid:** macOS always sleeps when you close the lid on battery,
and `caffeinate` can't prevent that. Keep the lid open, or plug in power and an
external display (clamshell mode).

```
vibe                 open the TUI (what's preselected comes from the config)
vibe 2h              start a 2 hour timer right away
vibe 1h30m           also: 90m, 1:30, 45s, or a bare number of hours
vibe inf             start on infinite right away
vibe @18:30          stay awake until 18:30 (also: 6pm, 6:30pm, "until 18:30" in the TUI)
vibe claude          stay awake until Claude Code is done
vibe --pid 4242      stay awake until PID 4242 exits
vibe --pid cargo     ... or until every process named cargo is gone
vibe -- make build   run a command, stay awake until it finishes
vibe 2h --headless   no TUI: print what happens, exit when it's over

vibe status          list running vibes
vibe stop            release every running vibe's lock
vibe config          show the config file (creates it with the defaults)
vibe hooks install   let claude mode tell working Claude from waiting Claude
vibe statusline install   show vibe in Claude Code's status line
vibe test-push       send a test alert to your phone
vibe log             past sessions: when, how long, how each one ended
```

## Modes

- **Timer**: counts down, then lets the machine sleep. A notification comes 5
  minutes before the end (`warn` in the config), so you can add time. Give it a
  time of day (`@18:30`, `6pm`) instead of a length to stay awake until then.
- **∞ Infinite**: until you stop it.
- **◆ Claude**: until Claude Code is done (the `claude` CLI or the npm
  package; the desktop app doesn't count). Without hooks that means until no
  Claude Code is running, plus 2 minutes (`claude_grace`) in case you start
  another. With hooks (below) it also lets go when every Claude has finished
  its turn and is waiting for you, after 10 minutes (`claude_idle`).
- **⌖ Process**: until a PID exits, or every process with a name exits. In
  the TUI, press `p` and type a PID (or several) or a name.
- **Wrapped command** (`vibe -- cmd ...`): runs the command in your terminal
  and keeps the lock for exactly as long as it runs. Exits with its exit code.

## Controls

| key              | action                                    |
|------------------|-------------------------------------------|
| ←→↑↓ / hjkl, tab | move between buttons                      |
| enter / space    | press the focused button                  |
| mouse click      | press a button                            |
| s                | start / stop                              |
| t                | type a time: 2h, 90m, 1:30, inf           |
| i                | toggle ∞ infinite                         |
| c                | until Claude Code is done                 |
| p                | until a process exits (type a PID / name) |
| 1–9              | add that many hours                       |
| + / -            | add / remove 15 minutes (`step`)          |
| d                | keep the screen on too                    |
| b                | battery limit: off, 5, 10, 15 … 50%       |
| e                | at end: nothing, sleep or lock            |
| w                | save the current settings as defaults     |
| r                | reset (stop, back to ∞)                   |
| a                | all running Claudes; mute a chat there    |
| g                | history of past sessions                  |
| n                | phone messages from all Claudes: on / off |
| H / L            | install the Claude hooks / status line    |
| ?                | all keys                                  |
| q / esc          | quit (asks twice while running)           |

Adding time while on ∞ or a watch mode switches to a timer. While a session
is running, the minus buttons stop at 1 minute left; only STOP ends a session
early. When a session ends by itself you get a beep and a desktop
notification (`notify-send` on Linux, Notification Center on macOS).

**Battery guard:** on battery power, vibe stops below 15% (`b` / `--battery`)
so a long run can't drain the laptop flat. It won't start below the limit.

**At end:** set to `sleep` or `lock`, and when a session ends by itself
(timer, Claude done, process exited, command finished) vibe suspends or locks
after a 10 second countdown. Any key cancels it (Ctrl-C when headless).
Stopping by hand never triggers it.

## Config

`~/.config/vibe/config` (or `$XDG_CONFIG_HOME/vibe/config`). Run `vibe config`
to create it with every setting and its default; `w` in the TUI saves the
current mode and options to it. Flags override it.

```ini
[vibe]
start = inf          # preselected in the TUI: inf, claude, or a duration
step = 15m           # what + and - add / remove
warn = 5m            # notify this long before a timer ends (0 = never)
claude_grace = 2m    # claude mode: wait this long after the last one exits
claude_idle = 10m    # ... or after every Claude is waiting for you (needs hooks)
screen = no          # keep the screen on too
battery = 15         # stop below this % on battery (0 = off)
on_end = nothing     # nothing, sleep or lock
beep = yes
notify = yes
push =               # ntfy topic URL for phone alerts (empty = off)
```

## Claude Code integration

**Hooks.** `vibe hooks install` adds a `vibe hook` command to
`~/.claude/settings.json` for `SessionStart`, `UserPromptSubmit`, `Stop` and
`SessionEnd`. Each Claude Code process then tells vibe whether it's working on
a prompt or waiting for you, so claude mode doesn't keep the machine awake for
hours while a session just sits at the prompt. `vibe hooks` shows what each
Claude is doing; `vibe hooks uninstall` takes them out again (anything else in
the file is left alone, and the previous file is kept as `settings.json.vibe-backup`).
Restart open Claude Code sessions to pick the hooks up; until then they count
as working.

A Claude stuck on a permission prompt ("Do you want to proceed?") or a
question counts as waiting too: leave it unanswered for 10 minutes and the
machine sleeps, the same as an unanswered prompt. Approve it and it's working
again. A compaction in the middle of a turn doesn't count as waiting, and
neither do tool calls (they mark Claude as working, so a turn Claude started by
itself is never missed).

A Claude you suspend with Ctrl-Z shows as "⏸ suspended" and counts for
nothing: it can't work or answer, so it neither keeps the machine awake nor
counts as waiting. `fg` brings it back to whatever it was doing.

Messages and alerts say which Claude, by chat name and folder: "Claude “Fix the
nav” in ~/coding/site needs your permission", "All 2 Claude sessions (site: Fix
the nav, api: Auth) are waiting for you". The name is the one Claude Code shows
(`/rename` changes it); a chat without one yet is just "Claude in ~/coding/site".

**Status line.** `vibe statusline install` sets Claude Code's status line to
`vibe statusline`, which prints `☕ awake · 1h 12m left` / `◆ claude` / `∞`
while a vibe is keeping the machine awake and `vibe off` when not. If you
already have a status line, vibe leaves it alone: have your script print the
output of `vibe statusline` too.

## Phone alerts

Set `push` in the config (or `--push URL`) to an [ntfy](https://ntfy.sh)
topic URL, like `https://ntfy.sh/some-long-secret-name`, and subscribe to that
topic in the ntfy app. vibe then also sends to your phone when a session ends,
when the battery guard stops it, and if the sleep lock is lost. Anyone who
knows a topic name on ntfy.sh can read it, so pick a long random one (or use
your own ntfy server). Any URL that accepts a plain-text POST works.
`vibe test-push` checks the setup.

With the Claude hooks installed, your phone also gets a message for each Claude
the moment it finishes ("Claude “Fix the nav” in ~/coding/site is done — waiting
for you") or stops at a permission prompt or question ("… needs your
permission"). This works in any mode, as long as vibe is open. The messages
contain the chat's name and folder, one more reason for a secret topic name.

At the computer anyway? Turn them all off with the **phone** button (`n`), and
SAVE to keep them off (`claude_push = no`). To silence just one chat, press `a`,
pick it with ↑↓ and press enter (or click it). It stays muted until you unmute
it, also after you resume it or restart vibe; `/clear` starts a new, unmuted chat.
The messages about vibe itself (session ended, battery, lock lost) still come.

## History

`vibe log` lists past sessions by day: when each started and ended, how long
the machine stayed awake, what it was waiting for, and how it ended (time's up,
Claude done, stopped by you, battery, ...), plus whether it then slept or
locked the screen. `vibe log 50` or `vibe log all` shows more; `g` shows it in
the TUI. It's kept in `~/.local/state/vibe/history.jsonl` (the last 1000).

## Headless, status and stop

`--headless` (`-q`) runs without the TUI and prints one line per event, so it
works in tmux, scripts or the background. `vibe status` lists every running
vibe (its exit code is 0 if one is keeping the machine awake). `vibe stop`
releases their locks: a TUI stays open, a headless run exits, and a wrapped
command keeps running without the lock.

## Safety

The lock only exists while vibe is running. Quit, Ctrl-C, closing the terminal,
or even `kill -9` all release it. On Linux the inhibitor's child reads from a
pipe that vibe holds open, so it exits as soon as vibe does. On macOS,
`caffeinate -w` watches vibe's process and exits with it.

## Tests

```
python3 -m unittest discover tests     # or: pytest
```

They use temp dirs for config, state and Claude settings, never your real ones.
The integration tests take a real sleep lock for a few seconds.

## Install

```
./install.sh      # symlinks vibe.py to ~/.local/bin/vibe
```

Needs Python 3.9+ (the `python3` that ships with macOS works). There are no
other dependencies. On macOS, `~/.local/bin` isn't on your PATH by default;
add `export PATH="$HOME/.local/bin:$PATH"` to `~/.zshrc`.
