"""Command line: serve specs, check a spec, manage agent tool requests.

    python -m mcpfactory serve --specs workspace [--http 8765] [--allow-tool-requests]
    python -m mcpfactory serve --spec workspace/support.yaml
    python -m mcpfactory check workspace/support.yaml
    python -m mcpfactory requests --specs workspace
    python -m mcpfactory approve <id> --specs workspace     (or: reject <id>)
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="mcpfactory", description="MCP Server Factory")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve", help="serve specs over stdio (or streamable HTTP)")
    src = s.add_mutually_exclusive_group(required=True)
    src.add_argument("--specs", help="folder of *.yaml specs (hot-reloaded)")
    src.add_argument("--spec", help="one spec file (hot-reloaded)")
    s.add_argument("--http", type=int, default=None, help="port for streamable HTTP on 127.0.0.1")
    s.add_argument("--watch", type=float, default=1.0, help="seconds between checks for spec changes")
    s.add_argument("--allow-tool-requests", action="store_true", help="offer request_new_tool (human approval)")
    c = sub.add_parser("check", help="validate a spec and print the safety review")
    c.add_argument("spec")
    for name in ("requests", "approve", "reject"):
        p = sub.add_parser(name)
        if name != "requests":
            p.add_argument("id")
        p.add_argument("--specs", required=True)
    a = ap.parse_args(argv)

    if a.cmd == "serve":
        import anyio

        from .runtime import serve

        source = Path(a.specs or a.spec)
        anyio.run(lambda: serve(source, http_port=a.http, watch_interval=a.watch,
                                allow_tool_requests=a.allow_tool_requests))
        return 0
    if a.cmd == "check":
        from .review import review
        from .spec import explain_errors, load_spec

        path = Path(a.spec)
        try:
            spec = load_spec(path)
        except Exception as exc:
            print("INVALID:\n  " + "\n  ".join(explain_errors(exc)))
            return 1
        print(f"OK: {spec.name}, {len(spec.tools)} tools")
        for f in review(spec, path.parent):
            print(f"  [{f.severity}] {f.tool or '(server)'}: {f.message}")
        return 0
    from .runtime import decide_request, list_requests

    specs = Path(a.specs)
    if a.cmd == "requests":
        for r in list_requests(specs):
            tool = r["spec_obj"].tools[0].name if r.get("spec_obj") else "?"
            print(f"{r['id']}  {r.get('status')}  {tool}  {r.get('reason', '')[:80]}")
        return 0
    target = decide_request(specs, a.id, approve=a.cmd == "approve")
    print(f"approved -> {target}" if target else "rejected")
    return 0


if __name__ == "__main__":
    sys.exit(main())
