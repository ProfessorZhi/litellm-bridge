import pytest

import litellm
from litellm.litellm_core_utils.litellm_logging import Logging
from litellm.types.utils import ModelResponse, Usage


def _make_logging(model: str, model_id: str, custom_llm_provider: str = "anthropic") -> Logging:
    obj = Logging(
        model=model,
        messages=[{"role": "user", "content": "hi"}],
        stream=False,
        call_type="anthropic_messages",
        start_time=None,
        litellm_call_id="test-call-id",
        function_id="test-fn-id",
    )
    obj.litellm_params = {
        "custom_llm_provider": custom_llm_provider,
        "litellm_metadata": {"model_info": {"id": model_id}},
    }
    obj.model_call_details["custom_llm_provider"] = custom_llm_provider
    obj.optional_params = {}
    return obj


def test_anthropic_messages_uses_router_registered_custom_pricing(monkeypatch):
    mid = "992e1387-81b6-42b1-a786-a488a4292cce"
    monkeypatch.setitem(
        litellm.model_cost,
        mid,
        {
            "input_cost_per_token": 9e-7,
            "output_cost_per_token": 3.6e-6,
            "litellm_provider": "anthropic",
            "mode": "chat",
        },
    )
    logging_obj = _make_logging("deepseek-v4.1-flash-1017", mid)
    resp = ModelResponse(
        model="deepseek-v4.1-flash-1017",
        usage=Usage(prompt_tokens=133004, completion_tokens=2423, total_tokens=135427),
    )

    assert logging_obj.custom_pricing_for(resp) is True
    cost = logging_obj._response_cost_calculator(result=resp)
    expected = 133004 * 9e-7 + 2423 * 3.6e-6
    assert cost == pytest.approx(expected, rel=1e-6)


def test_unregistered_router_model_id_does_not_force_custom_pricing():
    logging_obj = _make_logging("deepseek-v4.1-flash-1017", "nonexistent-router-model-id")
    resp = ModelResponse(
        model="deepseek-v4.1-flash-1017",
        usage=Usage(prompt_tokens=100, completion_tokens=10, total_tokens=110),
    )
    assert logging_obj.custom_pricing_for(resp) is False
