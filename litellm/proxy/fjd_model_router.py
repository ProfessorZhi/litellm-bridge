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
from typing import Dict, List, Optional, Tuple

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

DEFAULT_PATH_ROUTES: Dict[str, Dict[str, str]] = {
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


def _load_public_models() -> Optional[List[str]]:
    raw = os.environ.get("FJD_PUBLIC_MODELS")
    if raw is None:
        return list(DEFAULT_PUBLIC_MODELS)
    raw = raw.strip()
    if not raw or raw.upper() in ("OFF", "NONE", "DISABLED", "*"):
        return None
    return [m.strip() for m in raw.split(",") if m.strip()]


def _load_path_routes() -> Dict[str, Dict[str, str]]:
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


def _extract_token(headers: List[Tuple[bytes, bytes]]) -> str:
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


def _is_master_key(headers: List[Tuple[bytes, bytes]]) -> bool:
    mk = (os.environ.get("LITELLM_MASTER_KEY") or "").strip().strip('"').strip("'")
    if not mk:
        return False
    return _extract_token(headers) == mk


class FJDModelRouterMiddleware:
    """Pure ASGI middleware: zero streaming buffering on POST, <0.1ms dict lookup."""

    def __init__(self, app):
        self.app = app
        self.public_models = _load_public_models()
        self.path_routes = _load_path_routes()
        team_re = os.environ.get("FJD_TEAM_MODEL_REGEX", DEFAULT_TEAM_MODEL_REGEX).strip()
        self.team_model_re = re.compile(team_re) if team_re else None

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        method = scope.get("method", "").upper()
        path = (scope.get("path") or "").rstrip("/")

        # 1. Inbound POST path-based model auto-routing & key/team/user grant expansion
        if method == "POST" and self.path_routes and (path in _POST_PATH_KIND or path in _MODEL_GRANT_PATHS):
            chunks: List[bytes] = []
            while True:
                msg = await receive()
                chunks.append(msg.get("body", b""))
                if not msg.get("more_body", False):
                    break
            body = b"".join(chunks)

            new_body = body
            if path in _POST_PATH_KIND and body and b'"model"' in body:
                kind = _POST_PATH_KIND[path]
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
                                new_headers = [
                                    (k, v) for k, v in scope.get("headers", [])
                                    if k.lower() not in (b"content-length", b"transfer-encoding")
                                ]
                                new_headers.append((b"content-length", str(len(new_body)).encode("ascii")))
                                scope = dict(scope, headers=new_headers)
                except Exception:
                    new_body = body
            elif path in _MODEL_GRANT_PATHS and body and b'"models"' in body:
                try:
                    payload = json.loads(body)
                    if isinstance(payload, dict) and isinstance(payload.get("models"), list):
                        orig_models = payload["models"]
                        expanded: List[str] = []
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
                except Exception:
                    new_body = body

            sent = False

            async def _replay_receive():
                nonlocal sent
                if not sent:
                    sent = True
                    return {"type": "http.request", "body": new_body, "more_body": False}
                # Delegate subsequent calls (e.g. Starlette StreamingResponse's
                # listen_for_disconnect) to the real ASGI receive so SSE streams
                # are NEVER prematurely aborted!
                return await receive()

            await self.app(scope, _replay_receive, send)
            return

        # 2. Outbound GET /v1/models whitelist filtering (non-master keys only)
        if method == "GET" and path in _MODELS_PATHS and self.public_models is not None:
            qs = (scope.get("query_string") or b"").decode("latin-1", "ignore")
            if "include_all=true" not in qs and not _is_master_key(scope.get("headers", [])):
                resp_start = None
                resp_chunks: List[bytes] = []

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

    def _filter_models_json(self, raw: bytes, resp_start: Optional[dict]) -> bytes:
        if not resp_start or resp_start.get("status", 200) != 200:
            return raw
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
        return json.dumps(doc, ensure_ascii=False).encode("utf-8")
