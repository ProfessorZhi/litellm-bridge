import asyncio
import types
from litellm.proxy.hooks.tencent_maas_adapter import TencentMaaSAdapter, sanitize_messages
from litellm.types.utils import CallTypes


def test_anthropic_openai_alias_rewrite(monkeypatch):
    from litellm.proxy import proxy_server

    fake_router = types.SimpleNamespace(model_names=["deepseek-v4-flash-anthropic"])
    monkeypatch.setattr(proxy_server, "llm_router", fake_router, raising=False)

    adapter = TencentMaaSAdapter()
    data = {"model": "deepseek-v4-flash-openai", "messages": [{"role": "user", "content": "hi"}]}
    out = asyncio.run(adapter.async_pre_call_hook(None, None, data, "anthropic_messages"))
    assert out["model"] == "deepseek-v4-flash-anthropic"

    # Non-anthropic call should not rewrite
    data2 = {"model": "deepseek-v4-flash-openai", "messages": [{"role": "user", "content": "hi"}]}
    out2 = asyncio.run(adapter.async_pre_call_hook(None, None, data2, "acompletion"))
    assert out2["model"] == "deepseek-v4-flash-openai"


def test_strip_context_management_and_empty_thinking():
    adapter = TencentMaaSAdapter()
    data = {
        "model": "deepseek-v4.1-flash-1017",
        "context_management": {"edits": [{"keep": "all", "type": "clear_thinking_20251015"}]},
        "messages": [{"role": "user", "content": "hi"}],
    }
    out = asyncio.run(adapter.async_pre_call_hook(None, None, data, "anthropic_messages"))
    assert "context_management" not in out

    # Deployment hook also strips context_management and empty thinking blocks
    kwargs = {
        "model": "deepseek-v4.1-flash-1017",
        "api_base": "https://tokenhub.tencentmaas.com",
        "context_management": {"edits": []},
        "optional_params": {"context_management": {"edits": []}},
        "messages": [
            {"role": "assistant", "content": [{"type": "thinking", "thinking": ""}, {"type": "text", "text": "ok"}]},
            {"role": "assistant", "content": [{"type": "thinking", "thinking": "   "}]},
            {"role": "user", "content": None},
        ],
    }
    mod = asyncio.run(adapter.async_pre_call_deployment_hook(kwargs, CallTypes.anthropic_messages))
    assert mod is not None
    assert "context_management" not in mod
    assert "context_management" not in mod["optional_params"]
    assert mod["messages"][0]["content"] == [{"type": "text", "text": "ok"}]
    assert mod["messages"][1]["content"] == ""
    assert mod["messages"][2]["content"] == ""


def test_basispoints_tool_choice_normalization():
    adapter = TencentMaaSAdapter()
    kwargs = {
        "model": "gpt-6.1-sol",
        "api_base": "https://example.basispoints.ai/v1",
        "tool_choice": "required",
        "optional_params": {"tool_choice": {"type": "function", "name": "foo"}},
    }
    mod = asyncio.run(adapter.async_pre_call_deployment_hook(kwargs, CallTypes.aresponses))
    assert mod is not None
    assert mod["tool_choice"] == "auto"
    assert mod["optional_params"]["tool_choice"] == "auto"

    # "none" must be preserved
    kwargs_none = {
        "model": "gpt-6.1-sol",
        "api_base": "https://example.basispoints.ai/v1",
        "tool_choice": "none",
    }
    mod_none = asyncio.run(adapter.async_pre_call_deployment_hook(kwargs_none, CallTypes.aresponses))
    assert mod_none is None


def test_sol_anthropic_strips_web_search_preview():
    adapter = TencentMaaSAdapter()
    kwargs = {
        "model": "gpt-6.1-sol",
        "tools": [{"type": "web_search_preview"}, {"type": "function", "name": "read_file"}],
        "optional_params": {"tools": [{"type": "web_search_preview"}]},
        "tool_choice": "auto",
    }
    mod = asyncio.run(adapter.async_pre_call_deployment_hook(kwargs, CallTypes.anthropic_messages))
    assert mod is not None
    assert len(mod["tools"]) == 1
    assert mod["tools"][0]["name"] == "read_file"
    assert "tools" not in mod["optional_params"]
    assert "tool_choice" not in mod["optional_params"]


def test_400002_empty_content_and_empty_tools():
    msgs = sanitize_messages([
        {"role": "user", "content": []},
        {"role": "tool", "tool_call_id": "1", "content": None},
    ])
    assert msgs[0]["content"] == ""
    assert msgs[1]["content"] == ""

    adapter = TencentMaaSAdapter()
    kwargs = {
        "model": "deepseek-v4-pro-openai",
        "api_base": "https://tokenhub.tencentmaas.com/v1",
        "tools": [],
        "tool_choice": "auto",
    }
    mod = asyncio.run(adapter.async_pre_call_deployment_hook(kwargs, CallTypes.acompletion))
    assert mod is not None
    assert "tools" not in mod
    assert "tool_choice" not in mod
