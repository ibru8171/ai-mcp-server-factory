# 🏭 MCP Server Factory

> Describe what your AI agent needs in plain words, or point it at an OpenAPI file, a database or a folder, and get a validated MCP server you can test, export and change while agents are connected. The AI never writes code: it writes a declarative spec that a few fixed, tested handlers run.

[![tests](https://github.com/ibru8171/ai-mcp-server-factory/actions/workflows/tests.yml/badge.svg)](https://github.com/ibru8171/ai-mcp-server-factory/actions/workflows/tests.yml) ![Python](https://img.shields.io/badge/python-3.10%2B-blue) ![Streamlit](https://img.shields.io/badge/UI-Streamlit-red) ![Claude](https://img.shields.io/badge/LLM-Claude-orange) ![License: MIT](https://img.shields.io/badge/license-MIT-green)

![🏭 MCP Server Factory screenshot](docs/screenshot.png)

## The problem it solves

Agentic applications need tools: look up an order, search the policy documents, check a shipment, read a
price list. Each one usually becomes a hand-written MCP server, and each needs to be written, secured,
tested, deployed and kept in sync with what the agent is allowed to do. Teams either wait for developers,
or let an LLM generate server code that nobody has reviewed and that can do anything Python can do.

This project takes a different route:

> **The LLM never writes executable code.** It produces a declarative `ServerSpec` (YAML) that is
> validated and executed by a small set of fixed, tested handler types: `http`, `sql` (read-only),
> `file`, `template` and `lookup`.

So a non-developer can describe the agent's job, review exactly what each tool can reach in plain YAML,
test it, and serve it. When the needs change, editing the spec updates the running server and connected
agents are told that their tool list changed.

## Features

- **Four ways to create a server spec**
  1. **Describe the needs** in plain language. Claude reads them together with an inventory of the
     workspace (database tables, OpenAPI operations, folders, CSV files) and returns a plan through
     structured output. Fixed code turns each planned tool into a spec entry and validates it; anything
     that refers to a resource that does not exist is dropped with a note. Without an API key, a keyword
     planner finds the files, folders and API hosts mentioned and runs the importers below.
  2. **Import an OpenAPI 3 document**: one tool per operation, with typed inputs, patterns, defaults and
     the auth header taken from an environment variable. Only GET operations are selected by default.
  3. **Import a SQLite database**: `list_tables`, lookups by primary key and by `*_id` columns, and an
     optional guarded `run_select`.
  4. **Import a folder** of documents and CSV files: list, search and read tools, plus a lookup tool per CSV.
- **Fixed, tested handlers** (the only code that ever runs):
  - `http`: URL templates with URL-encoded inputs, query and JSON body mapping, response selection
    (`data.items[*].name`), timeout and size limit. The host must be on the spec's allowlist and cannot be
    an input; every resolved IP must be public unless `allow_private_network` is set (blocks
    `169.254.169.254`, `localhost`, `10.x`, ...). Redirects are not followed. Secrets come only from
    `${ENV_VARS}`, never from the spec. Anything other than GET needs `writes: true`.
  - `sql`: SQLite opened read-only, `PRAGMA query_only`, and an **authorizer that lets the engine itself
    refuse** anything but SELECT/READ and a list of safe functions. That covers `DELETE`, `WITH ... DELETE`,
    stacked statements, `PRAGMA`, `pragma_*()` functions, `ATTACH`, `VACUUM INTO` and `load_extension`.
    Also a row limit and a query time limit.
  - `file`: read, list and search under one folder; path traversal, hidden files and `.env` are blocked.
  - `template`: text with `{param}` fields plus arithmetic in a tiny evaluator (numbers, operators,
    comparisons, round/min/max/abs; no names, attributes or calls).
  - `lookup`: find rows in a CSV file.
- **Every tool** gets a JSON Schema derived from its typed inputs, a risk level (read / external / write),
  MCP annotations (`readOnlyHint`, `destructiveHint`, `idempotentHint`, `openWorldHint`) and a rate limit.
- **Safety review and lint** on every spec, however it was made: tools that change data, external hosts,
  agent-written SQL, broad folders or wildcard hosts, private-network access, vague descriptions, names that
  differ only by `-`/`_`, too many tools, placeholders, missing secrets.
- **Test bench**: run any tool in-process with a form built from its schema, and see the output and timing.
  The fictional sample API is answered by a built-in mock.
- **A live, dynamic MCP server** (`python -m mcpfactory serve --specs workspace`):
  - serves every spec in a folder over stdio, or streamable HTTP on 127.0.0.1;
  - **hot-reloads** when a spec is added, edited or removed, and notifies agents:
    `notifications/tools/list_changed` for handshake-era clients, and a `ToolsListChanged` event on
    `subscriptions/listen` streams for 2026-07-28 clients. It declares `tools.listChanged`;
  - optional **`request_new_tool`**: an agent can propose a tool. The proposal is validated and queued, and
    it only goes live after a person approves it in the app (or on the command line);
  - an activity log of tool, result and timing (argument names only, never values).
- **Export**: a zip with `spec.yaml`, the runtime modules copied unchanged, a fixed `server.py`,
  `requirements.txt`, `.env.example`, a README, the data files the tools read, and ready-to-paste
  connection snippets for Claude Desktop, Claude Code (`claude mcp add ...`) and other MCP clients.
- **Fictional samples**: a support-team scenario with an orders database, a made-up "ShopAPI" OpenAPI
  document (on the reserved `.example` domain), FAQ and policy documents, and a price list.

## How it works

```
 needs (text) ──► Claude plan (structured output) ─┐      OpenAPI / SQLite / folder ──► importers
           └───► offline keyword planner ──────────┤                                        │
                                                   ▼                                        ▼
                               fixed converter ──► ServerSpec (YAML, pydantic-validated) ◄──┘
                                                   │
                         safety review + lint ◄────┤────► test bench (same handlers, in-process)
                                                   │
                    ┌──────────────────────────────┴───────────────────────────┐
                    ▼                                                          ▼
   live folder: python -m mcpfactory serve                         export zip: spec + runtime + server.py
     watch specs ─► reload ─► tools/list_changed (both MCP eras)      + configs for Claude Desktop / Code
     request_new_tool ─► pending queue ─► human approval ─► live
```

A tool call goes: input checked against the tool's schema ─► rate limit ─► handler with the spec's
settings ─► text result (or an error the agent can read and correct) ─► activity log.

Example spec (abridged):

```yaml
name: support-agent-tools
allowed_hosts: [api.shopapi.example]
tools:
  - name: get_shipment_status
    description: Courier, tracking number, latest scan and expected delivery date for an order.
    params: [{name: order_id, type: string}]
    handler:
      type: http
      url: https://api.shopapi.example/v1/orders/{order_id}/shipment
      headers: {Authorization: "Bearer ${SHOPAPI_TOKEN}"}
  - name: list_orders_by_customer_id
    description: List rows in table orders where customer_id equals the given value.
    params: [{name: customer_id, type: string}]
    handler: {type: sql, database: data/orders.db, query: 'SELECT * FROM "orders" WHERE "customer_id" = :customer_id'}
```

### Run a live server

```bash
python -m mcpfactory serve --specs workspace                       # stdio
python -m mcpfactory serve --specs workspace --http 8765           # streamable HTTP (needs uvicorn)
python -m mcpfactory serve --specs workspace --allow-tool-requests # let agents propose tools
python -m mcpfactory check workspace/support-agent-tools.yaml      # validate + safety review
python -m mcpfactory requests --specs workspace                    # pending proposals
python -m mcpfactory approve <id> --specs workspace                # or: reject <id>
```

Connect Claude Code to the live folder:

```bash
claude mcp add --transport stdio --env PYTHONPATH=/ABSOLUTE/PATH/ai-mcp-server-factory agent-tools \
  -- python -m mcpfactory serve --specs /ABSOLUTE/PATH/ai-mcp-server-factory/workspace
```

## Quick start

```bash
git clone https://github.com/ibru8171/ai-mcp-server-factory.git
cd ai-mcp-server-factory
python -m venv .venv
# Windows: .venv\Scripts\activate    macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
streamlit run app.py
```

The app opens at http://localhost:8501. **It works without any API key**: the machine-learning
and rule-based parts run fully offline.

### Turn on the Claude features (optional)

With Claude enabled, **Describe needs** works for any wording: Claude designs the server from the needs and the real workspace inventory, using structured output with a fixed menu of tool kinds, and lists anything a person should confirm. Its plan is converted and validated by fixed code, so an invented endpoint or a SQL parameter without an input is dropped with a note, never served. Without Claude, the keyword planner and the importers build the same kind of spec.

Sign in once with the Anthropic CLI (`ant auth login`), **or** set an API key from
https://console.anthropic.com:

```bash
# macOS/Linux
export ANTHROPIC_API_KEY=sk-ant-...
# Windows PowerShell
$env:ANTHROPIC_API_KEY = "sk-ant-..."
```

| Variable | Default | Purpose |
|---|---|---|
| `CLAUDE_MODEL` | `claude-opus-5-5` | Claude model to use |
| `CLAUDE_EFFORT` | `medium` | Reasoning effort: `low`, `medium`, `high`, `xhigh`, `max` |
| `AI_OFFLINE` | unset | Set to `1` to force offline mode |

If Claude declines a request, the API retries it automatically on a fallback model (server-side
fallback). If Claude is unreachable, the app falls back to its built-in logic, so it never breaks.

## Run the tests

```bash
pip install -r requirements-dev.txt
pytest
```

## Project structure

```
mcpfactory/
  spec.py       ServerSpec / ToolSpec / handler models, validation, JSON Schema, MCP annotations, YAML
  handlers.py   the fixed handlers: http (allowlist + public-IP check), sql (read-only authorizer),
                file (no traversal), template, lookup; input validation
  safeexpr.py   arithmetic-only evaluator for template tools
  importers.py  OpenAPI 3, SQLite and folder importers
  planner.py    Claude planner (structured output + fixed converter) and offline keyword planner
  review.py     safety review and lint
  runtime.py    dynamic MCP server: hot reload, list_changed in both protocol eras, rate limits,
                activity log, request_new_tool with a human approval queue
  export.py     zip bundle: spec, runtime, server.py, configs for Claude Desktop / Claude Code
  samples.py    fictional sample data, workspace setup, ShopAPI mock
  llm.py        Claude helper with offline fallback
  __main__.py   command line (serve, check, requests, approve, reject)
samples/        ShopAPI OpenAPI document, FAQ and policy documents, price list (orders.db is generated)
tests/          spec validation, every handler incl. SSRF/SQL/traversal attacks, importers, planners,
                live server over both MCP eras, approvals, export bundle over stdio
app.py          Streamlit app (describe, import, review, test, export, live server)
```

## Limitations

- **The handlers limit what a tool can do, not what an agent does with the data.** A read-only tool can
  still show an agent everything it can read. Point SQL tools at databases (or views) that contain only
  what the agent should see, and keep `run_select` out of specs for databases with private tables.
- Tools with `writes: true` really change data. The factory marks them, but approving each call is the
  MCP client's job (or put a gateway such as `ai-agent-guardrail-gateway` in front).
- The public-IP check resolves the host before the request; a DNS answer that changes between the check
  and the connection (DNS rebinding) is not fully prevented. Use exact hosts you trust on the allowlist.
- SQL support is SQLite only. Other databases need an export to SQLite, or a read-only HTTP API in front.
- The OpenAPI importer handles common documents (path/query parameters, flat JSON bodies, bearer or
  header API keys). Nested bodies, OAuth flows and multipart uploads are not mapped.
- The offline planner only understands file names, folder names and API hosts it can find in the
  workspace; anything else needs Claude or the Import tab. Unknown hosts get a disabled placeholder.
- The live server polls the folder (default once a second) instead of using file-system events.
- The Claude planner has only been tested with a simulated Claude response; the live API path is
  untested here. The streamable HTTP mode was checked by hand, not in the automated tests.
- All sample people, orders, documents and the ShopAPI are fictional.

## License

MIT. See [LICENSE](LICENSE).
