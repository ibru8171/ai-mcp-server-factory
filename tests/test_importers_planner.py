import json

import pytest

from mcpfactory import planner
from mcpfactory.handlers import ExecContext, run_tool
from mcpfactory.importers import import_folder, import_openapi, import_sqlite, list_operations, parse_openapi
from mcpfactory.planner import DraftParam, DraftTool, PlanDraft, plan, plan_offline, scan_workspace
from mcpfactory.review import review
from mcpfactory.samples import SAMPLE_NEEDS, SAMPLES, SHOP_HOST, ensure_workspace, shopapi_mock_transport
from mcpfactory.spec import HttpHandler, ServerSpec


@pytest.fixture
def ws(tmp_path):
    return ensure_workspace(tmp_path / "ws")


def shop_doc():
    return parse_openapi((SAMPLES / "shopapi.yaml").read_text(encoding="utf-8"))


def test_openapi_import_is_read_only_by_default():
    res = import_openapi(shop_doc())
    assert {t.name for t in res.tools} == {"get_order", "get_shipment_status", "search_products", "get_stock"}
    assert all(not t.writes and t.handler.method == "GET" for t in res.tools)
    assert len(res.skipped) == 2 and res.allowed_hosts == [SHOP_HOST]
    order = next(t for t in res.tools if t.name == "get_order")
    assert order.handler.url == "https://api.shopapi.example/v1/orders/{order_id}"
    assert order.handler.headers == {"Authorization": "Bearer ${SHOPAPI_TOKEN}"}
    assert order.params[0].pattern == "^ORD-[0-9]{5}$"
    search = next(t for t in res.tools if t.name == "search_products")
    assert search.handler.query == {"q": "{q}", "limit": "{limit}"}
    assert search.params[1].default == 10 and search.params[1].type == "integer"


def test_openapi_write_operations_only_when_selected():
    res = import_openapi(shop_doc(), {"POST /orders/{order_id}/refunds"})
    (t,) = res.tools
    assert t.writes and t.handler.json_body == {"amount_inr": "{amount_inr}", "reason": "{reason}"}
    assert "CHANGES data" in t.description
    assert any(f.severity in ("medium", "high") and "CHANGES" in f.message
               for f in review(ServerSpec(name="s", allowed_hosts=res.allowed_hosts, tools=res.tools)))


def test_openapi_rejects_non_openapi():
    with pytest.raises(ValueError):
        parse_openapi("hello: world")


def test_sqlite_import_builds_lookups_and_guarded_select(ws):
    res = import_sqlite(ws / "data" / "orders.db", ws)
    names = {t.name for t in res.tools}
    assert {"orders_list_tables", "get_orders_by_order_id", "list_orders_by_customer_id", "orders_run_select"} <= names
    spec = ServerSpec(name="db", tools=res.tools)
    tool = next(t for t in res.tools if t.name == "list_orders_by_customer_id")
    out = json.loads(run_tool(spec, tool, {"customer_id": "CUS-1001"}, ExecContext(base_dir=ws)))
    assert out["row_count"] >= 1 and all(r["customer_id"] == "CUS-1001" for r in out["rows"])
    tables = next(t for t in res.tools if t.name == "orders_list_tables")
    assert {r["name"] for r in json.loads(run_tool(spec, tables, {}, ExecContext(base_dir=ws)))["rows"]} == {
        "customers", "orders", "shipments"}


def test_folder_import(ws):
    res = import_folder(ws / "data" / "docs", ws)
    assert [t.handler.operation for t in res.tools] == ["list", "search", "read"]
    spec = ServerSpec(name="docs", tools=res.tools)
    out = json.loads(run_tool(spec, res.tools[1], {"query": "refund"}, ExecContext(base_dir=ws)))
    assert out["total_matches"] >= 2


def test_offline_planner_on_the_sample_needs(ws):
    p = plan_offline(SAMPLE_NEEDS, ws)
    names = {t.name for t in p.spec.tools}
    assert {"get_orders_by_order_id", "get_shipment_status", "docs_search_documents", "lookup_price_list"} <= names
    assert all(not t.writes for t in p.spec.tools), "the needs say: never change anything"
    assert p.spec.allowed_hosts == [SHOP_HOST]
    assert any("read tools" in n for n in p.notes)


def test_offline_planner_includes_writes_only_when_asked(ws):
    p = plan_offline("Support agent using api.shopapi.example that can createRefund for damaged items.", ws)
    assert [t.name for t in p.spec.tools if t.writes] == ["create_refund"]


def test_offline_planner_unknown_host_gets_disabled_placeholder(ws):
    p = plan_offline("Check stock through api.unknownvendor.example please.", ws)
    (t,) = p.spec.tools
    assert not t.enabled and "TODO" in t.description
    assert any(f.severity == "high" and "placeholder" in f.message for f in review(p.spec, ws))


def test_offline_planner_units_and_gst(ws):
    p = plan_offline("Convert sizes in cm to inch and give the GST breakup of prices.", ws)
    assert {"convert_length", "convert_weight", "gst_breakup"} == {t.name for t in p.spec.tools}
    gst = next(t for t in p.spec.tools if t.name == "gst_breakup")
    assert run_tool(p.spec, gst, {"price": 118}, ExecContext(base_dir=ws)) == "Base price 100.00 + GST 18.00 (18%) = 118.00"


def test_claude_planner_draft_is_converted_and_validated(ws, monkeypatch):
    draft = PlanDraft(server_name="Shop Helper!", instructions="Use the tools.", open_questions=["Who owns the API token?"],
                      tools=[
                          DraftTool(name="find order", description="Get an order by its ID from ShopAPI.",
                                    kind="openapi_operation", openapi_file="data/shopapi.yaml",
                                    operation="GET /orders/{order_id}"),
                          DraftTool(name="orders_for_customer", description="List one customer's orders, newest first.",
                                    kind="sql_query", database="data/orders.db",
                                    sql="SELECT * FROM orders WHERE customer_id = :cid ORDER BY placed_on DESC",
                                    params=[DraftParam(name="cid", description="customer ID")]),
                          DraftTool(name="made_up", description="An endpoint that does not exist at all.",
                                    kind="openapi_operation", openapi_file="data/shopapi.yaml", operation="GET /nope"),
                          DraftTool(name="bad_sql", description="SQL whose parameter is not declared anywhere.",
                                    kind="sql_query", database="data/orders.db",
                                    sql="SELECT * FROM orders WHERE id = :missing"),
                      ])
    monkeypatch.setattr(planner.llm, "llm_available", lambda: True)
    seen = {}

    def fake_generate(system, prompt, schema, max_tokens=0):
        seen["prompt"] = prompt
        assert schema is PlanDraft
        return draft

    monkeypatch.setattr(planner.llm, "generate_structured", fake_generate)
    p = plan("support agent", ws)
    assert p.source == "Claude"
    assert "table orders(" in seen["prompt"] and "GET /orders/{order_id}" in seen["prompt"]
    assert [t.name for t in p.spec.tools] == ["find_order", "orders_for_customer"]
    assert p.spec.name == "Shop-Helper" and p.spec.allowed_hosts == [SHOP_HOST]
    assert any("GET /nope" in n for n in p.notes) and any("bad_sql" in n for n in p.notes)
    assert "Confirm: Who owns the API token?" in p.notes
    assert isinstance(p.spec.tools[0].handler, HttpHandler)


def test_claude_unavailable_falls_back_offline(ws, monkeypatch):
    monkeypatch.setattr(planner.llm, "llm_available", lambda: True)
    monkeypatch.setattr(planner.llm, "generate_structured", lambda *a, **k: None)
    assert plan(SAMPLE_NEEDS, ws).source == "offline rules"


def test_workspace_inventory_and_mock(ws):
    inv = scan_workspace(ws)
    assert "data/orders.db" in inv.databases and "data/shopapi.yaml" in inv.openapi and "data/docs" in inv.folders
    status, _, body = shopapi_mock_transport(ws / "data" / "orders.db")(
        "GET", "https://api.shopapi.example/v1/orders/ORD-50001", {}, None, 5, 10_000)
    assert status == 200 and json.loads(body)["order_id"] == "ORD-50001"
    assert len(list_operations(inv.openapi["data/shopapi.yaml"])) == 6
