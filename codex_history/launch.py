"""Launch Codex in a private tmux window when using its interactive TUI."""

import json
import os
from pathlib import Path
import re
import select
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from codex_history import __version__

SESSION = "history"
SCRIPT = Path(__file__).resolve()
PANE = re.compile(r"%[0-9]+\Z")
TITLE = 'tui.terminal_title=["session-id"]'
VALUE_OPTIONS = {
    "-a", "--ask-for-approval", "-C", "--cd", "-c", "--config",
    "-i", "--image", "-m", "--model", "-p", "--profile", "-s", "--sandbox",
    "--add-dir", "--enable", "--disable", "--local-provider",
}
SWITCHES = {
    "--oss", "--search", "--no-alt-screen", "--ephemeral",
}
NATIVE_COMMANDS = {
    "exec", "e", "review", "login", "logout", "mcp", "mcp-server", "app-server",
    "app", "completion", "sandbox", "debug", "apply", "a", "cloud", "features",
    "fork", "help", "desktop", "remote", "plugin", "serve", "doctor", "update",
    "responses-api-proxy", "stdio-to-uds", "exec-server",
}
HELP = """usage: codex-history [CODEX OPTIONS] [PROMPT]
       codex-history [CODEX OPTIONS] resume [SESSION_ID] [PROMPT]
       codex-history --help | --version | --demo

Open a read-only timeline beside the Codex CLI.
F6 focuses the timeline, F9 toggles it, and Esc returns to Codex.
Use arrows, Page Up/Down, j/k, or the mouse wheel to scroll.
Use Left/Right or Tab to filter by event type. Home returns to the newest event.
Set CODEX_DECK_MOTION=0 to disable the waiting animation.
Noninteractive commands run directly in Codex.
"""


def interactive_arguments(args):
    """Recognize the native interactive commands without consuming their arguments."""
    pending = iter(args)
    command = None
    for argument in pending:
        if argument == "--":
            break
        if argument.startswith("-") and argument != "-":
            option, equals, _ = argument.partition("=")
            if option in VALUE_OPTIONS:
                if not equals and next(pending, None) is None:
                    return False
            elif argument[:2] in {"-a", "-C", "-c", "-i", "-m", "-p", "-s"} and not argument.startswith("--"):
                continue
            elif option not in SWITCHES and (command != "resume" or option not in {"--last", "--all"}):
                return False
        elif command is None:
            if argument in NATIVE_COMMANDS:
                return False
            command = "resume" if argument == "resume" else "prompt"
        elif command != "resume":
            # The root command accepts a single positional prompt.
            return False
    return True


def native_command(binary, args):
    settings = set()
    index = 0
    while index < len(args):
        arg = args[index]
        index += 1
        if arg == "--":
            break
        if arg in {"-c", "--config"} and index < len(args):
            setting = args[index]
            index += 1
        elif arg.startswith("--config="):
            setting = arg[len("--config="):]
        elif arg.startswith("-c") and not arg.startswith("--"):
            setting = arg[2:].removeprefix("=")
        else:
            continue
        key = setting.partition("=")[0]
        settings.add("".join(key.replace('"', "").replace("'", "").split()))
    title = [] if settings & {"tui", "tui.terminal_title"} else ["-c", TITLE]
    return [binary, *title, *args]


class Tmux:
    def __init__(self, binary, directory):
        self.binary = binary
        self.directory = Path(directory)
        self.command = [binary, "-S", str(self.directory / "tm"), "-f", "/dev/null"]
        self.env = os.environ.copy()
        self.env.pop("TMUX", None)
        self.env.pop("TMUX_PANE", None)

    def call(self, *args, start=False):
        command = self.command if start else [*self.command, "-N"]
        return subprocess.check_output(
            [*command, *args], stderr=subprocess.DEVNULL, env=self.env,
            encoding="utf-8", errors="replace", timeout=3,
        ).removesuffix("\n")

    def helper_args(self, action, *args):
        return [sys.executable, "-B", str(SCRIPT), action, self.binary, str(self.directory), *args]


def configure(tmux, size):
    main = tmux.call(
        "new-session", "-dP", "-F", "#{pane_id}", "-s", SESSION,
        "-x", str(max(8, size.columns)), "-y", str(max(2, size.lines)),
        "--", *tmux.helper_args("pane"), start=True,
    )
    if not PANE.fullmatch(main):
        raise ValueError("invalid Codex pane")
    for key, value in {
        "status": "off", "prefix": "None", "prefix2": "None", "mouse": "on",
        "set-titles": "off",
    }.items():
        tmux.call("set-option", "-g", key, value)
    for key, value in {
        "escape-time": "50", "extended-keys": "always", "extended-keys-format": "csi-u",
    }.items():
        tmux.call("set-option", "-s", key, value)
    side = tmux.call(
        "split-window", "-dhP", "-l", "40%", "-t", main, "-F", "#{pane_id}", "--",
        *tmux.helper_args("sidebar", main),
    )
    if not PANE.fullmatch(side):
        raise ValueError("invalid timeline pane")

    # The bindings use tmux commands and validated pane IDs.
    select_main = f"select-pane -t {main}"
    select_side = f"select-pane -t {side}"
    zoom = f"resize-pane -Z -t {main}"
    zoomed = "#{window_zoomed_flag}"
    tmux.call("bind-key", "-n", "F6", "if-shell", "-F", "-t", main, zoomed,
              f"{zoom} ; {select_side}", select_side)
    tmux.call("bind-key", "-n", "F9", "if-shell", "-F", "-t", main, zoomed,
              zoom, f"{select_main} ; {zoom}")
    tmux.call("bind-key", "-n", "Escape", "if-shell", "-F",
              f"#{{==:#{{pane_id}},{side}}}", select_main, f"send-keys -t {main} Escape")
    # Codex expects CSI-u for Shift+Enter.
    tmux.call("bind-key", "-n", "S-Enter", "if-shell", "-F", f"#{{==:#{{pane_id}},{main}}}",
              f"send-keys -t {main} -H 1b 5b 31 33 3b 32 75")
    tmux.call("set-hook", "-g", "pane-exited",
              f'if-shell -F "#{{==:#{{hook_pane}},{main}}}" kill-server')


def run_pane(tmux):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as channel:
        channel.connect(str(tmux.directory / "argv"))
        # A newline commits the launch. The tmux command line carries no prompt.
        with channel.makefile("rb") as source:
            request = source.readline()
        if not request.endswith(b"\n"):
            return 1
        command, cwd = json.loads(request)
        try:
            child = subprocess.Popen(command, cwd=cwd)
        except OSError:
            print("codex-history: could not start Codex.", file=sys.stderr)
            status = 127
        else:
            while (status := child.poll()) is None:
                if select.select([channel], [], [], 0.2)[0] and not channel.recv(1):
                    # Closing this pane hangs up Codex's foreground process group.
                    return 1
        channel.sendall(str(status).encode("ascii") + b"\n")
    return 0


class Interrupted(BaseException):
    def __init__(self, number):
        self.number = number


def _interrupt(number, _frame):
    raise Interrupted(number)


def wait_status(channel, client):
    status = bytearray()
    channel.settimeout(0.2)
    while len(status) < 32:
        try:
            chunk = channel.recv(32)
        except TimeoutError:
            if client.poll() is not None:
                return 1
            continue
        if not chunk:
            break
        status.extend(chunk)
        if b"\n" in status:
            try:
                code = int(status)
            except ValueError:
                return 1
            return code if code >= 0 else 128 - code
    return 1


def serve(tmux, size, command):
    client = None
    committed = False
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(str(tmux.directory / "argv"))
            listener.listen(1)
            listener.settimeout(3)
            configure(tmux, size)
            channel, _ = listener.accept()
            with channel:
                client = subprocess.Popen(
                    [*tmux.command, "-N", "attach-session", "-E", "-t", SESSION], env=tmux.env,
                )
                deadline = time.monotonic() + 3
                while not tmux.call("list-clients", "-t", SESSION, "-F", "#{client_pid}"):
                    if client.poll() is not None or time.monotonic() >= deadline:
                        return None
                    time.sleep(0.03)
                tmux.call("set-option", "-s", "exit-unattached", "on")
                payload = json.dumps([command, os.getcwd()]).encode() + b"\n"
                channel.settimeout(3)
                committed = True
                channel.sendall(payload)
                return wait_status(channel, client)
    except (OSError, ValueError, subprocess.SubprocessError):
        return 1 if committed else None
    finally:
        try:
            tmux.call("kill-server")
        except (OSError, subprocess.SubprocessError):
            pass
        if client is not None:
            try:
                client.wait(timeout=2)
            except subprocess.TimeoutExpired:
                client.terminate()
                try:
                    client.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    client.kill()
                    client.wait()


def _same_file(path, other):
    try:
        return bool(other) and os.path.samefile(path, other)
    except OSError:
        return False


def main(args=None):
    args = list(sys.argv[1:] if args is None else args)
    if args in (["--help"], ["-h"]):
        print(HELP, end="")
        return 0
    if args in (["--version"], ["-V"]):
        print(f"codex-history {__version__}")
        return 0
    if args == ["--demo"]:
        from .sidebar import demo
        print(demo())
        return 0
    if args[:1] == ["--demo"]:
        print("codex-history: use --demo by itself.", file=sys.stderr)
        return 2
    binary = shutil.which("codex")
    if binary is None:
        print("codex-history: install the Codex CLI and put 'codex' on PATH.", file=sys.stderr)
        return 127
    binary = os.path.abspath(binary)
    if _same_file(binary, sys.argv[0]) or _same_file(binary, shutil.which("codex-history")):
        print("codex-history: 'codex' on PATH must point to the native Codex CLI.", file=sys.stderr)
        return 126
    if not sys.stdin.isatty() or not sys.stdout.isatty() or not interactive_arguments(args):
        try:
            os.execv(binary, [binary, *args])
        except OSError:
            print("codex-history: could not run Codex. Check the executable on PATH.", file=sys.stderr)
            return 126

    tmux = shutil.which("tmux")
    if tmux is None:
        print("codex-history: install modern tmux.", file=sys.stderr)
        return 127
    handlers = {}
    try:
        size = os.get_terminal_size(sys.stdout.fileno())
        for sig in (signal.SIGHUP, signal.SIGTERM, signal.SIGINT):
            handlers[sig] = signal.signal(sig, _interrupt)
        for parent in (tempfile.gettempdir(), "/tmp"):
            with tempfile.TemporaryDirectory(prefix="codex-history-", dir=parent) as directory:
                if len(os.fsencode(str(Path(directory) / "argv"))) < 104:
                    status = serve(Tmux(os.path.abspath(tmux), directory), size, native_command(binary, args))
                    break
        else:
            status = None
    except Interrupted as error:
        return 128 + error.number
    except OSError:
        status = None
    finally:
        for sig, previous in handlers.items():
            signal.signal(sig, previous)
    if status is None:
        print("codex-history: could not open the sidebar. Check your tmux version.",
              file=sys.stderr)
        return 1
    return status


def helper(args):
    action, binary, directory, *extra = args
    tmux = Tmux(binary, directory)
    if action == "pane":
        return run_pane(tmux)
    if action == "sidebar":
        from codex_history.sidebar import run
        return run(tmux, *extra)
    return 2


if __name__ == "__main__":
    raise SystemExit(helper(sys.argv[1:]))
