"""Package a ServerSpec as a ready-to-run folder (zip).

The bundle contains the spec, the runtime modules copied byte for byte from this package, a fixed
server.py that loads the spec, and connection snippets for Claude Desktop, Claude Code and generic
MCP clients. No code in the bundle is generated from the spec or by an LLM.
"""
from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path

from .spec import FileHandler, HttpHandler, LookupHandler, ServerSpec, SqlHandler

PKG = Path(__file__).resolve().parent
RUNTIME_FILES = ["spec.py", "handlers.py", "safeexpr.py", "runtime.py"]
MAX_DATA_BYTES = 25_000_000

SERVER_PY = '''"""MCP server built by mcpfactory from spec.yaml.

The bundled mcpfactory runtime reads spec.yaml and serves its tools. Edit spec.yaml (not code) to change
the tools; a running server reloads it and tells connected clients that the tool list changed.

    python server.py               # stdio (Claude Desktop, Claude Code, most MCP clients)
    python server.py --http 8765   # streamable HTTP on 127.0.0.1:8765/mcp
"""
import argparse
import sys
from pathlib import Path

import anyio

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from mcpfactory.runtime import serve  # noqa: E402


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--http", type=int, default=None, help="serve streamable HTTP on this port (127.0.0.1 only)")
    ap.add_argument("--watch", type=float, default=2.0, help="seconds between checks for spec changes")
    args = ap.parse_args()
    anyio.run(lambda: serve(HERE / "spec.yaml", http_port=args.http, watch_interval=args.watch))


if __name__ == "__main__":
    main()
'''

INIT_PY = '"""Runtime bundled by mcpfactory: spec validation, fixed handlers and the dynamic MCP server."""\n'

REQUIREMENTS = "mcp>=2.3\npydantic>=2.7\npyyaml>=6.0\nanyio>=4.0\n# for --http only:\n# uvicorn>=0.30\n"


def data_files(spec: ServerSpec, base_dir: Path) -> list[Path]:
    """Files the spec's tools read, relative to base_dir (only ones inside it)."""
    base = base_dir.resolve()
    paths: set[Path] = set()
    for t in spec.tools:
        h = t.handler
        rel = None
        if isinstance(h, SqlHandler):
            rel = h.database
        elif isinstance(h, LookupHandler):
            rel = h.csv
        elif isinstance(h, FileHandler):
            root = (base / h.root).resolve()
            if root.is_dir() and root.is_relative_to(base):
                for p in root.rglob("*"):
                    if p.is_file() and p.suffix.lower() in h.extensions and not any(
                            part.startswith(".") for part in p.relative_to(base).parts):
                        paths.add(p)
            continue
        if rel:
            p = (base / rel).resolve()
            if p.is_file() and p.is_relative_to(base):
                paths.add(p)
    return sorted(paths)


def snippets(spec: ServerSpec, folder_hint: str | None = None) -> dict[str, str]:
    folder = folder_hint or f"/ABSOLUTE/PATH/TO/{spec.name}"
    server = f"{folder}/server.py"
    env = {v: f"<your {v}>" for v in sorted(spec.env_vars())}
    desktop = {"mcpServers": {spec.name: {"command": "python", "args": [server], **({"env": env} if env else {})}}}
    env_flags = " ".join(f"--env {k}=<your-value>" for k in env)
    code = f"claude mcp add --transport stdio {env_flags + ' ' if env_flags else ''}{spec.name} -- python {server}"
    generic = {"name": spec.name, "transport": "stdio", "command": "python", "args": [server], "env": env}
    return {"claude_desktop_config.json": json.dumps(desktop, indent=2),
            "claude_code.txt": code + "\n",
            "mcp_server.json": json.dumps(generic, indent=2)}


def readme(spec: ServerSpec, data: list[Path], base_dir: Path) -> str:
    rows = "\n".join(f"| `{t.name}` | {t.handler.type} | {t.risk} | {t.description.splitlines()[0][:120]} |"
                     for t in spec.tools if t.enabled)
    env = sorted(spec.env_vars())
    env_text = ("Set these environment variables (see `.env.example`); the spec never contains secrets:\n\n"
                + "\n".join(f"- `{v}`" for v in env)) if env else "No credentials are needed."
    data_text = ("\n".join(f"- `{p.relative_to(base_dir.resolve()).as_posix()}`" for p in data)
                 if data else "- (none)")
    return f"""# {spec.name}

{spec.description or 'An MCP server built with mcpfactory.'}

Built with mcpfactory: the tools are declared in `spec.yaml` and run by a small fixed runtime
(`mcpfactory/`). Change the tools by editing `spec.yaml`; the running server reloads it.

## Tools

| Tool | Type | Risk | What it does |
|---|---|---|---|
{rows}

## Run

```bash
pip install -r requirements.txt
python server.py              # stdio
python server.py --http 8765  # streamable HTTP on 127.0.0.1 (needs: pip install uvicorn)
```

{env_text}

## Connect

- **Claude Desktop**: merge `config/claude_desktop_config.json` into your `claude_desktop_config.json`
  (replace the path with this folder's absolute path).
- **Claude Code**: run the command in `config/claude_code.txt`.
- **Other clients**: `config/mcp_server.json` has the command, arguments and environment.

## Data files included

{data_text}

## Safety

- HTTP tools only reach `allowed_hosts` ({', '.join(spec.allowed_hosts) or 'none'}) and refuse private
  network addresses unless `allow_private_network` is set.
- SQL tools open the database read-only; the SQLite engine itself refuses anything but SELECT.
- File tools only read inside their folder.
- Every call is checked against the tool's input schema and rate limit, and logged (tool name, argument
  names, timing; not argument values) to `.activity.jsonl`.
"""


def build_zip(spec: ServerSpec, base_dir: Path, *, include_data: bool = True) -> tuple[bytes, list[str]]:
    """Return (zip bytes, notes)."""
    notes: list[str] = []
    base = base_dir.resolve()
    data = data_files(spec, base) if include_data else []
    total = sum(p.stat().st_size for p in data)
    if total > MAX_DATA_BYTES:
        notes.append(f"Data files total {total / 1e6:.1f} MB, over the {MAX_DATA_BYTES / 1e6:.0f} MB limit; "
                     "they were left out. Copy them next to spec.yaml yourself.")
        data = []
    root = spec.name
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(f"{root}/spec.yaml", spec.to_yaml())
        z.writestr(f"{root}/server.py", SERVER_PY)
        z.writestr(f"{root}/mcpfactory/__init__.py", INIT_PY)
        for f in RUNTIME_FILES:
            z.write(PKG / f, f"{root}/mcpfactory/{f}")
        z.writestr(f"{root}/requirements.txt", REQUIREMENTS)
        env = sorted(spec.env_vars())
        z.writestr(f"{root}/.env.example", "".join(f"{v}=\n" for v in env) or "# no secrets needed\n")
        z.writestr(f"{root}/README.md", readme(spec, data, base))
        for name, text in snippets(spec).items():
            z.writestr(f"{root}/config/{name}", text)
        for p in data:
            z.write(p, f"{root}/{p.relative_to(base).as_posix()}")
    if any(isinstance(t.handler, HttpHandler) for t in spec.tools):
        notes.append("HTTP tools call live services: set the environment variables listed in .env.example.")
    if data:
        notes.append(f"Included {len(data)} data file(s) the tools read ({total / 1e3:.0f} kB).")
    return buf.getvalue(), notes
