import io
import json
import os
from pathlib import Path
import re
import tempfile
import tomllib
import unittest
from unittest.mock import Mock, patch
import uuid

from codex_history import __version__, launch
from codex_history.events import Event, Timeline
from codex_history.session import Reader, title_pin
from codex_history.sidebar import Keys, Screen, Sidebar, _poll, demo


def entry(kind, **payload):
    return json.dumps({"timestamp": "1970-01-02T00:00:01Z", "type": kind, "payload": payload}) + "\n"


def event(kind, **payload):
    return entry("event_msg", type=kind, **payload)


def thread_id(number):
    return str(uuid.UUID(int=(86400000 << 80) | (7 << 76) | (2 << 62) | number))


class ReaderTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.day = self.root / "1970" / "01" / "02"
        self.day.mkdir(parents=True)
        self.thread = thread_id(1)
        self.path = self.path_for(self.thread)
        self.reader = Reader(self.root)
        self.addCleanup(self.reader.close)

    def path_for(self, thread, time="00-00-00"):
        return self.day / f"rollout-1970-01-02T{time}-{thread}.jsonl"

    def read(self, title=None):
        return self.reader.snapshot(self.thread if title is None else title)[1]

    def test_only_opens_exact_active_thread(self):
        other = thread_id(0x10000000)
        self.path_for(other).write_text(entry("session_meta", id=other) + event("error"))
        self.path.write_text(entry("session_meta", id=self.thread) + event("turn_started"))
        with patch("codex_history.session.os.open", wraps=os.open) as open_file:
            self.assertEqual(self.read(), (Event(1, "00:00:01", "turn", "Turn started"),))
            opened = [call.args[0] for call in open_file.call_args_list if call.args[0].endswith(".jsonl")]
        self.assertEqual(opened, [self.path.name])

    def test_valid_title_and_unique_prefix(self):
        self.path.write_text(entry("session_meta", id=self.thread) + event("turn_started"))
        prefix = self.thread[:29] + "..."
        self.assertEqual(title_pin(prefix), self.thread[:29])
        self.assertTrue(self.read(prefix))
        self.assertFalse(title_pin(self.thread + " other"))
        collision = thread_id(2)
        self.path_for(collision).write_text(entry("session_meta", id=collision) + event("error"))
        self.assertFalse(self.read(prefix))
        self.path.unlink()
        self.assertFalse(self.read(prefix))
        self.assertEqual(self.read(collision)[0].label, "Session error")
        self.assertFalse(self.read(""))

    def test_duplicate_full_id_fails_closed(self):
        self.path.write_text(entry("session_meta", id=self.thread) + event("turn_started"))
        self.path_for(self.thread, "00-00-01").write_text(entry("session_meta", id=self.thread))
        self.assertFalse(self.read())

    def test_non_v7_title(self):
        thread = str(uuid.UUID(int=(4 << 76) | (2 << 62)))
        self.path_for(thread).write_text(entry("session_meta", id=thread) + event("turn_started"))
        self.assertEqual(self.read(thread)[0].label, "Turn started")

    def test_rejects_mismatched_metadata_and_links(self):
        target = self.day / "unrelated.jsonl"
        target.write_text(entry("session_meta", id=self.thread) + event("error"))
        self.path.symlink_to(target)
        self.assertFalse(self.read())
        self.path.unlink()
        os.link(target, self.path)
        self.assertFalse(self.read())
        self.path.unlink()
        self.path.write_text(entry("session_meta", id=thread_id(2)) + event("error"))
        self.assertFalse(self.read())
        self.path.write_text(entry("session_meta", id=self.thread) + event("turn_started"))
        self.assertEqual(self.read()[0].label, "Turn started")

    def test_invalid_metadata_later_clears_previous_events(self):
        self.path.write_text(entry("session_meta", id=self.thread) + event("turn_started"))
        self.assertTrue(self.read())
        with self.path.open("a") as stream:
            stream.write(entry("session_meta", id=thread_id(2)) + event("error"))
        self.assertFalse(self.read())
        self.assertFalse(self.reader.ready)

    def test_incremental_append_replace_and_truncate(self):
        start = entry("session_meta", id=self.thread)
        second = event("turn_completed")
        self.path.write_text(start + event("turn_started") + second[:-1])
        self.assertEqual([row.label for row in self.read()], ["Turn started"])
        with self.path.open("a") as stream:
            stream.write("\n")
        self.assertEqual([row.label for row in self.read()], ["Turn started", "Turn completed"])
        self.path.write_text(start + event("error"))
        self.assertEqual([row.label for row in self.read()], ["Session error"])
        replacement = self.day / "replacement"
        replacement.write_text(start + event("review_started"))
        replacement.replace(self.path)
        self.assertEqual([row.label for row in self.read()], ["Review"])

    def test_incremental_header_verification_after_large_metadata(self):
        start = entry("session_meta", padding="x" * 1000, id=self.thread)
        self.path.write_text(start + event("turn_started"))
        with patch("codex_history.session._READ_SIZE", 128):
            self.assertEqual(self.read()[0].label, "Turn started")
        with self.path.open("r+") as stream:
            stream.seek(0)
            stream.write(start.replace(self.thread, thread_id(2)))
            stream.seek(0, os.SEEK_END)
            stream.write(event("error"))
        self.assertFalse(self.read())

    def test_title_change_mid_poll_clears_rows(self):
        self.path.write_text(entry("session_meta", id=self.thread) + event("turn_started"))
        tmux = Mock()
        tmux.call.side_effect = [self.thread, thread_id(2)]
        self.assertFalse(_poll(self.reader, tmux, "%0")[1])
        self.assertFalse(self.reader.ready)


class EventTests(unittest.TestCase):
    def test_only_fixed_labels_and_clock_times(self):
        timeline = Timeline(16)
        sample = "SYNTHETIC_\x1b[31mPAYLOAD"
        timeline.feed("event_msg", {"type": "user_message", "message": sample}, sample)
        timeline.feed("response_item", {"type": "function_call", "name": "exec_command",
                                        "call_id": "sample", "arguments": sample}, "1970-01-02T00:00:03Z")
        timeline.feed("event_msg", {"type": "exec_command_end", "call_id": "sample", "exit_code": 1,
                                    "command": [sample], "output": sample}, None)
        timeline.feed("response_item", {"type": "custom_tool_call", "name": sample, "input": sample}, None)
        timeline.feed("event_msg", {"type": "stream_error", "message": sample}, None)
        timeline.feed("event_msg", {"type": {"malformed": True}}, None)
        self.assertEqual([(row.label, row.time) for row in timeline.rows], [
            ("User message", ""), ("Command", "00:00:03"), ("Tool failed", ""),
            ("Tool call", ""), ("Session error", ""),
        ])

    def test_keeps_bounded_events(self):
        timeline = Timeline(4)
        for index in range(10):
            timeline.feed("event_msg", {"type": "error", "id": str(index)}, None)
        self.assertEqual([row.number for row in timeline.rows], [7, 8, 9, 10])
        self.assertEqual(len(timeline.seen), 4)


class SidebarTests(unittest.TestCase):
    def test_event_count_and_marks_match_the_filter_and_fit(self):
        side = Sidebar()
        side.update(1, (
            Event(1, "10:00:00", "turn", "Turn started"),
            Event(2, "10:00:01", "input", "Input needed"),
            Event(3, "10:00:02", "error", "Session error"),
        ))
        frame = side.render(36, 7, styled=True)
        self.assertIn("\x1b[38;5;81m3 events", frame[0])
        self.assertIn("──", frame[1])
        self.assertIn("\x1b[38;5;203m!\x1b[0m Session error", frame[2])
        self.assertIn("\x1b[38;5;221m?\x1b[0m Input needed", frame[3])
        for width in (1, 13, 23, 36):
            styled = side.render(width, 7, styled=True)
            plain = [re.sub(r"\x1b\[[0-9;]*m", "", line) for line in styled]
            self.assertEqual(plain, side.render(width, 7))
            self.assertTrue(all(len(line) <= width for line in plain))
        side.key("next", 4)
        self.assertIn("1 event", side.render(36, 7)[0])

    def test_history_and_waiting_status_are_static(self):
        side, screen = Sidebar(), Screen()
        for ready, label in ((False, "Waiting for active thread"), (True, "No matching events")):
            frame = side.render(36, 6, ready=ready, styled=True)
            self.assertEqual(frame[2], label)
            self.assertTrue(screen.draw(frame, 36, 6))
            self.assertEqual(screen.draw(side.render(36, 6, ready=ready, styled=True), 36, 6), "")

    def test_scroll_and_filter_newest_first(self):
        sidebar = Sidebar()
        sidebar.update(1, tuple(Event(i, f"00:00:{i:02}", "turn" if i % 2 else "tool",
                                      "Turn started" if i % 2 else "Command") for i in range(1, 10)))
        self.assertIn("00:00:09", sidebar.render(40, 6)[2])
        sidebar.key("wheel-down", 3)
        self.assertIn("00:00:06", sidebar.render(40, 6)[2])
        sidebar.key("wheel-up", 3)
        self.assertIn("00:00:09", sidebar.render(40, 6)[2])
        sidebar.key("next", 3)
        self.assertIn("< Turns >", sidebar.render(40, 6)[1])
        sidebar.key("end", 3)
        self.assertIn("00:00:05", sidebar.render(40, 6)[2])
        self.assertNotIn("Command", "\n".join(sidebar.render(40, 6)))

    def test_scroll_anchor_and_thread_change(self):
        sidebar = Sidebar()
        rows = tuple(Event(i, f"00:00:{i:02}", "turn", "Turn started") for i in range(1, 10))
        sidebar.update(1, rows)
        sidebar.key("pagedown", 3)
        sidebar.render(40, 6)
        sidebar.update(1, rows + (Event(10, "00:00:10", "turn", "Turn completed"),))
        self.assertIn("00:00:06", sidebar.render(40, 6)[2])
        sidebar.update(2, rows)
        self.assertIn("00:00:09", sidebar.render(40, 6)[2])

    def test_split_keys_mouse_and_bracketed_paste(self):
        keys = Keys()
        self.assertEqual(keys.feed(b"\x1b[<65;", 1), [])
        self.assertEqual(keys.feed(b"2;4M\x1b[D", 1.01), ["wheel-down", "previous"])
        self.assertEqual(keys.feed(b"\x1b[200~jjjj\x1b[201~\t", 2), ["next"])
        self.assertEqual(keys.feed(b"\x1b", 3), [])
        self.assertEqual(keys.feed(b"", 3.1), ["escape"])

    def test_demo_is_deterministic_and_narrow_view_fits(self):
        self.assertEqual(demo(), demo())
        self.assertIn("Turn completed", demo())
        side = Sidebar()
        self.assertTrue(all(len(line) <= 8 for line in side.render(8, 4, ready=False)))


class LaunchTests(unittest.TestCase):
    def test_resume_and_literal_argument_forwarding(self):
        args = ["resume", "--last", "A literal $(example); question?"]
        self.assertTrue(launch.interactive_arguments(args))
        self.assertFalse(launch.interactive_arguments(["exec", "example"]))
        self.assertEqual(launch.native_command("codex", args), ["codex", "-c", launch.TITLE, *args])
        configured = ["-c", 'tui.terminal_title=["spinner"]', "resume", "--all"]
        self.assertEqual(launch.native_command("codex", configured), ["codex", *configured])

    def test_noninteractive_resume_passes_through_without_tmux(self):
        args = ["resume", "--last", "Sample prompt"]
        binary = os.path.abspath("codex")
        with (patch("shutil.which", side_effect=[binary, None]) as which,
              patch("sys.stdin.isatty", return_value=False),
              patch("os.execv", side_effect=OSError) as execute,
              patch("sys.stderr", new=io.StringIO())):
            self.assertEqual(launch.main(args), 126)
        execute.assert_called_once_with(binary, [binary, *args])
        self.assertEqual([call.args for call in which.call_args_list], [("codex",), ("codex-history",)])

    def test_private_socket_and_tmux_bindings(self):
        tmux = launch.Tmux("tmux", Path("private"))
        self.assertEqual(tmux.command, ["tmux", "-S", "private/tm", "-f", "/dev/null"])
        tmux.call = Mock(side_effect=lambda *args, **kw: {
            "new-session": "%0", "split-window": "%1",
        }.get(args[0], ""))
        launch.configure(tmux, os.terminal_size((100, 25)))
        calls = [call.args for call in tmux.call.call_args_list]
        self.assertIn(("set-option", "-g", "mouse", "on"), calls)
        bindings = {call[2]: call[3:] for call in calls if call[0] == "bind-key"}
        self.assertIn("F6", bindings)
        self.assertIn("F9", bindings)
        self.assertIn("Escape", bindings)
        self.assertNotIn("run-shell", " ".join(" ".join(call) for call in calls))

    def test_public_entrypoints_offline(self):
        spec = Path(__file__).resolve().parents[1] / "pyproject.toml"
        with spec.open("rb") as stream:
            project = tomllib.load(stream)["project"]
        self.assertEqual(project["scripts"], {"codex-history": "codex_history.launch:main"})
        self.assertEqual(project["version"], __version__)
        with (patch("shutil.which", side_effect=AssertionError("offline command looked on PATH")),
              patch("sys.stdout", new=io.StringIO()) as output):
            for args in (["--demo"], ["--help"], ["--version"]):
                self.assertEqual(launch.main(args), 0)
        self.assertIn(f"codex-history {__version__}", output.getvalue())


if __name__ == "__main__":
    unittest.main()
