from mcpfactory.__main__ import main
from mcpfactory.review import review, risk_summary
from mcpfactory.spec import FileHandler, HttpHandler, Param, ServerSpec, TemplateHandler, ToolSpec

DESC = "Return something useful for the agent in this test."


def tool(name, handler, **kw):
    return ToolSpec(name=name, description=kw.pop("description", DESC), handler=handler, **kw)



def test_review_flags_risky_choices(tmp_path):
    spec = ServerSpec(
        name="s", allowed_hosts=["*.example", "api.shop.example", "unused.example"], allow_private_network=True,
        tools=[
            tool("delete_order", HttpHandler(method="DELETE", url="https://api.shop.example/o/{id}"), writes=True,
                 params=[Param(name="id")]),
            tool("plain_http", HttpHandler(url="http://api.shop.example/x")),
            tool("get-thing", TemplateHandler(text="x")),
            tool("get_thing", TemplateHandler(text="y"), description="helper tool that does a thing"),
            tool("share_all", FileHandler(root=".", operation="list")),
        ])
    found = review(spec, tmp_path, env={})
    text = " | ".join(f"{f.severity}:{f.tool}:{f.message}" for f in found)
    assert "high:delete_order:DELETE request that CHANGES data" in text
    assert "high::allow_private_network is on" in text
    assert "high::allowed host '*.example' is extremely broad" in text
    assert "low::allowed host 'unused.example' is not used" in text
    assert "high:plain_http:plain http" in text
    assert "differ only by - and _" in text
    assert "medium:get_thing:the description is too short or vague" in text
    assert "high:share_all:shares the whole workspace folder" in text
    assert [f.severity for f in found] == sorted([f.severity for f in found],
                                                key=["high", "medium", "low", "info"].index)
    assert risk_summary(spec) == {"read": 3, "external": 1, "write": 1}


def test_review_flags_too_many_tools():
    spec = ServerSpec(name="s", tools=[tool(f"t{i}", TemplateHandler(text="x")) for i in range(30)])
    assert any("30 tools" in f.message for f in review(spec))


def test_cli_check(tmp_path, capsys):
    good = ServerSpec(name="s", tools=[tool("hello", TemplateHandler(text="hi"))])
    (tmp_path / "good.yaml").write_text(good.to_yaml())
    (tmp_path / "bad.yaml").write_text("name: s\ntools: [{name: 1x}]\n")
    assert main(["check", str(tmp_path / "good.yaml")]) == 0
    assert "OK: s, 1 tools" in capsys.readouterr().out
    assert main(["check", str(tmp_path / "bad.yaml")]) == 1
    assert "INVALID" in capsys.readouterr().out
