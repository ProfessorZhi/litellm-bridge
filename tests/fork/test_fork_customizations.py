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

        html_out = build_ui_login_form(base_url="https://gw.example.com", error_message="用户名或密码错误")
        self.assertIn("/sso/key/generate", html_out)
        self.assertIn("用户名或密码错误", html_out)
        self.assertIn("飞书", html_out)
        self.assertTrue(any(hasattr(ui_sso, a) for a in ("router", "sso_callback", "generic_sso_login")))

    def test_sso_and_customer_hierarchy_uncapped(self) -> None:
        from litellm.proxy.management_helpers import customer_hierarchy
        from litellm.repositories.user_repository import UserRepository

        self.assertGreaterEqual(customer_hierarchy.FREE_ORGANIZATION_LIMIT, 1_000_000)
        self.assertGreaterEqual(customer_hierarchy.FREE_TEAMS_PER_ORGANIZATION_LIMIT, 1_000_000)
        self.assertGreaterEqual(customer_hierarchy.FREE_MEMBERS_PER_TEAM_LIMIT, 1_000_000)

        src = inspect.getsource(UserRepository)
        self.assertNotIn(">= 5", src)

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
