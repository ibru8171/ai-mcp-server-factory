"""The live server end to end: both MCP protocol eras, hot reload, approvals, export and stdio."""
import io
import json
import os
import subprocess
import sys
import textwrap
import zipfile
from pathlib import Path

import anyio
import mcp_types as types
from mcp import Client, StdioServerParameters

from mcpfactory.export import build_zip
from mcpfactory.planner import plan_offline
from mcpfactory.runtime import (DynamicServer, RateLimiter, decide_request, list_requests, load_registry,
                                read_activity)
from mcpfactory.samples import SAMPLE_NEEDS, ensure_workspace

CONVERT = textwrap.dedent("""
    name: units
    tools:
      - name: cm_to_inch
        description: Convert centimetres to inches for product sizes.
        params: [{name: cm, type: number}]
        handler: {type: template, text: "{cm} cm = {inch:.2f} in", compute: {inch: "{cm} / 2.54"}}
""")
GREET = textwrap.dedent("""
    name: extra
    tools:
      - name: greet_customer
        description: Write a short greeting for a customer by first name.
        params: [{name: first_name}]
        handler: {type: template, text: "Hello {first_name}!"}
""")
PROPOSAL = textwrap.dedent("""
    name: shipping_fee
    description: Work out the delivery charge for an order total in rupees.
    params: [{name: total, type: number}]
    handler: {type: template, text: "Delivery fee: {fee}", compute: {fee: "49 * ({total} < 499)"}}
""")


def text(result) -> str:
    return "\n".join(getattr(c, "text", "") for c in result.content)


def names(listed) -> list[str]:
    return sorted(t.name for t in listed.tools)


def test_modern_client_gets_listen_event_and_new_tool(tmp_path):
    (tmp_path / "units.yaml").write_text(CONVERT)
    server = DynamicServer(tmp_path)

    async def run():
        async with Client(server) as client:
            listed = await client.list_tools()
            assert names(listed) == ["cm_to_inch"]
            tool = listed.tools[0]
            assert tool.annotations.read_only_hint and tool.input_schema["required"] == ["cm"]
            assert text(await client.call_tool("cm_to_inch", {"cm": 10})) == "10.0 cm = 3.94 in"
            async with client.listen(tools_list_changed=True) as sub:
                (tmp_path / "extra.yaml").write_text(GREET)
                assert await server.reload()
                with anyio.fail_after(5):
                    async for event in sub:
                        assert type(event).__name__ == "ToolsListChanged"
                        break
            assert names(await client.list_tools()) == ["cm_to_inch", "greet_customer"]
            assert text(await client.call_tool("greet_customer", {"first_name": "Asha"})) == "Hello Asha!"

    anyio.run(run)


def test_handshake_era_client_gets_list_changed_notification(tmp_path):
    (tmp_path / "units.yaml").write_text(CONVERT)
    (tmp_path / "extra.yaml").write_text(GREET)
    server = DynamicServer(tmp_path)
    got = []

    async def on_message(message):
        if isinstance(message, types.ToolListChangedNotification):
            got.append(message)

    async def run():
        async with Client(server, mode="legacy", message_handler=on_message) as client:
            assert client.server_capabilities.tools.list_changed is True
            assert names(await client.list_tools()) == ["cm_to_inch", "greet_customer"]
            (tmp_path / "extra.yaml").unlink()
            assert await server.reload()
            with anyio.fail_after(5):
                while not got:
                    await anyio.sleep(0.02)
            assert names(await client.list_tools()) == ["cm_to_inch"]

    anyio.run(run)


def test_reload_ignores_unchanged_files_and_reports_bad_specs(tmp_path):
    (tmp_path / "units.yaml").write_text(CONVERT)
    server = DynamicServer(tmp_path)

    async def run():
        assert not await server.reload()
        (tmp_path / "broken.yaml").write_text("name: broken\ntools: [{name: x}]\n")
        assert not await server.reload()            # the tool list did not change
        assert "broken.yaml" in server.registry.errors

    anyio.run(run)


def test_invalid_inputs_and_errors_come_back_as_tool_errors(tmp_path):
    (tmp_path / "units.yaml").write_text(CONVERT)
    server = DynamicServer(tmp_path)

    async def run():
        async with Client(server) as client:
            bad = await client.call_tool("cm_to_inch", {"cm": "ten"})
            assert bad.is_error
            unknown = await client.call_tool("nope", {})
            assert unknown.is_error

    anyio.run(run)
    log = read_activity(tmp_path / ".activity.jsonl")
    assert any(e["tool"] == "cm_to_inch" and e["ok"] is False and e["args"] == ["cm"] for e in log)
    assert "ten" not in (tmp_path / ".activity.jsonl").read_text()   # argument values are never logged


def test_rate_limiter():
    rl = RateLimiter()
    assert all(rl.allow("t", 3, now=0) for _ in range(3))
    assert not rl.allow("t", 3, now=10)
    assert rl.allow("t", 3, now=61)


def test_agent_tool_request_needs_human_approval(tmp_path):
    (tmp_path / "units.yaml").write_text(CONVERT)
    server = DynamicServer(tmp_path, allow_tool_requests=True)

    async def run():
        async with Client(server) as client:
            assert "request_new_tool" in names(await client.list_tools())
            bad = await client.call_tool("request_new_tool", {"tool_spec": "name: x", "reason": "test"})
            assert bad.is_error and "not valid" in text(bad)
            ok = await client.call_tool("request_new_tool", {"tool_spec": PROPOSAL, "reason": "fees questions"})
            assert not ok.is_error and "queued for human review" in text(ok)
            assert not await server.reload()                       # still not active
            assert "shipping_fee" not in names(await client.list_tools())

            (req,) = list_requests(tmp_path)
            assert req["status"] == "pending" and req["spec_obj"].tools[0].name == "shipping_fee"
            target = decide_request(tmp_path, req["id"], approve=True)
            assert target.exists() and not list_requests(tmp_path)
            assert await server.reload()
            assert "shipping_fee" in names(await client.list_tools())
            assert text(await client.call_tool("shipping_fee", {"total": 300})) == "Delivery fee: 49"

    anyio.run(run)


def test_rejected_request_is_never_served(tmp_path):
    from mcpfactory.runtime import submit_request

    rid = submit_request(tmp_path, PROPOSAL, "maybe")
    assert decide_request(tmp_path, rid, approve=False) is None
    assert "shipping_fee" not in load_registry(tmp_path).tools


def test_export_bundle_runs_over_stdio_on_its_own(tmp_path):
    ws = ensure_workspace(tmp_path / "ws")
    spec = plan_offline(SAMPLE_NEEDS, ws).spec
    data, notes = build_zip(spec, ws)
    out = tmp_path / "unzipped"
    zipfile.ZipFile(io.BytesIO(data)).extractall(out)
    root = out / spec.name
    for f in ("spec.yaml", "server.py", "requirements.txt", ".env.example", "README.md", "data/orders.db",
              "data/docs/faq/returns.md", "config/claude_desktop_config.json", "config/claude_code.txt",
              "mcpfactory/runtime.py"):
        assert (root / f).exists(), f
    assert "SHOPAPI_TOKEN=" in (root / ".env.example").read_text()
    desktop = json.loads((root / "config/claude_desktop_config.json").read_text())
    assert desktop["mcpServers"][spec.name]["env"] == {"SHOPAPI_TOKEN": "<your SHOPAPI_TOKEN>"}

    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    params = StdioServerParameters(command=sys.executable, args=[str(root / "server.py")], env=env, cwd=str(out))

    async def run():
        async with Client(params) as client:
            listed = names(await client.list_tools())
            assert "get_orders_by_order_id" in listed and "docs_search_documents" in listed
            res = await client.call_tool("get_orders_by_order_id", {"order_id": "ORD-50001"})
            assert not res.is_error and "ORD-50001" in text(res)
            blocked = await client.call_tool("orders_run_select", {"sql": "DELETE FROM orders"})
            assert blocked.is_error

    anyio.run(run)
    # the bundle used its own copy of the runtime, not this repository's
    probe = subprocess.run([sys.executable, "-c", "import sys; sys.path.insert(0, '.'); import mcpfactory, os; "
                            "print(os.path.dirname(mcpfactory.__file__))"], cwd=root, env=env,
                           capture_output=True, text=True, check=True)
    assert Path(probe.stdout.strip()).resolve() == (root / "mcpfactory").resolve()


def test_stdio_server_hot_reloads_from_the_folder(tmp_path):
    """Real subprocess over stdio, handshake-era client: editing the folder updates the agent's tools."""
    (tmp_path / "units.yaml").write_text(CONVERT)
    repo = Path(__file__).resolve().parent.parent
    env = {**os.environ, "PYTHONPATH": str(repo)}
    params = StdioServerParameters(command=sys.executable, args=["-m", "mcpfactory", "serve", "--specs", str(tmp_path),
                                                               "--watch", "0.2"], env=env, cwd=str(repo))
    got = []

    async def on_message(message):
        if isinstance(message, types.ToolListChangedNotification):
            got.append(message)

    async def run():
        async with Client(params, mode="legacy", message_handler=on_message) as client:
            assert names(await client.list_tools()) == ["cm_to_inch"]
            (tmp_path / "extra.yaml").write_text(GREET)
            with anyio.fail_after(15):
                while not got:
                    await anyio.sleep(0.05)
            assert names(await client.list_tools()) == ["cm_to_inch", "greet_customer"]

    anyio.run(run)
