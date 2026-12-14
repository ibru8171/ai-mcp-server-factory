"""The declarative server and tool specification.

A ServerSpec is plain data (YAML or JSON). Nothing in it is executed as code: every tool names one of a
few fixed handler types (http, sql, file, template, lookup), and the runtime runs that handler with the
spec's settings. Claude, the importers and people all produce the same kind of spec, and the same
validation applies to all of them.
"""
from __future__ import annotations

import re
import string
from pathlib import Path
from typing import Annotated, Any, Literal, Optional, Union

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

NAME_RE = r"^[a-zA-Z][a-zA-Z0-9_-]{0,63}$"
ENV_REF = re.compile(r"\$\{([A-Z][A-Z0-9_]{1,63})\}")
PLACEHOLDER = re.compile(r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}")
# Literal (non-secret) header values are allowed only for these; anything else must come from ${ENV_VARS}.
PLAIN_HEADERS = {"accept", "content-type", "user-agent", "accept-language"}
MAX_TOOLS = 64


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Param(Strict):
    """One input of a tool. Becomes a property of the tool's JSON Schema."""

    name: str = Field(pattern=r"^[a-zA-Z_][a-zA-Z0-9_]{0,63}$")
    type: Literal["string", "integer", "number", "boolean"] = "string"
    description: str = ""
    required: bool = True
    default: Optional[Union[str, int, float, bool]] = None
    enum: Optional[list[Union[str, int, float]]] = None
    minimum: Optional[float] = None
    maximum: Optional[float] = None
    max_length: Optional[int] = Field(default=200, ge=1, le=20000)
    pattern: Optional[str] = None

    @field_validator("pattern")
    @classmethod
    def _pattern_compiles(cls, v):
        if v is not None:
            re.compile(v)
        return v

    def json_schema(self) -> dict:
        s: dict[str, Any] = {"type": self.type}
        if self.description:
            s["description"] = self.description
        if self.enum:
            s["enum"] = self.enum
        if self.type in ("integer", "number"):
            if self.minimum is not None:
                s["minimum"] = self.minimum
            if self.maximum is not None:
                s["maximum"] = self.maximum
        if self.type == "string":
            if self.max_length:
                s["maxLength"] = self.max_length
            if self.pattern:
                s["pattern"] = self.pattern
        if self.default is not None:
            s["default"] = self.default
        return s


class HttpHandler(Strict):
    """Call one HTTP endpoint. The host must be on the server's allowlist."""

    type: Literal["http"] = "http"
    method: Literal["GET", "POST", "PUT", "PATCH", "DELETE"] = "GET"
    url: str = Field(description="https URL; {param} placeholders are filled from the inputs (URL-encoded)")
    query: dict[str, str] = Field(default_factory=dict, description="query name -> value template, e.g. {q}")
    json_body: Optional[dict[str, Any]] = Field(default=None, description="JSON body; string values may be templates")
    headers: dict[str, str] = Field(default_factory=dict, description="secrets only as ${ENV_VAR}")
    select: Optional[str] = Field(default=None, description="dot path into the JSON reply, e.g. data.items[*].name")
    timeout_s: float = Field(default=10, gt=0, le=30)
    max_bytes: int = Field(default=500_000, ge=1_000, le=5_000_000)

    @field_validator("url")
    @classmethod
    def _url_shape(cls, v: str) -> str:
        if not re.match(r"^https?://[^/{}\s]+", v):
            raise ValueError("url must start with https:// (or http://) and a fixed host; the host cannot be a {placeholder}")
        return v

    @model_validator(mode="after")
    def _headers_are_safe(self):
        for k, v in self.headers.items():
            if k.lower() not in PLAIN_HEADERS and not ENV_REF.search(v):
                raise ValueError(f"header {k!r} must take its value from an environment variable like ${{API_TOKEN}}; "
                                 "secrets never live in the spec")
        return self

    def host(self) -> str:
        return re.match(r"^https?://([^/:?#]+)", self.url).group(1).lower()

    def placeholders(self) -> set[str]:
        found = set(PLACEHOLDER.findall(self.url))
        for v in self.query.values():
            found |= set(PLACEHOLDER.findall(v))
        for v in _walk_strings(self.json_body):
            found |= set(PLACEHOLDER.findall(v))
        return found

    def env_vars(self) -> set[str]:
        return {m for v in self.headers.values() for m in ENV_REF.findall(v)}


class SqlHandler(Strict):
    """A read-only SELECT on a SQLite file. Writes are refused by the database engine itself."""

    type: Literal["sql"] = "sql"
    database: str = Field(description="SQLite file, relative to the spec's folder")
    query: Optional[str] = Field(default=None, description="fixed SELECT with :named parameters")
    query_from_param: Optional[str] = Field(default=None, description="name of an input holding agent-written SELECT")
    max_rows: int = Field(default=100, ge=1, le=1000)
    timeout_s: float = Field(default=5, gt=0, le=30)

    @model_validator(mode="after")
    def _one_query_source(self):
        if bool(self.query) == bool(self.query_from_param):
            raise ValueError("give exactly one of query (fixed SQL) or query_from_param")
        return self

    def placeholders(self) -> set[str]:
        if self.query_from_param:
            return {self.query_from_param}
        return set(re.findall(r"(?<!:):([a-zA-Z_][a-zA-Z0-9_]*)", self.query or ""))


class FileHandler(Strict):
    """Read-only access to text files under one folder."""

    type: Literal["file"] = "file"
    root: str = Field(description="folder, relative to the spec's folder")
    operation: Literal["list", "read", "search"]
    extensions: list[str] = Field(default_factory=lambda: [".md", ".txt", ".csv", ".json", ".yaml", ".yml"])
    max_bytes: int = Field(default=100_000, ge=100, le=2_000_000)
    max_results: int = Field(default=20, ge=1, le=500)

    def placeholders(self) -> set[str]:
        return {"read": {"path"}, "search": {"query"}, "list": set()}[self.operation]


class TemplateHandler(Strict):
    """Return text built from the inputs. `compute` holds arithmetic only (no names, calls or attributes)."""

    type: Literal["template"] = "template"
    text: str
    compute: dict[str, str] = Field(default_factory=dict, description="name -> arithmetic on {param}s")

    @model_validator(mode="after")
    def _fields_simple(self):
        for _, field, spec, conv in string.Formatter().parse(self.text):
            if field is not None and not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]*", field):
                raise ValueError(f"template field {{{field}}} must be a plain name (no attributes or indexes)")
            if conv:
                raise ValueError("template conversions like !r are not allowed")
            if spec and not re.fullmatch(r"[<>^]?\d*(\.\d+)?[fdse%]?", spec):
                raise ValueError(f"format spec {spec!r} is not allowed")
        return self

    def placeholders(self) -> set[str]:
        fields = {f for _, f, _, _ in string.Formatter().parse(self.text) if f}
        for expr in self.compute.values():
            fields |= set(PLACEHOLDER.findall(expr))
        return fields - set(self.compute)


class LookupHandler(Strict):
    """Find rows in a CSV file by one column."""

    type: Literal["lookup"] = "lookup"
    csv: str = Field(description="CSV file, relative to the spec's folder")
    key_column: str
    key_param: str = "key"
    match: Literal["exact", "contains"] = "contains"
    columns: Optional[list[str]] = None
    max_rows: int = Field(default=20, ge=1, le=500)

    def placeholders(self) -> set[str]:
        return {self.key_param}


Handler = Annotated[Union[HttpHandler, SqlHandler, FileHandler, TemplateHandler, LookupHandler],
                    Field(discriminator="type")]


class ToolSpec(Strict):
    name: str = Field(pattern=NAME_RE)
    title: Optional[str] = None
    description: str = Field(min_length=20, description="written for the agent: what it does, when to use it")
    params: list[Param] = Field(default_factory=list)
    handler: Handler
    writes: bool = Field(default=False, description="must be true for anything that changes data")
    rate_limit_per_minute: int = Field(default=60, ge=1, le=6000)
    enabled: bool = True

    @model_validator(mode="after")
    def _consistent(self):
        names = [p.name for p in self.params]
        if len(names) != len(set(names)):
            raise ValueError(f"tool {self.name}: duplicate parameter names")
        h = self.handler
        missing = h.placeholders() - set(names)
        if missing:
            raise ValueError(f"tool {self.name}: placeholders without a parameter: {sorted(missing)}")
        if isinstance(h, HttpHandler) and h.method != "GET" and not self.writes:
            raise ValueError(f"tool {self.name}: {h.method} requests change data, so the tool needs writes: true")
        if isinstance(h, (SqlHandler, FileHandler, TemplateHandler, LookupHandler)) and self.writes:
            raise ValueError(f"tool {self.name}: {h.type} tools are read-only; writes: true is not supported")
        return self

    # --- derived -------------------------------------------------------------------------------
    @property
    def risk(self) -> Literal["read", "write", "external"]:
        if self.writes:
            return "write"
        if isinstance(self.handler, HttpHandler):
            return "external"
        return "read"

    def input_schema(self) -> dict:
        return {
            "type": "object",
            "properties": {p.name: p.json_schema() for p in self.params},
            "required": [p.name for p in self.params if p.required and p.default is None],
            "additionalProperties": False,
        }

    def annotations(self) -> dict:
        """MCP tool annotations (hints for clients; the runtime enforces the real limits)."""
        h = self.handler
        return {
            "title": self.title or self.name.replace("_", " ").capitalize(),
            "readOnlyHint": not self.writes,
            "destructiveHint": bool(self.writes and isinstance(h, HttpHandler) and h.method in ("DELETE", "PUT")),
            "idempotentHint": not self.writes or (isinstance(h, HttpHandler) and h.method in ("PUT", "DELETE")),
            "openWorldHint": isinstance(h, HttpHandler),
        }


class ServerSpec(Strict):
    name: str = Field(pattern=NAME_RE)
    version: str = "0.1.0"
    description: str = ""
    instructions: str = Field(default="", description="shown to the agent when it connects")
    allowed_hosts: list[str] = Field(default_factory=list, description="exact host or *.domain")
    allow_private_network: bool = Field(default=False, description="let http tools reach private/loopback IPs")
    allow_tool_requests: bool = Field(default=False, description="offer request_new_tool (human approval required)")
    tools: list[ToolSpec] = Field(default_factory=list)

    @model_validator(mode="after")
    def _consistent(self):
        seen: dict[str, str] = {}
        for t in self.tools:
            key = t.name.lower()
            if key in seen:
                raise ValueError(f"two tools are named {t.name!r} (names must be unique, ignoring case)")
            seen[key] = t.name
        if len(self.tools) > MAX_TOOLS:
            raise ValueError(f"{len(self.tools)} tools; the limit is {MAX_TOOLS}. Split into several servers.")
        for t in self.tools:
            if isinstance(t.handler, HttpHandler) and not host_allowed(t.handler.host(), self.allowed_hosts):
                raise ValueError(f"tool {t.name}: host {t.handler.host()!r} is not in allowed_hosts")
        return self

    def env_vars(self) -> set[str]:
        return {v for t in self.tools if isinstance(t.handler, HttpHandler) for v in t.handler.env_vars()}

    def to_yaml(self) -> str:
        return dump_yaml(self)


def host_allowed(host: str, allowlist: list[str]) -> bool:
    host = host.lower().rstrip(".")
    for pat in allowlist:
        pat = pat.lower().strip().rstrip(".")
        if pat.startswith("*."):
            if host.endswith(pat[1:]) and host != pat[2:]:
                return True
        elif host == pat:
            return True
    return False


def _walk_strings(obj):
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for v in obj.values():
            yield from _walk_strings(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _walk_strings(v)


# --- YAML -----------------------------------------------------------------------------------------
def _clean(obj):
    """Drop None values and defaults that only add noise, keep the YAML short and readable."""
    if isinstance(obj, dict):
        return {k: _clean(v) for k, v in obj.items() if v is not None}
    if isinstance(obj, list):
        return [_clean(v) for v in obj]
    return obj


def dump_yaml(spec: ServerSpec) -> str:
    data = _clean(spec.model_dump(mode="json", exclude_defaults=False))
    for t in data.get("tools", []):
        for p in t.get("params", []):
            if p.get("max_length") == 200:
                p.pop("max_length")
    return yaml.safe_dump(data, sort_keys=False, allow_unicode=True, width=110)


def load_spec(text_or_path: str | Path) -> ServerSpec:
    """Parse YAML/JSON text or a file into a validated ServerSpec (raises pydantic.ValidationError)."""
    if isinstance(text_or_path, Path):
        text = text_or_path.read_text(encoding="utf-8")
    else:
        text = text_or_path
    data = yaml.safe_load(text) or {}
    if not isinstance(data, dict):
        raise ValueError("the spec must be a mapping with name, tools, ...")
    return ServerSpec.model_validate(data)


def explain_errors(exc: Exception) -> list[str]:
    """Readable one-liners from a pydantic ValidationError (or any error)."""
    errors = getattr(exc, "errors", None)
    if not callable(errors):
        return [str(exc)]
    out = []
    for e in errors():
        loc = ".".join(str(x) for x in e.get("loc", ()) if not str(x).startswith("function-after"))
        msg = e.get("msg", "").removeprefix("Value error, ")
        out.append(f"{loc}: {msg}" if loc else msg)
    return out
