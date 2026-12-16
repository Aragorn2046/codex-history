"""Locate and read only the rollout selected by the native pane title."""

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import errno
import json
import os
from pathlib import Path
import re
import stat
import time
import uuid

from .events import Timeline

_READ_SIZE = 512 * 1024
_READ_BUDGET = 8 * 1024 * 1024
_POLL_SECONDS = 0.05
_MAX_LINE = 1024 * 1024
_SCAN_STEPS = 2048
_HISTORY = 256
_IO_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC
_UUID_PATTERN = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
_UUID = re.compile(_UUID_PATTERN, re.I | re.ASCII)
_TITLE_PREFIX = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{5}", re.I | re.ASCII)
_ROLLOUT = re.compile(
    rf"rollout-\d{{4}}-\d{{2}}-\d{{2}}T\d{{2}}-\d{{2}}-\d{{2}}(?:\.\d+)?-({_UUID_PATTERN})\.jsonl",
    re.I | re.ASCII,
)


def _decode(value):
    if isinstance(value, (str, bytes)):
        try:
            return json.loads(value)
        except (ValueError, UnicodeError, RecursionError):
            return None
    return value


def _uuid(value):
    return value.lower() if isinstance(value, str) and _UUID.fullmatch(value) else ""


def title_pin(value):
    """Return a full UUID or the exact 29-character native UUIDv7 prefix."""
    if full := _uuid(value):
        return full
    if isinstance(value, str) and value.endswith("...") and _TITLE_PREFIX.fullmatch(value[:-3]):
        return value[:-3].lower()
    return ""


@contextmanager
def _directory(parts):
    """Walk from / with no symlink traversal, including CODEX_HOME ancestors."""
    fd = os.open("/", _IO_FLAGS | os.O_DIRECTORY)
    try:
        for part in parts:
            child = os.open(part, _IO_FLAGS | os.O_DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def _directories(fd, width):
    with os.scandir(fd) as entries:
        for entry in entries:
            name = entry.name
            yield name if len(name) == width and name.isascii() and name.isdecimal() else None


def _uuid_days(pin):
    thread = uuid.UUID(pin.ljust(36, "0"))
    if thread.version != 7:
        return ()
    try:
        date = datetime.fromtimestamp((thread.int >> 80) / 1000, timezone.utc).date()
        return tuple(tuple((date + timedelta(days=offset)).isoformat().split("-"))
                     for offset in (0, -1, 1))
    except (ValueError, OverflowError, OSError):
        return ()


def _scan_day(fd, day, pin):
    with os.scandir(fd) as entries:
        for entry in entries:
            match = _ROLLOUT.fullmatch(entry.name)
            thread = match[1].lower() if match else ""
            yield ((*day, entry.name), thread) if thread.startswith(pin) else None


def _mapping(value):
    return value if isinstance(value, dict) else {}


class Reader:
    def __init__(self, root=None):
        if root is None:
            home = os.environ.get("CODEX_HOME") or Path.home() / ".codex"
            root = Path(home).expanduser() / "sessions"
        self.root = Path(os.path.abspath(root)).parts[1:]
        self.pin = ""
        self.thread = None
        self.relative = None
        self.scan = None
        self.match = None
        self.stamps = None
        self.revision = 0
        self._reset_stream()

    def _reset_stream(self):
        self.revision += 1
        self.timeline = Timeline(_HISTORY)
        self.identity = None
        self.file_stamp = None
        self.offset = 0
        self.anchor = b""
        self.header = b""
        self.header_start = 0
        self.partial = b""
        self.dropping = False
        self.verified = False

    def _walk(self, fd, relative=()):
        if len(relative) == 3:
            yield from _scan_day(fd, relative, self.pin)
            return
        for name in _directories(fd, 4 if not relative else 2):
            yield None
            if name is None:
                continue
            try:
                child = os.open(name, _IO_FLAGS | os.O_DIRECTORY, dir_fd=fd)
            except OSError as error:
                if error.errno in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
                    continue
                raise
            try:
                yield from self._walk(child, (*relative, name))
            finally:
                os.close(child)

    def _entries(self, days):
        for day in days or ((),):
            try:
                with _directory((*self.root, *day)) as fd:
                    if day:
                        yield from _scan_day(fd, day, self.pin)
                    else:
                        yield from self._walk(fd)
            except OSError as error:
                if error.errno not in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
                    raise

    def _stamps(self, days):
        stamps = []
        for day in days:
            try:
                with _directory((*self.root, *day)) as fd:
                    info = os.fstat(fd)
                    stamps.append((info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns))
            except OSError as error:
                stamps.append(error.errno)
        return tuple(stamps)

    def close(self):
        if self.scan is not None:
            self.scan.close()
            self.scan = None

    def snapshot(self, title):
        pin = title_pin(title)
        if pin != self.pin:
            self.close()
            self.pin = pin
            self.thread = None
            self.relative = self.match = self.stamps = None
            self._reset_stream()
        if not pin:
            return self.revision, ()
        days = _uuid_days(pin)
        stamps = self._stamps(days)
        if stamps != self.stamps or (not days and self.scan is None):
            self.close()
            self.stamps = stamps
            self.match = None
            self.scan = self._entries(days)
        if self.scan is not None:
            try:
                for _ in range(_SCAN_STEPS):
                    match = next(self.scan)
                    if match is not None:
                        if self.match is not None:
                            self.close()
                            self.match = None
                            break
                        self.match = match
                else:
                    return self.revision, ()
            except StopIteration:
                self.close()
                if self._stamps(days) != stamps:
                    self.stamps = self.match = None
            except OSError:
                self.close()
                self.match = None
        if self.match and self.thread and self.match[1] != self.thread:
            self.match = None
        if self.relative != self.match:
            self.relative = self.match
            self._reset_stream()
        if self.relative is not None:
            self._tail()
        return self.revision, tuple(self.timeline.rows) if self.ready else ()

    @property
    def ready(self):
        return (self.scan is None and self.verified and self.file_stamp is not None
                and self.offset == self.file_stamp[0])

    def _tail(self):
        relative, thread = self.relative
        *day, name = relative
        try:
            with _directory((*self.root, *day)) as directory:
                info = os.stat(name, dir_fd=directory, follow_symlinks=False)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise ValueError
                fd = os.open(name, _IO_FLAGS | os.O_NONBLOCK, dir_fd=directory)
                try:
                    opened = os.fstat(fd)
                    if (not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1
                            or (info.st_dev, info.st_ino) != (opened.st_dev, opened.st_ino)):
                        raise ValueError
                    self._read(fd, opened, thread)
                finally:
                    os.close(fd)
        except (OSError, ValueError):
            if self.identity is not None:
                self._reset_stream()

    def _read(self, fd, info, thread):
        identity = info.st_dev, info.st_ino
        stamp = info.st_size, info.st_mtime_ns, info.st_ctime_ns
        rewritten = (self.file_stamp is not None and stamp[0] == self.file_stamp[0]
                     and stamp != self.file_stamp)
        if (identity != self.identity or info.st_size < self.offset
                or rewritten
                or os.pread(fd, len(self.header), self.header_start) != self.header
                or os.pread(fd, len(self.anchor), self.offset - len(self.anchor)) != self.anchor):
            self._reset_stream()
            self.identity = identity
        self.file_stamp = stamp
        budget = min(_READ_BUDGET, info.st_size - self.offset)
        deadline = time.monotonic() + _POLL_SECONDS
        while budget > 0 and time.monotonic() < deadline:
            chunk = os.pread(fd, min(_READ_SIZE, budget), self.offset)
            if not chunk:
                break
            consumed = self._consume(chunk, thread, deadline)
            self.offset += consumed
            budget -= consumed
            self.anchor = (self.anchor + chunk[max(0, consumed - 256):consumed])[-256:]

    def _consume(self, chunk, thread, deadline):
        start = 0
        lines = 0
        while start < len(chunk):
            end = chunk.find(b"\n", start)
            size = (len(chunk) if end < 0 else end) - start
            if not self.dropping and len(self.partial) + size <= _MAX_LINE:
                line = self.partial + chunk[start:start + size]
                if end < 0:
                    self.partial = line
                else:
                    self._line(line, thread, self.offset + start - len(self.partial))
            else:
                if not self.verified:
                    raise ValueError
                self.partial = b""
                self.dropping = end < 0
            if end < 0:
                return len(chunk)
            self.partial = b""
            start = end + 1
            lines += 1
            if lines % 64 == 0 and time.monotonic() >= deadline:
                break
        return start

    def _line(self, line, thread, start):
        if not line.strip():
            return
        entry = _mapping(_decode(line))
        kind = entry.get("type")
        payload = _mapping(entry.get("payload"))
        if not self.verified or kind == "session_meta":
            if kind != "session_meta" or _uuid(payload.get("id")) != thread:
                raise ValueError
            if not self.verified:
                self.header = line + b"\n"
                self.header_start = start
                self.thread = thread
            self.verified = True
        else:
            self.timeline.feed(kind, payload, entry.get("timestamp"))
