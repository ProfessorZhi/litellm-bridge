"""
fjd_model_router.py — Config-driven public model whitelist & path-based auto-router.

1. Inbound POST (/v1/messages, /v1/responses, /v1/chat/completions):
   Rewrites clean logical model names (e.g. "deepseek-v4.1-flash") to the matching
   protocol-native internal deployment pool in <0.1ms (zero extra network hops,
   zero protocol translation). Legacy suffixed names pass through untouched.

2. Outbound GET (/v1/models, /models):
   For normal Virtual Keys, filters and orders the returned model list to
   FJD_PUBLIC_MODELS (synthesizing virtual aliases only when the key has access
   to at least one backing pool). Master Key or ?include_all=true bypasses filter.
3. Inbound POST (/key/generate, /key/update, /team/new, /team/update,
   /user/new, /user/update):
   Automatically expands any logical routed model in `models` (from
   FJD_MODEL_PATH_ROUTES) to also include its backing protocol pools, so keys
   created without "All Proxy Models" (e.g. selecting only "deepseek-v4.1-flash")
   work seamlessly across all protocols. Future routed models inherit this
   automatically.
"""
import json
import os
import re
import time
from contextvars import ContextVar
from typing import NamedTuple


class IngressInfo(NamedTuple):
    body_bytes: int
    public_model: str | None


# Never trust client headers or metadata for model provenance.
ingress_info: ContextVar[IngressInfo | None] = ContextVar("fjd_ingress", default=None)

try:
    from litellm.proxy.fjd_patch_metrics import inc_patch_event as _inc_patch_event
    from litellm.proxy.fjd_patch_metrics import observe_patch_duration as _observe_patch_duration
except Exception:
    def _inc_patch_event(patch: str, event: str, amount: int = 1) -> None:  # type: ignore[misc]
        pass

    def _observe_patch_duration(patch: str, stage: str, elapsed_seconds: float) -> None:  # type: ignore[misc]
        pass

DEFAULT_PUBLIC_MODELS = [
    "deepseek-v4.1-flash",
    "gpt-6.3-astra",
    "gpt-6-astra",
    "gpt-6.2-sol",
    "gpt-6.1-sol",
    "gpt-6-luna",
    "kimi-k3.1-pro",
    "gpt-image-2",
    "gpt-image-2.5",
]

DEFAULT_PATH_ROUTES: dict[str, dict[str, str]] = {
    "deepseek-v4.1-flash": {
        "messages": "deepseek-v4-flash-anthropic",
        "responses": "deepseek-v4-flash-responses",
        "chat": "deepseek-v4-flash-openai",
        "default": "deepseek-v4-flash-openai",
    }
}

_POST_PATH_KIND = {
    "/v1/messages": "messages",
    "/messages": "messages",
    "/v1/responses": "responses",
    "/responses": "responses",
    "/v1/chat/completions": "chat",
    "/chat/completions": "chat",
}

_MODELS_PATHS = {"/v1/models", "/models"}

# Preserve team/project-exclusive models (e.g. *-R2602, *-P2603) that LiteLLM
# already scopes to authorized team members only.
DEFAULT_TEAM_MODEL_REGEX = r"-[A-Z]\d{3,}$"

_MODEL_GRANT_PATHS = {
    "/key/generate",
    "/key/update",
    "/team/new",
    "/team/update",
    "/user/new",
    "/user/update",
}


def _load_public_models() -> list[str] | None:
    raw = os.environ.get("FJD_PUBLIC_MODELS")
    if raw is None:
        return list(DEFAULT_PUBLIC_MODELS)
    raw = raw.strip()
    if not raw or raw.upper() in ("OFF", "NONE", "DISABLED", "*"):
        return None
    return [m.strip() for m in raw.split(",") if m.strip()]


def _load_path_routes() -> dict[str, dict[str, str]]:
    raw = os.environ.get("FJD_MODEL_PATH_ROUTES")
    if not raw or not raw.strip():
        return DEFAULT_PATH_ROUTES
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return parsed
    except Exception:
        pass
    return DEFAULT_PATH_ROUTES


def _extract_token(headers: list[tuple[bytes, bytes]]) -> str:
    for k, v in headers:
        kl = k.lower()
        if kl == b"authorization":
            s = v.decode("latin-1", "ignore").strip()
            if s.lower().startswith("bearer "):
                return s[7:].strip()
            return s
        if kl in (b"x-api-key", b"api-key", b"x-litellm-api-key"):
            return v.decode("latin-1", "ignore").strip()
    return ""


def _is_master_key(headers: list[tuple[bytes, bytes]]) -> bool:
    mk = (os.environ.get("LITELLM_MASTER_KEY") or "").strip().strip('"').strip("'")
    if not mk:
        return False
    return _extract_token(headers) == mk


_JSON_WS = frozenset(b" \t\r\n")
_FAST_SCAN_LIMIT = 4096


def _skip_json_ws(buf: bytes, i: int, limit: int) -> int:
    while i < limit and buf[i] in _JSON_WS:
        i += 1
    return i


def _scan_json_string_end(buf: bytes, quote_idx: int, limit: int) -> tuple[int, bool]:
    """Return (index_after_closing_quote, has_backslash), or (-1, False) if incomplete within limit."""
    i = quote_idx + 1
    has_escape = False
    while i < limit:
        b = buf[i]
        if b == 0x5C:  # '\\'
            has_escape = True
            i += 2
            continue
        if b == 0x22:  # '"'
            return i + 1, has_escape
        i += 1
    return -1, has_escape


def _try_fast_rewrite_top_level_model(
    body: bytes,
    target_map: dict[bytes, bytes],
    scope: dict | None = None,
) -> bytes | None:
    """Byte-level top-level JSON `"model"` rewriter (first 4 KB scan).

    Returns:
      - rewritten `bytes` if top-level `"model"` matched `target_map`
      - original `body` (unchanged) if top-level `"model"` was found and does NOT need rewriting
      - `None` if `"model"` was not located within the first 4 KB or syntax needs full `json.loads`
    """
    n = len(body)
    limit = min(n, _FAST_SCAN_LIMIT)
    i = _skip_json_ws(body, 0, limit)
    if i >= limit or body[i] != 0x7B:  # '{'
        return None
    i += 1

    while i < limit:
        i = _skip_json_ws(body, i, limit)
        if i >= limit:
            return None
        b = body[i]
        if b == 0x7D:  # '}' — end of top-level object, no "model" key
            return body
        if b == 0x2C:  # ','
            i += 1
            continue
        if b != 0x22:  # expected '"' for object key
            return None

        key_start = i + 1
        key_end_after, key_esc = _scan_json_string_end(body, i, limit)
        if key_end_after < 0:
            return None
        key_bytes = body[key_start : key_end_after - 1]
        i = _skip_json_ws(body, key_end_after, limit)
        if i >= limit or body[i] != 0x3A:  # ':'
            return None
        i = _skip_json_ws(body, i + 1, limit)
        if i >= limit:
            return None

        if not key_esc and key_bytes == b"model":
            if body[i] != 0x22:  # non-string model value -> fallback
                return None
            val_start = i + 1
            val_end_after, val_esc = _scan_json_string_end(body, i, limit)
            if val_end_after < 0 or val_esc:
                return None
            val_end = val_end_after - 1
            val_bytes = body[val_start:val_end]
            target = target_map.get(val_bytes)
            if target is not None and target != val_bytes:
                if scope is not None:
                    scope["_fjd_public_model"] = val_bytes.decode("utf-8")
                return body[:val_start] + target + body[val_end:]
            return body

        # Skip value for non-"model" top-level key
        vb = body[i]
        if vb == 0x22:  # string
            nxt, _ = _scan_json_string_end(body, i, limit)
            if nxt < 0:
                return None
            i = nxt
        elif vb in (0x7B, 0x5B):  # '{' or '['
            depth = 1
            i += 1
            while i < limit and depth > 0:
                cb = body[i]
                if cb == 0x22:
                    nxt, _ = _scan_json_string_end(body, i, limit)
                    if nxt < 0:
                        return None
                    i = nxt
                    continue
                if cb in (0x7B, 0x5B):
                    depth += 1
                elif cb in (0x7D, 0x5D):
                    depth -= 1
                i += 1
            if depth != 0:
                return None
        else:
            # primitive (number / true / false / null)
            while i < limit and body[i] not in (0x2C, 0x7D, 0x20, 0x09, 0x0A, 0x0D):
                i += 1
    return None


class FJDModelRouterMiddleware:
    """Pure ASGI middleware: zero streaming buffering on POST, <0.1ms byte-level routing."""

    def __init__(self, app):
        self.app = app
        self.public_models = _load_public_models()
        self.path_routes = _load_path_routes()
        team_re = os.environ.get("FJD_TEAM_MODEL_REGEX", DEFAULT_TEAM_MODEL_REGEX).strip()
        self.team_model_re = re.compile(team_re) if team_re else None
        self._route_needles: tuple[bytes, ...] = tuple(
            k.encode("utf-8") for k in self.path_routes if isinstance(k, str) and k
        )
        # Precompute {kind: {orig_model_bytes: target_model_bytes}} for zero-JSON-parse routing
        self._kind_target_maps: dict[str, dict[bytes, bytes]] = {}
        for kind in ("messages", "responses", "chat"):
            tmap: dict[bytes, bytes] = {}
            for req_model, route_map in self.path_routes.items():
                if not isinstance(req_model, str) or not isinstance(route_map, dict):
                    continue
                target = route_map.get(kind) or route_map.get("default")
                if isinstance(target, str) and target and target != req_model:
                    tmap[req_model.encode("utf-8")] = target.encode("utf-8")
            self._kind_target_maps[kind] = tmap

    def _rewrite_post_body(self, path: str, scope: dict, body: bytes) -> tuple[dict, bytes]:
        new_body = body
        scope = dict(scope, _fjd_body_bytes=len(body), _fjd_public_model=None)
        if path in _POST_PATH_KIND and body and self._route_needles:
            t0 = time.perf_counter()
            kind = _POST_PATH_KIND[path]
            target_map = self._kind_target_maps.get(kind)
            stage = "rewrite_fast"
            if target_map:
                # Fast path 1: O(1) top-level "model" scan in first 4 KB (0 dict allocations)
                fast_res = _try_fast_rewrite_top_level_model(body, target_map, scope)
                if fast_res is not None:
                    new_body = fast_res
                    _inc_patch_event(
                        "fjd_model_router",
                        "fast_rewrite" if new_body is not body else "fast_passthrough",
                    )
                elif b'"model"' in body and any(needle in body for needle in self._route_needles):
                    stage = "rewrite_fallback"
                    # Fallback: "model" appears after byte 4096 AND payload contains a routed name
                    try:
                        payload = json.loads(body)
                        if isinstance(payload, dict):
                            req_model = payload.get("model")
                            if isinstance(req_model, str) and req_model in self.path_routes:
                                route_map = self.path_routes[req_model]
                                target = route_map.get(kind) or route_map.get("default")
                                if target and target != req_model:
                                    payload["model"] = target
                                    new_body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
                                    scope["_fjd_public_model"] = req_model
                    except Exception:
                        new_body = body
                    _inc_patch_event(
                        "fjd_model_router",
                        "json_fallback_rewrite" if new_body is not body else "json_fallback_passthrough",
                    )
                else:
                    _inc_patch_event("fjd_model_router", "fast_passthrough")
            _observe_patch_duration("fjd_model_router", stage, time.perf_counter() - t0)
            if new_body is not body:
                new_headers = [
                    (k, v) for k, v in scope.get("headers", [])
                    if k.lower() not in (b"content-length", b"transfer-encoding")
                ]
                new_headers.append((b"content-length", str(len(new_body)).encode("ascii")))
                scope = dict(scope, headers=new_headers)
        elif (
            path in _MODEL_GRANT_PATHS
            and body
            and b'"models"' in body
            and any(needle in body for needle in self._route_needles)
        ):
            t0 = time.perf_counter()
            try:
                payload = json.loads(body)
                if isinstance(payload, dict) and isinstance(payload.get("models"), list):
                    orig_models = payload["models"]
                    expanded: list[str] = []
                    seen = set()
                    changed = False
                    for m in orig_models:
                        if isinstance(m, str) and m not in seen:
                            expanded.append(m)
                            seen.add(m)
                        if isinstance(m, str) and m in self.path_routes:
                            for target in self.path_routes[m].values():
                                if isinstance(target, str) and target not in seen:
                                    expanded.append(target)
                                    seen.add(target)
                                    changed = True
                    if changed:
                        payload["models"] = expanded
                        new_body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
                        new_headers = [
                            (k, v) for k, v in scope.get("headers", [])
                            if k.lower() not in (b"content-length", b"transfer-encoding")
                        ]
                        new_headers.append((b"content-length", str(len(new_body)).encode("ascii")))
                        scope = dict(scope, headers=new_headers)
                        _inc_patch_event("fjd_model_router", "grant_expand")
            except Exception:
                new_body = body
            _observe_patch_duration("fjd_model_router", "grant_expand", time.perf_counter() - t0)
        return scope, new_body

    async def _read_and_rewrite_body(self, path: str, scope: dict, receive) -> tuple[dict, bytes]:
        chunks: list[bytes] = []
        while True:
            msg = await receive()
            chunk = msg.get("body", b"")
            if chunk:
                chunks.append(chunk)
            if not msg.get("more_body", False):
                break
        body = chunks[0] if len(chunks) == 1 else b"".join(chunks)
        return self._rewrite_post_body(path, scope, body)

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        method = scope.get("method", "").upper()
        path = (scope.get("path") or "").rstrip("/")

        # 1. Inbound POST path-based model auto-routing & key/team/user grant expansion
        if method == "POST" and (path in _POST_PATH_KIND or (self.path_routes and path in _MODEL_GRANT_PATHS)):
            # All temporary buffers (chunks, msg, body, payload) go out of scope as soon as
            # _read_and_rewrite_body returns; pending_body is cleared on first downstream read
            # so 0 bytes remain pinned during 10-60s SSE streaming responses.
            scope, pending_body = await self._read_and_rewrite_body(path, scope, receive)
            holder: list[bytes | None] = [pending_body]
            del pending_body

            async def _replay_receive():
                data = holder[0]
                if data is not None:
                    holder[0] = None
                    return {"type": "http.request", "body": data, "more_body": False}
                # Delegate subsequent calls (e.g. Starlette StreamingResponse's
                # listen_for_disconnect) to the real ASGI receive so SSE streams
                # are NEVER prematurely aborted!
                return await receive()

            info = IngressInfo(scope.pop("_fjd_body_bytes"), scope.pop("_fjd_public_model"))
            token = ingress_info.set(info)
            try:
                await self.app(scope, _replay_receive, send)
            finally:
                ingress_info.reset(token)
            return

        # 2. Outbound GET /v1/models whitelist filtering (non-master keys only)
        if method == "GET" and path in _MODELS_PATHS and self.public_models is not None:
            qs = (scope.get("query_string") or b"").decode("latin-1", "ignore")
            if "include_all=true" not in qs and not _is_master_key(scope.get("headers", [])):
                resp_start = None
                resp_chunks: list[bytes] = []

                async def _capture_send(message):
                    nonlocal resp_start
                    mtype = message.get("type")
                    if mtype == "http.response.start":
                        resp_start = message
                    elif mtype == "http.response.body":
                        resp_chunks.append(message.get("body", b""))
                        if not message.get("more_body", False):
                            raw = b"".join(resp_chunks)
                            out_raw = self._filter_models_json(raw, resp_start)
                            hdrs = [
                                (k, v) for k, v in (resp_start.get("headers") or [])
                                if k.lower() not in (b"content-length", b"content-encoding")
                            ]
                            hdrs.append((b"content-length", str(len(out_raw)).encode("ascii")))
                            await send({**resp_start, "headers": hdrs})
                            await send({"type": "http.response.body", "body": out_raw, "more_body": False})
                    else:
                        await send(message)

                await self.app(scope, receive, _capture_send)
                return

        await self.app(scope, receive, send)

    def _filter_models_json(self, raw: bytes, resp_start: dict | None) -> bytes:
        if not resp_start or resp_start.get("status", 200) != 200:
            return raw
        t0 = time.perf_counter()
        try:
            doc = json.loads(raw)
        except Exception:
            return raw
        if not isinstance(doc, dict) or not isinstance(doc.get("data"), list):
            return raw

        by_id = {}
        for item in doc["data"]:
            if isinstance(item, dict) and isinstance(item.get("id"), str):
                by_id[item["id"]] = item

        now_ts = int(time.time())
        filtered = []
        included_ids = set()
        for pub_name in self.public_models:
            if pub_name in by_id:
                filtered.append(by_id[pub_name])
                included_ids.add(pub_name)
            elif pub_name in self.path_routes:
                # Synthesize virtual alias if the user's key has access to any backing pool
                targets = set(self.path_routes[pub_name].values())
                backing = next((by_id[t] for t in targets if t in by_id), None)
                if backing is not None:
                    synth = dict(backing)
                    synth["id"] = pub_name
                    synth.setdefault("object", "model")
                    synth.setdefault("created", now_ts)
                    synth.setdefault("owned_by", "fjd-gateway")
                    filtered.append(synth)
                    included_ids.add(pub_name)

        # Preserve team/project-exclusive models (LiteLLM already restricts these
        # to members of that team, e.g. R2602's *-R2602 models).
        if self.team_model_re is not None:
            for item in doc["data"]:
                mid = item.get("id") if isinstance(item, dict) else None
                if isinstance(mid, str) and mid not in included_ids and self.team_model_re.search(mid):
                    filtered.append(item)
                    included_ids.add(mid)

        doc["data"] = filtered
        out = json.dumps(doc, ensure_ascii=False).encode("utf-8")
        _observe_patch_duration("fjd_model_router", "filter_models", time.perf_counter() - t0)
        return out
