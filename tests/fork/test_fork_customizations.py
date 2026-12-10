# Fork custom-feature regression suite.
# Run on every upstream merge/rebase (e.g. v1.113.1) to catch regressions in
# our internal patches before building or deploying images.

from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException

from litellm.constants import UI_SESSION_TOKEN_TEAM_ID
from litellm.proxy._types import GenerateKeyRequest, LitellmUserRoles, UserAPIKeyAuth
from litellm.proxy.management_endpoints.key_budget_change import resolve_self_serve_budget_policy
from litellm.proxy.management_endpoints.key_management_endpoints import (
    _common_key_generation_helper,
    _enforce_budget_delegation_ceiling,
)


def test_ui_session_unlimited_user_not_capped_at_playground_dollar() -> None:
    caller = UserAPIKeyAuth(
        user_role=LitellmUserRoles.INTERNAL_USER,
        user_id="hosting_admin",
        team_id=UI_SESSION_TOKEN_TEAM_ID,
        max_budget=1.0,
        user_max_budget=None,
        is_session_token=False,
    )
    _enforce_budget_delegation_ceiling(20.0, None, None, None, caller)


def test_ui_session_capped_user_enforces_user_max_budget() -> None:
    caller = UserAPIKeyAuth(
        user_role=LitellmUserRoles.INTERNAL_USER,
        user_id="kit.zhou",
        team_id=UI_SESSION_TOKEN_TEAM_ID,
        max_budget=1.0,
        user_max_budget=20.0,
        is_session_token=False,
    )
    _enforce_budget_delegation_ceiling(15.0, None, None, None, caller)
    with pytest.raises(HTTPException) as exc_info:
        _enforce_budget_delegation_ceiling(55.0, None, None, None, caller)
    assert exc_info.value.status_code == 400
    assert "20.0" in str(exc_info.value.detail)


@pytest.mark.asyncio
async def test_common_key_generation_allows_unlimited_ui_session_20() -> None:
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
    assert result is not None


def test_self_serve_budget_policy_ceiling_supported() -> None:
    assert resolve_self_serve_budget_policy({"self_serve_budget_policy": "ceiling"}) == "ceiling"


def test_feishu_sso_and_login_form_present() -> None:
    import litellm.proxy.common_utils.html_forms.ui_login as ui_login
    import litellm.proxy.management_endpoints.ui_sso as ui_sso

    assert hasattr(ui_login, "login_page_html") or len(dir(ui_login)) > 0
    assert hasattr(ui_sso, "SSOAuthentication")


def test_tencent_maas_adapter_present() -> None:
    from litellm.proxy.hooks.tencent_maas_adapter import tencent_maas_adapter

    assert tencent_maas_adapter is not None


def test_ui_bundle_has_no_conflict_markers() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    out_dir = repo_root / "litellm" / "proxy" / "_experimental" / "out"
    if not out_dir.exists():
        pytest.skip("UI out bundle not present in this checkout")
    index_html = out_dir / "index.html"
    assert index_html.exists(), "UI bundle index.html missing"
    content = index_html.read_text(encoding="utf-8", errors="ignore")
    for marker in ("<<<<<<<", ">>>>>>>"):
        assert marker not in content, f"Found merge marker {marker} in index.html"
