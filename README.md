# vibe

Keeps your machine awake while Claude Code works. It's a terminal UI with a
timer or an infinite mode, and it works on Linux and macOS. It detects the OS
by itself:

| OS    | uses                                                  | while a session runs                                      |
|-------|-------------------------------------------------------|-----------------------------------------------------------|
| Linux | `systemd-inhibit --what=sleep:idle:handle-lid-switch` | no sleep, no idle-suspend, no suspend when the lid closes |
| macOS | `caffeinate -i -s` (built in)                         | no sleep, no idle sleep, while on power                   |

**macOS and the lid:** macOS always sleeps when you close the lid on battery,
and `caffeinate` can't prevent that. Keep the lid open, or plug in power and an
external display (clamshell mode).

```
vibe          open the TUI (∞ preselected, press enter to start)
vibe 2h       start a 2 hour timer right away
vibe 1h30m    also: 90m, 1:30, 45s, or a bare number of hours
vibe inf      start on infinite right away
```

## Controls

| key              | action                              |
|------------------|-------------------------------------|
| ←→↑↓ / hjkl, tab | move between buttons                |
| enter / space    | press the focused button            |
| mouse click      | press a button                      |
| s                | start / stop                        |
| i                | toggle ∞ infinite                   |
| 1–9              | add that many hours                 |
| + / -            | add / remove 15 minutes             |
| r                | reset (stop, back to ∞)             |
| q / esc          | quit (asks twice while running)     |

Adding time while on ∞ switches to a timer. While a session is running, the
minus buttons stop at 1 minute left; only STOP ends a session early. When a
timer runs out you get a beep and a desktop notification (`notify-send` on
Linux, Notification Center on macOS).

## Safety

The lock only exists while vibe is running. Quit, Ctrl-C, closing the terminal,
or even `kill -9` all release it. On Linux the inhibitor's child reads from a
pipe that vibe holds open, so it exits as soon as vibe does. On macOS,
`caffeinate -w` watches vibe's process and exits with it.

## Install

```
./install.sh      # symlinks vibe.py to ~/.local/bin/vibe
```

Needs Python 3.9+ (the `python3` that ships with macOS works). There are no
other dependencies. On macOS, `~/.local/bin` isn't on your PATH by default;
add `export PATH="$HOME/.local/bin:$PATH"` to `~/.zshrc`.
