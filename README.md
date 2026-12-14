# vibe

Keeps your machine awake while Claude Code works. It's a terminal UI around
`systemd-inhibit --what=sleep:idle:handle-lid-switch`: while a session runs,
the machine won't sleep, idle-suspend, or suspend when the lid closes.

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
timer runs out you get a beep and a desktop notification.

## Safety

The lock only exists while vibe is running. Quit, Ctrl-C, closing the terminal,
or even `kill -9` all release it: the inhibitor's child reads from a pipe that
vibe holds open, so it exits as soon as vibe does.

## Install

```
./install.sh      # symlinks vibe.py to ~/.local/bin/vibe
```

Needs Python 3.9+ and systemd. There are no other dependencies.
