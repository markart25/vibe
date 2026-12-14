#!/usr/bin/env bash
# Install vibe as a command: symlinks vibe.py to ~/.local/bin/vibe.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
bin="${HOME}/.local/bin"

mkdir -p "$bin"
chmod +x "$here/vibe.py"
ln -sfn "$here/vibe.py" "$bin/vibe"
echo "installed: $bin/vibe -> $here/vibe.py"

case ":$PATH:" in
  *":$bin:"*) ;;
  *) echo "note: $bin is not on your PATH — add it in your shell rc" ;;
esac

for rc in "$HOME/.zshrc" "$HOME/.bashrc"; do
  if [ -f "$rc" ] && grep -qE '^[[:space:]]*alias vibe=' "$rc"; then
    echo "note: $rc still defines 'alias vibe=…', which hides this command — remove it"
  fi
done
