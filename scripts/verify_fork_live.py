#!/usr/bin/env python3
# Live HTTP E2E smoke check for fork customizations against a running LiteLLM gateway.
import json
import os
import sys
import urllib.error
import urllib.request
import uuid


def req(base: str, path: str, token: str, body=None, method: str = "POST"):
    r = urllib.request.Request(
        f"{base}{path}",
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        method=method,
    )
    try:
        with urllib.request.urlopen(r, timeout=15) as resp:
            return resp.status, resp.read().decode("utf-8", "ignore")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "ignore")


def main() -> int:
    base = os.environ.get("LITELLM_LIVE_URL", "").rstrip("/")
    mk = os.environ.get("LITELLM_MASTER_KEY", "")
    if not base or not mk:
        print("LITELLM_LIVE_URL and LITELLM_MASTER_KEY are required", file=sys.stderr)
        return 2

    st, alive = req(base, "/health/liveliness", mk, method="GET")
    assert st == 200, f"/health/liveliness failed: {st} {alive}"
    print("LIVE_HEALTH_PASS")

    st, html = req(base, "/fallback/login", mk, method="GET")
    assert st == 200 and ("飞书" in html or "SSO" in html), f"/fallback/login missing SSO: {st}"
    print("LIVE_LOGIN_SSO_PASS")

    uid1 = f"ci_unlim_{uuid.uuid4().hex[:8]}"
    uid2 = f"ci_cap20_{uuid.uuid4().hex[:8]}"
    created_keys = []
    try:
        st, _ = req(base, "/user/new", mk, {"user_id": uid1, "user_role": "internal_user"})
        assert st == 200, st
        st, ui1 = req(base, "/key/generate", mk, {"user_id": uid1, "team_id": "litellm-dashboard", "max_budget": 1.0})
        assert st == 200, ui1
        ui1_key = json.loads(ui1)["key"]
        created_keys.append(ui1_key)

        st, k20 = req(base, "/key/generate", ui1_key, {"max_budget": 20.0, "key_alias": f"k20_{uid1}"})
        assert st == 200, f"Unlimited UI user failed to create $20 key: {st} {k20}"
        created_keys.append(json.loads(k20)["key"])
        print("LIVE_UNLIMITED_UI_CREATE_20_PASS")

        st, _ = req(base, "/user/new", mk, {"user_id": uid2, "user_role": "internal_user", "max_budget": 20.0})
        assert st == 200, st
        st, ui2 = req(base, "/key/generate", mk, {"user_id": uid2, "team_id": "litellm-dashboard", "max_budget": 1.0})
        assert st == 200, ui2
        ui2_key = json.loads(ui2)["key"]
        created_keys.append(ui2_key)

        st, k10 = req(base, "/key/generate", ui2_key, {"max_budget": 10.0, "key_alias": f"k10_{uid2}"})
        assert st == 200, k10
        k10_key = json.loads(k10)["key"]
        created_keys.append(k10_key)

        st, u15 = req(base, "/key/update", ui2_key, {"key": k10_key, "max_budget": 15.0})
        assert st == 200, f"Self-serve update to $15 failed: {st} {u15}"
        print("LIVE_SELF_SERVE_UPDATE_15_PASS")

        st, u55 = req(base, "/key/update", ui2_key, {"key": k10_key, "max_budget": 55.0})
        assert st == 400 and "20.0" in u55, f"Expected 400 capped at 20.0, got {st}: {u55}"
        print("LIVE_SELF_SERVE_UPDATE_55_BLOCKED_20_PASS")
    finally:
        if created_keys:
            req(base, "/key/delete", mk, {"keys": created_keys})
        req(base, "/user/delete", mk, {"user_ids": [uid1, uid2]})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
