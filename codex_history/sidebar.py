"""Render and navigate the timeline in the private tmux sidebar."""

import os
import re
import select
from subprocess import SubprocessError
import sys
import termios
import time
import tty

from .events import Event, FILTERS
from .session import Reader


KEYS = {
    b"j": "down", b"k": "up", b"\t": "next", b"\x1b[Z": "previous",
    b"\x1b[C": "next", b"\x1b[D": "previous",
    b"\x1bOC": "next", b"\x1bOD": "previous",
    b"\x1b[H": "home", b"\x1b[F": "end",
    b"\x1bOH": "home", b"\x1bOF": "end",
    b"\x1b[1~": "home", b"\x1b[4~": "end",
    b"\x1b[A": "up", b"\x1b[B": "down", b"\x1bOA": "up", b"\x1bOB": "down",
    b"\x1b[5~": "pageup", b"\x1b[6~": "pagedown",
}
INPUT_CSI = re.compile(rb"\x1b[\[O][0-?]*[ -/]*[@-~]")


MOUSE_WHEEL = re.compile(rb"\x1b\[<(64|65);[0-9]+;[0-9]+M")
EVENT_MARKS = {
    "turn": ("◆", 81), "message": ("●", 114), "tool": ("›", 75),
    "input": ("?", 221), "review": ("◇", 141), "error": ("!", 203),
}


def event_line(row, width, styled):
    # Event labels and times have fixed ASCII forms, and each mark uses one cell.
    clock = f"{row.time}  " if row.time and len(row.time) + 2 + len(row.label) <= width else ""
    glyph, color = EVENT_MARKS[row.kind]
    mark = f"{glyph} " if len(clock) + 2 + len(row.label) <= width else ""
    if styled:
        if clock:
            clock = f"\x1b[38;5;245m{clock}\x1b[0m"
        if mark:
            mark = f"\x1b[38;5;{color}m{glyph}\x1b[0m "
    return clock + mark + row.label[:width]


class Keys:
    def __init__(self):
        self.pending = b""
        self.deadline = 0
        self.pasting = False

    def feed(self, data, now):
        self.pending += data
        result = []
        while self.pending:
            if self.pasting:
                end = self.pending.find(b"\x1b[201~")
                if end == -1:
                    self.pending = self.pending[-5:]
                    break
                self.pending = self.pending[end + 6:]
                self.pasting = False
                continue
            if self.pending[0] != 27:
                token, self.pending = self.pending[:1], self.pending[1:]
            elif match := INPUT_CSI.match(self.pending):
                token = match[0]
                self.pending = self.pending[len(token):]
                if token == b"\x1b[200~":
                    self.pasting = True
            elif len(self.pending) == 1 or self.pending[1:2] in (b"[", b"O"):
                if data:
                    self.deadline = now + .045
                if now < self.deadline:
                    break
                if self.pending == b"\x1b":
                    result.append("escape")
                self.pending = b""
                break
            else:
                self.pending = self.pending[2:]
                continue
            if token in KEYS:
                result.append(KEYS[token])
            elif wheel := MOUSE_WHEEL.fullmatch(token):
                result.append("wheel-up" if wheel[1] == b"64" else "wheel-down")
        return result


class Screen:
    def __init__(self):
        self.previous = []
        self.size = None

    def draw(self, lines, width, height):
        output = []
        if self.size != (width, height):
            output.append("\x1b[2J")
            self.previous = []
            self.size = (width, height)
        fitted = (lines + [""] * height)[:height]
        for index, line in enumerate(fitted):
            if index >= len(self.previous) or line != self.previous[index]:
                output.append(f"\x1b[{index + 1};1H\x1b[2K{line}")
        self.previous = fitted
        return "".join(output)


class Sidebar:
    def __init__(self):
        self.revision = None
        self.rows = ()
        self.filter = 0
        self.offset = 0

    def visible(self):
        kind, _ = FILTERS[self.filter]
        return tuple(row for row in reversed(self.rows) if not kind or row.kind == kind)

    def update(self, revision, rows):
        if revision != self.revision:
            self.offset = 0
            self.revision = revision
        previous = self.visible() if self.offset else ()
        self.rows = rows
        if previous:
            anchor = previous[min(self.offset, len(previous) - 1)].number
            current = self.visible()
            self.offset = next((i for i, row in enumerate(current) if row.number <= anchor), len(current))

    def key(self, key, page):
        if key in {"next", "previous"}:
            self.filter = (self.filter + (1 if key == "next" else -1)) % len(FILTERS)
            self.offset = 0
        elif key == "home":
            self.offset = 0
        elif key == "end":
            self.offset = len(self.visible())
        else:
            amount = {"down": 1, "up": -1, "pageup": -page, "pagedown": page,
                      "wheel-up": -3, "wheel-down": 3}.get(key, 0)
            self.offset = max(0, self.offset + amount)

    def render(self, width, height, *, ready=True, styled=False):
        rows = self.visible()
        _, name = FILTERS[self.filter]
        capacity = max(0, height - 3)
        count = len(rows)
        self.offset = max(0, min(self.offset, count - max(1, capacity)))
        title = "History"[:width]
        marker = f"{count} {'event' if count == 1 else 'events'}"
        if self.offset:
            marker = f"{self.offset + 1}/{count}"
        header = f"\x1b[1;36m{title}\x1b[0m" if styled else title
        if ready and len(title) + len(marker) < width:
            header += " " * (width - len(title) - len(marker))
            header += f"\x1b[38;5;81m{marker}\x1b[0m" if styled else marker
        filters = f"< {name} >  Filter"[:width]
        rule = " " + "─" * (width - len(filters) - 1) if width - len(filters) > 1 else ""
        if styled:
            filters = f"\x1b[38;5;81m{filters}\x1b[0m"
            rule = f"\x1b[38;5;244m{rule}\x1b[0m" if rule else ""
        body = [event_line(row, width, styled) for row in rows[self.offset:self.offset + capacity]]
        if not rows:
            body.append(("No matching events" if ready else "Waiting for active thread")[:width])
        hint = "Up/Down  Esc Codex" if width < 30 else "Up/Down Scroll  Esc Codex"
        footer = [hint[:width]] if height >= 3 else []
        return [header, filters + rule, *body[:capacity],
                *([""] * max(0, capacity - len(body))), *footer][:height]


def demo():
    side = Sidebar()
    side.update(1, (
        Event(1, "10:00:00", "message", "User message"),
        Event(2, "10:00:01", "turn", "Turn started"),
        Event(3, "10:00:03", "tool", "Command"),
        Event(4, "10:00:04", "tool", "File change"),
        Event(5, "10:00:05", "tool", "Files changed"),
        Event(6, "10:00:07", "message", "Final answer"),
        Event(7, "10:00:08", "turn", "Turn completed"),
    ))
    preview = side.render(38, 10)
    side.key("next", 7)
    return "\n".join(preview + [""] + side.render(38, 5))


def _poll(reader, tmux, main):
    def title():
        return tmux.call("display-message", "-p", "-t", main, "#{pane_title}")

    try:
        current = title()
        revision, rows = reader.snapshot(current)
        if title() == current:
            return revision, rows
    except (OSError, SubprocessError):
        pass
    return reader.snapshot("")


def run(tmux, main):
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        return 1
    reader = Reader()
    side, screen, keys = Sidebar(), Screen(), Keys()
    fd = sys.stdin.fileno()
    saved = termios.tcgetattr(fd)
    next_poll = 0
    try:
        tty.setraw(fd)
        # Enable SGR mouse reports and bracketed paste inside this pane only.
        sys.stdout.write("\x1b[?1049h\x1b[?25l\x1b[?7l\x1b[?2004h\x1b[?1000h\x1b[?1006h")
        sys.stdout.flush()
        while True:
            tick = time.monotonic()
            if tick >= next_poll:
                side.update(*_poll(reader, tmux, main))
                next_poll = time.monotonic() + 0.25
            size = os.get_terminal_size(sys.stdout.fileno())
            width, height = max(1, size.columns), max(1, size.lines)
            lines = side.render(width, height, ready=reader.ready, styled=True)
            if update := screen.draw(lines, width, height):
                sys.stdout.write(update)
                sys.stdout.flush()
            wake = next_poll
            if keys.pending and not keys.pasting:
                wake = min(wake, keys.deadline)
            ready, _, _ = select.select([fd], [], [], max(0, wake - time.monotonic()))
            incoming = os.read(fd, 4096) if ready else b""
            if ready and not incoming:
                break
            for key in keys.feed(incoming, time.monotonic()):
                if key == "escape":
                    tmux.call("select-pane", "-t", main)
                else:
                    side.key(key, max(1, height - 3))
    except (OSError, SubprocessError, KeyboardInterrupt):
        pass
    finally:
        reader.close()
        termios.tcsetattr(fd, termios.TCSANOW, saved)
        sys.stdout.write("\x1b[0m\x1b[?1006l\x1b[?1000l\x1b[?2004l\x1b[?7h\x1b[?25h\x1b[?1049l")
        sys.stdout.flush()
    return 0
