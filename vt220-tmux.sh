#!/bin/sh
# vt220-tmux.sh - start (or reattach to) a tmux session on a real VT220,
# running inside vt220filter.py so tmux gets scrollback the terminal lacks.
#
# Usage:
#   vt220-tmux.sh                 # session "claude": runs claude, then a shell
#   vt220-tmux.sh bash            # run something else in a new session
#   vt220-tmux.sh claude --resume
#
# Scrollback: press Prev Screen; Prev/Next Screen to page, q to leave.
# Detach with Ctrl-b d; run this script again to reattach.
#
# Environment:
#   VT220_SESSION      tmux session name (default: claude)
#   VT220_TERM         TERM for tmux's outer terminal (default: vt220)
#   VT220_FILTER_OPTS  extra options for vt220filter.py, e.g. "--ascii-lines"

set -eu

DIR=$(cd "$(dirname "$0")" && pwd)
FILTER="$DIR/vt220filter.py"
CONF="$DIR/vt220.tmux.conf"
SESSION=${VT220_SESSION:-claude}

if ! command -v tmux >/dev/null 2>&1; then
    echo "vt220-tmux: tmux is not installed (try: sudo apt install tmux)" >&2
    exit 1
fi

if [ -n "${TMUX:-}" ] || [ -n "${VT220FILTER:-}" ]; then
    echo "vt220-tmux: already inside tmux or vt220filter; not nesting" >&2
    exit 1
fi

# Command for a new session. With no arguments, run claude and fall back to
# a shell when it exits, so the window doesn't vanish.
if [ $# -eq 0 ]; then
    set -- "${SHELL:-/bin/sh}" -c 'claude; exec "${SHELL:-/bin/sh}"'
fi

# -L vt220: own tmux server, so CONF is always the config in effect.
# -u: tmux may send UTF-8; vt220filter.py converts it for the VT220.
# new-session -A: reattach if the session already exists (the command is
# then ignored).
# VT220_FILTER_OPTS is deliberately unquoted so it splits into options.
# shellcheck disable=SC2086
exec "$FILTER" --term "${VT220_TERM:-vt220}" ${VT220_FILTER_OPTS:-} -- \
    tmux -L vt220 -u -f "$CONF" new-session -A -s "$SESSION" "$@"
