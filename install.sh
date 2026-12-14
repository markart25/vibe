#!/usr/bin/env bash
# Install vibe as a command: symlinks vibe.py to ~/.local/bin/vibe.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
bin="${HOME}/.local/bin"

mkdir -p "$bin"
chmod +x "$here/vibe.py"
ln -sfn "$here/vibe.py" "$bin/vibe"
echo "installed: $bin/vibe -> $here/vibe.py"

# Which config file does this user's shell read? (bash on macOS reads
# ~/.bash_profile for new terminal windows, not ~/.bashrc.)
shell_name="$(basename "${SHELL:-sh}")"
case "$shell_name" in
  zsh)  rc="$HOME/.zshrc" ;;
  bash) if [ "$(uname -s)" = "Darwin" ]; then rc="$HOME/.bash_profile"; else rc="$HOME/.bashrc"; fi ;;
  fish) rc="$HOME/.config/fish/config.fish" ;;
  *)    rc="$HOME/.profile" ;;
esac
tilde='~'   # in a variable, so bash doesn't expand it back to $HOME
pretty_rc="${rc/#$HOME/$tilde}"

case ":$PATH:" in
  *":$bin:"*)
    echo "ready: run 'vibe' to start it."
    ;;
  *)
    echo
    echo "One more step: ~/.local/bin is not on your PATH, so your shell can't find"
    echo "the 'vibe' command yet. Your shell is $shell_name, which reads $pretty_rc."
    echo
    if [ -f "$rc" ] && grep -q '\.local/bin' "$rc"; then
      echo "$pretty_rc already mentions ~/.local/bin, so it just hasn't been loaded in"
      echo "this terminal. Open a new terminal window, or run:"
      echo
      echo "    source $pretty_rc"
    elif [ "$shell_name" = "fish" ]; then
      echo "Run this once (fish remembers it):"
      echo
      echo "    fish_add_path ~/.local/bin"
    else
      echo "Copy and run these two commands:"
      echo
      # single quotes: $HOME and $PATH must land in the file unexpanded
      printf '    echo '"'"'export PATH="$HOME/.local/bin:$PATH"'"'"' >> %s\n' "$pretty_rc"
      echo "    source $pretty_rc"
      echo
      echo "The first adds ~/.local/bin to your PATH for every new terminal; the second"
      echo "applies it to this one. (Opening a new terminal works too.)"
    fi
    echo
    echo "Until then you can start it with the full path: $bin/vibe"
    ;;
esac

# An old `alias vibe=...` would take priority over the installed command.
for f in "$HOME/.zshrc" "$HOME/.bashrc" "$HOME/.bash_profile"; do
  [ -f "$f" ] || continue
  line="$(grep -nE '^[[:space:]]*alias vibe=' "$f" | head -n 1 | cut -d: -f1 || true)"
  if [ -n "$line" ]; then
    echo
    echo "Heads up: line $line of ${f/#$HOME/$tilde} defines 'alias vibe=…', and an alias"
    echo "beats the installed command, so typing 'vibe' would still run the old alias."
    echo "Delete that line, or put a # in front of it, then run:"
    echo
    echo "    unalias vibe"
    echo
    echo "in any terminal that's already open (new terminals pick it up on their own)."
  fi
done
