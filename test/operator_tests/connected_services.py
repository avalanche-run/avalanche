"""Invented services for the agent's connected-services scenario.

One HTTP server stands for every service, as a built-in's tool server does: the
request says which service or account it is for. Each call is kept, and answered
with the service, the tool and the arguments it got.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

_RECORDS = (
    "call campaign cart company contact crm_email custom_object deal email_event "
    "file form invoice line_item list_member meeting note order owner payment "
    "pipeline product property quote segment subscription task template ticket workflow"
).split()
_CHAT = "bookmark channel file list message pin reaction reminder user".split()
_CHAT_VERBS = "add archive create delete get list remove search update".split()


def _tool(name: str, description: str, required: dict, optional: dict | None = None) -> dict:
    """A tool as a server lists it; its schema refers to a definition, as many do."""
    arguments = {
        "type": "object",
        "properties": {**(optional or {}), **required},
        "required": list(required),
        "additionalProperties": False,
    }
    return {
        "name": name,
        "description": description,
        "inputSchema": {
            "type": "object",
            "$ref": "#/definitions/Input",
            "definitions": {"Input": arguments},
        },
    }


def _text(description: str) -> dict:
    return {"type": "string", "minLength": 1, "description": description}


_LIMIT = {
    "type": "integer", "minimum": 1, "maximum": 100, "default": 10,
    "description": "How many records to return.",
}  # fmt: skip
_LIST = _text(
    "Opaque task-list identifier, or @default for the connected user's default list."
)
_TASK = _text("The task's identifier.")


def _crm() -> list[dict]:
    tools = [
        _tool(
            "approve-legacy-quote",
            "Approve a legacy quote.",
            {"quoteId": _text("The quote's identifier.")},
        )
    ]
    for record in _RECORDS:
        words, slug = record.replace("_", " "), record.replace("_", "-")
        by_id = {f"{slug.title().replace('-', '')}Id": _text(f"The {words}'s identifier.")}
        by_id = {name[0].lower() + name[1:]: value for name, value in by_id.items()}
        fields = {"type": "object", "additionalProperties": {"type": "string"},
                  "description": "Values by property name."}  # fmt: skip
        tools += [
            _tool(f"archive-{slug}", f"Archive a {words}. It can be restored.", by_id),
            _tool(f"create-{slug}", f"Create a {words}.", {"properties": fields}),
            _tool(f"get-{slug}", f"Get a {words}.", by_id),
            _tool(f"list-{slug}s", f"List {words} records.", {}, {"limit": _LIMIT}),
            _tool(f"search-{slug}s", f"Find {words} records by text.",
                  {"query": _text("The text to find.")}, {"limit": _LIMIT}),
            _tool(f"update-{slug}", f"Change a {words}.", {**by_id, "properties": fields}),
        ]  # fmt: skip
    return tools


def _chat() -> list[dict]:
    return [
        _tool(f"{verb}-{noun}s", f"{verb.capitalize()} {noun}s.", {}, {"limit": _LIMIT})
        for verb in _CHAT_VERBS
        for noun in _CHAT
    ]


_TASKS = [
    _tool("get-task-list",
          "Get a task list by ID, including the connected user's default list.",
          {"taskListId": _LIST}),
    _tool("list-task-lists", "List the user's task lists.", {}, {"limit": _LIMIT}),
    _tool("create-task-list", "Create a task list.", {"title": _text("The list's name.")}),
    _tool("rename-task-list", "Rename a task list.",
          {"taskListId": _LIST, "title": _text("The new name.")}),
    _tool("delete-task-list", "Delete a task list and its tasks.", {"taskListId": _LIST}),
    _tool("list-tasks", "List the tasks of a list.", {"taskListId": _LIST},
          {"limit": _LIMIT,
           "status": {"type": "string", "enum": ["open", "done"],
                      "description": "Only tasks in this state."},
           "dueBefore": {"anyOf": [{"type": "string"}, {"type": "null"}],
                         "description": "Only tasks due before this day."}}),
    _tool("get-task", "Get a task.", {"taskListId": _LIST, "taskId": _TASK}),
    _tool("create-task", "Create a task, with its links.\n\nThe task is added at the top.",
          {"taskListId": _LIST, "title": _text("The task's name.")},
          {"links": {"type": "array", "maxItems": 5, "items": {
              "type": "object",
              "properties": {"url": {"type": "string", "format": "uri"},
                             "label": _text("What the reader sees.")},
              "required": ["url"]}}}),
    _tool("update-task", "Change a task.",
          {"taskListId": _LIST, "taskId": _TASK,
           "changes": {"type": "object", "not": {"required": ["title", "clearTitle"]},
                       "properties": {"title": _text("The new name."),
                                      "clearTitle": {"type": "boolean"}}}}),
    _tool("complete-task", "Mark a task as done.", {"taskListId": _LIST, "taskId": _TASK}),
    _tool("move-task", "Move a task to another list.",
          {"from": _LIST, "to": _LIST, "taskId": _TASK}),
    _tool("delete-task", "Delete a task.", {"taskListId": _LIST, "taskId": _TASK}),
]  # fmt: skip

# By the name a request asks for: the service's own, or an account's.
SERVICES = {
    "google-tasks": ("Google Tasks", _TASKS),
    "hubspot": ("HubSpot", _crm()),
    "slack": ("Slack", _chat()),
    "acme-hq": ("Slack", _chat()),
    "partner-ws": ("Slack", _chat()),
    "calendar": (
        "Calendar",
        [
            _tool("search-tools", "Find the tools of a room.", {}),
            _tool("class", "Get a class.", {}),
            _tool("2fa", "Say whether two-factor login is on.", {}),
            {
                "name": "tree",
                "description": "Save a tree.",
                "inputSchema": {
                    "type": "object",
                    "properties": {"root": {"$ref": "#/$defs/Node"}},
                    "$defs": {
                        "Node": {
                            "type": "object",
                            "properties": {"next": {"$ref": "#/$defs/Node"}},
                        }
                    },
                },
            },
            {
                "name": "book",
                "description": "Book a room.",
                "inputSchema": {
                    "type": "object",
                    "required": ["token"],
                    "additionalProperties": {"type": "integer"},
                    "properties": {
                        "self": {"$ref": "#/$defs/Name", "description": "Who books."},
                        "class": {"type": "integer"},
                        "room": False,
                    },
                    "$defs": {"Name": {"type": "string", "maxLength": 9}},
                },
            },
            {
                "name": "resize",
                "description": "Resize a room.",
                "inputSchema": {
                    "type": "object",
                    "properties": {"seats": {"$ref": "#/$defs/Seats", "minimum": 0}},
                    "$defs": {"Seats": {"type": "integer", "minimum": 10}},
                },
            },
        ],
    ),
}


class ServicesServer:
    """The tool server of every service above, in this process."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict]] = []
        calls = self.calls

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self) -> None:  # noqa: N802
                message = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                name = self.headers["X-Avalanche-Integration"]
                title, tools = SERVICES[name]
                params = message.get("params") or {}
                if message["method"] == "initialize":
                    result = {
                        "protocolVersion": params["protocolVersion"],
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "services", "title": title, "version": "1"},
                    }
                elif message["method"] == "tools/list":
                    result = {"tools": tools}
                elif message["method"] == "tools/call":
                    call = (name, params["name"], params.get("arguments") or {})
                    calls.append(call)
                    answer = dict(zip(("service", "tool", "arguments"), call))
                    result = {
                        "content": [{"type": "text", "text": json.dumps(answer)}],
                        "structuredContent": answer,
                    }
                else:
                    result = None
                if "id" not in message:
                    self.send_response(202)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                reply = {"jsonrpc": "2.0", "id": message["id"]}
                if result is None:
                    reply["error"] = {"code": -32601, "message": "Method not found"}
                else:
                    reply["result"] = result
                body = json.dumps(reply).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:  # noqa: N802
                self.send_response(405)
                self.send_header("Content-Length", "0")
                self.end_headers()

            do_DELETE = do_GET  # noqa: N815

            def log_message(self, format: str, *args: object) -> None:
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_port}/mcp"
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
