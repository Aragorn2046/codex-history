"""Convert rollout records to fixed labels and clock times."""

from collections import OrderedDict, deque
from dataclasses import dataclass
from datetime import datetime
import re


FILTERS = (
    ("", "All"), ("turn", "Turns"), ("message", "Messages"),
    ("tool", "Tools"), ("input", "Input"), ("review", "Reviews"), ("error", "Errors"),
)
EVENTS = {
    "task_started": ("turn", "Turn started"),
    "turn_started": ("turn", "Turn started"),
    "task_complete": ("turn", "Turn completed"),
    "turn_completed": ("turn", "Turn completed"),
    "turn_aborted": ("turn", "Turn interrupted"),
    "user_message": ("message", "User message"),
    "request_user_input": ("input", "Input needed"),
    "request_user_input_async": ("input", "Input needed"),
    "entered_review_mode": ("review", "Review"),
    "review_started": ("review", "Review"),
    "error": ("error", "Session error"),
    "stream_error": ("error", "Session error"),
    "plan_update": ("tool", "Plan update"),
}
ITEMS = {
    "command_execution": "Command", "file_change": "File change",
    "mcp_tool_call": "MCP tool", "collab_agent_tool_call": "Agent tool",
    "web_search": "Search", "plan": "Plan update",
}
NATIVE_TOOLS = {
    "exec_command": "Command", "shell": "Command", "shell_command": "Command",
    "write_stdin": "Command", "apply_patch": "File change", "update_plan": "Plan update",
    "review": "Review", "web_search": "Search", "spawn_agent": "Agent tool",
    "wait_agent": "Agent tool", "send_input": "Agent tool", "close_agent": "Agent tool",
    "resume_agent": "Agent tool",
}
TOOL_ENDS = {
    "exec_command_end": "Command", "patch_apply_end": "File change",
    "mcp_tool_call_end": "MCP tool", "web_search_end": "Search",
}
FINAL = ("message", "Final answer")
USER = EVENTS["user_message"]


@dataclass(frozen=True)
class Event:
    number: int
    time: str
    kind: str
    label: str


def _key(value):
    if not isinstance(value, str) or len(value) > 160:
        return ""
    return re.sub(r"(?<=[a-z])(?=[A-Z])", "_", value).lower()


def _mapping(value):
    return value if isinstance(value, dict) else {}


def _tool_name(payload):
    name = _key(payload.get("name") or payload.get("tool"))
    return name, re.split(r"__|[./]", name)[-1]


def _outcome(payload, label):
    status = _key(payload.get("status"))
    code = payload.get("exit_code")
    if status in {"denied", "declined", "rejected", "permission_denied"}:
        return "error", "Tool denied"
    if (status in {"failed", "error", "errored"} or payload.get("is_error") is True
            or payload.get("isError") is True or (type(code) is int and code != 0)):
        return "error", "Tool failed"
    if label == "File change" and (status in {"completed", "succeeded", "success", "applied"}
                                    or payload.get("success") is True):
        return "tool", "Files changed"
    return None


class Timeline:
    def __init__(self, limit):
        self.rows = deque(maxlen=limit)
        self.number = 0
        self.seen = OrderedDict()
        self.previous = None
        self.limit = limit

    def _add(self, event, timestamp, payload, source):
        if event is None:
            return
        kind, label = event
        identifier = payload.get("turn_id") if kind == "turn" else payload.get("call_id") or payload.get("id")
        if isinstance(identifier, str) and 0 < len(identifier) <= 160:
            key = event, identifier
            if key in self.seen:
                self.seen.move_to_end(key)
                return
            self.seen[key] = None
            if len(self.seen) > self.limit:
                self.seen.popitem(last=False)
        if kind == "message" and self.previous and self.previous[0] == event and self.previous[1] != source:
            self.previous = None
            return
        self.previous = event, source
        try:
            when = (datetime.fromisoformat(timestamp).strftime("%H:%M:%S")
                    if isinstance(timestamp, str) and len(timestamp) <= 64 else "")
        except ValueError:
            when = ""
        self.number += 1
        self.rows.append(Event(self.number, when, kind, label))

    def feed(self, source, payload, timestamp):
        kind = _key(payload.get("type"))
        if source == "event_msg":
            if kind == "item_completed":
                self.feed("item", _mapping(payload.get("item")), timestamp)
            elif kind in TOOL_ENDS:
                self._tool(payload, timestamp, source, TOOL_ENDS[kind], completed=True)
            elif kind == "agent_message" and _key(payload.get("phase")) == "final_answer":
                self._add(FINAL, timestamp, payload, source)
            else:
                self._add(EVENTS.get(kind), timestamp, payload, source)
        elif source == "item":
            if kind == "user_message":
                self._add(USER, timestamp, payload, source)
            elif kind == "agent_message" and _key(payload.get("phase")) == "final_answer":
                self._add(FINAL, timestamp, payload, source)
            elif label := ITEMS.get(kind):
                self._tool(payload, timestamp, source, label, completed=True)
        elif source == "response_item":
            if kind == "message":
                if payload.get("role") == "user":
                    self._add(USER, timestamp, payload, source)
                elif payload.get("role") == "assistant" and _key(payload.get("phase")) == "final_answer":
                    self._add(FINAL, timestamp, payload, source)
            elif kind in {"function_call", "custom_tool_call"}:
                original, name = _tool_name(payload)
                label = NATIVE_TOOLS.get(name, "MCP tool" if original.startswith("mcp__") else "Tool call")
                self._tool(payload, timestamp, source, label)
            elif kind in {"function_call_output", "custom_tool_call_output"}:
                self._add(_outcome(payload, ""), timestamp, payload, source)

    def _tool(self, payload, timestamp, source, label, *, completed=False):
        _, name = _tool_name(payload)
        if name in {"request_user_input", "request_user_input_async"}:
            event = "input", "Input needed"
        else:
            label = NATIVE_TOOLS.get(name, label)
            event = ("review" if label == "Review" else "tool"), label
        self._add(event, timestamp, payload, source)
        if completed:
            self._add(_outcome(payload, label), timestamp, payload, source)
