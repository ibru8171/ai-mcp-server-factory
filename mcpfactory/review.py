"""Deterministic safety review and lint for a ServerSpec. Runs on every spec, however it was made."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Optional

from .spec import FileHandler, HttpHandler, LookupHandler, ServerSpec, SqlHandler, TemplateHandler

Severity = Literal["high", "medium", "low", "info"]
ORDER = {"high": 0, "medium": 1, "low": 2, "info": 3}
VAGUE = re.compile(r"^(does stuff|helper|tool|utility|misc|todo|tbd)\b", re.I)


@dataclass
class Finding:
    severity: Severity
    tool: str
    message: str

    def as_row(self) -> dict:
        return {"severity": self.severity, "tool": self.tool or "(server)", "finding": self.message}


def review(spec: ServerSpec, base_dir: Optional[Path] = None, env: Optional[dict] = None) -> list[Finding]:
    env = dict(os.environ) if env is None else env
    out: list[Finding] = []
    add = lambda sev, tool, msg: out.append(Finding(sev, tool, msg))  # noqa: E731

    if not spec.tools:
        add("medium", "", "The server has no tools yet.")
    if len(spec.tools) > 25:
        add("medium", "", f"{len(spec.tools)} tools: agents choose less reliably from long lists. "
                          "Consider splitting by task or removing rarely used tools.")
    if spec.allow_private_network:
        add("high", "", "allow_private_network is on: http tools may reach internal or loopback addresses. "
                        "Use it only for a trusted internal API, with a tight allowed_hosts list.")
    if spec.allow_tool_requests:
        add("info", "", "request_new_tool is offered. Proposals only become active after a person approves them.")
    for h in spec.allowed_hosts:
        if h.startswith("*.") and h.count(".") < 2:
            add("high", "", f"allowed host {h!r} is extremely broad")
        elif h.startswith("*."):
            add("low", "", f"wildcard host {h!r}: prefer exact host names")
    used_hosts = {t.handler.host() for t in spec.tools if isinstance(t.handler, HttpHandler)}
    for h in spec.allowed_hosts:
        if not h.startswith("*.") and h not in used_hosts:
            add("low", "", f"allowed host {h!r} is not used by any tool; remove it")

    names = [t.name.lower().replace("-", "_") for t in spec.tools]
    for i, a in enumerate(names):
        for b in names[i + 1:]:
            if a == b:
                add("medium", a, f"tools {a!r} and {b!r} differ only by - and _; agents may confuse them")

    for t in spec.tools:
        h = t.handler
        if not t.enabled:
            add("info", t.name, "disabled: it will not be served")
        if VAGUE.match(t.description) or len(t.description.split()) < 6:
            add("medium", t.name, "the description is too short or vague; say what it returns and when to use it")
        if "TODO" in t.description or "placeholder" in t.description.lower():
            add("high", t.name, "contains a placeholder; confirm the details before serving it")
        for p in t.params:
            if not p.description and p.type == "string" and p.name not in ("query", "path", "key"):
                add("low", t.name, f"input {p.name!r} has no description")
            if p.type == "string" and (p.max_length or 0) > 5000 and not isinstance(h, SqlHandler):
                add("low", t.name, f"input {p.name!r} accepts very long text ({p.max_length} chars)")

        if isinstance(h, HttpHandler):
            if t.writes:
                sev = "high" if h.method in ("DELETE", "PUT") else "medium"
                add(sev, t.name, f"{h.method} request that CHANGES data at {h.host()}. Keep it only if the agent "
                                 "really must do this, and pair it with human approval in the client "
                                 "(or a gateway such as ai-agent-guardrail-gateway).")
            else:
                add("info", t.name, f"reads from the external service {h.host()} (data leaves this computer)")
            if h.url.startswith("http://"):
                add("high", t.name, "plain http: requests and credentials travel unencrypted. Use https.")
            if re.search(r"\{[a-zA-Z_]\w*\}", h.url.split("://", 1)[1].split("/", 1)[0]):
                add("high", t.name, "the host part of the URL contains a placeholder")
            if re.search(r"\{(url|path|endpoint|route)\}", h.url, re.I):
                add("medium", t.name, "the agent controls the whole path: this is a very broad tool")
            missing = sorted(v for v in h.env_vars() if not env.get(v))
            if missing:
                add("low", t.name, f"needs environment variable(s) {', '.join(missing)} on the machine that runs "
                                   "the server")
        elif isinstance(h, SqlHandler):
            if h.query_from_param:
                add("medium", t.name, "the agent writes its own SELECT: it cannot change data, but it can read "
                                      "every table in the database")
            _check_path(add, t.name, base_dir, h.database, "database", want_file=True)
        elif isinstance(h, FileHandler):
            root = _check_path(add, t.name, base_dir, h.root, "folder", want_file=False)
            if h.root in (".", "", "./"):
                add("high", t.name, "shares the whole workspace folder; point it at a specific sub-folder")
            if root and root.is_dir():
                n = sum(1 for _ in root.rglob("*"))
                if n > 2000:
                    add("medium", t.name, f"the folder has {n} entries; search and list may be slow and broad")
        elif isinstance(h, LookupHandler):
            _check_path(add, t.name, base_dir, h.csv, "CSV file", want_file=True)
        elif isinstance(h, TemplateHandler):
            pass
        if t.rate_limit_per_minute > 600:
            add("low", t.name, f"rate limit {t.rate_limit_per_minute}/min is high")

    out.sort(key=lambda f: (ORDER[f.severity], f.tool))
    return out


def _check_path(add, tool, base_dir, rel, what, want_file):
    if base_dir is None:
        return None
    p = (Path(base_dir) / rel).resolve()
    if not p.is_relative_to(Path(base_dir).resolve()):
        add("high", tool, f"the {what} {rel!r} is outside the workspace; the server will refuse it")
        return None
    if want_file and not p.is_file():
        add("medium", tool, f"the {what} {rel!r} does not exist yet")
    if not want_file and not p.is_dir():
        add("medium", tool, f"the {what} {rel!r} does not exist yet")
    return p


def risk_summary(spec: ServerSpec) -> dict:
    counts = {"read": 0, "external": 0, "write": 0}
    for t in spec.tools:
        counts[t.risk] += 1
    return counts


def tool_table(spec: ServerSpec) -> list[dict]:
    return [{"tool": t.name, "type": t.handler.type, "risk": t.risk,
             "inputs": ", ".join(p.name for p in t.params) or "-", "enabled": t.enabled,
             "per min": t.rate_limit_per_minute} for t in spec.tools]
