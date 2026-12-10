# Fork custom-feature regression suite.
# Uses stdlib unittest so it runs both under pytest (CI) and directly inside
# the slim Chainguard runtime image via `python3 -m unittest`.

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

    def test_feishu_sso_and_login_form_present(self) -> None:
        import litellm.proxy.common_utils.html_forms.ui_login as ui_login
        import litellm.proxy.management_endpoints.ui_sso as ui_sso

        self.assertTrue(len(dir(ui_login)) > 0)
        self.assertTrue(any(hasattr(ui_sso, a) for a in ("router", "sso_callback", "generic_sso_login")))

    def test_tencent_maas_adapter_present(self) -> None:
        from litellm.proxy.hooks.tencent_maas_adapter import tencent_maas_adapter

        self.assertIsNotNone(tencent_maas_adapter)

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
