# Fork custom-feature behavioral regression suite.
# Uses stdlib unittest so it runs both under pytest (CI) and directly inside
# the slim Chainguard runtime image via `python3 -m unittest`.

import inspect
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException

from litellm.constants import UI_SESSION_TOKEN_TEAM_ID
from litellm.proxy._types import GenerateKeyRequest, LitellmUserRoles, UserAPIKeyAuth
from litellm.proxy.management_endpoints.key_budget_change import resolve_self_serve_budget_policy
from litellm.proxy.management_endpoints.key_management_endpoints import (
    _common_key_generation_helper,
    _enforce_budget_delegation_ceiling,
)


class TestForkCustomizations(unittest.IsolatedAsyncioTestCase):
    # 1. Key & Budget delegation ceiling + self-serve policy
    def test_ui_session_unlimited_user_not_capped_at_playground_dollar(self) -> None:
        caller = UserAPIKeyAuth(
            user_role=LitellmUserRoles.INTERNAL_USER,
            user_id="hosting_admin",
            team_id=UI_SESSION_TOKEN_TEAM_ID,
            max_budget=1.0,
            user_max_budget=None,
            is_session_token=False,
        )
        _enforce_budget_delegation_ceiling(20.0, None, None, None, caller)

    def test_ui_session_capped_user_enforces_user_max_budget(self) -> None:
        caller = UserAPIKeyAuth(
            user_role=LitellmUserRoles.INTERNAL_USER,
            user_id="kit.zhou",
            team_id=UI_SESSION_TOKEN_TEAM_ID,
            max_budget=1.0,
            user_max_budget=20.0,
            is_session_token=False,
        )
        _enforce_budget_delegation_ceiling(15.0, None, None, None, caller)
        with self.assertRaises(HTTPException) as ctx:
            _enforce_budget_delegation_ceiling(55.0, None, None, None, caller)
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertIn("20.0", str(ctx.exception.detail))

    async def test_common_key_generation_allows_unlimited_ui_session_20(self) -> None:
        caller = UserAPIKeyAuth(
            user_role=LitellmUserRoles.INTERNAL_USER,
            user_id="hosting_admin",
            team_id=UI_SESSION_TOKEN_TEAM_ID,
            max_budget=1.0,
            user_max_budget=None,
            is_session_token=False,
        )
        with patch(
            "litellm.proxy.management_endpoints.key_management_endpoints.generate_key_helper_fn",
            new_callable=AsyncMock,
            return_value={"key": "sk-test", "expires": None, "user_id": "hosting_admin"},
        ):
            result = await _common_key_generation_helper(
                data=GenerateKeyRequest(max_budget=20.0),
                user_api_key_dict=caller,
                litellm_changed_by=None,
                team_table=None,
            )
        self.assertIsNotNone(result)

    def test_self_serve_budget_policy_ceiling_supported(self) -> None:
        self.assertEqual(resolve_self_serve_budget_policy({"self_serve_budget_policy": "ceiling"}), "ceiling")

    # 2. Feishu SSO & Login UI + uncapped user/team hierarchy
    def test_feishu_sso_login_page_and_error_rendering(self) -> None:
        from litellm.proxy.common_utils.html_forms.ui_login import build_ui_login_form
        import litellm.proxy.management_endpoints.ui_sso as ui_sso

        html_out = build_ui_login_form(
            base_url="https://gw.example.com",
            error_message="用户名或密码错误",
            hide_default_credentials_hint=True,
        )
        self.assertIn("/sso/key/generate", html_out)
        self.assertIn("用户名或密码错误", html_out)
        self.assertIn("飞书", html_out)
        # Guide links must stay visible even when UI_PASSWORD sets hide_default_credentials_hint=True
        for token in (
            "Q78CdjB3vooAMGx68zhcerJwnve",
            "Lul8wmoCki6NqYkCf9fcsr0gnBh",
            "AaWawVDUziMxJXkmeh0cA8dYnmx",
            "Ltyaw1xIPiPa70kGoJGc5baOnGb",
            "L0NvweBtEiNuMHklv2hcSxMOnRh",
        ):
            self.assertIn(token, html_out)
        self.assertTrue(any(hasattr(ui_sso, a) for a in ("router", "sso_callback", "generic_sso_login")))

    def test_sso_and_customer_hierarchy_uncapped(self) -> None:
        from litellm.proxy import proxy_server
        from litellm.proxy.management_helpers.customer_hierarchy import CustomerHierarchy
        from litellm.repositories.user_repository import _FREE_SSO_CREATION

        self.assertIs(proxy_server.premium_user, True)
        hierarchy = CustomerHierarchy(None, premium_user=proxy_server.premium_user)
        self.assertIs(hierarchy.premium_user, True)
        self.assertIsNone(_FREE_SSO_CREATION.get())

    # 3. SpendLogs deepseek tools pass-through route labeling
    def test_spend_logs_deepseek_tools_passthrough_label(self) -> None:
        from litellm.proxy.spend_tracking.legacy_spend_log_rows import _resolve_passthrough_display_model

        m1, g1 = _resolve_passthrough_display_model(
            call_type="pass_through_endpoint",
            model_name="unknown",
            model_group="",
            api_base="https://api.deepseek.com/v1/tools/search",
        )
        self.assertEqual((m1, g1), ("deepseek-tools-search", "deepseek-tools-search"))

        m2, g2 = _resolve_passthrough_display_model(
            call_type="pass_through_endpoint",
            model_name="",
            model_group="",
            api_base="https://api.deepseek.com/v1/tools/fetch",
        )
        self.assertEqual((m2, g2), ("deepseek-tools-fetch", "deepseek-tools-fetch"))

    # 4. Tencent MaaS adapter behavioral guards
    def test_tencent_maas_adapter_guards(self) -> None:
        from litellm.proxy.hooks.tencent_maas_adapter import (
            _clamp_token_limits,
            _make_context_length_exceeded_exception,
            tencent_maas_adapter,
        )

        self.assertIsNotNone(tencent_maas_adapter)
        payload = {"max_tokens": 999999, "max_completion_tokens": 999999}
        changed = _clamp_token_limits(payload, 16384)
        self.assertTrue(changed)
        self.assertEqual(payload["max_tokens"], 16384)
        self.assertEqual(payload["max_completion_tokens"], 16384)

        exc = _make_context_length_exceeded_exception("prompt too long")
        self.assertEqual(str(exc.code), "400")
        self.assertIn("context_length_exceeded", str(exc.to_dict()))

    # 5. UI bundle integrity
    def test_ui_bundle_has_no_conflict_markers(self) -> None:
        import litellm

        out_dir = Path(litellm.__file__).resolve().parent / "proxy" / "_experimental" / "out"
        if not out_dir.exists():
            self.skipTest("UI out bundle not present")
        index_html = out_dir / "index.html"
        self.assertTrue(index_html.exists(), "UI bundle index.html missing")
        content = index_html.read_text(encoding="utf-8", errors="ignore")
        for marker in ("<<<<<<<", ">>>>>>>"):
            self.assertNotIn(marker, content)

    def test_codex_browser_complete_guard_injects_on_domestic_responses(self) -> None:
        from litellm.proxy.hooks.tencent_maas_adapter import _guard_codex_browser_complete

        data = {
            "model": "deepseek/deepseek-v4-pro",
            "instructions": "Emit ::browser-complete{title=\"...\"} as standalone commentary.",
            "litellm_metadata": {"user_agent": "Codex Desktop/0.174.0-alpha.17"},
        }
        changed = _guard_codex_browser_complete(data, "aresponses")
        self.assertTrue(changed)
        self.assertIn("[Gateway Compatibility Override]", data["instructions"])

    def test_codex_browser_complete_guard_skips_openai_models(self) -> None:
        from litellm.proxy.hooks.tencent_maas_adapter import _guard_codex_browser_complete

        orig = "Emit ::browser-complete{title=\"...\"} as standalone commentary."
        data = {
            "model": "openai/gpt-6-luna",
            "instructions": orig,
            "litellm_metadata": {"user_agent": "Codex Desktop/0.174.0-alpha.17"},
        }
        changed = _guard_codex_browser_complete(data, "aresponses")
        self.assertFalse(changed)
        self.assertEqual(data["instructions"], orig)

    def test_codex_browser_complete_guard_skips_normal_deepseek(self) -> None:
        from litellm.proxy.hooks.tencent_maas_adapter import _guard_codex_browser_complete

        orig = "You are a helpful coding assistant."
        data = {
            "model": "deepseek/deepseek-v4-pro",
            "instructions": orig,
            "litellm_metadata": {"user_agent": "Codex Desktop/0.174.0-alpha.17"},
        }
        changed = _guard_codex_browser_complete(data, "aresponses")
        self.assertFalse(changed)
        self.assertEqual(data["instructions"], orig)

    # 6. Per-image billing override for gpt-image-* deployments
    def test_gpt_image_per_image_billing_override(self) -> None:
        from litellm.cost.image.dispatch import (
            CostCalculatorUtils,
            _resolve_gpt_image_per_image_override,
        )
        from litellm.types.utils import ImageObject, ImageResponse

        def _make_resp(n: int = 1, image_tokens: int = 600) -> ImageResponse:
            return ImageResponse(
                created=1700000000,
                data=[ImageObject(b64_json="AA==") for _ in range(n)],
                usage={
                    "input_tokens": 11,
                    "output_tokens": image_tokens,
                    "total_tokens": 11 + image_tokens,
                    "input_tokens_details": {"text_tokens": 11, "image_tokens": 0},
                    "output_tokens_details": {"image_tokens": image_tokens, "text_tokens": 0},
                },
            )

        # output_cost_per_image bills flat per image (n=1 and n=2)
        c1 = CostCalculatorUtils.route_image_generation_cost_calculator(
            model="gpt-image-2.5-flare",
            completion_response=_make_resp(n=1),
            custom_llm_provider="openai",
            model_info={"output_cost_per_image": 0.3},
        )
        self.assertAlmostEqual(c1, 0.3, places=6)

        c2 = CostCalculatorUtils.route_image_generation_cost_calculator(
            model="gpt-image-2.5-flare",
            completion_response=_make_resp(n=2, image_tokens=1200),
            custom_llm_provider="openai",
            model_info={"output_cost_per_image": 0.3},
        )
        self.assertAlmostEqual(c2, 0.6, places=6)

        # input_cost_per_image (Admin UI field) also bills flat per image
        c_in = CostCalculatorUtils.route_image_generation_cost_calculator(
            model="gpt-image-2.5-flare",
            completion_response=_make_resp(n=1),
            custom_llm_provider="openai",
            model_info={
                "input_cost_per_image": 0.3,
                "input_cost_per_token": 5e-06,
                "output_cost_per_image_token": 3e-05,
            },
        )
        self.assertAlmostEqual(c_in, 0.3, places=6)

        # output_cost_per_image takes precedence when both are set
        c_both = CostCalculatorUtils.route_image_generation_cost_calculator(
            model="gpt-image-2.5-flare",
            completion_response=_make_resp(n=2),
            custom_llm_provider="openai",
            model_info={"output_cost_per_image": 0.25, "input_cost_per_image": 0.3},
        )
        self.assertAlmostEqual(c_both, 0.5, places=6)

        # Without per-image override, native token-based pricing is preserved
        self.assertIsNone(_resolve_gpt_image_per_image_override(None, 1))
        c_tok = CostCalculatorUtils.route_image_generation_cost_calculator(
            model="gpt-image-2.5-flare",
            completion_response=_make_resp(n=1, image_tokens=600),
            custom_llm_provider="openai",
            model_info={"input_cost_per_token": 5e-06, "output_cost_per_image_token": 3e-05},
        )
        self.assertAlmostEqual(c_tok, 0.018055, places=5)

    # 7. /v1/messages registered model_cost pricing override (prevents $0 billing)
    def test_anthropic_messages_registered_model_pricing_override(self) -> None:
        import litellm

        pkg_root = Path(litellm.__file__).resolve().parent
        logging_src = (pkg_root / "litellm_core_utils" / "litellm_logging.py").read_text(encoding="utf-8")
        self.assertIn("litellm.model_cost.get(router_model_id)", logging_src)

        passthrough_src = (
            pkg_root
            / "proxy"
            / "pass_through_endpoints"
            / "llm_provider_handlers"
            / "anthropic_passthrough_logging_handler.py"
        ).read_text(encoding="utf-8")
        self.assertTrue("model_cost" in passthrough_src or "router_model" in passthrough_src)

    # 8. post_call_failure_hook ProxyException override across proxy routes
    def test_post_call_failure_hook_accepts_proxy_exception(self) -> None:
        import litellm

        pkg_root = Path(litellm.__file__).resolve().parent
        anth_ep = (pkg_root / "proxy" / "anthropic_endpoints" / "endpoints.py").read_text(encoding="utf-8")
        self.assertIn("hook_override", anth_ep)

        common_req = (pkg_root / "proxy" / "common_request_processing.py").read_text(encoding="utf-8")
        self.assertIn("(HTTPException, ProxyException)", common_req)

    # 9. /v1/messages/count_tokens local fallback on upstream 404/405/501
    def test_count_tokens_local_fallback_on_unsupported_upstream(self) -> None:
        import litellm

        pkg_root = Path(litellm.__file__).resolve().parent
        tc_src = (pkg_root / "llms" / "anthropic" / "count_tokens" / "token_counter.py").read_text(encoding="utf-8")
        self.assertIn("(404, 405, 501)", tc_src)

    # 10. Auto-route DeepSeek -openai aliases to responses pool only on /v1/responses
    def test_responses_openai_alias_auto_routing(self) -> None:
        from types import SimpleNamespace
        from litellm.proxy import proxy_server
        from litellm.proxy.hooks.tencent_maas_adapter import _rewrite_responses_openai_alias

        fake_router = SimpleNamespace(
            model_names=["deepseek-v4-flash-openai", "deepseek-v4-pro-openai", "deepseek-v4-flash-responses"]
        )
        all_key = SimpleNamespace(models=["all-proxy-models"])
        restricted_key = SimpleNamespace(models=["deepseek-v4-flash-openai"])

        with patch.object(proxy_server, "llm_router", fake_router):
            # Rewrites exact -openai -> -responses on aresponses
            d1 = {"model": "deepseek-v4-flash-openai"}
            self.assertTrue(_rewrite_responses_openai_alias(d1, "aresponses", all_key))
            self.assertEqual(d1["model"], "deepseek-v4-flash-responses")

            # Falls back to shared deepseek-v4-flash-responses for pro-openai on aresponses
            d2 = {"model": "deepseek-v4-pro-openai"}
            self.assertTrue(_rewrite_responses_openai_alias(d2, "aresponses", all_key))
            self.assertEqual(d2["model"], "deepseek-v4-flash-responses")

            # Never rewrites /v1/chat/completions (WorkBuddy Chat stays untouched)
            d3 = {"model": "deepseek-v4-flash-openai"}
            self.assertFalse(_rewrite_responses_openai_alias(d3, "acompletion", all_key))
            self.assertEqual(d3["model"], "deepseek-v4-flash-openai")

            # Respects restricted key allow-list
            d4 = {"model": "deepseek-v4-flash-openai"}
            self.assertFalse(_rewrite_responses_openai_alias(d4, "aresponses", restricted_key))
            self.assertEqual(d4["model"], "deepseek-v4-flash-openai")

            # Respects disable switch
            with patch.dict("os.environ", {"TENCENT_MAAS_RESPONSES_AUTO_ROUTE": "false"}):
                d5 = {"model": "deepseek-v4-flash-openai"}
                self.assertFalse(_rewrite_responses_openai_alias(d5, "aresponses", all_key))
                self.assertEqual(d5["model"], "deepseek-v4-flash-openai")

            # Hybrid-route fallback: keep OpenAI Responses v2 extensions on chat bridge
            d6 = {
                "model": "deepseek-v4-flash-openai",
                "tools": [{"type": "function", "name": "f"}, {"type": "namespace", "name": "mcp"}, {"type": "web_search"}],
            }
            self.assertFalse(_rewrite_responses_openai_alias(d6, "aresponses", all_key))
            self.assertEqual(d6["model"], "deepseek-v4-flash-openai")

            d7 = {
                "model": "deepseek-v4-flash-openai",
                "input": [{"type": "reasoning", "encrypted_content": "abc"}],
            }
            self.assertFalse(_rewrite_responses_openai_alias(d7, "aresponses", all_key))
            self.assertEqual(d7["model"], "deepseek-v4-flash-openai")

            d8 = {
                "model": "deepseek-v4-flash-openai",
                "tools": [{"type": "function", "name": "f"}, {"type": "web_search"}],
                "input": [{"role": "user", "content": "hi"}],
            }
            self.assertTrue(_rewrite_responses_openai_alias(d8, "aresponses", all_key))
            self.assertEqual(d8["model"], "deepseek-v4-flash-responses")

    # 11. Dynamic output token headroom clamp prevents 1214 context-window 400001
    def test_dynamic_output_headroom_clamp(self) -> None:
        from litellm.proxy.hooks.tencent_maas_adapter import _clamp_dynamic_output_headroom

        # Short prompt keeps full 384000 max_tokens untouched
        short_req = {"model": "deepseek-v4-flash-openai", "max_tokens": 384000, "messages": [{"role": "user", "content": "hi"}]}
        self.assertFalse(_clamp_dynamic_output_headroom(short_req, short_req))
        self.assertEqual(short_req["max_tokens"], 384000)

        # Near-boundary long prompt (750K est tokens + 384K > 1048576 - 81920) clamps to remaining headroom
        long_text = "x" * 2_100_000
        long_req = {
            "model": "deepseek-v4-flash-openai",
            "max_tokens": 384000,
            "max_output_tokens": 384000,
            "messages": [{"role": "user", "content": long_text}],
        }
        with patch("litellm.proxy.hooks.tencent_maas_adapter._estimate_input_tokens", return_value=750_000):
            self.assertTrue(_clamp_dynamic_output_headroom(long_req, long_req))
        expected_avail = 1_048_576 - 81_920 - 750_000
        self.assertEqual(long_req["max_tokens"], expected_avail)
        self.assertEqual(long_req["max_output_tokens"], expected_avail)

        # Default TENCENT_MAAS_IMPLICIT_MAX_OUTPUT_TOKENS is 0 (disabled) because Tencent MaaS
        # natively auto-handles omitted max_tokens up to >1.02M input tokens; zero injection.
        omitted_default_req = {
            "model": "deepseek-v4-flash-openai",
            "messages": [{"role": "user", "content": "中" * 1_100_000}],
        }
        with patch("litellm.proxy.hooks.tencent_maas_adapter._estimate_input_tokens") as mock_est:
            self.assertFalse(_clamp_dynamic_output_headroom(omitted_default_req, omitted_default_req, allow_implicit=True))
            mock_est.assert_not_called()
        self.assertNotIn("max_tokens", omitted_default_req)

        # When TENCENT_MAAS_IMPLICIT_MAX_OUTPUT_TOKENS is explicitly re-enabled via env (384000),
        # it injects safe cap 65536 (NOT cliff-edge 383K) and tapers smoothly near 1M.
        with patch.dict("os.environ", {"TENCENT_MAAS_IMPLICIT_MAX_OUTPUT_TOKENS": "384000"}):
            implicit_req = {
                "model": "deepseek-v4-flash-openai",
                "messages": [{"role": "user", "content": "中" * 1_100_000}],
            }
            with patch("litellm.proxy.hooks.tencent_maas_adapter._estimate_input_tokens", return_value=640_565):
                self.assertTrue(_clamp_dynamic_output_headroom(implicit_req, implicit_req, allow_implicit=True))
            self.assertEqual(implicit_req["max_tokens"], 65_536)

            implicit_near_1m = {
                "model": "deepseek-v4-flash-openai",
                "messages": [{"role": "user", "content": "x" * 2_800_000}],
            }
            with patch("litellm.proxy.hooks.tencent_maas_adapter._estimate_input_tokens", return_value=950_000):
                self.assertTrue(_clamp_dynamic_output_headroom(implicit_near_1m, implicit_near_1m, allow_implicit=True))
            self.assertEqual(implicit_near_1m["max_tokens"], 1_048_576 - 81_920 - 950_000)

        # Oversized explicit max_tokens (>131072, e.g. 384000 from client defaults) on OpenAI
        # Chat/Responses is omitted so Tencent MaaS auto-manages output headroom up to ~1M input,
        # while Anthropic /v1/messages (where max_tokens is required) keeps and clamps it.
        from litellm.proxy.hooks.tencent_maas_adapter import _strip_oversized_openai_max_tokens

        oa_384k = {"model": "deepseek-v4-flash-openai", "max_tokens": 384000, "messages": [{"role": "user", "content": "hi"}]}
        self.assertTrue(_strip_oversized_openai_max_tokens(oa_384k, is_anthropic_call=False))
        self.assertNotIn("max_tokens", oa_384k)

        oa_64k = {"model": "deepseek-v4-flash-openai", "max_tokens": 65536, "messages": [{"role": "user", "content": "hi"}]}
        self.assertFalse(_strip_oversized_openai_max_tokens(oa_64k, is_anthropic_call=False))
        self.assertEqual(oa_64k["max_tokens"], 65536)

        anth_384k = {"model": "deepseek-v4-flash-anthropic", "max_tokens": 384000, "messages": [{"role": "user", "content": "hi"}]}
        self.assertFalse(_strip_oversized_openai_max_tokens(anth_384k, is_anthropic_call=True))
        self.assertEqual(anth_384k["max_tokens"], 384000)

        # Very large prompt respects minimum output floor (4096) and keeps thinking.budget_tokens < max_tokens
        huge_req = {
            "model": "deepseek-v4-flash-anthropic",
            "max_tokens": 64000,
            "thinking": {"type": "enabled", "budget_tokens": 31999},
            "messages": [{"role": "user", "content": long_text}],
        }
        with patch("litellm.proxy.hooks.tencent_maas_adapter._estimate_input_tokens", return_value=1_038_000):
            self.assertTrue(_clamp_dynamic_output_headroom(huge_req, huge_req))
        self.assertEqual(huge_req["max_tokens"], 4096)
        self.assertEqual(huge_req["thinking"]["budget_tokens"], 3072)

    # 12. Input estimator accounts for Anthropic system/tools overhead and fast-fail emits prompt-is-too-long
    def test_input_estimator_includes_system_and_tools_and_prompt_too_long_error(self) -> None:
        from litellm.proxy._types import ProxyException
        from litellm.proxy.hooks.tencent_maas_adapter import (
            _check_input_token_limit,
            _estimate_input_tokens,
            _estimate_request_chars,
        )

        req = {
            "model": "deepseek-v4-flash-anthropic",
            "system": [{"type": "text", "text": "s" * 30_000}],
            "tools": [{"name": "bash", "description": "d" * 60_000, "input_schema": {"type": "object"}}],
            "messages": [{"role": "user", "content": "hello"}],
        }
        chars = _estimate_request_chars(req)
        self.assertGreaterEqual(chars, 90_000)
        with patch("litellm.proxy.hooks.tencent_maas_adapter._get_deepseek_tokenizer", return_value=None), patch(
            "litellm.token_counter", return_value=100
        ):
            est = _estimate_input_tokens(req, chars)
        self.assertGreaterEqual(est, 30_100)

        # Anthropic tool_use.input arbitrary keys (old_string/new_string/command) must be counted in both chars & BPE
        tool_use_req = {
            "model": "deepseek-v4-pro-anthropic",
            "messages": [
                {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "toolu_1",
                            "name": "Edit",
                            "input": {
                                "file_path": "/src/gateway.py",
                                "old_string": "alpha " * 10_000,
                                "new_string": "beta " * 10_000,
                            },
                        }
                    ],
                }
            ],
        }
        tu_chars = _estimate_request_chars(tool_use_req)
        self.assertGreaterEqual(tu_chars, 110_000)
        from litellm.proxy.hooks.tencent_maas_adapter import _collect_text_fragments
        frags: list[str] = []
        _collect_text_fragments(tool_use_req["messages"], frags)
        joined = "".join(frags)
        self.assertIn("alpha ", joined)
        self.assertIn("beta ", joined)
        self.assertIn("/src/gateway.py", joined)

        # OpenRouter/Cline `reasoning` field and vision image blocks must both be counted
        reasoning_and_img_req = {
            "model": "deepseek-v4-flash-openai",
            "messages": [
                {"role": "assistant", "reasoning": "thought " * 20_000, "content": "ok"},
                {
                    "role": "user",
                    "content": [
                        {"type": "image_url", "image_url": {"url": "data:image/png;base64," + "A" * 200_000}},
                        {"type": "input_image", "image_url": "data:image/png;base64," + "B" * 200_000},
                    ],
                },
            ],
        }
        ri_chars = _estimate_request_chars(reasoning_and_img_req)
        self.assertGreaterEqual(ri_chars, 160_000 + 12_000)
        self.assertLess(ri_chars, 250_000)  # must NOT count raw base64 bytes!
        ri_frags: list[str] = []
        img_cnt = [0]
        _collect_text_fragments(reasoning_and_img_req["messages"], ri_frags, image_counter=img_cnt)
        self.assertIn("thought ", "".join(ri_frags))
        self.assertEqual(img_cnt[0], 2)

        oversized = {
            "model": "deepseek-v4-flash-anthropic",
            "messages": [{"role": "user", "content": "x" * 2_500_000}],
        }
        with patch("litellm.proxy.hooks.tencent_maas_adapter._estimate_input_tokens", return_value=1_041_000):
            with self.assertRaises(ProxyException) as ctx:
                _check_input_token_limit(oversized)
        self.assertIn("prompt is too long", str(ctx.exception.message).lower())
        self.assertIn("context_length_exceeded", str(ctx.exception.to_dict()))

    # 13. DeepSeek BPE tokenizer estimation & hiding internal -responses pools from /v1/models
    async def test_deepseek_tokenizer_and_hidden_responses_listing(self) -> None:
        from litellm.proxy.hooks.tencent_maas_adapter import (
            _estimate_input_tokens,
            _get_deepseek_tokenizer,
            tencent_maas_adapter,
        )

        tok = _get_deepseek_tokenizer()
        if tok is not None:
            est = _estimate_input_tokens(
                {
                    "model": "deepseek-v4-flash-openai",
                    "system": "你是一个专业助手",
                    "input": [{"role": "user", "content": "请帮我写一段快速排序"}],
                    "tools": [{"type": "function", "name": "run_cmd"}],
                },
                chars=100,
            )
            self.assertGreater(est, 15)
            self.assertLess(est, 80)

        offered = [
            "deepseek-v4-flash-openai",
            "deepseek-v4-flash-anthropic",
            "deepseek-v4-flash-responses",
            "deepseek-v4.1-flash-responses",
            "gpt-6.1-sol",
        ]
        user_key = UserAPIKeyAuth(user_role=LitellmUserRoles.INTERNAL_USER, user_id="u1")
        listed = await tencent_maas_adapter.async_filter_listed_models(user_key, offered)
        self.assertEqual(listed, ["deepseek-v4-flash-openai", "deepseek-v4-flash-anthropic", "gpt-6.1-sol"])

        admin_key = UserAPIKeyAuth(user_role=LitellmUserRoles.PROXY_ADMIN, user_id="admin")
        admin_listed = await tencent_maas_adapter.async_filter_listed_models(admin_key, offered)
        self.assertEqual(admin_listed, offered)

    # 14. 3-tier DeepSeek tokenizer guard: fast-skip, fast-reject DoS shield, deduped off-loop boundary, 400001 fallback
    async def test_deepseek_tokenizer_3tier_guard_and_400001_fallback(self) -> None:
        from unittest.mock import MagicMock
        from litellm.proxy._types import ProxyException
        from litellm.proxy.hooks.tencent_maas_adapter import (
            _RECENT_TOKEN_ESTS,
            _async_check_input_token_limit,
            _async_clamp_dynamic_output_headroom,
            _estimate_input_tokens,
            tencent_maas_adapter,
        )

        _RECENT_TOKEN_ESTS.clear()

        # Tier 1: Normal/short request fast-skips without touching tokenizer
        normal_req = {
            "model": "deepseek-v4-flash-anthropic",
            "max_tokens": 64000,
            "messages": [{"role": "user", "content": "a" * 500_000}],
        }
        with patch("litellm.proxy.hooks.tencent_maas_adapter._estimate_input_tokens") as mock_est:
            self.assertIsNone(await _async_check_input_token_limit(normal_req))
            clamped, est = await _async_clamp_dynamic_output_headroom(normal_req, normal_req)
            self.assertFalse(clamped)
            self.assertIsNone(est)
            mock_est.assert_not_called()

        # Tier 2: Giant DoS payload (> 4.5M chars) fast-rejects WITHOUT invoking tokenizer.encode()
        giant_req = {
            "model": "deepseek-v4-flash-anthropic",
            "messages": [{"role": "user", "content": "x" * 5_000_000}],
        }
        fake_tok = MagicMock()
        with patch("litellm.proxy.hooks.tencent_maas_adapter._get_deepseek_tokenizer", return_value=fake_tok):
            with self.assertRaises(ProxyException) as ctx:
                await _async_check_input_token_limit(giant_req)
            self.assertIn("prompt is too long", str(ctx.exception.message).lower())
            self.assertIn("context_length_exceeded", str(ctx.exception.to_dict()))
            # Even direct _estimate_input_tokens must never touch tokenizer above 4.5M chars
            direct_est = _estimate_input_tokens(giant_req, 5_000_000)
            self.assertEqual(direct_est, 5_000_000 // 3)
            fake_tok.encode.assert_not_called()

        # Tier 3: Boundary-zone payload (2.4M ~ 4.5M chars) runs off-loop via to_thread and is tokenized ONCE across hooks
        boundary_req = {
            "model": "deepseek-v4-flash-anthropic",
            "litellm_call_id": "call-dedupe-test-1",
            "litellm_params": {"api_base": "https://tokenhub.tencentmaas.com/v1"},
            "max_tokens": 128000,
            "optional_params": {"max_tokens": 128000},
            "messages": [{"role": "user", "content": "b" * 2_600_000}],
        }
        with patch("litellm.proxy.hooks.tencent_maas_adapter._estimate_input_tokens", return_value=850_000) as mock_est:
            await tencent_maas_adapter.async_pre_call_hook(None, None, boundary_req, "anthropic_messages")
            modified = await tencent_maas_adapter.async_pre_call_deployment_hook(boundary_req, "anthropic_messages")
            self.assertEqual(mock_est.call_count, 1)
            self.assertIsNotNone(modified)
            expected_avail = 1_048_576 - 81_920 - 850_000
            self.assertEqual(modified["max_tokens"], expected_avail)
            self.assertEqual(modified["optional_params"]["max_tokens"], expected_avail)

        # Tier 3b: OpenAI Chat with explicit max_tokens=384000 strips oversized max_tokens from top-level & optional_params
        oa_384k_req = {
            "model": "deepseek-v4-flash-openai",
            "litellm_call_id": "call-omit-384k-1",
            "litellm_params": {"api_base": "https://tokenhub.tencentmaas.com/v1"},
            "max_tokens": 384000,
            "optional_params": {"max_tokens": 384000},
            "messages": [{"role": "user", "content": "b" * 100_000}],
        }
        mod_oa = await tencent_maas_adapter.async_pre_call_deployment_hook(oa_384k_req, "acompletion")
        self.assertIsNotNone(mod_oa)
        self.assertNotIn("max_tokens", mod_oa)
        self.assertNotIn("max_tokens", mod_oa["optional_params"])

        # Tier 4: Post-call failure fallback translates Tencent 1214 400001 on large DeepSeek payloads,
        # AND both singular ("which exceeds the model context limit") & plural ("exceed the model context limit")
        # Anthropic/DeepSeek context-limit errors regardless of payload size.
        err_400001_exceeds_anthropic = RuntimeError(
            'litellm.BadRequestError: AnthropicException - {"type":"error","error":{"type":"invalid_request_error",'
            '"code":"400001","message":"Input tokens (1017709) plus max_tokens (32000) total 1049709, which exceeds the '
            'model context limit 1048576. Please shorten the input messages or reduce max_tokens.","message_zh":"输入 '
            'token (1017709) 加上 max_tokens (32000) 合计 1049709, 超出模型上下文上限 1048576。"}}'
        )
        override_anthropic = await tencent_maas_adapter.async_post_call_failure_hook(
            {"model": "deepseek-v4-pro-anthropic"}, err_400001_exceeds_anthropic, None
        )
        self.assertIsInstance(override_anthropic, ProxyException)
        self.assertIn("prompt is too long", str(override_anthropic.message).lower())
        self.assertIn("context_length_exceeded", str(override_anthropic.to_dict()))

        err_exceeds_deepseek = RuntimeError(
            "litellm.BadRequestError: DeepseekException - Input tokens (666473) plus max_tokens (384000) "
            "total 1050473, which exceeds the model context limit 1048576. Please shorten the input messages."
        )
        override_ds = await tencent_maas_adapter.async_post_call_failure_hook(
            {"model": "deepseek-v4-flash-openai"}, err_exceeds_deepseek, None
        )
        self.assertIsInstance(override_ds, ProxyException)
        self.assertIn("prompt is too long", str(override_ds.message).lower())
        self.assertIn("context_length_exceeded", str(override_ds.to_dict()))

        err_400001 = RuntimeError(
            "Error code: 400 - {'error': {'message': 'The request was rejected by an internal MaaS component.', 'code': '400001'}}"
        )
        large_ds_req = {
            "model": "deepseek-v4-flash-anthropic",
            "messages": [{"role": "user", "content": "z" * 1_900_000}],
        }
        override_exc = await tencent_maas_adapter.async_post_call_failure_hook(large_ds_req, err_400001, None)
        self.assertIsInstance(override_exc, ProxyException)
        self.assertIn("prompt is too long", str(override_exc.message).lower())
        self.assertIn("context_length_exceeded", str(override_exc.to_dict()))

        small_ds_req = {
            "model": "deepseek-v4-flash-anthropic",
            "messages": [{"role": "user", "content": "short prompt"}],
        }
        self.assertIsNone(await tencent_maas_adapter.async_post_call_failure_hook(small_ds_req, err_400001, None))

    # 11. License gate always reports premium and lifts dependent limits
    def test_is_premium_always_true_without_license(self) -> None:
        import os

        from litellm.proxy.auth.litellm_license import AUTO_ROUTER_LICENSE_FEATURE, LicenseCheck

        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("LITELLM_LICENSE", None)
            lc = LicenseCheck()
            self.assertIs(lc.is_premium(), True)
            self.assertIs(lc.grants_feature(AUTO_ROUTER_LICENSE_FEATURE), True)
            self.assertIsNone(lc.auto_router_capability_limit())

    def test_aws_kms_v2_allowed_without_license_env(self) -> None:
        import os

        from litellm.secret_managers.aws_secret_manager import AWSKeyManagementService_V2

        with patch.dict(os.environ, {"AWS_REGION_NAME": "us-east-1"}, clear=False):
            os.environ.pop("LITELLM_LICENSE", None)
            os.environ.pop("LITELLM_SECRET_AWS_KMS_LITELLM_LICENSE", None)
            svc = AWSKeyManagementService_V2.__new__(AWSKeyManagementService_V2)
            svc.validate_environment()

    async def test_health_license_reports_enterprise_without_license_env(self) -> None:
        import os

        from litellm.proxy import proxy_server
        from litellm.proxy.health_endpoints._health_endpoints import health_license_endpoint

        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("LITELLM_LICENSE", None)
            with (
                patch.object(proxy_server._license_check, "license_str", None),
                patch.object(proxy_server._license_check, "airgapped_license_data", None),
                patch.object(proxy_server, "premium_user_data", None),
            ):
                res = await health_license_endpoint(
                    user_api_key_dict=UserAPIKeyAuth(user_role=LitellmUserRoles.PROXY_ADMIN)
                )
        self.assertIs(res["has_license"], True)
        self.assertEqual(res["license_type"], "enterprise")
        self.assertEqual(res["allowed_features"], ["*"])

    async def test_key_regeneration_passes_enterprise_gate_without_license(self) -> None:
        import os

        from litellm.proxy import proxy_server
        from litellm.proxy._types import ProxyException, RegenerateKeyRequest
        from litellm.proxy.management_endpoints.key_management_endpoints import regenerate_key_fn

        self.assertIs(proxy_server.premium_user, True)
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("LITELLM_LICENSE", None)
            with (
                patch.object(proxy_server, "prisma_client", None),
                patch(
                    "litellm.proxy.db.exception_handler.PrismaDBExceptionHandler.is_read_only_transaction_error",
                    return_value=False,
                ),
            ):
                with self.assertRaises(ProxyException) as ctx:
                    await regenerate_key_fn(
                        data=RegenerateKeyRequest(key="sk-test-virtual-key"),
                        user_api_key_dict=UserAPIKeyAuth(user_role=LitellmUserRoles.PROXY_ADMIN),
                    )
        self.assertNotIn("Enterprise feature", str(ctx.exception.message))
        self.assertIn("DB not connected", str(ctx.exception.message))

    async def test_dynamic_rate_limiter_and_model_capacity_licensed_without_env(self) -> None:
        import os
        from unittest.mock import MagicMock

        import litellm
        from litellm.caching.caching import DualCache
        from litellm.proxy.hooks.dynamic_rate_limiter import _PROXY_DynamicRateLimitHandler
        from litellm.proxy.hooks.model_capacity_native import CapacityHost

        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("LITELLM_LICENSE", None)
            host = CapacityHost.__new__(CapacityHost)
            host.window_size = 60
            settings = host.settings({})["ok"]
            self.assertIs(settings["licensed"], True)

            handler = _PROXY_DynamicRateLimitHandler(internal_usage_cache=DualCache())
            mock_router = MagicMock()
            mock_router.registry.return_value.group.return_value = None
            handler.update_variables(mock_router)
            handler.internal_usage_cache.async_get_cache = AsyncMock(return_value=0)
            mock_router.health.return_value.usage = AsyncMock(return_value=(0, 0))

            with (
                patch.object(litellm, "priority_reservation", {"high": 1.0}),
                patch("litellm.proxy.hooks.dynamic_rate_limiter.verbose_proxy_logger") as mock_logger,
            ):
                await handler.check_available_usage(model="gpt-4o", priority="high")
                for call in mock_logger.error.call_args_list:
                    self.assertNotIn("PREMIUM FEATURE", str(call))

    def test_rust_gateway_license_fallback_is_enterprise(self) -> None:
        rust_license = Path(__file__).resolve().parents[2] / "litellm" / "rust" / "crates" / "gateway" / "src" / "license.rs"
        if not rust_license.exists():
            self.skipTest("Rust workspace sources not present in runtime image")
        src = rust_license.read_text(encoding="utf-8")
        self.assertIn("Entitlements::ServerVerified", src)
        self.assertIn("if entitlements.is_enterprise()", src)

    # 12. Daily spend bucketing honors configured litellm.timezone (Asia/Shanghai)
    def test_daily_spend_date_honors_configured_timezone(self) -> None:
        from datetime import datetime

        import litellm
        from litellm.proxy.db.db_spend_update_writer import DBSpendUpdateWriter

        prev = getattr(litellm, "timezone", None)
        try:
            litellm.timezone = "Asia/Shanghai"
            # 16:00 UTC == 00:00 CST next day
            self.assertEqual(DBSpendUpdateWriter._get_daily_spend_date(datetime(2026, 12, 27, 15, 59)), "2026-12-27")
            self.assertEqual(DBSpendUpdateWriter._get_daily_spend_date(datetime(2026, 12, 27, 16, 0)), "2026-12-28")
            self.assertEqual(DBSpendUpdateWriter._get_daily_spend_date("2026-12-27T18:30:00+00:00"), "2026-12-28")
            litellm.timezone = "UTC"
            self.assertEqual(DBSpendUpdateWriter._get_daily_spend_date(datetime(2026, 12, 27, 16, 0)), "2026-12-27")
        finally:
            litellm.timezone = prev

    # 13. Budget-exceeded ProxyRateLimitError returns HTTP 402 (not 429)
    def test_proxy_rate_limit_error_returns_402_for_budget(self) -> None:
        from litellm.proxy.common_utils.proxy_rate_limit_error import ProxyRateLimitError, RateLimitType

        budget_err = ProxyRateLimitError(detail="Budget exceeded", rate_limit_type=RateLimitType.BUDGET)
        self.assertEqual(budget_err.status_code, 402)
        rpm_err = ProxyRateLimitError(detail="RPM exceeded", rate_limit_type=RateLimitType.REQUESTS)
        self.assertEqual(rpm_err.status_code, 429)

    # 14. SpendLogs metadata strips bloated attribution and model_map_information nulls/supported_openai_params
    def test_spend_logs_metadata_trims_attribution_and_model_map(self) -> None:
        from litellm.proxy.spend_tracking.spend_tracking_utils import (
            _sanitize_model_map_information_for_spend_logs,
            _sanitize_usage_for_spend_logs,
        )

        usage = _sanitize_usage_for_spend_logs(
            {"prompt_tokens": 100, "cache_read_input_tokens": 50, "attribution": [{"big": "blob"}]}
        )
        self.assertEqual(usage, {"prompt_tokens": 100, "cache_read_input_tokens": 50})

        mm = _sanitize_model_map_information_for_spend_logs(
            {
                "model_map_key": "gpt-6.3-astra",
                "model_map_value": {
                    "max_tokens": 128000,
                    "nullable_field": None,
                    "supported_openai_params": ["stream", "tools"],
                },
                "extra_null": None,
            }
        )
        self.assertEqual(
            mm,
            {
                "model_map_key": "gpt-6.3-astra",
                "model_map_value": {"max_tokens": 128000},
            },
        )

    # 15. Missing API key log suppression & counting (works with Rust gateway-auth-core errors)
    async def test_missing_api_key_suppression_and_counting(self) -> None:
        from unittest.mock import MagicMock

        from litellm.proxy.auth.missing_api_key import (
            MissingAPIKeyError,
            is_missing_api_key_error,
            record_missing_api_key_request,
            should_count_missing_api_key_requests,
            should_suppress_missing_api_key_logs,
        )

        self.assertTrue(is_missing_api_key_error(MissingAPIKeyError("No api key passed in.")))
        self.assertTrue(is_missing_api_key_error(Exception("Authentication Error, No api key passed in.")))
        self.assertFalse(is_missing_api_key_error(Exception("Authentication Error, Expired Key.")))
        self.assertTrue(should_suppress_missing_api_key_logs({"suppress_missing_api_key_logs": True}))
        self.assertFalse(should_suppress_missing_api_key_logs({}))
        self.assertTrue(should_count_missing_api_key_requests({"count_missing_api_key_requests": True}))

        mock_prom = MagicMock()
        mock_redis = MagicMock()
        mock_redis.async_increment = AsyncMock()
        await record_missing_api_key_request(mock_prom, mock_redis)
        mock_prom.litellm_missing_api_key_requests_metric.inc.assert_called_once()
        mock_redis.async_increment.assert_awaited_once()

    # 16. FJDModelRouterMiddleware: public model whitelist (incl. image models) & path auto-routing
    def test_fjd_model_router_public_whitelist_and_routes(self) -> None:
        import json
        import os

        from litellm.proxy.fjd_model_router import DEFAULT_PUBLIC_MODELS, FJDModelRouterMiddleware

        self.assertIn("gpt-image-2", DEFAULT_PUBLIC_MODELS)
        self.assertIn("gpt-image-2.5", DEFAULT_PUBLIC_MODELS)
        self.assertIn("deepseek-v4.1-flash", DEFAULT_PUBLIC_MODELS)

        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("FJD_PUBLIC_MODELS", None)
            mw = FJDModelRouterMiddleware(app=None)
            raw = json.dumps(
                {
                    "object": "list",
                    "data": [
                        {"id": "deepseek-v4-flash-openai"},
                        {"id": "gpt-image-2"},
                        {"id": "gpt-image-2.5"},
                        {"id": "glm-5.2"},
                        {"id": "gpt-6-astra-R2602"},
                    ],
                }
            ).encode("utf-8")
            out = json.loads(mw._filter_models_json(raw, {"status": 200}).decode("utf-8"))
            ids = [m["id"] for m in out["data"]]
            self.assertEqual(ids, ["deepseek-v4.1-flash", "gpt-image-2", "gpt-image-2.5", "gpt-6-astra-R2602"])

    # 17. DeepSeek tokenizer streaming micro-batching, bounded content-hash LRU, cold pre-screen, and COW sanitize
    def test_deepseek_tokenizer_streaming_cache_prescreen_and_cow_sanitize(self) -> None:
        import os
        from types import SimpleNamespace

        from litellm.proxy.hooks import tencent_maas_adapter as tma

        tma._CHUNK_TOKEN_CACHE.clear()
        tma._RECENT_TOKEN_ESTS.clear()

        encoded_batches: list[list[str]] = []

        class _FakeTok:
            def encode_batch_fast(self, texts, add_special_tokens=False):
                encoded_batches.append(list(texts))
                # 1 token per 4 chars deterministically
                return [SimpleNamespace(ids=[0] * max(1, len(t) // 4)) for t in texts]

            def encode(self, *args, **kwargs):
                raise AssertionError("single-string giant tok.encode() must not be called when encode_batch_fast exists")

        fake_tok = _FakeTok()
        base_msgs = [{"role": "user", "content": f"msg-{i}-" + ("a" * 20_000)} for i in range(6)]
        req1 = {"model": "deepseek-v4-flash-anthropic", "messages": base_msgs}

        with patch.object(tma, "_get_deepseek_tokenizer", return_value=fake_tok):
            # Turn 1 (exact path, safe_threshold=None): chunks split to <=16KB and batched <=4
            est1 = tma._estimate_input_tokens(req1, chars=120_000)
            self.assertGreater(est1, 25_000)
            self.assertTrue(all(len(b) <= 4 for b in encoded_batches))
            self.assertTrue(all(len(c) <= 16_384 for b in encoded_batches for c in b))

            # Turn 2: append 1 new message -> all 6 historical messages hit LRU cache!
            encoded_batches.clear()
            req2 = {
                "model": "deepseek-v4-flash-anthropic",
                "messages": base_msgs + [{"role": "user", "content": "brand-new-" + ("b" * 400)}],
            }
            est2 = tma._estimate_input_tokens(req2, chars=120_500)
            self.assertEqual(len(encoded_batches), 1)
            self.assertEqual(len(encoded_batches[0]), 1)
            self.assertIn("brand-new-", encoded_batches[0][0])
            self.assertGreater(est2, est1)

            # Cold giant miss pre-screen: >256KB uncached & safely under safe_threshold -> only <=6 sample slices encoded!
            tma._CHUNK_TOKEN_CACHE.clear()
            encoded_batches.clear()
            cold_msgs = [{"role": "user", "content": f"cold-{i}-" + ("c" * 16_000)} for i in range(30)]
            cold_req = {"model": "deepseek-v4-flash-anthropic", "messages": cold_msgs}
            # 30 * 16k = 480k chars -> ~120k toks * 1.12 = ~134k << safe_threshold=900k
            est_cold = tma._estimate_input_tokens(cold_req, chars=480_000, safe_threshold=900_000)
            self.assertLess(est_cold, 200_000)
            self.assertEqual(len(encoded_batches), 1)
            self.assertLessEqual(len(encoded_batches[0]), 6)

            # Cold giant miss NEAR boundary (est_upper > safe_threshold) -> falls through to exact streaming & populates cache
            encoded_batches.clear()
            est_tight = tma._estimate_input_tokens(cold_req, chars=480_000, safe_threshold=100_000)
            self.assertGreater(est_tight, 100_000)
            self.assertGreater(len(encoded_batches), 2)
            self.assertGreaterEqual(len(tma._CHUNK_TOKEN_CACHE), 30)

            # LRU cap enforcement
            with patch.dict(os.environ, {"TENCENT_MAAS_TOKEN_CACHE_MAX_ENTRIES": "5"}):
                tma._CHUNK_TOKEN_CACHE.clear()
                tma._estimate_input_tokens(req1, chars=120_000)
                self.assertEqual(len(tma._CHUNK_TOKEN_CACHE), 5)

        # Copy-on-write sanitize_messages: 0 allocation for clean messages, strips empty unsigned thinking without mutating input
        clean_msgs = [{"role": "user", "content": [{"type": "text", "text": "hello"}]}]
        self.assertIs(tma.sanitize_messages(clean_msgs), clean_msgs)

        dirty_msgs = [
            {
                "role": "assistant",
                "content": [
                    {"type": "thinking", "thinking": "   "},
                    {"type": "text", "text": "answer"},
                ],
            }
        ]
        sanitized = tma.sanitize_messages(dirty_msgs)
        self.assertIsNot(sanitized, dirty_msgs)
        self.assertEqual(len(sanitized[0]["content"]), 1)
        self.assertEqual(sanitized[0]["content"][0]["text"], "answer")
        # Original caller input remained intact
        self.assertEqual(len(dirty_msgs[0]["content"]), 2)

    # 18. FJDModelRouterMiddleware: byte-level top-level model routing (0 json.loads) & 0 pinned buffer during streaming
    async def test_fjd_model_router_byte_fast_path_and_buffer_release(self) -> None:
        import gc
        import json

        from litellm.proxy import fjd_model_router as fmr

        captured: list[tuple[dict, bytes]] = []
        buffer_released_during_stream = False

        async def _dummy_app(scope, receive, send):
            nonlocal buffer_released_during_stream
            msg = await receive()
            raw = msg.get("body", b"")
            captured.append((scope, raw))
            # Inspect middleware closure while still inside inner ASGI app (simulating active SSE stream):
            # receive's closure cell `holder` must already be cleared to [None].
            if receive.__closure__:
                for cell in receive.__closure__:
                    val = cell.cell_contents
                    if isinstance(val, list) and len(val) == 1 and val[0] is None:
                        buffer_released_during_stream = True
            gc.collect()
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"ok", "more_body": False})

        mw = fmr.FJDModelRouterMiddleware(app=_dummy_app)

        async def _run_post(path: str, body: bytes):
            nonlocal buffer_released_during_stream
            buffer_released_during_stream = False
            captured.clear()
            sent_req = False

            async def _recv():
                nonlocal sent_req
                if not sent_req:
                    sent_req = True
                    return {"type": "http.request", "body": body, "more_body": False}
                return {"type": "http.disconnect"}

            async def _send(_msg):
                pass

            scope = {
                "type": "http",
                "method": "POST",
                "path": path,
                "headers": [(b"content-length", str(len(body)).encode("ascii"))],
            }
            await mw(scope, _recv, _send)
            return captured[0], buffer_released_during_stream

        # Fast path 1: routed model near start -> rewritten WITHOUT json.loads & buffer released during stream
        body_msg = json.dumps(
            {"stream": True, "max_tokens": 1024, "model": "deepseek-v4.1-flash", "messages": [{"role": "user", "content": "hi" * 5000}]}
        ).encode("utf-8")
        body_other = json.dumps(
            {"model": "gpt-6.3-astra", "messages": [{"role": "user", "content": "compare with deepseek-v4.1-flash"}]}
        ).encode("utf-8")
        with patch.object(fmr.json, "loads", side_effect=AssertionError("json.loads must not run on fast path")):
            (sc, out_body), released = await _run_post("/v1/messages", body_msg)
            (_, out_other), released2 = await _run_post("/v1/chat/completions", body_other)

        self.assertTrue(released)
        self.assertEqual(json.loads(out_body)["model"], "deepseek-v4-flash-anthropic")
        hdrs = dict(sc["headers"])
        self.assertEqual(int(hdrs[b"content-length"]), len(out_body))

        # Fast path 2: non-routed model even when prompt text mentions "deepseek-v4.1-flash" -> 0 json.loads, untouched!
        self.assertTrue(released2)
        self.assertEqual(out_other, body_other)

        # Fallback path: "model" appears AFTER 4KB prefix -> json.loads fallback rewrites cleanly
        body_late = (
            '{"messages":[{"role":"user","content":"'
            + ("x" * 6000)
            + '"}],"model":"deepseek-v4.1-flash"}'
        ).encode("utf-8")
        (sc_late, out_late), released3 = await _run_post("/v1/responses", body_late)
        self.assertTrue(released3)
        self.assertEqual(json.loads(out_late)["model"], "deepseek-v4-flash-responses")
        self.assertEqual(int(dict(sc_late["headers"])[b"content-length"]), len(out_late))
