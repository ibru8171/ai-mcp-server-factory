import pytest
from pydantic import ValidationError

from mcpfactory import safeexpr
from mcpfactory.spec import (HttpHandler, Param, ServerSpec, SqlHandler, TemplateHandler, ToolSpec, explain_errors,
                             host_allowed, load_spec)

DESC = "Look up one order by its ID and return its status."


def http_tool(**kw):
    h = dict(url="https://api.shop.example/orders/{order_id}")
    h.update(kw.pop("handler", {}))
    return ToolSpec(name=kw.pop("name", "get_order"), description=DESC, params=[Param(name="order_id")],
                    handler=HttpHandler(**h), **kw)


def test_valid_spec_round_trips_through_yaml():
    spec = ServerSpec(name="shop", allowed_hosts=["api.shop.example"], tools=[http_tool()])
    again = load_spec(spec.to_yaml())
    assert again == spec


def test_tool_names_must_be_unique_ignoring_case():
    with pytest.raises(ValidationError, match="named"):
        ServerSpec(name="s", allowed_hosts=["api.shop.example"], tools=[http_tool(), http_tool(name="GET_ORDER")])


def test_http_host_must_be_on_the_allowlist():
    with pytest.raises(ValidationError, match="allowed_hosts"):
        ServerSpec(name="s", tools=[http_tool()])
    assert ServerSpec(name="s", allowed_hosts=["*.shop.example"], tools=[http_tool()])


def test_host_allowlist_matching():
    assert host_allowed("api.shop.example", ["api.shop.example"])
    assert host_allowed("eu.api.shop.example", ["*.shop.example"])
    assert not host_allowed("shop.example", ["*.shop.example"])          # wildcard means a sub-domain
    assert not host_allowed("evilshop.example", ["*.shop.example"])
    assert not host_allowed("api.shop.example.evil.com", ["api.shop.example"])


def test_secrets_must_come_from_environment_variables():
    with pytest.raises(ValidationError, match="environment variable"):
        http_tool(handler={"headers": {"Authorization": "Bearer sk-live-123"}})
    ok = http_tool(handler={"headers": {"Authorization": "Bearer ${SHOP_TOKEN}", "Accept": "application/json"}})
    assert ok.handler.env_vars() == {"SHOP_TOKEN"}


def test_non_get_requests_need_writes_true():
    with pytest.raises(ValidationError, match="writes: true"):
        http_tool(handler={"method": "DELETE"})
    t = http_tool(handler={"method": "DELETE"}, writes=True)
    assert t.risk == "write" and t.annotations()["destructiveHint"] and not t.annotations()["readOnlyHint"]


def test_host_cannot_be_a_placeholder():
    with pytest.raises(ValidationError, match="fixed host"):
        ToolSpec(name="t", description=DESC, params=[Param(name="host")],
                 handler=HttpHandler(url="https://{host}/x"))


def test_every_placeholder_needs_a_parameter():
    with pytest.raises(ValidationError, match="placeholders without a parameter"):
        ToolSpec(name="t", description=DESC, handler=HttpHandler(url="https://a.example/{id}"))
    with pytest.raises(ValidationError, match="placeholders"):
        ToolSpec(name="t", description=DESC, handler=SqlHandler(database="x.db", query="SELECT * FROM o WHERE id=:id"))


def test_read_only_handlers_reject_writes_flag():
    with pytest.raises(ValidationError, match="read-only"):
        ToolSpec(name="t", description=DESC, writes=True, handler=SqlHandler(database="x.db", query="SELECT 1"))


def test_template_fields_are_plain_names():
    for bad in ("{x.__class__}", "{x[0]}", "{x!r}"):
        with pytest.raises(ValidationError):
            TemplateHandler(text=bad)
    assert TemplateHandler(text="{value:.2f} cm")


def test_description_too_short_is_rejected():
    with pytest.raises(ValidationError):
        ToolSpec(name="t", description="does x", handler=TemplateHandler(text="hi"))


def test_input_schema_and_annotations():
    t = ToolSpec(name="conv", description="Convert centimetres to inches for sizes.",
                 params=[Param(name="cm", type="number", minimum=0), Param(name="unit", enum=["cm"], required=False,
                                                                           default="cm")],
                 handler=TemplateHandler(text="{cm} {unit}"))
    s = t.input_schema()
    assert s["required"] == ["cm"] and s["additionalProperties"] is False
    assert s["properties"]["cm"] == {"type": "number", "minimum": 0}
    assert t.annotations()["readOnlyHint"] and not t.annotations()["openWorldHint"]


def test_explain_errors_is_readable():
    try:
        load_spec("name: s\ntools:\n  - name: 1bad\n    description: short\n    handler: {type: nope}\n")
    except Exception as exc:
        msgs = explain_errors(exc)
    assert any("tools.0.name" in m for m in msgs)
    assert len(msgs) >= 2


@pytest.mark.parametrize("expr,expected", [("{cm} / 2.54", 10 / 2.54), ("round({cm} * 2, 1)", 20.0),
                                           ("max({cm}, 3) - -1", 11), ("2 ** 3", 8)])
def test_safe_arithmetic(expr, expected):
    assert safeexpr.evaluate(expr, {"cm": 10}) == pytest.approx(expected)


@pytest.mark.parametrize("expr", ["__import__('os')", "{cm}.__class__", "open('x')", "[1, 2]", "'a' * 3",
                                  "(lambda: 1)()", "9 ** 9999", "{nope} + 1", "1 / 0"])
def test_safe_arithmetic_refuses_everything_else(expr):
    with pytest.raises(safeexpr.ExprError):
        safeexpr.evaluate(expr, {"cm": 10})
