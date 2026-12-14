"""Turn plain-language needs into a ServerSpec.

With Claude: Claude reads the needs plus an inventory of the workspace (databases with their schema,
OpenAPI operations, folders, CSV files) and returns a PlanDraft through structured output. Each draft
tool is then converted by fixed code into a ToolSpec and validated; anything invalid is dropped with a
note. Claude never writes code, and it cannot invent handler types.

Offline: a keyword planner finds the files, folders and hosts the text mentions and runs the same
importers, so the demo works with no API key.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, Optional

from pydantic import BaseModel, Field

from . import llm
from .importers import (ImportResult, csv_lookup_tool, describe_sqlite, import_folder, import_openapi,
                        import_sqlite, list_operations, merge, parse_openapi, snake)
from .spec import (FileHandler, HttpHandler, LookupHandler, Param, ServerSpec, SqlHandler, TemplateHandler,
                   ToolSpec, explain_errors)

READ_ONLY = re.compile(r"\b(never|must not|mustn't|should not|shouldn't|do not|don't|no)\b[^.]{0,40}"
                       r"\b(change|modify|delete|write|update|cancel|refund)", re.I)


@dataclass
class Plan:
    spec: ServerSpec
    notes: list[str] = field(default_factory=list)
    source: str = "offline rules"


# --- workspace inventory -----------------------------------------------------------------------------
@dataclass
class Inventory:
    base_dir: Path
    databases: dict[str, dict] = field(default_factory=dict)      # rel path -> schema
    openapi: dict[str, dict] = field(default_factory=dict)        # rel path -> parsed doc
    folders: list[str] = field(default_factory=list)
    csvs: list[str] = field(default_factory=list)

    def describe(self) -> str:
        lines = [f"Workspace files (paths are relative to the workspace):"]
        for rel, schema in self.databases.items():
            lines.append(f"- SQLite database {rel}:")
            for t, cols in schema.items():
                lines.append(f"    table {t}({', '.join(c['name'] + (' PK' if c['pk'] else '') for c in cols)})")
        for rel, doc in self.openapi.items():
            host = ((doc.get("servers") or [{}])[0].get("url", ""))
            lines.append(f"- OpenAPI document {rel} for {host}:")
            for op in list_operations(doc):
                lines.append(f"    {op.key}  ({op.summary[:80]})")
        for f in self.folders:
            lines.append(f"- folder {f}")
        for c in self.csvs:
            lines.append(f"- CSV file {c}")
        return "\n".join(lines)


def scan_workspace(base_dir: Path) -> Inventory:
    base_dir = Path(base_dir).resolve()
    inv = Inventory(base_dir)
    for p in sorted(base_dir.rglob("*")):
        rel = p.relative_to(base_dir)
        if any(part.startswith(".") for part in rel.parts):
            continue
        r = rel.as_posix()
        if p.is_file() and p.suffix.lower() in (".db", ".sqlite", ".sqlite3"):
            try:
                inv.databases[r] = describe_sqlite(p)
            except Exception:
                pass
        elif p.is_file() and p.suffix.lower() in (".yaml", ".yml", ".json") and p.parent != base_dir:
            try:
                inv.openapi[r] = parse_openapi(p.read_text(encoding="utf-8"))
            except Exception:
                pass
        elif p.is_file() and p.suffix.lower() == ".csv":
            inv.csvs.append(r)
        elif p.is_dir() and any(x.suffix.lower() in (".md", ".txt") for x in p.rglob("*") if x.is_file()):
            inv.folders.append(r)
    return inv


# --- offline planner ---------------------------------------------------------------------------------
def _server_name(text: str) -> str:
    for word, name in (("support", "support-agent-tools"), ("sales", "sales-agent-tools"),
                       ("hr", "hr-agent-tools"), ("finance", "finance-agent-tools"),
                       ("inventory", "inventory-agent-tools")):
        if re.search(rf"\b{word}\b", text, re.I):
            return name
    return "custom-agent-tools"


UNIT_TOOLS = [
    ToolSpec(name="convert_length", description="Convert a length between centimetres and inches (both directions).",
             params=[Param(name="value", type="number"), Param(name="unit", enum=["cm", "inch"],
                                                                     description="unit of the value given")],
             handler=TemplateHandler(text="{value} {unit} = {cm_to_inch:.2f} inch if cm, or {inch_to_cm:.2f} cm if inch",
                                     compute={"cm_to_inch": "{value} / 2.54", "inch_to_cm": "{value} * 2.54"})),
    ToolSpec(name="convert_weight", description="Convert a weight between kilograms and pounds (both directions).",
             params=[Param(name="value", type="number"), Param(name="unit", enum=["kg", "lb"],
                                                                     description="unit of the value given")],
             handler=TemplateHandler(text="{value} {unit} = {kg_to_lb:.2f} lb if kg, or {lb_to_kg:.2f} kg if lb",
                                     compute={"kg_to_lb": "{value} * 2.20462", "lb_to_kg": "{value} / 2.20462"})),
]
GST_TOOL = ToolSpec(
    name="gst_breakup", description="Split a GST-inclusive price into the base price and the GST amount.",
    params=[Param(name="price", type="number", minimum=0), Param(name="rate_percent", type="number", default=18,
                                                                 minimum=0, maximum=28, required=False)],
    handler=TemplateHandler(text="Base price {base:.2f} + GST {gst:.2f} ({rate_percent}%) = {price:.2f}",
                            compute={"base": "{price} / (1 + {rate_percent} / 100)",
                                     "gst": "{price} - {price} / (1 + {rate_percent} / 100)"}))


def plan_offline(needs: str, base_dir: Path) -> Plan:
    inv = scan_workspace(base_dir)
    spec = ServerSpec(name=_server_name(needs), description=needs.strip()[:500],
                      instructions="Use these tools to answer from real data. Say when a tool returns nothing "
                                   "instead of guessing.")
    notes: list[str] = []
    text = needs.lower()
    read_only = bool(READ_ONLY.search(needs))

    def find(name: str, pool) -> Optional[str]:
        name = name.lower().strip("./")
        for rel in pool:
            if rel.lower() == name or rel.lower().endswith("/" + name) or Path(rel).name.lower() == name:
                return rel
        return None

    used = set()
    for m in re.finditer(r"[\w\-./]+\.(?:db|sqlite3?|csv)\b", needs, re.I):
        fname = m.group(0)
        if (rel := find(fname, inv.databases)) and rel not in used:
            used.add(rel)
            res = import_sqlite(base_dir / rel, base_dir, include_run_select=not re.search(r"only look ?ups?", text))
            spec = merge(spec, res)
            notes.append(f"{rel}: {len(res.tools)} database tools (read-only)")
            notes += res.notes
        elif (rel := find(fname, inv.csvs)) and rel not in used:
            used.add(rel)
            spec = merge(spec, ImportResult(tools=[csv_lookup_tool(base_dir / rel, base_dir)]))
            notes.append(f"{rel}: a lookup tool")
        elif fname.lower().endswith((".db", ".sqlite", ".sqlite3", ".csv")) and fname not in used:
            notes.append(f"{fname} is mentioned but not in the workspace; upload it and plan again")

    hosts = {h.lower() for h in re.findall(r"\b(?:[a-z0-9-]+\.)+(?:example|com|net|org|io|in|dev|app|co|ai)\b",
                                            needs, re.I)
             if not re.search(r"\.(db|csv|md|txt|yaml|yml|json)$", h, re.I)}
    for host in sorted(hosts):
        doc_rel = next((rel for rel, doc in inv.openapi.items()
                        if host in str((doc.get("servers") or [{}])[0].get("url", "")).lower()), None)
        if doc_rel:
            doc = inv.openapi[doc_rel]
            selected = None
            if not read_only:
                selected = {op.key for op in list_operations(doc)
                            if not op.writes or re.search(rf"\b{re.escape(op.op_id.lower())}\b", text)}
            res = import_openapi(doc, selected)
            spec = merge(spec, res)
            notes.append(f"{host}: {len(res.tools)} API tools from {doc_rel}"
                         + (" (read-only: data-changing operations left out)" if read_only else ""))
            notes += res.notes
        else:
            stub = ToolSpec(
                name=snake(f"call_{host.split('.')[0]}_api"), enabled=False,
                description=f"TODO: placeholder for an API at {host}. Replace the URL and inputs with a real "
                            "endpoint, or import its OpenAPI document, then enable it.",
                params=[Param(name="id", description="identifier to look up")],
                handler=HttpHandler(url=f"https://{host}/TODO/{{id}}"))
            spec = merge(spec, ImportResult(tools=[stub], allowed_hosts=[host]))
            notes.append(f"{host}: no OpenAPI document in the workspace, so a disabled placeholder was added. "
                         "Import the API's OpenAPI file for real tools.")

    for m in re.finditer(r"\b(?:the\s+)?([\w\-]+)\s+(?:folder|directory)|\b(?:folder|directory)\s+([\w\-]+)",
                         needs, re.I):
        word = (m.group(1) or m.group(2) or "").lower()
        rel = find(word, inv.folders) if word else None
        if rel and rel not in used:
            used.add(rel)
            res = import_folder(base_dir / rel, base_dir)
            res.tools = [t for t in res.tools if not isinstance(t.handler, LookupHandler)
                         or t.handler.csv not in used]
            spec = merge(spec, res)
            notes.append(f"{rel}: {len(res.tools)} document tools")

    if re.search(r"\b(convert|conversion|units?|inch|kg|pounds?)\b", text):
        spec = merge(spec, ImportResult(tools=UNIT_TOOLS))
        notes.append("unit conversion tools")
    if re.search(r"\b(gst|tax breakup|tax)\b", text):
        spec = merge(spec, ImportResult(tools=[GST_TOOL]))
        notes.append("a GST calculator")
    if not spec.tools:
        notes.append("Nothing in the text matched the workspace. Mention file names (orders.db, price_list.csv), "
                     "folder names or API hosts, or use the Import tab.")
    if read_only:
        notes.append("The text asks for no changes, so only read tools were created.")
    return Plan(spec, notes, "offline rules")


# --- Claude planner -----------------------------------------------------------------------------------
class DraftParam(BaseModel):
    name: str
    type: Literal["string", "integer", "number", "boolean"] = "string"
    description: str = ""
    required: bool = True


class DraftCompute(BaseModel):
    name: str
    expression: str


class DraftTool(BaseModel):
    name: str = Field(description="snake_case, unique")
    description: str = Field(description="for the agent: what it returns and when to use it (1-3 sentences)")
    kind: Literal["openapi_operation", "sql_query", "sql_run_select", "folder_search", "folder_read",
                  "folder_list", "csv_lookup", "template"]
    openapi_file: Optional[str] = None
    operation: Optional[str] = Field(default=None, description='exactly as listed, e.g. "GET /orders/{order_id}"')
    database: Optional[str] = None
    sql: Optional[str] = Field(default=None, description="one SELECT with :named parameters matching params")
    folder: Optional[str] = None
    csv_file: Optional[str] = None
    key_column: Optional[str] = None
    template_text: Optional[str] = Field(default=None, description="text with {param} fields")
    compute: list[DraftCompute] = Field(default_factory=list, description="arithmetic only, e.g. {cm} / 2.54")
    params: list[DraftParam] = Field(default_factory=list)


class PlanDraft(BaseModel):
    server_name: str = Field(description="lowercase-with-dashes")
    instructions: str = Field(description="2-4 sentences for the agent on how to use these tools")
    tools: list[DraftTool]
    open_questions: list[str] = Field(default_factory=list, description="things a person should confirm")


SYSTEM = """You design MCP tool servers for AI agents. You never write code. You choose tools from a fixed
menu of declarative kinds and from the resources that actually exist in the workspace inventory.

Rules:
- Use only files, tables, folders and API operations listed in the inventory. Do not invent endpoints.
- Prefer a few precise tools over many broad ones (aim for 3-12). Each description says what the tool returns
  and when an agent should use it.
- Read-only by default. Include an API operation that changes data (POST/PUT/PATCH/DELETE) only if the needs
  clearly ask the agent to do that action; never if they say the agent must not change data.
- sql_query: one SELECT with :named parameters; every :name must be a param. sql_run_select only if ad-hoc
  questions over the data are clearly needed.
- template: text with {param} fields plus optional arithmetic in compute (numbers, + - * / ( ), round).
- List anything a person must confirm (credentials, unclear scope) in open_questions."""


def _draft_to_tool(d: DraftTool, inv: Inventory) -> tuple[Optional[ToolSpec], list[str], str]:
    """Returns (tool, allowed hosts, note)."""
    params = [Param(name=p.name, type=p.type, description=p.description[:300], required=p.required)
              for p in d.params]
    common = dict(name=snake(d.name), description=d.description[:1000], params=params)
    if d.kind == "openapi_operation":
        doc = inv.openapi.get(d.openapi_file or "") or (next(iter(inv.openapi.values())) if len(inv.openapi) == 1 else None)
        if not doc:
            return None, [], f"{d.name}: unknown OpenAPI file {d.openapi_file!r}"
        res = import_openapi(doc, {d.operation or ""})
        if not res.tools:
            return None, [], f"{d.name}: operation {d.operation!r} is not in the document"
        t = res.tools[0].model_copy(update={"name": snake(d.name), "description": d.description[:1000]
                                            + (" This CHANGES data on the server." if res.tools[0].writes else "")})
        return ToolSpec.model_validate(t.model_dump()), res.allowed_hosts, ""
    if d.kind in ("sql_query", "sql_run_select"):
        if d.database not in inv.databases:
            return None, [], f"{d.name}: unknown database {d.database!r}"
        if d.kind == "sql_run_select":
            return ToolSpec(**{**common, "params": [Param(name="sql", description="one SELECT", max_length=4000)]},
                            handler=SqlHandler(database=d.database, query_from_param="sql")), [], ""
        return ToolSpec(**common, handler=SqlHandler(database=d.database, query=d.sql or "")), [], ""
    if d.kind.startswith("folder_"):
        if d.folder not in inv.folders:
            return None, [], f"{d.name}: unknown folder {d.folder!r}"
        op = d.kind.removeprefix("folder_")
        need = {"search": [Param(name="query", description="words to look for")],
                "read": [Param(name="path", description="path from the list tool")], "list": []}[op]
        return ToolSpec(**{**common, "params": need}, handler=FileHandler(root=d.folder, operation=op)), [], ""
    if d.kind == "csv_lookup":
        if d.csv_file not in inv.csvs:
            return None, [], f"{d.name}: unknown CSV file {d.csv_file!r}"
        base = csv_lookup_tool(inv.base_dir / d.csv_file, inv.base_dir)
        h = base.handler
        if d.key_column:
            h = h.model_copy(update={"key_column": d.key_column})
        return ToolSpec(name=snake(d.name), description=d.description[:1000], params=base.params, handler=h), [], ""
    if d.kind == "template":
        return ToolSpec(**common, handler=TemplateHandler(text=d.template_text or "",
                                                          compute={c.name: c.expression for c in d.compute})), [], ""
    return None, [], f"{d.name}: unknown kind {d.kind}"


def draft_to_plan(draft: PlanDraft, inv: Inventory, needs: str) -> Plan:
    notes: list[str] = []
    tools, hosts = [], set()
    for d in draft.tools:
        try:
            tool, h, note = _draft_to_tool(d, inv)
        except Exception as exc:
            tool, h, note = None, [], f"{d.name}: dropped ({'; '.join(explain_errors(exc))})"
        if tool is None:
            notes.append(note)
            continue
        tools.append(tool)
        hosts |= set(h)
    name = re.sub(r"[^a-zA-Z0-9_-]+", "-", draft.server_name).strip("-")[:64] or "custom-agent-tools"
    if not name[0].isalpha():
        name = "s-" + name
    spec = merge(ServerSpec(name=name[:64], description=needs.strip()[:500], instructions=draft.instructions[:2000]),
                 ImportResult(tools=tools, allowed_hosts=sorted(hosts)))
    notes += [f"Confirm: {q}" for q in draft.open_questions]
    return Plan(spec, notes, "Claude")


def plan(needs: str, base_dir: Path, use_claude: bool = True) -> Plan:
    """Claude when available, otherwise (or if Claude's draft yields no tools) the offline planner."""
    if use_claude and llm.llm_available():
        inv = scan_workspace(base_dir)
        prompt = f"Needs:\n{needs.strip()}\n\n{inv.describe()}\n\nDesign the tool server."
        draft = llm.generate_structured(SYSTEM, prompt, PlanDraft, max_tokens=8000)
        if draft is not None:
            p = draft_to_plan(draft, inv, needs)
            if p.spec.tools:
                return p
            fallback = plan_offline(needs, base_dir)
            fallback.notes = ["Claude's plan had no valid tools; used the offline planner."] + p.notes + fallback.notes
            return fallback
    return plan_offline(needs, base_dir)
