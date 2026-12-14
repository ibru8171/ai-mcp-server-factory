import json
import sqlite3

import pytest

from mcpfactory.handlers import ExecContext, ToolInputError, ToolRefused, run_tool, validate_args
from mcpfactory.spec import (FileHandler, HttpHandler, LookupHandler, Param, ServerSpec, SqlHandler, TemplateHandler,
                             ToolSpec)

DESC = "A tool used in the tests, with a long enough description."


class FakeTransport:
    def __init__(self, status=200, body=b'{"data": {"items": [{"name": "a"}, {"name": "b"}]}}', headers=None):
        self.calls = []
        self.status, self.body = status, body
        self.headers = headers or {"Content-Type": "application/json"}

    def __call__(self, method, url, headers, body, timeout, max_bytes):
        self.calls.append(dict(method=method, url=url, headers=headers, body=body))
        return self.status, self.headers, self.body


def spec_with(tool, hosts=("api.shop.example",), **kw):
    return ServerSpec(name="t", allowed_hosts=list(hosts), tools=[tool], **kw)


def http(url="https://api.shop.example/items/{id}", params=None, **kw):
    return ToolSpec(name="t1", description=DESC, params=params or [Param(name="id")],
                    handler=HttpHandler(url=url, **kw.pop("handler", {})), **kw)


def public_resolver(host):
    return ["93.184.216.34"]


@pytest.fixture
def ctx(tmp_path):
    return ExecContext(base_dir=tmp_path, env={"SHOP_TOKEN": "s3cret"}, transport=FakeTransport(),
                       resolver=public_resolver)


# --- http --------------------------------------------------------------------------------------------
def test_http_fills_url_query_and_secret_header(ctx):
    tool = http(params=[Param(name="id"), Param(name="q", required=False)],
                handler={"query": {"search": "{q}"}, "headers": {"Authorization": "Bearer ${SHOP_TOKEN}"},
                         "select": "data.items[*].name"})
    out = run_tool(spec_with(tool), tool, {"id": "a/b c", "q": "x&y"}, ctx)
    call = ctx.transport.calls[0]
    assert call["url"] == "https://api.shop.example/items/a%2Fb%20c?search=x%26y"
    assert call["headers"]["Authorization"] == "Bearer s3cret"
    assert json.loads(out) == ["a", "b"]


def test_http_empty_optional_query_is_dropped(ctx):
    tool = http(params=[Param(name="id"), Param(name="q", required=False)], handler={"query": {"search": "{q}"}})
    run_tool(spec_with(tool), tool, {"id": "1"}, ctx)
    assert ctx.transport.calls[0]["url"] == "https://api.shop.example/items/1"


def test_http_json_body_keeps_types(ctx):
    tool = ToolSpec(name="refund", description=DESC, writes=True,
                    params=[Param(name="amount", type="number"), Param(name="reason")],
                    handler=HttpHandler(method="POST", url="https://api.shop.example/refunds",
                                        json_body={"amount": "{amount}", "note": "Refund: {reason}"}))
    run_tool(spec_with(tool), tool, {"amount": "120.5", "reason": "late"}, ctx)
    assert json.loads(ctx.transport.calls[0]["body"]) == {"amount": 120.5, "note": "Refund: late"}


@pytest.mark.parametrize("ip", ["127.0.0.1", "10.1.2.3", "192.168.1.5", "169.254.169.254", "::1", "fd00::1"])
def test_http_blocks_private_addresses_after_dns(tmp_path, ip):
    tool = http()
    ctx = ExecContext(base_dir=tmp_path, transport=FakeTransport(), resolver=lambda h: [ip])
    with pytest.raises(ToolRefused, match="private or local"):
        run_tool(spec_with(tool), tool, {"id": "1"}, ctx)
    assert not ctx.transport.calls


def test_http_private_network_only_with_explicit_opt_in(tmp_path):
    tool = http()
    ctx = ExecContext(base_dir=tmp_path, transport=FakeTransport(), resolver=lambda h: ["10.0.0.7"])
    run_tool(spec_with(tool, allow_private_network=True), tool, {"id": "1"}, ctx)
    assert ctx.transport.calls


def test_http_refuses_hosts_off_the_allowlist_even_via_inputs(ctx):
    # the input cannot change the host: it is URL-encoded into the path
    tool = http()
    run_tool(spec_with(tool), tool, {"id": "@evil.example/x"}, ctx)
    assert ctx.transport.calls[0]["url"].startswith("https://api.shop.example/items/%40evil.example")


def test_http_refuses_literal_loopback_ip(tmp_path):
    tool = http(url="https://127.0.0.1/items/{id}")
    ctx = ExecContext(base_dir=tmp_path, transport=FakeTransport())
    with pytest.raises(ToolRefused):
        run_tool(spec_with(tool, hosts=["127.0.0.1"]), tool, {"id": "1"}, ctx)


def test_http_missing_secret_is_refused(tmp_path):
    tool = http(handler={"headers": {"X-Key": "${MISSING_KEY}"}})
    ctx = ExecContext(base_dir=tmp_path, env={}, transport=FakeTransport(), resolver=public_resolver)
    with pytest.raises(ToolRefused, match="MISSING_KEY"):
        run_tool(spec_with(tool), tool, {"id": "1"}, ctx)


def test_http_redirect_is_not_followed_and_size_is_capped(tmp_path):
    tool = http(handler={"max_bytes": 1000})
    ctx = ExecContext(base_dir=tmp_path, transport=FakeTransport(status=302, body=b""), resolver=public_resolver)
    assert "redirect" in run_tool(spec_with(tool), tool, {"id": "1"}, ctx)
    ctx = ExecContext(base_dir=tmp_path, transport=FakeTransport(body=b"x" * 1001), resolver=public_resolver)
    with pytest.raises(ToolRefused, match="larger"):
        run_tool(spec_with(tool), tool, {"id": "1"}, ctx)


def test_http_error_status_is_reported_as_text(tmp_path):
    tool = http()
    ctx = ExecContext(base_dir=tmp_path, transport=FakeTransport(status=404, body=b'{"error":"nope"}'),
                      resolver=public_resolver)
    assert run_tool(spec_with(tool), tool, {"id": "1"}, ctx).startswith("HTTP 404")


# --- sql ---------------------------------------------------------------------------------------------
@pytest.fixture
def db(tmp_path):
    path = tmp_path / "shop.db"
    con = sqlite3.connect(path)
    con.executescript("CREATE TABLE orders(id TEXT PRIMARY KEY, total REAL);"
                      "INSERT INTO orders VALUES ('A1', 10), ('A2', 20), ('A3', 30);")
    con.commit()
    con.close()
    return path


def sql_tool(**h):
    params = [Param(name="sql", max_length=4000)] if "query_from_param" in h else [Param(name="id")]
    return ToolSpec(name="q", description=DESC, params=params, handler=SqlHandler(database="shop.db", **h))


def test_sql_fixed_query_with_parameters(db, tmp_path):
    tool = sql_tool(query="SELECT * FROM orders WHERE id = :id")
    out = json.loads(run_tool(spec_with(tool, hosts=()), tool, {"id": "A2"}, ExecContext(base_dir=tmp_path)))
    assert out["rows"] == [{"id": "A2", "total": 20.0}]


def test_sql_injection_through_a_parameter_is_just_a_value(db, tmp_path):
    tool = sql_tool(query="SELECT * FROM orders WHERE id = :id")
    out = json.loads(run_tool(spec_with(tool, hosts=()), tool, {"id": "A1' OR '1'='1"}, ExecContext(base_dir=tmp_path)))
    assert out["rows"] == []


@pytest.mark.parametrize("sql", [
    "DELETE FROM orders", "UPDATE orders SET total = 0", "INSERT INTO orders VALUES ('x', 1)",
    "DROP TABLE orders", "SELECT 1; DELETE FROM orders", "WITH a AS (SELECT 1) DELETE FROM orders",
    "WITH a AS (SELECT 1) UPDATE orders SET total = 0", "PRAGMA writable_schema = 1",
    "ATTACH DATABASE 'other.db' AS o", "SELECT * FROM pragma_table_info('orders')",
    "SELECT load_extension('evil')", "VACUUM INTO 'copy.db'", "SELECT 1;  ;DROP TABLE orders",
])
def test_sql_agent_written_queries_cannot_write(db, tmp_path, sql):
    tool = sql_tool(query_from_param="sql")
    with pytest.raises((ToolRefused, ToolInputError)):
        run_tool(spec_with(tool, hosts=()), tool, {"sql": sql}, ExecContext(base_dir=tmp_path))
    con = sqlite3.connect(db)
    assert con.execute("SELECT count(*), sum(total) FROM orders").fetchone() == (3, 60.0)
    assert [r[0] for r in con.execute("SELECT name FROM sqlite_master")] == ["orders", "sqlite_autoindex_orders_1"]
    con.close()
    assert not (tmp_path / "copy.db").exists() and not (tmp_path / "other.db").exists()


def test_sql_select_works_and_is_row_limited(db, tmp_path):
    tool = sql_tool(query_from_param="sql", max_rows=2)
    out = json.loads(run_tool(spec_with(tool, hosts=()), tool, {"sql": "SELECT id FROM orders ORDER BY id;"},
                              ExecContext(base_dir=tmp_path)))
    assert out["row_count"] == 2 and "narrow" in out["note"]


def test_sql_long_query_is_stopped(db, tmp_path):
    tool = sql_tool(query_from_param="sql", timeout_s=0.3)
    loop = "WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c) SELECT count(*) FROM c"
    with pytest.raises(ToolRefused, match="stopped"):
        run_tool(spec_with(tool, hosts=()), tool, {"sql": loop}, ExecContext(base_dir=tmp_path))


def test_sql_database_must_be_inside_the_spec_folder(tmp_path):
    tool = ToolSpec(name="q", description=DESC, handler=SqlHandler(database="../elsewhere.db", query="SELECT 1"))
    with pytest.raises(ToolRefused, match="inside"):
        run_tool(spec_with(tool, hosts=()), tool, {}, ExecContext(base_dir=tmp_path))


# --- files -------------------------------------------------------------------------------------------
@pytest.fixture
def docs(tmp_path):
    d = tmp_path / "docs"
    (d / "faq").mkdir(parents=True)
    (d / "faq" / "returns.md").write_text("Returns within 10 days.\nRefunds in 5 days.", encoding="utf-8")
    (d / ".env").write_text("SECRET=1")
    (d / ".hidden.md").write_text("hidden")
    (tmp_path / "secret.md").write_text("outside")
    return d


def file_tool(op):
    params = {"read": [Param(name="path")], "search": [Param(name="query")], "list": []}[op]
    return ToolSpec(name="f", description=DESC, params=params, handler=FileHandler(root="docs", operation=op))


def test_file_list_and_search(docs, tmp_path):
    ctx = ExecContext(base_dir=tmp_path)
    listed = json.loads(run_tool(spec_with(file_tool("list"), hosts=()), file_tool("list"), {}, ctx))
    assert [f["path"] for f in listed["files"]] == ["faq/returns.md"]
    found = json.loads(run_tool(spec_with(file_tool("search"), hosts=()), file_tool("search"), {"query": "refunds"}, ctx))
    assert found["matches"][0] == {"file": "faq/returns.md", "line": 2, "text": "Refunds in 5 days."}


@pytest.mark.parametrize("path", ["../secret.md", "faq/../../secret.md", "..\\secret.md", ".env", ".hidden.md",
                                  "/etc/passwd", "C:/Windows/win.ini"])
def test_file_read_cannot_escape_the_folder(docs, tmp_path, path):
    tool = file_tool("read")
    with pytest.raises((ToolRefused, ToolInputError)):
        run_tool(spec_with(tool, hosts=()), tool, {"path": path}, ExecContext(base_dir=tmp_path))


def test_file_read_inside_works(docs, tmp_path):
    tool = file_tool("read")
    assert "10 days" in run_tool(spec_with(tool, hosts=()), tool, {"path": "faq/returns.md"},
                                 ExecContext(base_dir=tmp_path))


# --- template, lookup, inputs ------------------------------------------------------------------------
def test_template_with_arithmetic():
    tool = ToolSpec(name="c", description=DESC, params=[Param(name="cm", type="number")],
                    handler=TemplateHandler(text="{cm} cm = {inch:.2f} in", compute={"inch": "{cm} / 2.54"}))
    assert run_tool(spec_with(tool, hosts=()), tool, {"cm": 10}, ExecContext(base_dir=".")) == "10.0 cm = 3.94 in"


def test_lookup_csv(tmp_path):
    (tmp_path / "prices.csv").write_text("sku,product,price\nS1,Steel bottle,449\nS2,Mug,299\n", encoding="utf-8")
    tool = ToolSpec(name="l", description=DESC, params=[Param(name="key")],
                    handler=LookupHandler(csv="prices.csv", key_column="product"))
    out = json.loads(run_tool(spec_with(tool, hosts=()), tool, {"key": "BOTTLE"}, ExecContext(base_dir=tmp_path)))
    assert out["matches"] == [{"sku": "S1", "product": "Steel bottle", "price": "449"}]


def test_validate_args():
    tool = ToolSpec(name="v", description=DESC, params=[
        Param(name="n", type="integer", minimum=1, maximum=10), Param(name="flag", type="boolean", required=False),
        Param(name="code", pattern=r"[A-Z]{3}", required=False), Param(name="mode", enum=["a", "b"], default="a")],
        handler=TemplateHandler(text="{n}"))
    assert validate_args(tool, {"n": "3", "flag": "true"}) == {"n": 3, "flag": True, "mode": "a"}
    for bad in ({"n": 0}, {"n": 2.5}, {"n": True}, {"n": 1, "code": "abc"}, {"n": 1, "mode": "c"}, {"n": 1, "x": 1}, {}):
        with pytest.raises(ToolInputError):
            validate_args(tool, bad)
