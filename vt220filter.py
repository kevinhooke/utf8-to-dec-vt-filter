#!/usr/bin/env python3
"""
vt220filter.py - PTY passthrough that makes modern UTF-8 terminal apps
(e.g. Claude Code) display properly on a real DEC VT220.

What it does to output (program -> VT220):
  * Unicode box-drawing characters  -> DEC Special Graphics line drawing
    (wrapped in ESC ( 0 ... ESC ( B), incl. heavy/double/rounded variants.
  * Other symbols (arrows, bullets, spinners, quotes, blocks, ...) ->
    same-width 7-bit ASCII so screen layout is preserved.
  * Never sends raw UTF-8: bytes 0x80-0x9F are C1 controls to a VT220 and
    would corrupt the display.
  * SGR (colour) sequences are filtered down to what a VT220 understands
    (bold, underline, blink, reverse). Otherwise e.g. "38;5;208" would be
    read by the VT220 as ...;5 (blink);...
  * OSC sequences (window title etc.) are dropped. A VT220 does not accept
    BEL as a string terminator and would swallow following output.

What it does to input (VT220 -> program):
  * 8-bit C1 controls (e.g. 0x9B CSI) -> 7-bit ESC equivalents.
  * DEC Multinational / Latin-1 bytes 0xA0-0xFF -> UTF-8.
  * F11 (sends ESC[23~ on a VT220) -> ESC, since the VT220 has no Esc key
    (disable with --no-f11-esc).
  * PC-style Page Up/Down (ESC[V / ESC[U) -> DEC Prev/Next Screen
    (ESC[5~ / ESC[6~), so tmux scrollback and apps recognise them.
  * Key sequences split across reads (normal on a serial line) are
    reassembled before translating.

Flow control: XON/XOFF stays enabled on the serial line (the VT220 relies
on it when it can't keep up), unless --no-xonxoff is given.

Usage:
    vt220filter.py               # starts $SHELL inside the filter; run claude there
    vt220filter.py claude        # or start a command directly
    vt220filter.py -- claude --some-flag
"""

import argparse
import codecs
import errno
import fcntl
import os
import pty
import select
import signal
import struct
import sys
import termios
import time
import tty
import unicodedata

ESC = "\x1b"
DEC_ON = ESC + "(0"   # G0 = DEC Special Graphics
DEC_OFF = ESC + "(B"  # G0 = US ASCII

# ---------------------------------------------------------------------------
# Character tables
# ---------------------------------------------------------------------------

# Unicode -> DEC Special Graphics character (sent while G0 = graphics)
DEC_GROUPS = {
    "q": "─━═╌╍┄┅┈┉╼╾╴╶╸╺⎯",          # horizontal line
    "x": "│┃║╎╏┆┇┊┋╽╿╵╷╹╻⎸⎹▏▕",      # vertical line
    "l": "┌┍┎┏╒╓╔╭⎾",                 # top-left corner
    "k": "┐┑┒┓╕╖╗╮",                  # top-right corner
    "m": "└┕┖┗╘╙╚╰⎿",                 # bottom-left corner
    "j": "┘┙┚┛╛╜╝╯",                  # bottom-right corner
    "t": "├┝┞┟┠┡┢┣╞╟╠",               # tee pointing right
    "u": "┤┥┦┧┨┩┪┫╡╢╣",               # tee pointing left
    "w": "┬┭┮┯┰┱┲┳╤╥╦",               # tee pointing down
    "v": "┴┵┶┷┸┹┺┻╧╨╩",               # tee pointing up
    "n": "┼┽┾┿╀╁╂╃╄╅╆╇╈╉╊╋╪╫╬",       # cross
    "o": "⎺▔",                        # scan line 1
    "p": "⎻",                         # scan line 3
    "r": "⎼",                         # scan line 7
    "s": "⎽▁",                        # scan line 9
    "`": "◆♦◈",                       # diamond
    "a": "▒░▓█▀▄▌▐▖▗▘▙▚▛▜▝▞▟▂▃▅▆▇▉▊▋▍▎", # checkerboard (stands in for blocks)
    "f": "°",
    "g": "±",
    "y": "≤",
    "z": "≥",
    "{": "π",
    "|": "≠",
    "}": "£",
    "~": "·∙⋅",                       # centred dot
}
DEC_MAP = {ch: dec for dec, chars in DEC_GROUPS.items() for ch in chars}

# Unicode -> plain ASCII fallback (padded/truncated to the original width)
ASCII_GROUPS = {
    ">": "→⇒⟶➜➔➤▶▸►⏵❯›»⇥",
    "<": "←⇐⟵◀◂◄⏴‹«⇤",
    "^": "↑⇑▲▴⏶⇧",
    "v": "↓⇓▼▾⏷",
    "-": "↔⇔–—―‐‑‒−⁃",
    "*": "•●⏺✻✽✶✳✢✦✧★☆✱✲✴✵✷✸✹✺❋❊∗⁎⊛",
    "o": "○◦◯◉◎⊙⏻",
    "+": "✓✔☑✚",
    "x": "✗✘✕✖×☒",
    "#": "■□▪▫▬▭▮▯⌘",
    "!": "⚠❗❕",
    "?": "❓❔",
    "'": "‘’‚‛′`",
    '"': "“”„‟″",
    "/": "╱÷⁄",
    "\\": "╲",
    "X": "╳",
    "|": "¦‖",
    ".": "…⋯",
    "~": "≈∼⌥",
    "[": "☐",
}
ASCII_MAP = {ch: a for a, chars in ASCII_GROUPS.items() for ch in chars}


def char_width(ch):
    """Display width the application most likely assumed for ch."""
    if unicodedata.combining(ch) or unicodedata.category(ch) in ("Mn", "Me", "Cf"):
        return 0
    if 0xFE00 <= ord(ch) <= 0xFE0F:  # variation selectors
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def ascii_fallback(ch):
    """Best-effort 7-bit replacement for a non-ASCII, non-DEC character."""
    if ch in ASCII_MAP:
        return ASCII_MAP[ch]
    if unicodedata.category(ch) == "Zs":  # nbsp, em space, etc.
        return " "
    decomposed = unicodedata.normalize("NFKD", ch)
    ascii_only = "".join(c for c in decomposed if " " <= c < "\x7f")
    return ascii_only or "?"


# ---------------------------------------------------------------------------
# SGR filtering
# ---------------------------------------------------------------------------

VT220_SGR = {0, 1, 4, 5, 7, 22, 24, 25, 27}


def filter_sgr(params, keep_color):
    """Return the SGR parameter string to send, or None to drop the sequence."""
    if keep_color:
        return params
    if params == "":
        return ""
    tokens = params.split(";")
    out = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        i += 1
        if ":" in tok:  # colon sub-parameters (38:5:n, 4:3 ...) - drop
            continue
        try:
            n = int(tok) if tok else 0
        except ValueError:
            continue
        if n in (38, 48, 58):  # extended colour: skip its arguments
            if i < len(tokens) and tokens[i] == "5":
                i += 2
            elif i < len(tokens) and tokens[i] == "2":
                i += 4
            continue
        if n in VT220_SGR:
            out.append(str(n))
    if not out:
        return None  # e.g. pure colour change: drop it, don't send a reset
    return ";".join(out)


# ---------------------------------------------------------------------------
# Output translator (stateful; escape sequences may span reads)
# ---------------------------------------------------------------------------

class OutputTranslator:
    GROUND, ESCAPE, ESC_INTER, CSI, STRING, STRING_ESC = range(6)

    def __init__(self, keep_color=False, ascii_lines=False):
        self.keep_color = keep_color
        self.ascii_lines = ascii_lines
        self.decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self.state = self.GROUND
        self.seq = ""
        self.graphics = False  # whether *we* switched G0 to DEC graphics

    def _plain(self, out, s):
        if self.graphics:
            out.append(DEC_OFF)
            self.graphics = False
        out.append(s)

    def _dec(self, out, c):
        if not self.graphics:
            out.append(DEC_ON)
            self.graphics = True
        out.append(c)

    def _printable(self, out, ch):
        o = ord(ch)
        if o < 0x80:
            self._plain(out, ch)
            return
        if o < 0xA0:  # C1 controls - never pass through
            return
        w = char_width(ch)
        if w == 0:
            return
        if ch in DEC_MAP and not self.ascii_lines:
            self._dec(out, DEC_MAP[ch])
            if w == 2:
                self._plain(out, " ")
            return
        if ch in DEC_MAP:  # --ascii-lines mode
            d = DEC_MAP[ch]
            rep = {"q": "-", "x": "|", "o": "-", "p": "-", "r": "-", "s": "_",
                   "`": "*", "a": "#", "~": "."}.get(d, "+")
        else:
            rep = ascii_fallback(ch)
        rep = (rep + " " * w)[:w]
        self._plain(out, rep)

    def feed(self, data: bytes) -> bytes:
        text = self.decoder.decode(data)
        out = []
        for ch in text:
            self._step(out, ch)
        return "".join(out).encode("ascii", "replace")

    def _restart(self, out, ch):
        """Abandon the current sequence and handle ch from ground state."""
        self.state = self.GROUND
        self.seq = ""
        self._step(out, ch)

    def _step(self, out, ch):
        st = self.state
        if st != self.GROUND and ch in "\x18\x1a":
            # CAN / SUB cancel any escape sequence or control string
            self.state = self.GROUND
            self.seq = ""
            return

        if st == self.GROUND:
            if ch == ESC:
                self.state = self.ESCAPE
                self.seq = ch
            elif ch == "\x9b":  # 8-bit CSI written as unicode
                self.state = self.CSI
                self.seq = ESC + "["
            else:
                self._printable(out, ch)

        elif st == self.ESCAPE:
            if ch == ESC:
                return  # ESC ESC: the first one is abandoned
            if ord(ch) >= 0x80:  # not an escape sequence: keep the char
                self._restart(out, ch)
                return
            if ch < " ":  # C0 controls inside a sequence execute immediately
                self._plain(out, ch)
                return
            self.seq += ch
            if ch == "[":
                self.state = self.CSI
            elif ch in "]P^_X":  # OSC, DCS, PM, APC, SOS: dropped
                self.state = self.STRING
            elif " " <= ch <= "/":
                self.state = self.ESC_INTER
            else:
                self._plain(out, self.seq)
                self.state = self.GROUND

        elif st == self.ESC_INTER:
            if ch == ESC or ord(ch) >= 0x80:
                self._restart(out, ch)
                return
            if ch < " ":
                self._plain(out, ch)
                return
            self.seq += ch
            if not (" " <= ch <= "/"):
                # e.g. ESC ( 0 sent by the program itself: pass through,
                # and forget our own graphics state since it was replaced.
                if self.graphics:
                    out.append(DEC_OFF)
                self.graphics = False
                out.append(self.seq)
                self.state = self.GROUND

        elif st == self.CSI:
            if ch == ESC or ord(ch) >= 0x80:  # malformed: abort sequence
                self._restart(out, ch)
                return
            if ch < " ":
                self._plain(out, ch)
                return
            self.seq += ch
            if "@" <= ch <= "~":
                self._emit_csi(out)
                self.state = self.GROUND

        elif st == self.STRING:
            if ch in "\x07\x9c":  # BEL or 8-bit ST ends the string
                self.state = self.GROUND
            elif ch == ESC:
                self.state = self.STRING_ESC

        elif st == self.STRING_ESC:
            if ch == "\\":  # ESC \ = ST
                self.state = self.GROUND
            else:
                # Any other ESC also ends the string and starts a new
                # sequence, so an unterminated OSC can't hide later output.
                self.state = self.ESCAPE
                self.seq = ESC
                self._step(out, ch)

    def _emit_csi(self, out):
        seq = self.seq
        body = seq[2:-1]
        final = seq[-1]
        if final == "m" and (not body or body[0] not in "<=>?"):
            params = filter_sgr(body, self.keep_color)
            if params is None:
                return
            seq = ESC + "[" + params + "m"
        self._plain(out, seq)

    def reset(self) -> bytes:
        self.graphics = False
        return DEC_OFF.encode()


# ---------------------------------------------------------------------------
# Input translator (VT220 -> program)
# ---------------------------------------------------------------------------

class InputTranslator:
    """Translate keyboard input. Key sequences often arrive one byte per
    read on a serial line, so a partial sequence is held back until the
    rest arrives or flush() is called after PENDING_TIMEOUT."""

    PENDING_TIMEOUT = 0.05  # seconds to wait for the rest of a key sequence

    def __init__(self, f11_esc=True):
        self.keymap = {
            # PC-style Page Up/Down (some VT220-compatibles) -> DEC
            # Prev Screen / Next Screen, which tmux and most apps know.
            b"\x1b[V": b"\x1b[5~",
            b"\x1b[U": b"\x1b[6~",
        }
        if f11_esc:
            self.keymap[b"\x1b[23~"] = b"\x1b"
        self.pending = b""

    @staticmethod
    def _convert(data: bytes) -> bytes:
        out = bytearray()
        for b in data:
            if 0x80 <= b <= 0x9F:  # 8-bit C1 -> 7-bit ESC form
                out += bytes((0x1B, b - 0x40))
            elif b >= 0xA0:  # DEC MCS ~ Latin-1 -> UTF-8
                out += chr(b).encode("utf-8")
            else:
                out.append(b)
        return bytes(out)

    def feed(self, data: bytes) -> bytes:
        buf = self.pending + self._convert(data)
        self.pending = b""
        out = bytearray()
        i = 0
        while i < len(buf):
            if buf[i] == 0x1B:
                rest = buf[i:]
                for key, rep in self.keymap.items():
                    if rest.startswith(key):
                        out += rep
                        i += len(key)
                        break
                else:
                    if any(key.startswith(rest) for key in self.keymap):
                        self.pending = rest  # incomplete: wait for more
                        break
                    out.append(buf[i])
                    i += 1
                continue
            out.append(buf[i])
            i += 1
        return bytes(out)

    def flush(self) -> bytes:
        """Release a held partial sequence as-is (e.g. a lone ESC)."""
        data, self.pending = self.pending, b""
        return data


# ---------------------------------------------------------------------------
# PTY plumbing
# ---------------------------------------------------------------------------

def get_winsize(fd, default_rows, default_cols):
    try:
        rows, cols, _, _ = struct.unpack(
            "HHHH", fcntl.ioctl(fd, termios.TIOCGWINSZ, b"\0" * 8))
    except OSError:
        rows = cols = 0
    return (rows or default_rows, cols or default_cols)


def set_winsize(fd, rows, cols):
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))


def write_all(fd, data):
    while data:
        try:
            n = os.write(fd, data)
        except InterruptedError:
            continue
        data = data[n:]


def reap_child(pid, grace=2.0):
    """Wait for the child; if it ignores the hangup, escalate to SIGTERM,
    then SIGKILL, so the filter never blocks forever."""
    for sig in (None, signal.SIGTERM, signal.SIGKILL):
        if sig is not None:
            try:
                os.killpg(pid, sig)  # pty.fork() made the child a group leader
            except OSError:
                pass
        deadline = time.monotonic() + grace
        while time.monotonic() < deadline:
            done, status = os.waitpid(pid, os.WNOHANG)
            if done:
                return status
            time.sleep(0.05)
    return os.waitpid(pid, 0)[1]


def main():
    ap = argparse.ArgumentParser(
        description="Translate UTF-8 line drawing to DEC graphics for a VT220.")
    ap.add_argument("command", nargs=argparse.REMAINDER,
                    help="command to run (default: $SHELL)")
    ap.add_argument("--rows", type=int, default=None,
                    help="force terminal rows (default: from tty, else 24)")
    ap.add_argument("--cols", type=int, default=None,
                    help="force terminal columns (default: from tty, else 80)")
    ap.add_argument("--term", default=None,
                    help="set TERM for the child (default: inherit)")
    ap.add_argument("--keep-color", action="store_true",
                    help="pass SGR colour sequences through unfiltered")
    ap.add_argument("--ascii-lines", action="store_true",
                    help="use +-| ASCII instead of DEC line graphics")
    ap.add_argument("--no-f11-esc", action="store_true",
                    help="don't translate F11 into ESC")
    ap.add_argument("--no-xonxoff", action="store_true",
                    help="disable XON/XOFF flow control on the terminal")
    args = ap.parse_args()

    cmd = args.command
    if cmd and cmd[0] == "--":
        cmd = cmd[1:]
    if not cmd:
        cmd = [os.environ.get("SHELL", "/bin/sh")]

    stdin_fd, stdout_fd = sys.stdin.fileno(), sys.stdout.fileno()
    if not os.isatty(stdin_fd):
        sys.exit("vt220filter: stdin is not a terminal")

    rows, cols = get_winsize(stdin_fd, 24, 80)
    rows = args.rows or rows
    cols = args.cols or cols

    pid, master = pty.fork()
    if pid == 0:  # child
        os.environ["VT220FILTER"] = "1"
        if args.term:
            os.environ["TERM"] = args.term
        try:
            os.execvp(cmd[0], cmd)
        except OSError as e:
            sys.stderr.write(f"vt220filter: cannot run {cmd[0]}: {e}\n")
            os._exit(127)

    set_winsize(master, rows, cols)

    def on_winch(signum, frame):
        if args.rows or args.cols:
            return
        r, c = get_winsize(stdin_fd, 24, 80)
        try:
            set_winsize(master, r, c)
            os.kill(pid, signal.SIGWINCH)
        except OSError:
            pass

    signal.signal(signal.SIGWINCH, on_winch)

    saved = termios.tcgetattr(stdin_fd)
    out_tr = OutputTranslator(keep_color=args.keep_color,
                              ascii_lines=args.ascii_lines)
    in_tr = InputTranslator(f11_esc=not args.no_f11_esc)

    try:
        tty.setraw(stdin_fd)
        if not args.no_xonxoff:
            # Keep the kernel handling ^S/^Q from the VT220 so it can
            # throttle output when its buffer fills.
            attrs = termios.tcgetattr(stdin_fd)
            attrs[0] |= termios.IXON | termios.IXOFF
            termios.tcsetattr(stdin_fd, termios.TCSANOW, attrs)
        write_all(stdout_fd, DEC_OFF.encode())

        try:
            while True:
                timeout = in_tr.PENDING_TIMEOUT if in_tr.pending else None
                rfds, _, _ = select.select([stdin_fd, master], [], [], timeout)
                if not rfds:  # partial key sequence timed out: send it as-is
                    write_all(master, in_tr.flush())
                    continue
                if master in rfds:
                    data = os.read(master, 4096)
                    if not data:
                        break
                    write_all(stdout_fd, out_tr.feed(data))
                if stdin_fd in rfds:
                    data = os.read(stdin_fd, 1024)
                    if not data:  # terminal hung up
                        break
                    write_all(master, in_tr.feed(data))
        except OSError as e:
            # EIO: the child closed the pty, or the serial line hung up.
            if e.errno != errno.EIO:
                raise
    finally:
        try:
            write_all(stdout_fd, out_tr.reset())
            termios.tcsetattr(stdin_fd, termios.TCSAFLUSH, saved)
        except (OSError, termios.error):
            pass  # terminal already gone
        # Closing the master hangs up the child's terminal, so a child
        # still running (e.g. after the serial line dropped) gets SIGHUP
        # and exits instead of leaving waitpid() blocked forever.
        os.close(master)

    status = reap_child(pid)
    sys.exit(os.waitstatus_to_exitcode(status) if hasattr(os, "waitstatus_to_exitcode")
             else (status >> 8))


if __name__ == "__main__":
    main()
