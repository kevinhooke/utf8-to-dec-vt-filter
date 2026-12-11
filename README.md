# serial-tty-filter

Run modern UTF-8 terminal programs, such as Claude Code, on a real DEC VT220
connected over a serial line.

Today's terminal apps assume a UTF-8, 256-colour xterm. A VT220 speaks 7-bit
ASCII with DEC line graphics and only a few text attributes. Without
translation, box-drawing characters turn into garbage, colour codes make
text blink, and UTF-8 bytes are read as C1 control codes that corrupt the
screen. `vt220filter.py` sits between the program and the terminal and
translates in both directions.

## Files

| File | Purpose |
| --- | --- |
| `vt220filter.py` | PTY passthrough filter that does the translation |
| `vt220-tmux.sh` | Starts (or reattaches to) a tmux session inside the filter, which adds scrollback |
| `vt220.tmux.conf` | tmux settings tuned for a VT220 on a slow serial line |

## Requirements

- Python 3 (standard library only)
- Linux or another Unix with `pty` support
- tmux, if you use `vt220-tmux.sh` (`sudo apt install tmux`)
- A VT220 (or compatible) on a serial port with a login `getty` running on it

## Usage

Log in on the VT220, then run either the filter on its own or the tmux
wrapper.

### Filter only

```sh
./vt220filter.py                 # start $SHELL inside the filter
./vt220filter.py claude          # start a command directly
./vt220filter.py -- claude --resume
```

Options:

| Option | Effect |
| --- | --- |
| `--term TERM` | Set `TERM` for the child (default: inherit) |
| `--rows N`, `--cols N` | Force the screen size (default: from the tty, else 24x80) |
| `--ascii-lines` | Draw boxes with `+ - \|` instead of DEC line graphics |
| `--keep-color` | Pass SGR colour sequences through unfiltered |
| `--no-f11-esc` | Don't map F11 to Esc |
| `--no-xonxoff` | Disable XON/XOFF flow control |

### With tmux (recommended)

The VT220 has no scrollback, so the wrapper runs tmux inside the filter:

```sh
./vt220-tmux.sh                  # session "claude": runs claude, then a shell
./vt220-tmux.sh bash             # run something else in a new session
./vt220-tmux.sh claude --resume
```

- **Scrollback:** press Prev Screen; Prev/Next Screen page through it, and
  `q` leaves. In full-screen programs (Claude Code, less, vim) Prev Screen
  goes to the program instead; `Ctrl-b [` always enters tmux scrollback.
- **Detach:** `Ctrl-b d`. Run the script again to reattach.

The wrapper uses its own tmux server (`tmux -L vt220`), so
`vt220.tmux.conf` applies only to this session and doesn't affect any other
tmux you run. It refuses to start inside tmux or another filter.

Environment variables:

| Variable | Default | Purpose |
| --- | --- | --- |
| `VT220_SESSION` | `claude` | tmux session name |
| `VT220_TERM` | `vt220` | `TERM` for tmux's outer terminal |
| `VT220_FILTER_OPTS` | (none) | Extra filter options, e.g. `--ascii-lines` |

## What gets translated

### Output (program to VT220)

- Unicode box-drawing characters, including heavy, double and rounded
  variants, become DEC Special Graphics line drawing.
- Other symbols (arrows, bullets, spinners, curly quotes, block elements)
  become ASCII characters of the same width, so the screen layout holds.
- Raw UTF-8 is never sent.
- SGR sequences are reduced to what a VT220 supports: bold, underline,
  blink and reverse. Colour-only changes are dropped.
- OSC, DCS, PM, APC and SOS strings (window titles and so on) are dropped.
  A VT220 doesn't accept BEL as a terminator and would otherwise swallow
  the output that follows.

### Input (VT220 to program)

- 8-bit C1 controls (e.g. `0x9B` CSI) become their 7-bit `ESC` forms.
- DEC Multinational / Latin-1 characters become UTF-8.
- F11 (`ESC[23~`) becomes Esc, since the VT220 keyboard has no Esc key.
- PC-style Page Up/Down (`ESC[V` / `ESC[U`) become DEC Prev/Next Screen
  (`ESC[5~` / `ESC[6~`).
- Key sequences split across reads, which is normal on a serial line, are
  reassembled before translation.

## Flow control

XON/XOFF stays enabled on the serial line, because the VT220 relies on it
when it can't keep up. Configure the terminal's setup to use XON/XOFF as
well. Use `--no-xonxoff` only if your line uses hardware flow control
instead.
