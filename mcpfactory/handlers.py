"""The fixed, tested handler types that execute a ToolSpec.

Every tool call goes: validate inputs against the tool's params -> run one of these handlers with the
spec's settings -> return text. Handlers never evaluate code from the spec.
"""
from __future__ import annotations

import csv
import ipaddress
import json
import os
import re
import socket
import sqlite3
import string
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

from . import safeexpr
from .spec import (ENV_REF, FileHandler, HttpHandler, LookupHandler, ServerSpec, SqlHandler, TemplateHandler,
                   ToolSpec, host_allowed)

MAX_OUTPUT_CHARS = 20_000
BLOCKED_NAMES = re.compile(r"(^|[\\/])(\.env|\.git|\.ssh|id_rsa|.*\.key|.*\.pem)([\\/]|$)", re.I)


class ToolInputError(ValueError):
    """The agent sent bad inputs. Shown to the agent so it can correct itself."""


class ToolRefused(PermissionError):
    """A safety rule stopped the call."""


# A transport takes (method, url, headers, body, timeout, max_bytes) and returns (status, headers, body bytes).
Transport = Callable[[str, str, dict, Optional[bytes], float, int], tuple[int, dict, bytes]]
Resolver = Callable[[str], list[str]]


@dataclass
class ExecContext:
    base_dir: Path
    env: dict = field(default_factory=lambda: dict(os.environ))
    transport: Optional[Transport] = None        # None = real network via urllib
    resolver: Optional[Resolver] = None          # None = real DNS
    trusted_hosts: frozenset = frozenset()       # skip the public-IP check (only used with a mock transport)


# --- inputs -----------------------------------------------------------------------------------------
def validate_args(tool: ToolSpec, args: dict | None) -> dict:
    args = dict(args or {})
    known = {p.name for p in tool.params}
    extra = set(args) - known
    if extra:
        raise ToolInputError(f"unknown input(s): {sorted(extra)}. Allowed: {sorted(known)}")
    out = {}
    for p in tool.params:
        if p.name not in args or args[p.name] is None:
            if p.default is not None:
                out[p.name] = p.default
                continue
            if p.required:
                raise ToolInputError(f"missing required input {p.name!r}")
            continue
        v = args[p.name]
        try:
            if p.type == "integer":
                if isinstance(v, bool) or (isinstance(v, float) and not v.is_integer()):
                    raise ValueError
                v = int(v)
            elif p.type == "number":
                if isinstance(v, bool):
                    raise ValueError
                v = float(v)
            elif p.type == "boolean":
                if isinstance(v, str):
                    if v.lower() not in ("true", "false"):
                        raise ValueError
                    v = v.lower() == "true"
                elif not isinstance(v, bool):
                    raise ValueError
            else:
                if isinstance(v, (dict, list)):
                    raise ValueError
                v = str(v)
        except (TypeError, ValueError):
            raise ToolInputError(f"input {p.name!r} must be a {p.type}") from None
        if p.enum and v not in p.enum:
            raise ToolInputError(f"input {p.name!r} must be one of {p.enum}")
        if p.type in ("integer", "number"):
            if p.minimum is not None and v < p.minimum:
                raise ToolInputError(f"input {p.name!r} must be at least {p.minimum:g}")
            if p.maximum is not None and v > p.maximum:
                raise ToolInputError(f"input {p.name!r} must be at most {p.maximum:g}")
        if p.type == "string":
            if p.max_length and len(v) > p.max_length:
                raise ToolInputError(f"input {p.name!r} is longer than {p.max_length} characters")
            if p.pattern and not re.fullmatch(p.pattern, v):
                raise ToolInputError(f"input {p.name!r} does not match the expected format")
        out[p.name] = v
    return out


def run_tool(spec: ServerSpec, tool: ToolSpec, args: dict | None, ctx: ExecContext) -> str:
    """Validate the inputs and run the tool's handler. Returns text for the agent."""
    values = validate_args(tool, args)
    h = tool.handler
    if isinstance(h, HttpHandler):
        out = run_http(spec, h, values, ctx)
    elif isinstance(h, SqlHandler):
        out = run_sql(h, values, ctx)
    elif isinstance(h, FileHandler):
        out = run_file(h, values, ctx)
    elif isinstance(h, TemplateHandler):
        out = run_template(h, values)
    elif isinstance(h, LookupHandler):
        out = run_lookup(h, values, ctx)
    else:  # pragma: no cover - the spec's discriminated union makes this unreachable
        raise ToolRefused(f"unknown handler {h!r}")
    return _truncate(out)


def _truncate(text: str) -> str:
    if len(text) <= MAX_OUTPUT_CHARS:
        return text
    return text[:MAX_OUTPUT_CHARS] + f"\n... [truncated: {len(text) - MAX_OUTPUT_CHARS} more characters]"


def _json(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=2, default=str)


# --- http ---------------------------------------------------------------------------------------------
def _fill(template: str, values: dict, *, encode: bool) -> str:
    def sub(m):
        v = values.get(m.group(1), "")
        v = "" if v is None else (str(v).lower() if isinstance(v, bool) else str(v))
        return urllib.parse.quote(v, safe="") if encode else v
    return re.sub(r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}", sub, template)


def _fill_body(obj, values: dict):
    if isinstance(obj, str):
        whole = re.fullmatch(r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}", obj)
        if whole:  # keep the input's type for a value that is only a placeholder
            return values.get(whole.group(1))
        return _fill(obj, values, encode=False)
    if isinstance(obj, dict):
        return {k: _fill_body(v, values) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_fill_body(v, values) for v in obj]
    return obj


def _default_resolver(host: str) -> list[str]:
    try:
        return sorted({info[4][0] for info in socket.getaddrinfo(host, None)})
    except socket.gaierror as exc:
        raise ToolRefused(f"could not resolve {host}: {exc}") from None


def check_destination(url: str, spec: ServerSpec, ctx: ExecContext) -> str:
    """Refuse hosts outside the allowlist and (unless allowed) any non-public IP address."""
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("https", "http"):
        raise ToolRefused("only http(s) URLs are allowed")
    host = (parts.hostname or "").lower()
    if not host:
        raise ToolRefused("the URL has no host")
    if parts.username or parts.password:
        raise ToolRefused("URLs with credentials are not allowed")
    if not host_allowed(host, spec.allowed_hosts):
        raise ToolRefused(f"host {host!r} is not in this server's allowed_hosts")
    if host in ctx.trusted_hosts:
        return host
    try:
        addresses = [host] if ipaddress.ip_address(host) else []
    except ValueError:
        addresses = (ctx.resolver or _default_resolver)(host)
    if not addresses:
        raise ToolRefused(f"could not resolve {host}")
    if not spec.allow_private_network:
        for a in addresses:
            ip = ipaddress.ip_address(a.split("%")[0])
            if not ip.is_global:
                raise ToolRefused(f"{host} resolves to a private or local address ({a}); "
                                  "set allow_private_network: true only for a trusted internal API")
    return host


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


def _urllib_transport(method, url, headers, body, timeout, max_bytes):
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        resp = opener.open(req, timeout=timeout)
    except urllib.error.HTTPError as err:
        resp = err
    with resp:
        data = resp.read(max_bytes + 1)
        return resp.status if hasattr(resp, "status") else resp.code, dict(resp.headers.items()), data


def _select(data, path: str):
    """Tiny JSON path: a.b[0].c and a.items[*].name."""
    current = [data]
    for part in re.findall(r"[^.\[\]]+|\[\d+\]|\[\*\]", path):
        nxt = []
        for item in current:
            if part == "[*]":
                if isinstance(item, list):
                    nxt.extend(item)
            elif part.startswith("["):
                i = int(part[1:-1])
                if isinstance(item, list) and -len(item) <= i < len(item):
                    nxt.append(item[i])
            elif isinstance(item, dict) and part in item:
                nxt.append(item[part])
        current = nxt
    wildcard = "[*]" in path
    if not current:
        return None
    return current if wildcard else current[0]


def run_http(spec: ServerSpec, h: HttpHandler, values: dict, ctx: ExecContext) -> str:
    url = _fill(h.url, values, encode=True)
    query = {k: _fill(v, values, encode=False) for k, v in h.query.items()}
    query = {k: v for k, v in query.items() if v != ""}
    if query:
        url += ("&" if "?" in url else "?") + urllib.parse.urlencode(query)
    check_destination(url, spec, ctx)

    headers = {"Accept": "application/json", "User-Agent": "mcpfactory/1.0"}
    for k, v in h.headers.items():
        missing = [n for n in ENV_REF.findall(v) if not ctx.env.get(n)]
        if missing:
            raise ToolRefused(f"environment variable(s) {missing} are not set on the server")
        headers[k] = ENV_REF.sub(lambda m: ctx.env[m.group(1)], v)
    body = None
    if h.json_body is not None:
        body = json.dumps(_fill_body(h.json_body, values)).encode()
        headers["Content-Type"] = "application/json"

    transport = ctx.transport or _urllib_transport
    started = time.perf_counter()
    try:
        status, resp_headers, data = transport(h.method, url, headers, body, h.timeout_s, h.max_bytes)
    except (urllib.error.URLError, socket.timeout, TimeoutError, OSError) as exc:
        raise ToolRefused(f"request failed: {getattr(exc, 'reason', exc)}") from None
    ms = (time.perf_counter() - started) * 1000
    if len(data) > h.max_bytes:
        raise ToolRefused(f"reply is larger than the {h.max_bytes} byte limit")
    if 300 <= status < 400:
        return f"HTTP {status}: the API answered with a redirect, which this server does not follow."
    text = data.decode("utf-8", errors="replace")
    ctype = {k.lower(): v for k, v in resp_headers.items()}.get("content-type", "")
    parsed: Any = None
    if "json" in ctype or text[:1] in "{[":
        try:
            parsed = json.loads(text)
        except ValueError:
            parsed = None
    if status >= 400:
        return f"HTTP {status} error from {urllib.parse.urlsplit(url).hostname}: {text[:500]}"
    if parsed is not None and h.select:
        parsed = _select(parsed, h.select)
    if parsed is not None:
        return _json(parsed)
    return f"HTTP {status} ({ms:.0f} ms)\n{text}"


# --- sql ----------------------------------------------------------------------------------------------
_ALLOWED_SQL_ACTIONS = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION}
if hasattr(sqlite3, "SQLITE_RECURSIVE"):
    _ALLOWED_SQL_ACTIONS.add(sqlite3.SQLITE_RECURSIVE)
_ALLOWED_FUNCTIONS = {
    "abs", "avg", "count", "max", "min", "sum", "total", "group_concat", "length", "lower", "upper", "trim",
    "ltrim", "rtrim", "substr", "substring", "replace", "instr", "round", "coalesce", "ifnull", "nullif",
    "date", "time", "datetime", "julianday", "strftime", "unixepoch", "cast", "like", "glob", "printf",
    "format", "iif", "typeof", "json_extract", "json", "json_array", "json_object", "row_number", "rank",
    "dense_rank", "lag", "lead", "first_value", "last_value", "ntile",
}


def _authorizer(action, arg1, arg2, dbname, source):
    if action == sqlite3.SQLITE_FUNCTION:
        return sqlite3.SQLITE_OK if (arg2 or "").lower() in _ALLOWED_FUNCTIONS else sqlite3.SQLITE_DENY
    if action in _ALLOWED_SQL_ACTIONS:
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def resolve_inside(base: Path, rel: str, what: str) -> Path:
    p = (base / rel).resolve()
    if not p.is_relative_to(base.resolve()):
        raise ToolRefused(f"the {what} must be inside the spec's folder")
    return p


def open_readonly(db_path: Path, timeout_s: float = 5) -> sqlite3.Connection:
    if not db_path.is_file():
        raise ToolRefused(f"database file not found: {db_path.name}")
    conn = sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True, timeout=timeout_s, check_same_thread=False)
    conn.execute("PRAGMA query_only = ON")
    conn.set_authorizer(_authorizer)
    deadline = time.monotonic() + timeout_s
    conn.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 10_000)
    return conn


def run_sql(h: SqlHandler, values: dict, ctx: ExecContext) -> str:
    db = resolve_inside(ctx.base_dir, h.database, "database")
    if h.query_from_param:
        sql, params = values[h.query_from_param].strip().rstrip(";").strip(), {}
        if not re.match(r"^(select|with)\b", sql, re.I):
            raise ToolRefused("only SELECT queries are allowed")
    else:
        sql, params = h.query, {k: values.get(k) for k in h.placeholders()}
    conn = open_readonly(db, h.timeout_s)
    try:
        cur = conn.execute(sql, params)
        cols = [d[0] for d in cur.description or []]
        rows = cur.fetchmany(h.max_rows + 1)
    except sqlite3.DatabaseError as exc:
        msg = str(exc)
        if "not authorized" in msg or "prohibited" in msg or "readonly" in msg:
            raise ToolRefused("refused: this tool can only read with plain SELECT statements") from None
        if "interrupted" in msg:
            raise ToolRefused(f"query took longer than {h.timeout_s:g}s and was stopped") from None
        if "one statement at a time" in msg:
            raise ToolRefused("only one SQL statement is allowed") from None
        raise ToolInputError(f"SQL error: {msg}") from None
    except sqlite3.Warning as exc:  # e.g. several statements
        raise ToolRefused(f"only one SQL statement is allowed ({exc})") from None
    finally:
        conn.close()
    more = len(rows) > h.max_rows
    result = {"columns": cols, "rows": [dict(zip(cols, r)) for r in rows[: h.max_rows]],
              "row_count": min(len(rows), h.max_rows)}
    if more:
        result["note"] = f"only the first {h.max_rows} rows are shown; narrow the query"
    return _json(result)


# --- files --------------------------------------------------------------------------------------------
def _visible_files(root: Path, h: FileHandler):
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root)
        if p.is_file() and not any(part.startswith(".") for part in rel.parts) \
                and p.suffix.lower() in h.extensions and not BLOCKED_NAMES.search(str(rel)):
            if p.resolve().is_relative_to(root):
                yield p, rel


def run_file(h: FileHandler, values: dict, ctx: ExecContext) -> str:
    root = resolve_inside(ctx.base_dir, h.root, "folder")
    if not root.is_dir():
        raise ToolRefused(f"folder not found: {h.root}")
    if h.operation == "list":
        files = [{"path": rel.as_posix(), "bytes": p.stat().st_size} for p, rel in _visible_files(root, h)]
        return _json({"files": files[: h.max_results], "total": len(files)})
    if h.operation == "read":
        rel = values["path"].replace("\\", "/").lstrip("/")
        target = (root / rel).resolve()
        if not target.is_relative_to(root) or BLOCKED_NAMES.search(rel) or any(
                part.startswith(".") for part in Path(rel).parts):
            raise ToolRefused("that path is outside the shared folder")
        if not target.is_file():
            raise ToolInputError(f"no such file: {rel}. Use the list tool to see the files.")
        if target.suffix.lower() not in h.extensions:
            raise ToolRefused(f"{target.suffix or 'this'} files are not shared")
        data = target.read_bytes()[: h.max_bytes + 1]
        text = data[: h.max_bytes].decode("utf-8", errors="replace")
        return text + ("\n... [file truncated]" if len(data) > h.max_bytes else "")
    # search
    q = values["query"].strip().lower()
    if len(q) < 2:
        raise ToolInputError("the search text must have at least 2 characters")
    words = [w for w in re.split(r"\s+", q) if w]
    hits = []
    for p, rel in _visible_files(root, h):
        try:
            lines = p.read_text(encoding="utf-8", errors="replace")[: h.max_bytes].splitlines()
        except OSError:
            continue
        for i, line in enumerate(lines, 1):
            low = line.lower()
            score = sum(w in low for w in words)
            if score:
                hits.append((score, rel.as_posix(), i, line.strip()[:240]))
    hits.sort(key=lambda x: (-x[0], x[1], x[2]))
    return _json({"query": values["query"], "matches": [
        {"file": f, "line": n, "text": t} for _, f, n, t in hits[: h.max_results]], "total_matches": len(hits)})


# --- template and lookup ------------------------------------------------------------------------------
def run_template(h: TemplateHandler, values: dict) -> str:
    computed = dict(values)
    for name, expr in h.compute.items():
        try:
            computed[name] = safeexpr.evaluate(expr, computed)
        except safeexpr.ExprError as exc:
            raise ToolInputError(f"could not compute {name}: {exc}") from None
    try:
        return string.Formatter().vformat(h.text, (), computed)
    except (KeyError, ValueError) as exc:
        raise ToolInputError(f"could not fill the template: {exc}") from None


def run_lookup(h: LookupHandler, values: dict, ctx: ExecContext) -> str:
    path = resolve_inside(ctx.base_dir, h.csv, "CSV file")
    if not path.is_file():
        raise ToolRefused(f"CSV file not found: {h.csv}")
    key = str(values[h.key_param]).strip().lower()
    with path.open(newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        if h.key_column not in (reader.fieldnames or []):
            raise ToolRefused(f"column {h.key_column!r} is not in {h.csv}")
        rows = []
        for row in reader:
            cell = (row.get(h.key_column) or "").strip().lower()
            if (cell == key) if h.match == "exact" else (key in cell):
                rows.append({c: row.get(c) for c in (h.columns or reader.fieldnames)})
                if len(rows) > h.max_rows:
                    break
    more = len(rows) > h.max_rows
    out = {"matches": rows[: h.max_rows], "count": min(len(rows), h.max_rows)}
    if not rows:
        out["note"] = f"nothing matched {values[h.key_param]!r} in column {h.key_column}"
    if more:
        out["note"] = f"more than {h.max_rows} rows matched; be more specific"
    return _json(out)
