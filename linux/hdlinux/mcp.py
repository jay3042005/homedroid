"""The built-in MCP server (Mcp.kt, McpCore.kt): AI assistants check on and manage the phone over Streamable HTTP
(POST /mcp) or the older SSE transport (GET /mcp/sse). Off by default; clients send their own token, never the
dashboard password; changing tools only with "allow changes"; every call goes to the audit log. Also the dashboard's
agent, a chat with a model of the AI page that runs read-only tools at once and holds changing ones for approval."""
from __future__ import annotations

import json
import os
import queue
import re
import secrets
import socket
import threading
import time
from urllib.parse import urlsplit

from . import device, units
from .diagnostics import redact_all

VERSIONS = ["2025-06-18", "2025-03-26", "2024-11-05"]
PARSE_ERROR, INVALID_REQUEST, METHOD_NOT_FOUND, INVALID_PARAMS, INTERNAL_ERROR = -32700, -32600, -32601, -32602, -32603
MAX_STREAMS, MAX_PENDING, PENDING_S, AUDIT_BYTES = 4, 20, 3600, 512 * 1024
AGENT_ROUNDS, TOOL_OUTPUT = 5, 6000
AGENT_PROMPT = ("You are the assistant of Homedroid, a home server running on a phone with Arch Linux. Use the tools to look things "
                "up instead of guessing, and keep answers short. Tools that change something (restarts, redeploys, wake on LAN) only "
                "run after the user approves them in the dashboard: say what you queued.")
NAME = r"^[A-Za-z0-9._-]{1,64}$"


def negotiate(requested) -> str:
    return requested if requested in VERSIONS else VERSIONS[0]


def new_token() -> str:
    return "hdm_" + secrets.token_hex(32)


def token_matches(given: str | None, expected: str) -> bool:
    import hmac
    return bool(given) and bool(expected) and hmac.compare_digest(given.encode(), expected.encode())


def hidden_path(root: str, rel: str) -> bool:
    """A dot-file or dot-folder in the home location (keys, shell history, .env) stays hidden from assistants."""
    if root != "home":
        return False
    kept: list[str] = []
    for seg in rel.split("/"):
        if seg in ("", "."):
            continue
        if seg == "..":
            if kept:
                kept.pop()
        else:
            kept.append(seg)
    return any(s.startswith(".") for s in kept)


def _schema(props: dict | None = None, required: list[str] | None = None) -> dict:
    return {"type": "object", "properties": props or {}, "required": required or [], "additionalProperties": False}


def _string(desc: str, pattern: str | None = None, max_length: int = 256) -> dict:
    o = {"type": "string", "description": desc, "maxLength": max_length}
    if pattern:
        o["pattern"] = pattern
    return o


def _integer(desc: str, lo: int, hi: int, default: int) -> dict:
    return {"type": "integer", "description": desc, "minimum": lo, "maximum": hi, "default": default}


class Tool:
    def __init__(self, name, title, description, schema, write=False):
        self.name, self.title, self.description, self.schema, self.write = name, title, description, schema, write

    def json(self) -> dict:
        return {"name": self.name, "title": self.title, "description": self.description, "inputSchema": self.schema,
                "annotations": {"title": self.title, "readOnlyHint": not self.write, "destructiveHint": self.write, "openWorldHint": False}}


class ToolError(Exception):
    pass


TOOLS = [
    Tool("get_status", "Phone status", "Battery, temperature, memory, storage, CPU load, uptime and addresses of the Homedroid phone.", _schema()),
    Tool("list_services", "List services", "Every service the supervisor runs, with its state and restart count.", _schema()),
    Tool("get_service_logs", "Service logs", "The last lines a service wrote.",
         _schema({"name": _string("Service name, from list_services", NAME, 64), "lines": _integer("How many lines", 1, 200, 50)}, ["name"])),
    Tool("restart_service", "Restart service", "Restarts one running service.",
         _schema({"name": _string("Service name, from list_services", NAME, 64)}, ["name"]), write=True),
    Tool("list_modules", "List modules", "Built-in modules and catalog apps: installed, enabled and their state.", _schema()),
    Tool("list_deployments", "List deployments", "Git deployments with their state, branch and last commit.", _schema()),
    Tool("redeploy", "Redeploy", "Pulls and rebuilds one deployment.",
         _schema({"id": _string("Deployment id, from list_deployments", "^[a-z0-9-]{1,64}$", 64)}, ["id"]), write=True),
    Tool("list_files", "List files", "Lists a folder in one of the file browser's locations. Without root, lists the locations.",
         _schema({"root": _string("Location id, from list_files without arguments", "^[a-z0-9]{1,40}$", 40),
                  "path": _string('Folder inside the location, like "www"; empty for its top', max_length=1024)})),
    Tool("read_text_file", "Read text file", "Reads the start of a text file in one of the file browser's locations.",
         _schema({"root": _string("Location id, from list_files", "^[a-z0-9]{1,40}$", 40), "path": _string("File inside the location", max_length=1024),
                  "maxBytes": _integer("Most bytes to return", 1, 262144, 65536)}, ["root", "path"])),
    Tool("wake_on_lan", "Wake on LAN", "Wakes a saved Wake on LAN device by its name or id.",
         _schema({"device": _string("Device name or id, as saved in Wake on LAN", max_length=64)}, ["device"]), write=True),
    Tool("network_info", "Network info", "The phone's network interfaces and addresses, and how the dashboard is reachable (Tailscale, Cloudflare Tunnel).", _schema()),
]


def tools(allow_write: bool) -> list[Tool]:
    return [t for t in TOOLS if allow_write or not t.write]


def openai_tools(ts: list[Tool]) -> list[dict]:
    return [{"type": "function", "function": {"name": t.name, "description": t.description + (" Needs the user's approval." if t.write else ""),
                                              "parameters": t.schema}} for t in ts]


def validate(schema: dict, args: dict) -> str | None:
    props = schema.get("properties") or {}
    for k in schema.get("required") or []:
        if args.get(k) is None:
            return f"Missing argument: {k}"
    for k, v in args.items():
        p = props.get(k)
        if p is None:
            if schema.get("additionalProperties", True):
                continue
            return f"Unknown argument: {k}"
        t = p.get("type")
        if t == "string":
            if not isinstance(v, str):
                return f"{k} must be a string"
            if "maxLength" in p and len(v) > p["maxLength"]:
                return f"{k} is too long"
            if "minLength" in p and len(v) < p["minLength"]:
                return f"{k} is too short"
            if "pattern" in p and not re.fullmatch(p["pattern"].lstrip("^").rstrip("$"), v):
                return f"{k} has an invalid format"
        elif t in ("integer", "number"):
            if isinstance(v, bool) or not isinstance(v, (int, float)):
                return f"{k} must be a number"
            if t == "integer" and (isinstance(v, float) and not v.is_integer()):
                return f"{k} must be a whole number"
            if "minimum" in p and v < p["minimum"]:
                return f"{k} must be at least {p['minimum']}"
            if "maximum" in p and v > p["maximum"]:
                return f"{k} must be at most {p['maximum']}"
        elif t == "boolean" and not isinstance(v, bool):
            return f"{k} must be true or false"
        if "enum" in p and v not in p["enum"]:
            return f"{k} must be one of {p['enum']}"
    return None


def summarize(args: dict) -> str:
    o = {k: (v[:80] + "…" if isinstance(v, str) and len(v) > 80 else "…" if isinstance(v, (dict, list)) else v) for k, v in args.items()}
    s = json.dumps(o, separators=(",", ":"))
    return s[:300] + "…" if len(s) > 300 else s


def error(rid, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": message}}


def text_result(text: str, is_error: bool) -> dict:
    return {"content": [{"type": "text", "text": text}], "isError": is_error}


def agent(messages: list, ts: list[Tool], complete, execute, queue_write, rounds: int = AGENT_ROUNDS) -> dict:
    """McpCore.agent: asks the model and runs the tools it calls; changing tools wait for the user."""
    calls, reply = [], None
    for rnd in range(rounds):
        choice = ((complete(messages) or {}).get("choices") or [{}])[0]
        message = choice.get("message") if isinstance(choice, dict) else None
        if not isinstance(message, dict):
            raise RuntimeError("The model sent no answer")
        content = message.get("content") if isinstance(message.get("content"), str) else None
        requested = message.get("tool_calls") or []
        if not requested:
            reply = (content or "").strip()
            break
        messages.append({"role": "assistant", "content": content, "tool_calls": requested})
        for i, c in enumerate(requested):
            if not isinstance(c, dict):
                continue
            cid = c.get("id") or f"call_{rnd}_{i}"
            c["id"] = cid
            fn = c.get("function") or {}
            name = fn.get("name", "")
            record = {"name": name}
            raw = fn.get("arguments")
            try:
                args = raw if isinstance(raw, dict) else json.loads(raw or "{}") if isinstance(raw, str) else {}
                if not isinstance(args, dict):
                    raise ValueError
            except ValueError:
                args = None
            if args is None:
                output = "Error: the arguments aren't valid JSON"
                record["error"] = output
            else:
                record["args"] = args
                try:
                    tool = next((t for t in ts if t.name == name), None)
                    if tool is None:
                        raise ToolError(f"There is no tool called {name}")
                    bad = validate(tool.schema, args)
                    if bad:
                        raise ToolError(bad)
                    if tool.write:
                        pid = queue_write(tool, args)
                        record.update({"pending": True, "id": pid})
                        output = f"Not run yet: this action waits for the user's approval in the dashboard (action {pid}). Tell the user."
                    else:
                        output = execute(tool, args)
                        record["result"] = output[:TOOL_OUTPUT]
                except Exception as e:
                    output = f"Error: {e or type(e).__name__}"
                    record["error"] = output
            calls.append(record)
            messages.append({"role": "tool", "tool_call_id": cid, "content": output[:TOOL_OUTPUT]})
    return {"reply": reply if reply is not None else f"I stopped after {rounds} rounds of tool calls; ask again to continue.", "toolCalls": calls}


class RpcServer:
    """JSON-RPC over the tools (McpCore.Server)."""

    def __init__(self, version: str, tool_list, run, rejected=lambda name, args, why: None):
        self.version, self.tool_list, self.run, self.rejected = version, tool_list, run, rejected

    def handle(self, body: str) -> str | None:
        try:
            parsed = json.loads(body)
        except ValueError:
            return json.dumps(error(None, PARSE_ERROR, "Parse error"))
        if isinstance(parsed, list):
            if not parsed:
                return json.dumps(error(None, INVALID_REQUEST, "Empty batch"))
            replies = [r for r in (self.message(m) for m in parsed) if r is not None]
            return json.dumps(replies) if replies else None
        r = self.message(parsed)
        return json.dumps(r) if r is not None else None

    @staticmethod
    def _id(m):
        v = m.get("id") if isinstance(m, dict) else None
        return v if isinstance(v, (str, int, float)) and not isinstance(v, bool) else None

    def message(self, m) -> dict | None:
        if not isinstance(m, dict) or m.get("jsonrpc") != "2.0":
            return error(self._id(m), INVALID_REQUEST, "Invalid request")
        if "method" not in m:
            return None if ("result" in m or "error" in m) else error(self._id(m), INVALID_REQUEST, "Invalid request")
        method = m.get("method")
        if not isinstance(method, str):
            return error(self._id(m), INVALID_REQUEST, "Invalid request")
        if "id" not in m:
            return None  # a notification
        rid = self._id(m)
        if rid is None:
            return error(None, INVALID_REQUEST, "The id must be a string or a number")
        params = m.get("params")
        params = {} if params is None else params
        if not isinstance(params, dict):
            return error(rid, INVALID_PARAMS, "params must be an object")
        try:
            if method == "initialize":
                return {"jsonrpc": "2.0", "id": rid, "result": {
                    "protocolVersion": negotiate(params.get("protocolVersion")), "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "homedroid", "title": "Homedroid", "version": self.version},
                    "instructions": "Tools to check on and manage a Homedroid home server running on a phone with Arch Linux."}}
            if method == "ping":
                return {"jsonrpc": "2.0", "id": rid, "result": {}}
            if method == "tools/list":
                return {"jsonrpc": "2.0", "id": rid, "result": {"tools": [t.json() for t in self.tool_list()]}}
            if method == "tools/call":
                return self.call(rid, params)
            return error(rid, METHOD_NOT_FOUND, f"Method not found: {method}")
        except Exception:
            return error(rid, INTERNAL_ERROR, "Internal error")

    def call(self, rid, params: dict) -> dict:
        name = params.get("name")
        if not isinstance(name, str):
            return error(rid, INVALID_PARAMS, "Missing tool name")
        args = params.get("arguments")
        args = {} if args is None else args
        if not isinstance(args, dict):
            return error(rid, INVALID_PARAMS, "arguments must be an object")
        tool = next((t for t in self.tool_list() if t.name == name), None)
        if tool is None:
            self.rejected(name[:64], args, "unknown tool")
            return error(rid, INVALID_PARAMS, f"Unknown tool: {name}")
        bad = validate(tool.schema, args)
        if bad:
            self.rejected(name, args, bad)
            return {"jsonrpc": "2.0", "id": rid, "result": text_result(bad, True)}
        try:
            out = text_result(self.run(tool, args), False)
        except ToolError as e:
            out = text_result(str(e) or "Failed", True)
        except Exception as e:
            out = text_result(f"Failed: {e or type(e).__name__}", True)
        return {"jsonrpc": "2.0", "id": rid, "result": out}


class _Capture:
    """Stands in for the request handler when a tool reuses the file browser's own listing."""

    def __init__(self):
        self.status, self.body = 200, None

    def json(self, o, status: int = 200, headers=None):
        self.status, self.body = status, o

    def error(self, status: int, message: str):
        self.status, self.body = status, {"error": message}


class Mcp:
    def __init__(self, app, version: str = ""):
        self.app, self.version = app, version
        self.audit = os.path.join(app.layout.state, "logs", "mcp-audit.jsonl")
        self.failures: dict[str, tuple[int, float]] = {}
        self.sessions: dict[str, tuple[str, queue.Queue]] = {}
        self.pending: dict[str, tuple] = {}
        self.lock = threading.Lock()

    # ---- settings ----

    @property
    def enabled(self) -> bool:
        return bool(self.app.config.get("mcpEnabled", False))

    @property
    def allow_write(self) -> bool:
        return bool(self.app.config.get("mcpAllowWrite", False))

    def token(self) -> str:
        t = self.app.config.get("mcpToken", "")
        if not t:
            t = new_token()
            self.app.config.set("mcpToken", t)
        return t

    def settings(self) -> dict:
        port = self.app.port if hasattr(self.app, "port") else 8800
        hosts = device.ipv4s()
        ts = self.app.config.get("tailscaleHostname")
        return {"enabled": self.enabled, "allowWrite": self.allow_write, "versions": VERSIONS,
                "urls": [f"http://{h}:{port}/mcp" for h in hosts], "sseUrls": [f"http://{h}:{port}/mcp/sse" for h in hosts],
                "tailscaleUrl": f"https://{ts}.<your-tailnet>.ts.net/mcp" if ts else None,
                "tools": [{"name": t.name, "title": t.title, "write": t.write} for t in TOOLS]}

    # ---- the guard: wrong tokens count like wrong passwords ----

    def guard(self, client: str, ok: bool) -> tuple[bool, int]:
        with self.lock:
            n, until = self.failures.get(client, (0, 0.0))
            if until > time.time():
                return False, int(until - time.time()) + 1
            if ok:
                self.failures.pop(client, None)
                return True, 0
            n += 1
            wait = 0 if n < 5 else min(300, 2 ** (n - 4) * 15)
            self.failures[client] = (n, time.time() + wait)
            return False, wait

    def rpc(self, client: str) -> RpcServer:
        return RpcServer(self.version, lambda: tools(self.allow_write), lambda t, a: self.run_tool(t, a, client, "mcp"),
                         lambda name, args, why: self.record(client, "mcp", name, args, why))

    # ---- the HTTP side (called by the server with the handler) ----

    def http(self, h, path: str, query: dict):
        if not self.enabled:
            return h.error(404, "The MCP server is off; turn it on in the dashboard")
        origin = h.headers.get("Origin")
        if h.headers.get("Sec-Fetch-Site") == "cross-site" or (origin and urlsplit(origin).netloc.lower() != (h.headers.get("Host") or "").lower()):
            return h.error(403, "Cross-origin requests are not allowed")
        given = h.bearer()
        if not given:
            return h.json({"error": "Send the MCP token as: Authorization: Bearer <token>"}, 401, {"WWW-Authenticate": 'Bearer realm="homedroid-mcp"'})
        ok, wait = self.guard(h.client_address[0], token_matches(given, self.token()))
        if not ok:
            if wait:
                return h.json({"error": f"Too many wrong tokens; try again in {wait} seconds"}, 429, {"Retry-After": str(wait)})
            return h.json({"error": "Wrong MCP token"}, 401, {"WWW-Authenticate": 'Bearer realm="homedroid-mcp"'})
        v = h.headers.get("mcp-protocol-version")
        if v and v not in VERSIONS:
            return h.error(400, f"Unsupported MCP protocol version {v}")
        client = h.client_address[0]
        if path == "/mcp":
            if h.command != "POST":
                return h.send(405, b"", "text/plain", {"Allow": "POST"})
            out = self.rpc(client).handle(h.body.decode("utf-8", "replace"))
            return h.send(202, b"", "text/plain") if out is None else h.send(200, out.encode(), "application/json")
        if path == "/mcp/sse" and h.command == "GET":
            return self.stream(h, given)
        if path == "/mcp/messages" and h.command == "POST":
            sid = (query.get("sessionId") or [""])[0]
            s = self.sessions.get(sid)
            if not s or not token_matches(given, s[0]):
                return h.error(404, "No such session; open /mcp/sse again")
            out = self.rpc(client).handle(h.body.decode("utf-8", "replace"))
            if out is not None:
                try:
                    s[1].put(out, timeout=5)
                except queue.Full:
                    return h.error(503, "The event stream isn't being read")
            return h.send(202, b"", "text/plain")
        return h.error(404, "Use POST /mcp, or GET /mcp/sse for the older SSE transport")

    def stream(self, h, token: str):
        if len(self.sessions) >= MAX_STREAMS:
            return h.error(429, "Too many open MCP streams")
        sid = secrets.token_hex(16)
        q: queue.Queue = queue.Queue(64)
        self.sessions[sid] = (token, q)
        h.close_connection = True
        try:
            h.send_response(200)
            h.send_header("Content-Type", "text/event-stream")
            h.send_header("Cache-Control", "no-cache")
            h.send_header("X-Accel-Buffering", "no")
            h.end_headers()
            h.wfile.write(f"event: endpoint\ndata: /mcp/messages?sessionId={sid}\n\n".encode())
            h.wfile.flush()
            # Ends when the client goes away, MCP is turned off or the token changes.
            while self.enabled and token_matches(token, self.token()):
                try:
                    msg = q.get(timeout=15)
                    h.wfile.write(f"event: message\ndata: {msg}\n\n".encode())
                except queue.Empty:
                    h.wfile.write(b": keep-alive\n\n")
                h.wfile.flush()
        except (OSError, ValueError):
            pass
        finally:
            self.sessions.pop(sid, None)

    # ---- the dashboard's API: /api/mcp/… ----

    def api(self, method: str, seg: list[str], body: dict, query: dict, client: str) -> tuple[int, object]:
        if seg == ["settings"] and method == "GET":
            return 200, self.settings()
        if seg == ["settings"] and method == "POST":
            for k in ("enabled", "allowWrite"):
                if k in body and not isinstance(body[k], bool):
                    return 400, {"error": f"{k} must be true or false"}
            if "enabled" in body:
                self.app.config.set("mcpEnabled", body["enabled"])
                if body["enabled"]:
                    self.token()
            if "allowWrite" in body:
                self.app.config.set("mcpAllowWrite", body["allowWrite"])
            return 200, self.settings()
        if seg == ["token"] and method == "GET":
            return 200, {"token": self.token()}
        if seg == ["token"] and method == "POST":
            t = new_token()
            self.app.config.set("mcpToken", t)
            return 200, {"token": t}
        if seg == ["audit"] and method == "GET":
            try:
                limit = max(1, min(1000, int((query.get("limit") or ["100"])[0])))
            except ValueError:
                limit = 100
            return 200, {"entries": self.audit_tail(limit)}
        if seg == ["agent"] and method == "POST":
            return self.agent(body, client)
        if seg == ["agent", "pending"] and method == "GET":
            return 200, {"pending": [self._pending_json(p) for p in self.pending_list()]}
        if seg == ["agent", "approve"] and method == "POST":
            p = self.take_pending(str(body.get("id") or ""))
            if not p:
                return 404, {"error": "That action is gone; ask the agent again"}
            pid, tool, args, _ = p
            try:
                return 200, {"ok": True, "id": pid, "name": tool.name, "result": self.run_tool(tool, args, client, "agent (approved)")}
            except Exception as e:
                return 200, {"ok": False, "id": pid, "name": tool.name, "error": str(e) or "Failed"}
        if seg == ["agent", "reject"] and method == "POST":
            p = self.take_pending(str(body.get("id") or ""))
            if not p:
                return 404, {"error": "That action is gone"}
            self.record(client, "agent", p[1].name, p[2], "rejected by the user")
            return 200, {"ok": True}
        return 404, {"error": "No such MCP endpoint"}

    # ---- tools ----

    def run_tool(self, tool: Tool, args: dict, client: str, via: str) -> str:
        try:
            out = self.exec(tool, args)
        except Exception as e:
            self.record(client, via, tool.name, args, str(e) or type(e).__name__)
            raise
        self.record(client, via, tool.name, args, None)
        return out

    def exec(self, tool: Tool, a: dict) -> str:
        app, m = self.app, self.app.modules
        n = tool.name
        if n == "get_status":
            return json.dumps(app.status())
        if n == "list_services":
            return json.dumps(m.services_json())
        if n == "get_service_logs":
            from .server import journal
            unit = self._unit(a["name"])
            lines = [x.split(" ", 2)[-1] for x in journal(unit, 400)]
            # Launchers print first-run logins for the module cards; an assistant must not get them.
            return "\n".join(redact_all(lines)[-int(a.get("lines", 50)):]) or "(no output yet)"
        if n == "restart_service":
            from .modules import systemctl
            rc, out = systemctl("restart", "--no-block", self._unit(a["name"]))
            if rc != 0:
                raise ToolError(out.strip() or "The restart failed")
            return f"Restarted {a['name']}"
        if n == "list_modules":
            o = m.modules_json()
            rows = []
            for group in ("core", "apps"):
                for x in o.get(group) or []:
                    rows.append({k: x.get(k) for k in ("id", "name", "kind", "installed", "enabled", "state", "port")})
            return json.dumps(rows)
        if n == "list_deployments":
            return json.dumps(app.deploys.list_json())
        if n == "redeploy":
            if not app.deploys.get(a["id"]):
                raise ToolError(f"No deployment {a['id']}")
            st, out = app.deploys.start(a["id"], False)
            if st != 200:
                raise ToolError(out.get("error", "Failed"))
            return f"Redeploying {a['id']}; check list_deployments for progress"
        if n == "list_files":
            root = a.get("root") or ""
            cap = _Capture()
            if not root:
                app.files.handle(cap, "GET", [], {})
                return json.dumps(cap.body)
            if hidden_path(root, a.get("path", "")):
                raise ToolError("That path is hidden from assistants")
            app.files.handle(cap, "GET", [root], {"path": [a.get("path", "")]})
            if cap.status >= 400:
                raise ToolError(cap.body.get("error", "Failed"))
            if root == "home":
                cap.body["entries"] = [e for e in cap.body.get("entries", []) if not e["name"].startswith(".")]
            return json.dumps(cap.body)
        if n == "read_text_file":
            return self.read_text(a["root"], a["path"], int(a.get("maxBytes", 65536)))
        if n == "wake_on_lan":
            if not app.config.get("wolEnabled", False):
                raise ToolError("Wake on LAN is off; turn it on in Modules")
            want = a["device"].strip()
            d = next((x for x in app.wol.load() if x.get("id") == want or str(x.get("name", "")).lower() == want.lower()), None)
            if not d:
                raise ToolError(f"No saved device called {want}")
            st, out = app.wol.handle("POST", ["wake"], {"id": d["id"]})
            if st != 200:
                raise ToolError(out.get("error", "Failed"))
            return f"Sent the wake packet to {d.get('name')} ({d.get('mac')})"
        if n == "network_info":
            return json.dumps(self.network_info())
        raise ToolError(f"Unknown tool {n}")

    def _unit(self, name: str) -> str:
        known = {s["name"] for s in self.app.modules.services_json()}
        if name not in known:
            raise ToolError(f"No service {name}; see list_services")
        return units.unit_name(name)

    def read_text(self, root_id: str, path: str, limit: int) -> str:
        from .files import resolve
        root = next((r for r in self.app.files.roots() if r.id == root_id), None)
        if root is None:
            raise ToolError(f"No location {root_id}; see list_files")
        f = resolve(root, path, True)
        if f is None:
            raise ToolError(f"That path is outside {root.label}")
        if not os.path.isfile(f):
            raise ToolError(f"No file {path}")
        # Dot-files in the home location hold keys and shell history; checked again after links are followed.
        if hidden_path(root.id, path) or hidden_path(root.id, os.path.relpath(f, os.path.realpath(root.path))):
            raise ToolError("That file is hidden from assistants")
        size = os.path.getsize(f)
        with open(f, "rb") as fh:
            data = fh.read(min(limit, size))
        if b"\0" in data:
            raise ToolError(f"{path} looks like a binary file")
        text = data.decode("utf-8", "replace")
        return f"{text}\n[showing the first {len(data)} of {size} bytes]" if size > len(data) else text

    def network_info(self) -> dict:
        import subprocess
        interfaces = []
        try:
            out = subprocess.run(["ip", "-j", "addr"], capture_output=True, text=True, timeout=5).stdout
            for i in json.loads(out or "[]"):
                if i.get("ifname") == "lo" or "UP" not in (i.get("flags") or []):
                    continue
                addrs = [a["local"] for a in i.get("addr_info") or [] if a.get("scope") != "link"]
                if addrs:
                    interfaces.append({"name": i["ifname"], "addresses": addrs})
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
        cfg = self.app.config
        return {"interfaces": interfaces, "ips": device.ipv4s(), "dashboardPort": getattr(self.app, "port", 8800),
                "webPort": 8080, "tailscale": {"enabled": "tailscale" not in self.app.modules.disabled()},
                "cloudflareTunnel": bool(cfg.get("tunnelEnabled", False))}

    # ---- the audit log ----

    def record(self, client: str, via: str, tool: str, args: dict, err: str | None) -> None:
        line = {"time": int(time.time() * 1000), "client": client, "via": via, "tool": tool, "args": summarize(args), "ok": err is None}
        if err:
            line["error"] = err[:300]
        try:
            with self.lock:
                os.makedirs(os.path.dirname(self.audit), exist_ok=True)
                if os.path.exists(self.audit) and os.path.getsize(self.audit) > AUDIT_BYTES:
                    os.replace(self.audit, self.audit + ".1")
                fd = os.open(self.audit, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
                with os.fdopen(fd, "a") as f:
                    f.write(json.dumps(line) + "\n")
        except OSError:
            pass

    def audit_tail(self, limit: int) -> list[dict]:
        try:
            with open(self.audit) as f:
                lines = f.readlines()[-limit:]
        except OSError:
            return []
        out = []
        for x in lines:
            try:
                out.append(json.loads(x))
            except ValueError:
                pass
        return out

    # ---- the agent ----

    def _pending_json(self, p) -> dict:
        pid, tool, args, created = p
        return {"id": pid, "name": tool.name, "title": tool.title, "args": args, "created": int(created * 1000)}

    def _prune(self):
        cutoff = time.time() - PENDING_S
        for k in [k for k, p in self.pending.items() if p[3] < cutoff]:
            del self.pending[k]

    def add_pending(self, tool: Tool, args: dict) -> str:
        with self.lock:
            self._prune()
            while len(self.pending) >= MAX_PENDING:
                del self.pending[next(iter(self.pending))]
            pid = secrets.token_hex(8)
            self.pending[pid] = (pid, tool, args, time.time())
            return pid

    def take_pending(self, pid: str):
        with self.lock:
            self._prune()
            return self.pending.pop(pid, None)

    def pending_list(self) -> list:
        with self.lock:
            self._prune()
            return list(self.pending.values())

    def agent(self, body: dict, client: str) -> tuple[int, object]:
        message = str(body.get("message") or "").strip()
        if not message or len(message) > 8000:
            return 400, {"error": "Write a message (up to 8000 characters)"}
        ai = getattr(self.app, "ai", None)
        if ai is None:
            return 409, {"error": "Set up a model in AI first: one on this phone or a cloud service"}
        models = ai.models()
        model = str(body.get("model") or "") or (models[0]["id"] if models else "")
        if not model:
            return 409, {"error": "Set up a model in AI first: one on this phone or a cloud service"}
        try:
            target = ai.target(model)
        except LookupError as e:
            return 404, {"error": str(e) or "Unknown model"}
        except RuntimeError as e:
            return 503, {"error": str(e) or "The model isn't available"}
        messages = [{"role": "system", "content": AGENT_PROMPT}]
        for h in (body.get("history") or [])[-20:]:
            if isinstance(h, dict) and h.get("role") in ("user", "assistant") and isinstance(h.get("content"), str):
                messages.append({"role": h["role"], "content": h["content"][:4000]})
        messages.append({"role": "user", "content": message})
        try:
            out = agent(messages, TOOLS,
                        lambda msgs: ai.complete(target, {"messages": msgs, "tools": openai_tools(TOOLS), "tool_choice": "auto",
                                                          "stream": False, "max_tokens": 800, "temperature": 0.2}),
                        lambda t, a: self.run_tool(t, a, client, "agent"), self.add_pending)
        except Exception as e:
            return 502, {"error": str(e) or "The model failed"}
        out.update({"model": target["id"], "where": "local" if target.get("local") else "cloud",
                    "pending": [self._pending_json(p) for p in self.pending_list()]})
        return 200, out
