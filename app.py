"""MCP Server Factory: describe what your agent needs, get a safe, hot-reloadable MCP server."""
from __future__ import annotations

import time
from pathlib import Path

import pandas as pd
import streamlit as st

from mcpfactory.export import build_zip, snippets
from mcpfactory.handlers import ExecContext, ToolInputError, ToolRefused, run_tool
from mcpfactory.importers import (ImportResult, import_folder, import_openapi, import_sqlite, list_operations, merge,
                                  parse_openapi)
from mcpfactory.llm import llm_available
from mcpfactory.planner import plan, scan_workspace
from mcpfactory.review import review, risk_summary, tool_table
from mcpfactory.runtime import (ACTIVITY_FILE, decide_request, list_requests, load_registry, read_activity,
                                submit_request)
from mcpfactory.samples import SAMPLE_NEEDS, SHOP_HOST, ensure_workspace, shopapi_mock_transport
from mcpfactory.spec import ServerSpec, explain_errors, load_spec

st.set_page_config(page_title="MCP Server Factory", page_icon="🏭", layout="wide")

WS = ensure_workspace()
DATA = WS / "data"
ss = st.session_state
ss.setdefault("spec_yaml", "")
ss.setdefault("notes", [])
ss.setdefault("source", "")
ss.setdefault("ver", 0)
ss.setdefault("needs", "")


def set_spec(spec: ServerSpec, notes: list[str] | None = None, source: str = "") -> None:
    ss.spec_yaml = spec.to_yaml()
    ss.ver += 1
    if notes is not None:
        ss.notes, ss.source = notes, source


def current_spec() -> tuple[ServerSpec | None, list[str]]:
    if not ss.spec_yaml.strip():
        return None, []
    try:
        return load_spec(ss.spec_yaml), []
    except Exception as exc:
        return None, explain_errors(exc)


def base_spec() -> ServerSpec:
    spec, _ = current_spec()
    return spec or ServerSpec(name="custom-agent-tools")



def save_upload(upload, sub: str) -> Path:
    target = DATA / "uploads" / sub
    target.mkdir(parents=True, exist_ok=True)
    name = Path(upload.name).name
    path = target / name
    path.write_bytes(upload.getvalue())
    return path


SEV_ICON = {"high": "🔴", "medium": "🟠", "low": "🟡", "info": "🔵"}

# ------------------------------------------------------------------ sidebar
with st.sidebar:
    st.header("🏭 MCP Server Factory")
    online = llm_available()
    st.markdown(f"**Planner:** {'🟢 Claude' if online else '⚪ offline keyword rules'}")
    if not online:
        st.caption("Set ANTHROPIC_API_KEY or run `ant auth login` to let Claude design specs from any description.")
    st.markdown("**Workspace:** `workspace/` (specs + data, not committed)")
    mock = st.toggle("Answer ShopAPI calls from the built-in mock", value=True,
                     help="The sample ShopAPI host is fictional. With this on, the test bench answers its GET "
                          "requests from the sample database. Real hosts are always called for real.")
    spec_now, _ = current_spec()
    if spec_now:
        r = risk_summary(spec_now)
        st.divider()
        st.markdown(f"**Current spec:** `{spec_now.name}`")
        st.caption(f"{len(spec_now.tools)} tools · {r['read']} read · {r['external']} external · {r['write']} write")

st.title("🏭 MCP Server Factory")
st.caption("Describe what your agent needs. Get a validated MCP server you can test, export, and change while "
           "agents are connected.")
st.info("**The AI never writes code.** It produces a declarative spec (YAML) that is validated and run by a few "
        "fixed, tested handlers: `http`, `sql` (read-only), `file`, `template` and `lookup`.", icon="🛡️")

t_need, t_imp, t_rev, t_test, t_exp, t_live = st.tabs(
    ["1 · Describe needs", "2 · Import", "3 · Review & edit", "4 · Test tools", "5 · Export & connect", "6 · Live server"])

# ------------------------------------------------------------------ 1. needs
with t_need:
    st.subheader("What should the agent be able to do?")
    st.button("Use the example (support team)", on_click=lambda: ss.update(needs=SAMPLE_NEEDS))
    st.text_area("Needs, in your own words. Mention the files, folders and API hosts it should use.",
                 key="needs", height=140,
                 placeholder="An agent for our sales team that can look up customers in crm.db and ...")
    inv = scan_workspace(WS)
    with st.expander("What is in the workspace"):
        st.code(inv.describe(), language=None)
    if st.button("Generate spec", type="primary", disabled=not ss.needs.strip()):
        with st.spinner("Designing the tools..."):
            p = plan(ss.needs, WS)
        set_spec(p.spec, p.notes, p.source)
    if ss.source and ss.spec_yaml:
        spec, errs = current_spec()
        st.success(f"Spec created by **{ss.source}**. Review it in tab 3 before serving it.")
        for n in ss.notes:
            st.markdown(f"- {n}")
        if spec:
            st.dataframe(pd.DataFrame(tool_table(spec)), hide_index=True, width="stretch")

# ------------------------------------------------------------------ 2. import
with t_imp:
    st.subheader("Import tools from something you already have")
    kind = st.radio("Source", ["OpenAPI document", "SQLite database", "Folder of documents / CSV"], horizontal=True)
    inv = scan_workspace(WS)
    if kind == "OpenAPI document":
        up = st.file_uploader("OpenAPI 3 file (YAML or JSON)", type=["yaml", "yml", "json"], key="up_openapi")
        choices = list(inv.openapi)
        doc_path = save_upload(up, "openapi") if up else None
        if doc_path is None and choices:
            doc_path = WS / st.selectbox("Or one from the workspace", choices)
        if doc_path:
            try:
                doc = parse_openapi(doc_path.read_text(encoding="utf-8"))
                ops = list_operations(doc)
                labels = {f"{'✏️ ' if o.writes else ''}{o.key} — {o.summary[:70]}": o.key for o in ops}
                picked = st.multiselect("Operations to turn into tools (✏️ = changes data)", list(labels),
                                        default=[k for k, v in labels.items() if not v.startswith(("POST", "PUT",
                                                                                                  "PATCH", "DELETE"))])
                if st.button("Add these tools", type="primary", disabled=not picked):
                    res = import_openapi(doc, {labels[k] for k in picked})
                    set_spec(merge(base_spec(), res), res.notes + res.skipped, "OpenAPI import")
                    st.success(f"Added {len(res.tools)} tools. See tab 3.")
            except Exception as exc:
                st.error("; ".join(explain_errors(exc)))
    elif kind == "SQLite database":
        up = st.file_uploader("SQLite file", type=["db", "sqlite", "sqlite3"], key="up_db")
        db_path = save_upload(up, "db") if up else None
        if db_path is None and inv.databases:
            db_path = WS / st.selectbox("Or one from the workspace", list(inv.databases))
        if db_path:
            run_select = st.checkbox("Also add run_select (agent-written read-only SELECT)", value=True)
            if st.button("Add database tools", type="primary"):
                try:
                    res = import_sqlite(db_path, WS, include_run_select=run_select)
                    set_spec(merge(base_spec(), res), res.notes + res.skipped, "SQLite import")
                    st.success(f"Added {len(res.tools)} tools. See tab 3.")
                except Exception as exc:
                    st.error("; ".join(explain_errors(exc)))
    else:
        ups = st.file_uploader("Documents (.md, .txt, .csv)", type=["md", "txt", "csv"], accept_multiple_files=True,
                               key="up_docs")
        folder = None
        if ups:
            for u in ups:
                folder = save_upload(u, "docs").parent
        elif inv.folders:
            folder = WS / st.selectbox("Or a folder from the workspace", inv.folders)
        if folder and st.button("Add folder tools", type="primary"):
            try:
                res = import_folder(folder, WS)
                set_spec(merge(base_spec(), res), res.notes, "folder import")
                st.success(f"Added {len(res.tools)} tools. See tab 3.")
            except Exception as exc:
                st.error("; ".join(explain_errors(exc)))

# ------------------------------------------------------------------ 3. review
with t_rev:
    spec, errs = current_spec()
    if not ss.spec_yaml:
        st.info("No spec yet. Start in tab 1 or 2.")
    else:
        left, right = st.columns([1.1, 1])
        with left:
            st.subheader("Spec (YAML)")
            edited = st.text_area("Edit and apply. Everything is validated again.", value=ss.spec_yaml,
                                  height=620, key=f"editor_{ss.ver}")
            c1, c2 = st.columns(2)
            if c1.button("Apply edits", type="primary", disabled=edited == ss.spec_yaml):
                ss.spec_yaml = edited
                ss.ver += 1
                st.rerun()
            c2.download_button("Download spec.yaml", ss.spec_yaml, file_name="spec.yaml", width="stretch")
        with right:
            if errs:
                st.subheader("❌ Not valid")
                for e in errs:
                    st.error(e)
            else:
                r = risk_summary(spec)
                st.subheader(f"✅ {spec.name}")
                m1, m2, m3, m4 = st.columns(4)
                m1.metric("Tools", len(spec.tools))
                m2.metric("Read", r["read"])
                m3.metric("External", r["external"])
                m4.metric("Write", r["write"])
                st.dataframe(pd.DataFrame(tool_table(spec)), hide_index=True, width="stretch")
                st.subheader("Safety review")
                findings = review(spec, WS)
                if findings:
                    df = pd.DataFrame([f.as_row() for f in findings])
                    df["severity"] = df["severity"].map(lambda s: f"{SEV_ICON[s]} {s}")
                    st.dataframe(df, hide_index=True, width="stretch")
                else:
                    st.success("No findings.")

# ------------------------------------------------------------------ 4. test
with t_test:
    spec, errs = current_spec()
    if not spec or not spec.tools:
        st.info("Create a valid spec with at least one tool first.")
    else:
        st.subheader("Run a tool here, exactly as the server would")
        names = [t.name for t in spec.tools]
        name = st.selectbox("Tool", names)
        tool = next(t for t in spec.tools if t.name == name)
        st.caption(f"{tool.handler.type} · risk: {tool.risk} · {tool.description}")
        args = {}
        for p in tool.params:
            key = f"in_{name}_{p.name}"
            label = f"{p.name}{'' if p.required else ' (optional)'}"
            if p.enum:
                args[p.name] = st.selectbox(label, p.enum, key=key, help=p.description or None)
            elif p.type == "boolean":
                args[p.name] = st.checkbox(label, key=key, help=p.description or None)
            elif p.type in ("integer", "number"):
                raw = st.text_input(label, value="" if p.default is None else str(p.default), key=key,
                                    help=p.description or None)
                if raw.strip():
                    args[p.name] = raw.strip()
            else:
                height = 120 if (p.max_length or 0) > 500 else None
                raw = (st.text_area(label, key=key, height=height, help=p.description or None) if height
                       else st.text_input(label, key=key, help=p.description or None,
                                          value="" if p.default is None else str(p.default)))
                if raw != "":
                    args[p.name] = raw
        if st.button("▶ Run tool", type="primary"):
            use_mock = mock and getattr(tool.handler, "host", lambda: "")() == SHOP_HOST
            ctx = ExecContext(base_dir=WS)
            if use_mock:
                ctx = ExecContext(base_dir=WS, transport=shopapi_mock_transport(DATA / "orders.db"),
                                  trusted_hosts=frozenset({SHOP_HOST}),
                                  env={**ctx.env, "SHOPAPI_TOKEN": ctx.env.get("SHOPAPI_TOKEN", "demo-token")})
            started = time.perf_counter()
            try:
                out = run_tool(spec, tool, args, ctx)
                ms = (time.perf_counter() - started) * 1000
                st.success(f"OK in {ms:.0f} ms" + (" (answered by the ShopAPI mock)" if use_mock else ""))
                st.code(out, language="json" if out[:1] in "{[" else None)
            except ToolInputError as exc:
                st.warning(f"Input problem (the agent would see this and retry): {exc}")
            except ToolRefused as exc:
                st.error(f"Refused by a safety rule: {exc}")
        tool_findings = [f for f in review(spec, WS) if f.tool == name]
        if tool_findings:
            st.caption("Review notes for this tool: " + " · ".join(f"{SEV_ICON[f.severity]} {f.message}"
                                                                   for f in tool_findings))

# ------------------------------------------------------------------ 5. export
with t_exp:
    spec, errs = current_spec()
    if not spec:
        st.info("Create a valid spec first.")
    else:
        st.subheader(f"Package `{spec.name}` as a server you can run anywhere")
        include = st.checkbox("Include the data files the tools read (database, documents, CSV)", value=True)
        data, notes = build_zip(spec, WS, include_data=include)
        st.download_button(f"⬇ Download {spec.name}.zip", data, file_name=f"{spec.name}.zip",
                           mime="application/zip", type="primary")
        for n in notes:
            st.caption(n)
        st.markdown("The zip holds `spec.yaml`, the fixed runtime, `server.py`, `requirements.txt`, `.env.example`, "
                    "a README and these connection snippets (replace the path with where you unzip it):")
        sn = snippets(spec)
        a, b, c = st.tabs(["Claude Desktop", "Claude Code", "Other MCP clients"])
        a.code(sn["claude_desktop_config.json"], language="json")
        b.code(sn["claude_code.txt"], language="bash")
        c.code(sn["mcp_server.json"], language="json")
        if spec.env_vars():
            st.warning("Secrets are never stored in the spec. Set: " + ", ".join(sorted(spec.env_vars())))

# ------------------------------------------------------------------ 6. live
with t_live:
    st.subheader("A live server that changes while agents are connected")
    st.markdown("Every `*.yaml` spec in `workspace/` is served by one MCP server. When a spec is added, edited or "
                "removed, the server reloads and notifies connected agents (`tools/list_changed`).")
    st.code("python -m mcpfactory serve --specs workspace --allow-tool-requests", language="bash")
    spec, errs = current_spec()
    if spec and st.button(f"Publish `{spec.name}` to the live folder", type="primary"):
        (WS / f"{spec.name}.yaml").write_text(spec.to_yaml(), encoding="utf-8")
        st.success(f"Saved workspace/{spec.name}.yaml. A running server picks it up within a second.")
    reg = load_registry(WS)
    st.markdown(f"**Live now:** {len(reg.specs)} spec file(s), {len(reg.tools)} tools")
    for fname, s in reg.specs:
        c1, c2 = st.columns([4, 1])
        c1.markdown(f"`{fname}` · {s.name} · {len(s.tools)} tools")
        if c2.button("Remove", key=f"rm_{fname}"):
            (WS / fname).unlink(missing_ok=True)
            st.rerun()
    for fname, errs_ in reg.errors.items():
        st.warning(f"{fname}: " + "; ".join(errs_))

    st.subheader("Tool requests from agents")
    st.caption("With --allow-tool-requests, an agent can propose a new tool. Nothing is activated until you approve it.")
    if st.button("Simulate an agent request (demo)"):
        submit_request(WS, "name: gst_breakup\ndescription: Split a GST-inclusive price into base price and GST.\n"
                           "params: [{name: price, type: number}]\nhandler:\n  type: template\n"
                           "  text: 'Base {base:.2f} + GST {gst:.2f}'\n  compute: {base: '{price} / 1.18', "
                           "gst: '{price} - {price} / 1.18'}\n",
                       "Customers keep asking how much GST is in a price.")
    reqs = [r for r in list_requests(WS) if r.get("status") == "pending"]
    if not reqs:
        st.write("No pending requests.")
    for r in reqs:
        s = r.get("spec_obj")
        with st.container(border=True):
            st.markdown(f"**{r['id']}** · requested {r.get('requested_at', '')} · _{r.get('reason', '')}_")
            if s:
                findings = review(s, WS)
                st.code(s.tools[0].model_dump_json(indent=2, exclude_defaults=True), language="json")
                for f in findings:
                    st.caption(f"{SEV_ICON[f.severity]} {f.message}")
            c1, c2 = st.columns(2)
            if c1.button("Approve", key=f"ok_{r['id']}", disabled=s is None):
                decide_request(WS, r["id"], True)
                st.rerun()
            if c2.button("Reject", key=f"no_{r['id']}"):
                decide_request(WS, r["id"], False)
                st.rerun()

    st.subheader("Activity")
    log = read_activity(WS / ACTIVITY_FILE)
    if log:
        df = pd.DataFrame(log)
        st.dataframe(df[[c for c in ["ts", "tool", "ok", "ms", "error", "args"] if c in df]], hide_index=True,
                     width="stretch")
    else:
        st.write("No calls yet. Calls made by agents through the live server appear here (tool, timing, "
                 "argument names; never argument values).")
