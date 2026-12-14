"""Deterministic importers: OpenAPI 3 document, SQLite database, or a folder of documents -> tools."""
from __future__ import annotations

import csv
import re
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlsplit

import yaml

from .spec import (FileHandler, HttpHandler, LookupHandler, Param, ServerSpec, SqlHandler, ToolSpec)

TYPE_MAP = {"string": "string", "integer": "integer", "number": "number", "boolean": "boolean"}


def snake(text: str, limit: int = 60) -> str:
    s = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", text)
    s = re.sub(r"[^a-zA-Z0-9]+", "_", s).strip("_").lower()
    if not s or not s[0].isalpha():
        s = "t_" + s
    return s[:limit]


def env_name(text: str) -> str:
    return re.sub(r"[^A-Z0-9]+", "_", text.upper()).strip("_")[:40] or "API"


@dataclass
class ImportResult:
    tools: list[ToolSpec] = field(default_factory=list)
    allowed_hosts: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)


def merge(spec: ServerSpec, result: ImportResult) -> ServerSpec:
    """Add imported tools to a spec, renaming on collision."""
    data = spec.model_dump()
    names = {t["name"].lower() for t in data["tools"]}
    for t in result.tools:
        d = t.model_dump()
        base, i = d["name"], 2
        while d["name"].lower() in names:
            d["name"] = f"{base[:60]}_{i}"
            i += 1
        names.add(d["name"].lower())
        data["tools"].append(d)
    data["allowed_hosts"] = sorted(set(data["allowed_hosts"]) | set(result.allowed_hosts))
    return ServerSpec.model_validate(data)


# --- OpenAPI ------------------------------------------------------------------------------------------
@dataclass
class Operation:
    key: str            # "GET /orders/{order_id}"
    method: str
    path: str
    op_id: str
    summary: str
    op: dict

    @property
    def writes(self) -> bool:
        return self.method != "GET"


def parse_openapi(text: str) -> dict:
    doc = yaml.safe_load(text)
    if not isinstance(doc, dict) or not str(doc.get("openapi", "")).startswith("3"):
        raise ValueError("this is not an OpenAPI 3 document (the 'openapi: 3.x' field is missing)")
    if not doc.get("paths"):
        raise ValueError("the document has no paths")
    return doc


def list_operations(doc: dict) -> list[Operation]:
    ops = []
    for path, item in (doc.get("paths") or {}).items():
        if not isinstance(item, dict):
            continue
        shared = item.get("parameters") or []
        for method in ("get", "post", "put", "patch", "delete"):
            op = item.get(method)
            if not isinstance(op, dict):
                continue
            op = {**op, "parameters": shared + (op.get("parameters") or [])}
            op_id = op.get("operationId") or f"{method}_{path}"
            ops.append(Operation(f"{method.upper()} {path}", method.upper(), path, op_id,
                                 (op.get("summary") or op.get("description") or "").strip(), op))
    return ops


def _resolve(doc: dict, obj: Any) -> Any:
    if isinstance(obj, dict) and "$ref" in obj and str(obj["$ref"]).startswith("#/"):
        node: Any = doc
        for part in obj["$ref"][2:].split("/"):
            node = node.get(part, {}) if isinstance(node, dict) else {}
        return node
    return obj


def _param_from_schema(name: str, schema: dict, required: bool, description: str) -> Param:
    t = TYPE_MAP.get(schema.get("type", "string"), "string")
    kw: dict[str, Any] = dict(name=re.sub(r"[^a-zA-Z0-9_]", "_", name)[:64], type=t,
                              description=(description or schema.get("description") or "")[:300],
                              required=required)
    if schema.get("enum"):
        kw["enum"] = [e for e in schema["enum"] if isinstance(e, (str, int, float))][:50] or None
    if t in ("integer", "number"):
        kw["minimum"] = schema.get("minimum")
        kw["maximum"] = schema.get("maximum")
    if t == "string":
        kw["max_length"] = min(int(schema.get("maxLength", 200)), 20000)
        if schema.get("pattern"):
            try:
                re.compile(schema["pattern"])
                kw["pattern"] = schema["pattern"]
            except re.error:
                pass
    if "default" in schema and isinstance(schema["default"], (str, int, float, bool)):
        kw["default"] = schema["default"]
    return Param(**kw)


def import_openapi(doc: dict, selected: Optional[set[str]] = None, *, prefix: str = "") -> ImportResult:
    """One tool per selected operation. By default only GET operations are selected."""
    res = ImportResult()
    servers = doc.get("servers") or []
    base = (servers[0].get("url") if servers and isinstance(servers[0], dict) else "") or ""
    if not base.startswith(("https://", "http://")):
        raise ValueError("the document needs an absolute servers[0].url such as https://api.example.com/v1")
    base = base.rstrip("/")
    host = urlsplit(base).hostname or ""
    res.allowed_hosts.append(host)

    title = (doc.get("info") or {}).get("title") or host
    token_env = env_name(title.split("(")[0]) + "_TOKEN"
    headers: dict[str, str] = {}
    schemes = ((doc.get("components") or {}).get("securitySchemes") or {})
    for sch in schemes.values():
        sch = _resolve(doc, sch)
        if sch.get("type") == "http" and sch.get("scheme", "").lower() == "bearer":
            headers["Authorization"] = f"Bearer ${{{token_env}}}"
            break
        if sch.get("type") == "apiKey" and sch.get("in") == "header":
            headers[sch.get("name", "X-API-Key")] = f"${{{env_name(title.split('(')[0])}_API_KEY}}"
            break
    if headers:
        res.notes.append("Credentials come from environment variables: " + ", ".join(
            sorted({m for v in headers.values() for m in re.findall(r"\$\{(\w+)\}", v)})))

    for op in list_operations(doc):
        if selected is None and op.writes:
            res.skipped.append(f"{op.key} (changes data; select it explicitly to include)")
            continue
        if selected is not None and op.key not in selected:
            continue
        params: list[Param] = []
        query: dict[str, str] = {}
        for p in op.op.get("parameters") or []:
            p = _resolve(doc, p)
            where = p.get("in")
            if where not in ("path", "query"):
                continue
            schema = _resolve(doc, p.get("schema") or {})
            param = _param_from_schema(p["name"], schema, bool(p.get("required") or where == "path"),
                                       p.get("description", ""))
            if param.name in {x.name for x in params}:
                continue
            params.append(param)
            if where == "query":
                query[p["name"]] = "{" + param.name + "}"
        body = None
        rb = _resolve(doc, op.op.get("requestBody") or {})
        schema = _resolve(doc, (((rb.get("content") or {}).get("application/json") or {}).get("schema")) or {})
        if schema.get("type") == "object":
            body = {}
            req = set(schema.get("required") or [])
            for name, ps in (schema.get("properties") or {}).items():
                ps = _resolve(doc, ps)
                if ps.get("type") in ("object", "array"):
                    continue
                param = _param_from_schema(name, ps, name in req, ps.get("description", ""))
                if param.name in {x.name for x in params}:
                    continue
                params.append(param)
                body[name] = "{" + param.name + "}"
        url = base + re.sub(r"\{([^}]+)\}", lambda m: "{" + re.sub(r"[^a-zA-Z0-9_]", "_", m.group(1)) + "}",
                            op.path)
        desc = op.summary or f"{op.method} {op.path} on {title}."
        if len(desc.split()) < 8:
            desc = f"{desc.rstrip('.')}. Calls {op.method} {op.path} on {title}."
        if op.writes:
            desc += " This CHANGES data on the server."
        try:
            tool = ToolSpec(name=(prefix + snake(op.op_id))[:64], description=desc[:1000], params=params,
                            handler=HttpHandler(method=op.method, url=url, query=query, json_body=body,
                                                headers=dict(headers)),
                            writes=op.writes, rate_limit_per_minute=30 if op.writes else 60)
        except Exception as exc:  # a strange operation should not stop the others
            res.skipped.append(f"{op.key}: {exc}")
            continue
        res.tools.append(tool)
    return res


# --- SQLite -------------------------------------------------------------------------------------------
def _affinity(decl: str) -> str:
    d = (decl or "").upper()
    if "INT" in d:
        return "integer"
    if any(x in d for x in ("REAL", "FLOA", "DOUB", "NUM", "DEC")):
        return "number"
    return "string"


def describe_sqlite(db: Path) -> dict[str, list[dict]]:
    con = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True)
    try:
        tables = [r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type IN ('table','view') AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        out = {}
        for t in tables:
            cols = con.execute(f'PRAGMA table_info("{t}")').fetchall()
            idx_cols = set()
            for idx in con.execute(f'PRAGMA index_list("{t}")').fetchall():
                for ic in con.execute(f'PRAGMA index_info("{idx[1]}")').fetchall():
                    idx_cols.add(ic[2])
            out[t] = [{"name": c[1], "type": c[2], "pk": bool(c[5]), "indexed": c[1] in idx_cols} for c in cols]
        return out
    finally:
        con.close()


def import_sqlite(db: Path, base_dir: Path, *, include_run_select: bool = True) -> ImportResult:
    res = ImportResult()
    rel = Path(db).resolve().relative_to(base_dir.resolve()).as_posix()
    schema = describe_sqlite(db)
    if not schema:
        raise ValueError("the database has no tables")
    stem = snake(Path(db).stem, 20)
    res.tools.append(ToolSpec(
        name=f"{stem}_list_tables",
        description=f"List the tables in the {Path(db).name} database with their CREATE statements "
                    "(column names and types). Call this first to learn the schema.",
        handler=SqlHandler(database=rel, query="SELECT name, sql FROM sqlite_master WHERE type IN ('table','view') "
                                                "AND name NOT LIKE 'sqlite_%' ORDER BY name")))
    for table, cols in schema.items():
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", table):
            res.skipped.append(f"table {table!r}: unusual name")
            continue
        keys = [c for c in cols if c["pk"]] + [c for c in cols if not c["pk"] and (c["indexed"] or
                                                                                    c["name"].endswith("_id"))]
        seen = set()
        for c in keys[:3]:
            if c["name"] in seen or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", c["name"]):
                continue
            seen.add(c["name"])
            unique = c["pk"]
            verb = "get" if unique else "list"
            res.tools.append(ToolSpec(
                name=snake(f"{verb}_{table}_by_{c['name']}"),
                description=(f"{'Get the row' if unique else 'List rows'} in table {table} where {c['name']} "
                             f"equals the given value. Columns: {', '.join(x['name'] for x in cols)}."),
                params=[Param(name=c["name"], type=_affinity(c["type"]), description=f"{table}.{c['name']}")],
                handler=SqlHandler(database=rel, query=f'SELECT * FROM "{table}" WHERE "{c["name"]}" = :{c["name"]}',
                                   max_rows=1 if unique else 50)))
    if include_run_select:
        res.tools.append(ToolSpec(
            name=f"{stem}_run_select",
            description=f"Run one read-only SELECT on {Path(db).name} when the lookup tools are not enough. "
                        "Only SELECT/WITH is accepted; the database engine refuses writes, PRAGMA and ATTACH. "
                        "Use LIMIT.",
            params=[Param(name="sql", description="one SELECT statement", max_length=4000)],
            handler=SqlHandler(database=rel, query_from_param="sql", max_rows=100),
            rate_limit_per_minute=30))
        res.notes.append("run_select lets the agent write its own SELECT. It cannot change data, but it can read "
                         "every table in the file. Remove it if some tables are private.")
    return res


# --- folder -------------------------------------------------------------------------------------------
def import_folder(folder: Path, base_dir: Path) -> ImportResult:
    res = ImportResult()
    folder = Path(folder).resolve()
    rel = folder.relative_to(base_dir.resolve()).as_posix()
    label = snake(folder.name, 20)
    docs = [p for p in folder.rglob("*") if p.is_file() and p.suffix.lower() in (".md", ".txt")]
    if docs:
        common = dict(root=rel, extensions=[".md", ".txt"])
        res.tools += [
            ToolSpec(name=f"{label}_list_documents",
                     description=f"List the documents in the {folder.name} folder (path and size).",
                     handler=FileHandler(operation="list", **common)),
            ToolSpec(name=f"{label}_search_documents",
                     description=f"Search the {folder.name} documents for words and get the matching lines with "
                                 "file names. Use it before answering policy or how-to questions.",
                     params=[Param(name="query", description="words to look for")],
                     handler=FileHandler(operation="search", **common)),
            ToolSpec(name=f"{label}_read_document",
                     description=f"Read one document from the {folder.name} folder by its path from the list tool.",
                     params=[Param(name="path", description="path as shown by the list tool")],
                     handler=FileHandler(operation="read", **common)),
        ]
    for p in sorted(folder.rglob("*.csv")):
        res.tools.append(csv_lookup_tool(p, base_dir))
    if not res.tools:
        raise ValueError("no .md, .txt or .csv files in that folder")
    return res


def csv_lookup_tool(path: Path, base_dir: Path) -> ToolSpec:
    with path.open(newline="", encoding="utf-8-sig") as f:
        header = next(csv.reader(f), [])
    if not header:
        raise ValueError(f"{path.name} has no header row")
    key = next((h for h in header if re.search(r"name|product|title", h, re.I)), header[0])
    rel = path.resolve().relative_to(base_dir.resolve()).as_posix()
    return ToolSpec(
        name=snake(f"lookup_{path.stem}"),
        description=f"Find rows in {path.name} whose {key} contains the given text. "
                    f"Columns: {', '.join(header)}.",
        params=[Param(name="key", description=f"text to find in the {key} column")],
        handler=LookupHandler(csv=rel, key_column=key, key_param="key", match="contains"))
