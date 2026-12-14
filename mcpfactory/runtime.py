"""Serve ServerSpecs as a live MCP server whose tool list can change while agents are connected.

    python -m mcpfactory serve --specs live_specs            # every *.yaml in the folder, hot-reloaded
    python -m mcpfactory serve --spec my_server.yaml         # one spec file, hot-reloaded
    python -m mcpfactory serve --specs live_specs --http 8765  # streamable HTTP on 127.0.0.1

When a spec file is added, changed or removed, the server reloads and tells connected clients that the
tool list changed: `notifications/tools/list_changed` on handshake-era connections, and a ToolsListChanged
event on `subscriptions/listen` streams for 2026-07-28 clients. The server declares `tools.listChanged`.

With `--allow-tool-requests` (or allow_tool_requests: true in a spec) the agent also gets
`request_new_tool`. Proposals go to a pending queue and are never activated without a person
approving them (in the Streamlit app, or `python -m mcpfactory approve <id>`).
"""
from __future__ import annotations

import hashlib
import json
import logging
import secrets
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import anyio
import anyio.to_thread
import mcp_types as types
import yaml
from mcp.server import Server
from mcp.server.lowlevel.server import NotificationOptions
from mcp.server.subscriptions import InMemorySubscriptionBus, ListenHandler, ToolsListChanged
from mcp_types.version import HANDSHAKE_PROTOCOL_VERSIONS
from pydantic import ValidationError

from .handlers import ExecContext, ToolInputError, ToolRefused, run_tool
from .spec import ServerSpec, ToolSpec, explain_errors, host_allowed, load_spec

log = logging.getLogger("mcpfactory")
SPEC_SUFFIXES = {".yaml", ".yml", ".json"}
PENDING_DIR = ".pending"
ACTIVITY_FILE = ".activity.jsonl"
REQUEST_TOOL = "request_new_tool"


# --- loading ------------------------------------------------------------------------------------------
@dataclass
class LoadedTool:
    tool: ToolSpec
    spec: ServerSpec
    base_dir: Path
    source: str


@dataclass
class Registry:
    tools: dict[str, LoadedTool] = field(default_factory=dict)
    specs: list[tuple[str, ServerSpec]] = field(default_factory=list)
    errors: dict[str, list[str]] = field(default_factory=dict)

    @property
    def allow_tool_requests(self) -> bool:
        return any(s.allow_tool_requests for _, s in self.specs)

    def fingerprint(self) -> str:
        """Changes whenever an agent would see a different tool list."""
        data = [(n, lt.tool.model_dump_json()) for n, lt in sorted(self.tools.items())]
        return hashlib.sha256(json.dumps(data).encode()).hexdigest()


def spec_files(source: Path) -> list[Path]:
    if source.is_file():
        return [source]
    if not source.is_dir():
        return []
    return sorted(p for p in source.iterdir()
                  if p.is_file() and p.suffix.lower() in SPEC_SUFFIXES and not p.name.startswith("."))


def load_registry(source: Path) -> Registry:
    reg = Registry()
    for path in spec_files(source):
        try:
            spec = load_spec(path)
        except (ValidationError, ValueError, yaml.YAMLError) as exc:
            reg.errors[path.name] = explain_errors(exc)
            continue
        reg.specs.append((path.name, spec))
        for tool in spec.tools:
            if not tool.enabled:
                continue
            name = tool.name
            if name in reg.tools or name == REQUEST_TOOL:
                name = f"{spec.name}_{tool.name}"[:64]
                reg.errors.setdefault(path.name, []).append(
                    f"tool {tool.name!r} already exists; served as {name!r}")
            reg.tools[name] = LoadedTool(tool, spec, path.parent, path.name)
    return reg


def source_signature(source: Path) -> tuple:
    files = spec_files(source)
    return tuple((p.name, p.stat().st_mtime_ns, p.stat().st_size) for p in files)


# --- activity log and rate limits ---------------------------------------------------------------------
class ActivityLog:
    def __init__(self, path: Optional[Path]):
        self.path = path

    def write(self, **event) -> None:
        if self.path is None:
            return
        event = {"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), **event}
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(event, ensure_ascii=False) + "\n")
        except OSError:
            log.warning("could not write the activity log")


def read_activity(path: Path, limit: int = 200) -> list[dict]:
    if not path.is_file():
        return []
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()[-limit:]
    out = []
    for line in reversed(lines):
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


class RateLimiter:
    def __init__(self):
        self._calls: dict[str, deque] = {}

    def allow(self, name: str, per_minute: int, now: Optional[float] = None) -> bool:
        now = time.monotonic() if now is None else now
        q = self._calls.setdefault(name, deque())
        while q and now - q[0] > 60:
            q.popleft()
        if len(q) >= per_minute:
            return False
        q.append(now)
        return True


# --- pending tool requests ----------------------------------------------------------------------------
REQUEST_SCHEMA = {
    "type": "object",
    "properties": {
        "tool_spec": {"type": "string", "maxLength": 20000,
                      "description": "YAML or JSON of ONE tool: name, description, params, handler "
                                     "(type http|sql|file|template|lookup with its settings). No code."},
        "reason": {"type": "string", "maxLength": 1000, "description": "why the task needs this tool"},
        "hosts": {"type": "array", "items": {"type": "string"}, "maxItems": 5,
                  "description": "hosts an http tool needs on its allowlist"},
    },
    "required": ["tool_spec", "reason"],
    "additionalProperties": False,
}


def submit_request(specs_dir: Path, tool_spec: str, reason: str, hosts: list[str] | None = None) -> str:
    """Validate a proposed tool and queue it for a person to review. Returns the request id."""
    try:
        data = yaml.safe_load(tool_spec)
    except yaml.YAMLError as exc:
        raise ToolInputError(f"tool_spec is not valid YAML/JSON: {exc}") from None
    if not isinstance(data, dict):
        raise ToolInputError("tool_spec must describe one tool as a mapping")
    try:
        tool = ToolSpec.model_validate(data)
        spec = ServerSpec(name=f"requested-{tool.name}"[:64], allowed_hosts=list(hosts or []),
                          description=f"Requested by an agent: {reason[:300]}", tools=[tool])
    except ValidationError as exc:
        raise ToolInputError("the proposed tool is not valid: " + "; ".join(explain_errors(exc))) from None
    rid = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S") + "-" + secrets.token_hex(3)
    pending = specs_dir / PENDING_DIR
    pending.mkdir(parents=True, exist_ok=True)
    record = {"id": rid, "requested_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
              "reason": reason, "status": "pending", "spec": json.loads(spec.model_dump_json())}
    (pending / f"{rid}.yaml").write_text(yaml.safe_dump(record, sort_keys=False, allow_unicode=True), encoding="utf-8")
    return rid


def list_requests(specs_dir: Path) -> list[dict]:
    pending = specs_dir / PENDING_DIR
    out = []
    for p in sorted(pending.glob("*.yaml")) if pending.is_dir() else []:
        try:
            rec = yaml.safe_load(p.read_text(encoding="utf-8"))
            rec["spec_obj"] = ServerSpec.model_validate(rec["spec"])
            out.append(rec)
        except Exception as exc:  # a broken file should not hide the others
            out.append({"id": p.stem, "status": "invalid", "reason": str(exc), "spec": None, "spec_obj": None})
    return out


def decide_request(specs_dir: Path, rid: str, approve: bool) -> Optional[Path]:
    """Approve (move into the live folder as its own spec file) or reject a pending request."""
    if not rid or "/" in rid or "\\" in rid or ".." in rid:
        raise ValueError("bad request id")
    path = specs_dir / PENDING_DIR / f"{rid}.yaml"
    if not path.is_file():
        raise FileNotFoundError(rid)
    rec = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not approve:
        rejected = specs_dir / PENDING_DIR / "rejected"
        rejected.mkdir(exist_ok=True)
        path.replace(rejected / path.name)
        return None
    spec = ServerSpec.model_validate(rec["spec"])
    target = specs_dir / f"approved-{spec.tools[0].name}-{rid}.yaml"
    target.write_text(spec.to_yaml(), encoding="utf-8")
    path.unlink()
    return target


# --- the server ---------------------------------------------------------------------------------------
def _text(text: str, error: bool = False) -> types.CallToolResult:
    return types.CallToolResult(content=[types.TextContent(type="text", text=text)], is_error=error)


class DynamicServer(Server):
    """A lowlevel MCP server whose tools come from spec files and can change at runtime."""

    def __init__(self, source: Path, *, allow_tool_requests: bool = False, ctx_overrides: Optional[dict] = None,
                 activity_path: Optional[Path] = None, name: str = "mcpfactory"):
        self.source = Path(source)
        self.specs_dir = self.source if self.source.is_dir() or not self.source.suffix else self.source.parent
        self.force_tool_requests = allow_tool_requests
        self.ctx_overrides = ctx_overrides or {}
        self.registry = load_registry(self.source)
        self._signature = source_signature(self.source)
        self._fingerprint = self._tool_fingerprint()
        self.bus = InMemorySubscriptionBus()
        # handshake-era connections: one session per connection (the SDK makes a new session object per request)
        self._legacy_sessions: dict[int, object] = {}
        self.limiter = RateLimiter()
        self.activity = ActivityLog(activity_path if activity_path is not None else self.specs_dir / ACTIVITY_FILE)
        self.reload_count = 0
        names = [s.name for _, s in self.registry.specs]
        super().__init__(
            name if len(names) != 1 else names[0], version="1.0.0",
            instructions=self._instructions(),
            on_list_tools=self._on_list_tools,
            on_call_tool=self._on_call_tool,
            on_subscriptions_listen=ListenHandler(self.bus),
            get_tool_input_schema=self._input_schema,
        )

    # capabilities: always advertise tools.listChanged on handshake-era connections
    def create_initialization_options(self, notification_options=None, experimental_capabilities=None,
                                      extensions=None):
        return super().create_initialization_options(notification_options or NotificationOptions(tools_changed=True),
                                                     experimental_capabilities, extensions)

    def _instructions(self) -> str:
        parts = [s.instructions for _, s in self.registry.specs if s.instructions]
        parts.append("The tool list can change while you are connected; refetch it when notified.")
        return "\n".join(parts)

    @property
    def tool_requests_enabled(self) -> bool:
        return self.force_tool_requests or self.registry.allow_tool_requests

    def _tool_fingerprint(self) -> str:
        return self.registry.fingerprint() + str(self.force_tool_requests or self.registry.allow_tool_requests)

    def _input_schema(self, name: str):
        if name == REQUEST_TOOL and self.tool_requests_enabled:
            return REQUEST_SCHEMA
        lt = self.registry.tools.get(name)
        return lt.tool.input_schema() if lt else None

    def mcp_tools(self) -> list[types.Tool]:
        out = []
        for name, lt in self.registry.tools.items():
            ann = lt.tool.annotations()
            out.append(types.Tool(
                name=name, title=ann["title"], description=lt.tool.description,
                input_schema=lt.tool.input_schema(),
                annotations=types.ToolAnnotations(
                    title=ann["title"], read_only_hint=ann["readOnlyHint"], destructive_hint=ann["destructiveHint"],
                    idempotent_hint=ann["idempotentHint"], open_world_hint=ann["openWorldHint"])))
        if self.tool_requests_enabled:
            out.append(types.Tool(
                name=REQUEST_TOOL, title="Request a new tool",
                description="Propose a new tool when none of the current tools can do the task. The proposal is "
                            "validated and queued for a person to review; it is NOT available until approved. "
                            "Describe it declaratively (handler types: http, sql, file, template, lookup).",
                input_schema=REQUEST_SCHEMA,
                annotations=types.ToolAnnotations(title="Request a new tool", read_only_hint=False,
                                                  destructive_hint=False, idempotent_hint=False,
                                                  open_world_hint=False)))
        return out

    def _track(self, ctx) -> None:
        if getattr(ctx, "protocol_version", None) in HANDSHAKE_PROTOCOL_VERSIONS:
            conn = getattr(ctx.session, "_connection", ctx.session)
            if id(conn) not in self._legacy_sessions and len(self._legacy_sessions) >= 256:
                self._legacy_sessions.pop(next(iter(self._legacy_sessions)))
            self._legacy_sessions[id(conn)] = ctx.session

    async def _on_list_tools(self, ctx, params) -> types.ListToolsResult:
        self._track(ctx)
        return types.ListToolsResult(tools=self.mcp_tools())

    async def _on_call_tool(self, ctx, params: types.CallToolRequestParams) -> types.CallToolResult:
        self._track(ctx)
        return await self.call(params.name, params.arguments or {})

    async def call(self, name: str, args: dict) -> types.CallToolResult:
        started = time.perf_counter()
        arg_names = sorted(args)[:20]
        if name == REQUEST_TOOL and self.tool_requests_enabled:
            try:
                rid = submit_request(self.specs_dir, args.get("tool_spec", ""), str(args.get("reason", "")),
                                     args.get("hosts"))
            except ToolInputError as exc:
                self.activity.write(tool=name, ok=False, ms=0, error=str(exc)[:300], args=arg_names)
                return _text(str(exc), error=True)
            self.activity.write(tool=name, ok=True, ms=0, request_id=rid, args=arg_names)
            return _text(f"Request {rid} is queued for human review. The tool is not available yet; "
                         "continue with the tools you have or tell the user it is waiting for approval.")
        lt = self.registry.tools.get(name)
        if lt is None:
            return _text(f"Unknown tool {name!r}. Refetch the tool list.", error=True)
        if not self.limiter.allow(name, lt.tool.rate_limit_per_minute):
            self.activity.write(tool=name, ok=False, ms=0, error="rate limited", args=arg_names)
            return _text(f"Rate limit: {name} allows {lt.tool.rate_limit_per_minute} calls per minute. "
                         "Wait and try again.", error=True)
        ctx = ExecContext(base_dir=lt.base_dir, **self.ctx_overrides)
        try:
            text = await anyio.to_thread.run_sync(run_tool, lt.spec, lt.tool, args, ctx)
            error = None
        except (ToolInputError, ToolRefused) as exc:
            text, error = str(exc), str(exc)
        except Exception as exc:  # a handler bug must not take the server down
            log.exception("tool %s failed", name)
            text, error = f"The tool failed unexpectedly: {type(exc).__name__}", type(exc).__name__
        ms = round((time.perf_counter() - started) * 1000, 1)
        self.activity.write(tool=name, ok=error is None, ms=ms, error=(error or "")[:300] or None, args=arg_names)
        return _text(text, error=error is not None)

    # --- hot reload ----------------------------------------------------------------------------------
    async def reload(self, force: bool = False) -> bool:
        """Reload specs if the files changed. Returns True (and notifies clients) if the tool list changed."""
        sig = source_signature(self.source)
        if sig == self._signature and not force:
            return False
        self._signature = sig
        self.registry = load_registry(self.source)
        for fname, errs in self.registry.errors.items():
            log.warning("%s: %s", fname, "; ".join(errs))
        fp = self._tool_fingerprint()
        if fp == self._fingerprint:
            return False
        self._fingerprint = fp
        self.reload_count += 1
        self.activity.write(tool="(reload)", ok=True, ms=0, tools=sorted(self.registry.tools))
        await self.notify_tools_changed()
        return True

    async def notify_tools_changed(self) -> None:
        await self.bus.publish(ToolsListChanged())
        for key, session in list(self._legacy_sessions.items()):
            try:
                await session.send_tool_list_changed()
            except Exception:  # the client went away
                self._legacy_sessions.pop(key, None)

    async def watch(self, interval_s: float = 1.0) -> None:
        while True:
            await anyio.sleep(interval_s)
            try:
                await self.reload()
            except Exception:
                log.exception("reload failed")


async def serve(source: Path, *, http_port: Optional[int] = None, watch_interval: float = 1.0,
                allow_tool_requests: bool = False) -> None:
    from mcp.server.stdio import stdio_server

    server = DynamicServer(Path(source), allow_tool_requests=allow_tool_requests)
    async with anyio.create_task_group() as tg:
        tg.start_soon(server.watch, watch_interval)
        if http_port:
            import uvicorn

            app = server.streamable_http_app(host="127.0.0.1")
            config = uvicorn.Config(app, host="127.0.0.1", port=http_port, log_level="warning")
            await uvicorn.Server(config).serve()
        else:
            async with stdio_server() as (read, write):
                await server.run(read, write, server.create_initialization_options())
        tg.cancel_scope.cancel()


__all__ = ["DynamicServer", "Registry", "load_registry", "serve", "submit_request", "list_requests",
           "decide_request", "read_activity", "host_allowed"]
