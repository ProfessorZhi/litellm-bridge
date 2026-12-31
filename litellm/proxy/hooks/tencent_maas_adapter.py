"""
Tencent MaaS (tokenhub.tencentmaas.com) outbound request adapter & 400001 diagnostics.

Runs in `async_pre_call_deployment_hook` (after deployment selection and after
`/v1/responses -> /v1/chat/completions` conversion, right before the upstream call)
so it covers both `acompletion` (Aria, Claude Code, ccswitch, SDKs) and
`aresponses -> acompletion` (Codex direct).

Controlled via env vars:
  - TENCENT_MAAS_ADAPTER_ENABLED (default: "true")
  - TENCENT_MAAS_ADAPTER_HOSTS   (default: "tencentmaas.com")
  - MAAS_DIAG_LOG_DIR            (default: ARIA_LOG_DIR or "/app/aria_logs")
"""

from __future__ import annotations

import asyncio
import atexit
import base64
import binascii
import hashlib
import json
import logging
import os
import re
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from itertools import islice
from pathlib import Path
from typing import Any, NamedTuple

from litellm._logging import verbose_proxy_logger
from litellm.integrations.custom_logger import CustomLogger
from litellm.proxy.fjd_model_router import ingress_info
from litellm.types.utils import CallTypes

try:
    from litellm.proxy.fjd_patch_metrics import (
        inc_patch_event as _inc_patch_event,
    )
    from litellm.proxy.fjd_patch_metrics import (
        observe_patch_duration as _observe_patch_duration,
    )
    from litellm.proxy.fjd_patch_metrics import (
        set_tokenizer_cache_entries as _set_tokenizer_cache_entries,
    )
except Exception:
    def _inc_patch_event(patch: str, event: str, amount: int = 1) -> None:  # type: ignore[misc]
        pass

    def _observe_patch_duration(patch: str, stage: str, elapsed_seconds: float) -> None:  # type: ignore[misc]
        pass

    def _set_tokenizer_cache_entries(count: int) -> None:  # type: ignore[misc]
        pass

_CST = timezone(timedelta(hours=8))
_DEEPSEEK_TOKENIZER_UNSET = object()
_DEEPSEEK_TOKENIZER: Any = _DEEPSEEK_TOKENIZER_UNSET
_RECENT_TOKEN_ESTS: dict[tuple[str, int], int] = {}
_RECENT_TOKEN_ESTS_MAX = 128

# Bounded per-worker content-hash -> token-count LRU cache.
# Stores ONLY (chunk_len, 12-byte blake2b digest) -> int (~80 B/entry, ~4 MB cap at 50k entries),
# NEVER retains prompt text strings.
_CHUNK_TOKEN_CACHE: OrderedDict[tuple[int, bytes], int] = OrderedDict()
_CHUNK_TOKEN_CACHE_LOCK = threading.Lock()
_TOKENIZER_EXECUTOR: ThreadPoolExecutor | None = None
_TOKENIZER_EXECUTOR_PID: int = -1
_TOKENIZER_EXECUTOR_LOCK = threading.Lock()


def _chunk_cache_max_entries() -> int:
    raw = os.getenv("TENCENT_MAAS_TOKEN_CACHE_MAX_ENTRIES", "50000").strip()
    try:
        return max(0, int(raw))
    except ValueError:
        return 50_000


def _token_chunk_chars() -> int:
    raw = os.getenv("TENCENT_MAAS_TOKEN_CHUNK_CHARS", "16384").strip()
    try:
        return max(2048, int(raw))
    except ValueError:
        return 16_384


def _token_micro_batch_size() -> int:
    raw = os.getenv("TENCENT_MAAS_TOKEN_MICRO_BATCH", "4").strip()
    try:
        return max(1, int(raw))
    except ValueError:
        return 4


def _exact_miss_max_chars() -> int:
    raw = os.getenv("TENCENT_MAAS_EXACT_MISS_MAX_CHARS", "262144").strip()
    try:
        return max(0, int(raw))
    except ValueError:
        return 262_144


def _get_tokenizer_executor() -> ThreadPoolExecutor:
    """Dedicated single-thread executor per worker process.

    Prevents concurrent giant cold payloads from saturating asyncio's default 40-thread pool
    and confines native BPE heap allocations to a single thread arena per worker.
    """
    global _TOKENIZER_EXECUTOR, _TOKENIZER_EXECUTOR_PID
    pid = os.getpid()
    if _TOKENIZER_EXECUTOR is not None and _TOKENIZER_EXECUTOR_PID == pid:
        return _TOKENIZER_EXECUTOR
    with _TOKENIZER_EXECUTOR_LOCK:
        if _TOKENIZER_EXECUTOR is None or _TOKENIZER_EXECUTOR_PID != pid:
            ex = ThreadPoolExecutor(max_workers=1, thread_name_prefix="ds-tokenizer")
            _TOKENIZER_EXECUTOR = ex
            _TOKENIZER_EXECUTOR_PID = pid
            atexit.register(ex.shutdown, False)
        return _TOKENIZER_EXECUTOR


async def _run_in_tokenizer_executor(fn: Any, *args: Any) -> Any:
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(_get_tokenizer_executor(), fn, *args)


def _chunk_hash_key(chunk: str) -> tuple[int, bytes]:
    digest = hashlib.blake2b(chunk.encode("utf-8", errors="ignore"), digest_size=12).digest()
    return (len(chunk), digest)


def _chunk_cache_get(key: tuple[int, bytes]) -> int | None:
    if _chunk_cache_max_entries() <= 0:
        return None
    with _CHUNK_TOKEN_CACHE_LOCK:
        val = _CHUNK_TOKEN_CACHE.get(key)
        if val is not None:
            _CHUNK_TOKEN_CACHE.move_to_end(key)
        return val


def _is_tokenizer_enabled() -> bool:
    # The local BPE path is an emergency diagnostic fallback only.  The normal
    # production path uses O(n) guards plus provider-reported exact headroom.
    raw = os.getenv("TENCENT_MAAS_USE_LOCAL_TOKENIZER", "false")
    if "TENCENT_MAAS_USE_LOCAL_TOKENIZER" not in os.environ:
        raw = os.getenv("TENCENT_MAAS_TOKENIZER_ENABLED", "false")
    return raw.strip().lower() not in (
        "0",
        "false",
        "no",
        "off",
    )


def _is_dynamic_headroom_enabled() -> bool:
    return os.getenv("TENCENT_MAAS_DYNAMIC_HEADROOM_ENABLED", "true").strip().lower() not in (
        "0",
        "false",
        "no",
        "off",
    )


def _chunk_cache_put_many(items: list[tuple[tuple[int, bytes], int]]) -> None:
    max_entries = _chunk_cache_max_entries()
    if max_entries <= 0 or not items:
        return
    with _CHUNK_TOKEN_CACHE_LOCK:
        for key, val in items:
            _CHUNK_TOKEN_CACHE[key] = val
            _CHUNK_TOKEN_CACHE.move_to_end(key)
        while len(_CHUNK_TOKEN_CACHE) > max_entries:
            _CHUNK_TOKEN_CACHE.popitem(last=False)
        cache_len = len(_CHUNK_TOKEN_CACHE)
    _set_tokenizer_cache_entries(cache_len)


def _split_parts_into_chunks(parts: list[str], chunk_chars: int) -> list[str]:
    chunks: list[str] = []
    for p in parts:
        if not p:
            continue
        plen = len(p)
        if plen <= chunk_chars:
            chunks.append(p)
        else:
            for i in range(0, plen, chunk_chars):
                chunks.append(p[i : i + chunk_chars])
    return chunks


def _encode_batch_lengths(tok: Any, texts: list[str]) -> list[int]:
    """Encode a small batch of chunks without building char-offset tables when supported."""
    if not texts:
        return []
    fn = getattr(tok, "encode_batch_fast", None)
    if callable(fn):
        encs = fn(texts, add_special_tokens=False)
        return [len(e.ids) for e in encs]
    fn = getattr(tok, "encode_batch", None)
    if callable(fn):
        encs = fn(texts, add_special_tokens=False)
        return [len(e.ids) for e in encs]
    return [len(tok.encode(t, add_special_tokens=False).ids) for t in texts]


def _encode_chunks_streaming(
    tok: Any,
    miss_items: list[tuple[str, tuple[int, bytes]]],
) -> int:
    """Stream chunks in tiny micro-batches (default 4x16KB = <=64KB) so peak RSS delta is ~0 MB."""
    batch_sz = _token_micro_batch_size()
    total = 0
    to_cache: list[tuple[tuple[int, bytes], int]] = []
    for i in range(0, len(miss_items), batch_sz):
        window = miss_items[i : i + batch_sz]
        lengths = _encode_batch_lengths(tok, [text for text, _ in window])
        for (_, key), n_toks in zip(window, lengths):
            total += n_toks
            to_cache.append((key, n_toks))
    _chunk_cache_put_many(to_cache)
    return total


def _sample_miss_chunks_upper_bound(
    tok: Any,
    miss_items: list[tuple[str, tuple[int, bytes]]],
    miss_chars: int,
) -> int:
    """Stratified 6x8KB BPE sample across uncached chunks + 12% conservative cushion (~15-35ms)."""
    n_items = len(miss_items)
    sample_count = min(6, n_items)
    slices: list[str] = []
    if sample_count == n_items:
        slices = [t[:8192] for t, _ in miss_items]
    else:
        for k in range(sample_count):
            idx = (k * (n_items - 1)) // max(1, sample_count - 1)
            slices.append(miss_items[idx][0][:8192])
    s_chars = sum(len(s) for s in slices)
    if s_chars <= 0:
        return miss_chars // 3
    s_toks = sum(_encode_batch_lengths(tok, slices))
    rate = s_toks / s_chars
    return int(miss_chars * rate * 1.12) + 64


def _fast_reject_chars() -> int:
    raw = os.getenv("TENCENT_MAAS_FAST_REJECT_CHARS", "4500000").strip()
    try:
        return int(raw)
    except ValueError:
        return 4_500_000


def _400001_fallback_min_chars() -> int:
    raw = os.getenv("TENCENT_MAAS_400001_FALLBACK_MIN_CHARS", "1800000").strip()
    try:
        return int(raw)
    except ValueError:
        return 1_800_000


def _extract_cache_call_id(kwargs: Mapping[str, Any]) -> str | None:
    cid = kwargs.get("litellm_call_id")
    if isinstance(cid, str) and cid:
        return cid
    meta = kwargs.get("metadata")
    if isinstance(meta, Mapping):
        mcid = meta.get("litellm_call_id")
        if isinstance(mcid, str) and mcid:
            return mcid
    lp = kwargs.get("litellm_params")
    if isinstance(lp, Mapping):
        lmeta = lp.get("metadata")
        if isinstance(lmeta, Mapping):
            lmcid = lmeta.get("litellm_call_id")
            if isinstance(lmcid, str) and lmcid:
                return lmcid
    return None


def _get_cached_token_est(kwargs: Mapping[str, Any], chars: int) -> int | None:
    cid = _extract_cache_call_id(kwargs)
    if not cid:
        return None
    return _RECENT_TOKEN_ESTS.get((cid, chars))


def _set_cached_token_est(kwargs: Mapping[str, Any], chars: int, toks: int) -> None:
    cid = _extract_cache_call_id(kwargs)
    if not cid:
        return
    if len(_RECENT_TOKEN_ESTS) >= _RECENT_TOKEN_ESTS_MAX:
        try:
            _RECENT_TOKEN_ESTS.pop(next(iter(_RECENT_TOKEN_ESTS)))
        except StopIteration:
            pass
    _RECENT_TOKEN_ESTS[(cid, chars)] = toks


def _get_deepseek_tokenizer() -> Any:
    global _DEEPSEEK_TOKENIZER
    if _DEEPSEEK_TOKENIZER is not _DEEPSEEK_TOKENIZER_UNSET:
        return _DEEPSEEK_TOKENIZER
    tok_path = Path(__file__).with_name("deepseek_tokenizer.json")
    if not tok_path.is_file():
        _DEEPSEEK_TOKENIZER = None
        return None
    try:
        from tokenizers import Tokenizer

        _DEEPSEEK_TOKENIZER = Tokenizer.from_file(str(tok_path))
    except Exception as e:
        verbose_proxy_logger.warning("[tencent_maas_adapter] failed to load deepseek_tokenizer.json: %s", e)
        _DEEPSEEK_TOKENIZER = None
    return _DEEPSEEK_TOKENIZER

_ASSISTANT_ALLOWED_KEYS = frozenset(
    {"role", "content", "name", "tool_calls", "reasoning_content"}
)
_USER_ALLOWED_KEYS = frozenset({"role", "content", "name"})
_SYSTEM_ALLOWED_KEYS = frozenset({"role", "content", "name"})
_TOOL_ALLOWED_KEYS = frozenset({"role", "content", "tool_call_id", "name"})


def _is_enabled() -> bool:
    return os.getenv("TENCENT_MAAS_ADAPTER_ENABLED", "true").strip().lower() not in (
        "0",
        "false",
        "no",
        "off",
    )


def _target_hosts() -> tuple[str, ...]:
    raw = os.getenv("TENCENT_MAAS_ADAPTER_HOSTS", "tencentmaas.com")
    return tuple(h.strip().lower() for h in raw.split(",") if h.strip())


def _extract_api_base(kwargs: Mapping[str, Any]) -> str:
    api_base = kwargs.get("api_base")
    if isinstance(api_base, str) and api_base:
        return api_base
    lp = kwargs.get("litellm_params")
    if isinstance(lp, Mapping):
        ab = lp.get("api_base")
        if isinstance(ab, str) and ab:
            return ab
    return ""



def _max_completion_tokens_cap(kwargs: Mapping[str, Any]) -> int:
    env_raw = os.getenv("TENCENT_MAAS_MAX_COMPLETION_TOKENS", "0").strip()
    try:
        cap = int(env_raw)
    except ValueError:
        cap = 16384
    if cap <= 0:
        return 0
    lp = kwargs.get("litellm_params")
    if isinstance(lp, Mapping):
        mi = lp.get("model_info")
        if isinstance(mi, Mapping):
            mo = mi.get("max_output_tokens")
            if isinstance(mo, int) and mo > 0:
                cap = min(cap, mo)
    return cap


def _has_thinking(request: Mapping[str, Any]) -> bool:
    opt = request.get("optional_params")
    return request.get("thinking") is not None or (isinstance(opt, Mapping) and opt.get("thinking") is not None)


def _clamp_token_limits(container: dict[str, Any], cap: int) -> bool:
    if cap <= 0 or _has_thinking(container):
        return False
    changed = False
    for key in ("max_completion_tokens", "max_tokens", "max_output_tokens"):
        val = container.get(key)
        if isinstance(val, int) and val > cap:
            container[key] = cap
            changed = True
    return changed


def _estimate_json_obj_chars(val: Any, depth: int = 0) -> int:
    """Zero-allocation approximate JSON character length for tools/schemas."""
    if val is None or depth > 8:
        return 4
    if isinstance(val, str):
        return len(val) + 2
    if isinstance(val, (int, float, bool)):
        return 6
    if isinstance(val, list):
        total = 2
        for item in val:
            total += _estimate_json_obj_chars(item, depth + 1) + 1
        return total
    if isinstance(val, dict):
        total = 2
        for k, v in val.items():
            total += (len(k) if isinstance(k, str) else 4) + 4 + _estimate_json_obj_chars(v, depth + 1)
        return total
    return 8


def _estimate_extra_overhead_chars(kwargs: Mapping[str, Any]) -> int:
    """Estimate characters from non-message prompt overhead (system, instructions, tools)."""
    chars = 0
    for field in ("instructions", "system"):
        val = kwargs.get(field)
        if isinstance(val, str):
            chars += len(val)
        elif isinstance(val, list):
            chars += _estimate_value_chars(val, depth=0)
    tools = kwargs.get("tools")
    if isinstance(tools, list) and tools:
        chars += _estimate_json_obj_chars(tools, depth=0)
    return chars


def _estimate_request_chars(kwargs: Mapping[str, Any]) -> int:
    chars = _estimate_messages_chars(kwargs.get("messages"))
    raw_input = kwargs.get("input")
    if chars == 0 and raw_input is not None:
        if isinstance(raw_input, str):
            chars = len(raw_input)
        elif isinstance(raw_input, list):
            chars = _estimate_messages_chars(raw_input)
    chars += _estimate_extra_overhead_chars(kwargs)
    return chars


def _collect_json_strings(val: Any, out: list[str], depth: int = 0) -> None:
    """Walk arbitrary JSON structures (e.g. Anthropic tool_use.input dicts) without json.dumps."""
    if val is None or depth > 8:
        return
    if isinstance(val, str):
        if val:
            out.append(val)
        return
    if isinstance(val, list):
        for item in val:
            _collect_json_strings(item, out, depth + 1)
        return
    if isinstance(val, dict):
        for k, v in val.items():
            if isinstance(k, str) and k:
                out.append(k)
            if v is not None:
                _collect_json_strings(v, out, depth + 1)


_IMAGE_BLOCK_TYPES = frozenset({"image_url", "image", "input_image"})
_IMAGE_BLOCK_EST_CHARS = 6000
_IMAGE_BLOCK_EST_TOKENS = 2000


def _collect_text_fragments(
    val: Any,
    out: list[str],
    depth: int = 0,
    image_counter: list[int] | None = None,
) -> None:
    if val is None or depth > 6:
        return
    if isinstance(val, str):
        if val:
            out.append(val)
        return
    if isinstance(val, list):
        for item in val:
            _collect_text_fragments(item, out, depth + 1, image_counter)
        return
    if isinstance(val, dict):
        if val.get("type") in _IMAGE_BLOCK_TYPES:
            if image_counter is not None:
                image_counter[0] += 1
            return
        for key in (
            "role",
            "name",
            "text",
            "content",
            "output",
            "arguments",
            "thinking",
            "reasoning",
            "reasoning_content",
            "summary",
            "input_text",
            "output_text",
        ):
            v = val.get(key)
            if v is not None:
                _collect_text_fragments(v, out, depth + 1, image_counter)
        inp = val.get("input")
        if inp is not None:
            _collect_json_strings(inp, out, depth=0)
        fn = val.get("function")
        if isinstance(fn, dict):
            _collect_text_fragments(fn.get("name"), out, depth + 1, image_counter)
            _collect_text_fragments(fn.get("arguments"), out, depth + 1, image_counter)
        tcs = val.get("tool_calls")
        if isinstance(tcs, list):
            _collect_text_fragments(tcs, out, depth + 1, image_counter)


def _estimate_input_tokens(
    kwargs: Mapping[str, Any],
    chars: int,
    *,
    safe_threshold: int | None = None,
) -> int:
    # DoS shield: payloads above fast-reject threshold (>4.5M chars => >1.125M tokens even at 4 chars/tok)
    # must never invoke BPE tokenizer.encode() to avoid CPU/memory runaway on giant loops.
    fast_reject = _fast_reject_chars()
    if fast_reject > 0 and chars > fast_reject:
        _inc_patch_event("tencent_maas_adapter", "tok_fast_reject")
        return chars // 3

    if not _is_tokenizer_enabled():
        _inc_patch_event("tencent_maas_adapter", "tok_disabled_fallback")
        return chars // 3

    tok = _get_deepseek_tokenizer()
    if tok is not None:
        try:
            t_tok0 = time.perf_counter()
            parts: list[str] = []
            overhead = 0
            img_count = [0]
            messages = kwargs.get("messages")
            raw_input = kwargs.get("input")
            if isinstance(messages, list) and messages:
                overhead += len(messages) * 4
                _collect_text_fragments(messages, parts, image_counter=img_count)
            elif isinstance(raw_input, str):
                overhead += 4
                parts.append(raw_input)
            elif isinstance(raw_input, list) and raw_input:
                overhead += len(raw_input) * 4
                _collect_text_fragments(raw_input, parts, image_counter=img_count)
            for field in ("instructions", "system"):
                val = kwargs.get(field)
                if val is not None:
                    overhead += 4
                    _collect_text_fragments(val, parts, image_counter=img_count)
            if img_count[0] > 0:
                overhead += img_count[0] * _IMAGE_BLOCK_EST_TOKENS
            tools = kwargs.get("tools")
            if isinstance(tools, list) and tools:
                overhead += len(tools) * 8
                parts.append(json.dumps(tools, ensure_ascii=False, separators=(",", ":")))
            if parts:
                chunks = _split_parts_into_chunks(parts, _token_chunk_chars())
                hit_tokens = 0
                hit_count = 0
                miss_items: list[tuple[str, tuple[int, bytes]]] = []
                miss_chars = 0
                for c in chunks:
                    key = _chunk_hash_key(c)
                    cached = _chunk_cache_get(key)
                    if cached is not None:
                        hit_tokens += cached
                        hit_count += 1
                    else:
                        miss_items.append((c, key))
                        miss_chars += len(c)

                if hit_count:
                    _inc_patch_event("tencent_maas_adapter", "tok_cache_hit", hit_count)
                if miss_items:
                    _inc_patch_event("tencent_maas_adapter", "tok_cache_miss", len(miss_items))

                if not miss_items:
                    _observe_patch_duration("tencent_maas_adapter", "tokenizer_exact", time.perf_counter() - t_tok0)
                    return hit_tokens + overhead

                # Cold giant miss pre-screen: when >256KB is uncached and caller supplies a
                # safe_threshold (strictly below rejection threshold), run a 48KB stratified
                # BPE sample (~15-35ms, +0 MB RSS). If conservatively well below safe_threshold,
                # return early without paying full cold BPE; near the boundary, run exact
                # streaming micro-batches and populate the LRU cache for subsequent turns.
                exact_miss_cap = _exact_miss_max_chars()
                if (
                    safe_threshold is not None
                    and exact_miss_cap > 0
                    and miss_chars > exact_miss_cap
                ):
                    est_upper = (
                        hit_tokens
                        + _sample_miss_chunks_upper_bound(tok, miss_items, miss_chars)
                        + overhead
                    )
                    if est_upper <= safe_threshold:
                        _inc_patch_event("tencent_maas_adapter", "tok_prescreen_skip")
                        _observe_patch_duration("tencent_maas_adapter", "tokenizer_prescreen", time.perf_counter() - t_tok0)
                        return est_upper

                _inc_patch_event("tencent_maas_adapter", "tok_exact_run")
                exact_miss_tokens = _encode_chunks_streaming(tok, miss_items)
                _observe_patch_duration("tencent_maas_adapter", "tokenizer_exact", time.perf_counter() - t_tok0)
                return hit_tokens + exact_miss_tokens + overhead
        except Exception:
            pass

    messages = kwargs.get("messages")
    raw_input = kwargs.get("input")
    extra_chars = _estimate_extra_overhead_chars(kwargs)
    extra_tokens = extra_chars // 3 if extra_chars > 0 else 0
    try:
        import litellm

        if isinstance(messages, list) and messages:
            return int(litellm.token_counter(model=str(kwargs.get("model") or "gpt-4"), messages=messages)) + extra_tokens
        if isinstance(raw_input, str):
            return int(litellm.token_counter(model=str(kwargs.get("model") or "gpt-4"), text=raw_input)) + extra_tokens
    except Exception:
        pass
    return chars // 3


def _implicit_max_output_tokens() -> int:
    # Default 0 (disabled): live probes confirm Tencent MaaS natively auto-handles
    # omitted max_tokens/max_output_tokens up to >1.02M input tokens without 400001.
    # Can still be re-enabled via env if an upstream model ever regresses.
    raw = os.getenv("TENCENT_MAAS_IMPLICIT_MAX_OUTPUT_TOKENS", "0").strip()
    try:
        return max(0, int(raw))
    except ValueError:
        return 0


def _omit_oversized_max_tokens_threshold() -> int:
    # On OpenAI Chat / Responses (where max_tokens is optional), clients that explicitly
    # send huge defaults like max_tokens=384000 trigger Tencent MaaS 400001 at ~665K input.
    # Omitting >131072 lets Tencent MaaS auto-manage output headroom cleanly up to ~1M input.
    raw = os.getenv("TENCENT_MAAS_OMIT_OVERSIZED_MAX_TOKENS_THRESHOLD", "131072").strip()
    try:
        return max(0, int(raw))
    except ValueError:
        return 131072


def _strip_oversized_openai_max_tokens(
    container: dict[str, Any], *, is_anthropic_call: bool = False
) -> bool:
    if is_anthropic_call:
        return False
    threshold = _omit_oversized_max_tokens_threshold()
    if threshold <= 0:
        return False
    if isinstance(container.get("thinking"), Mapping):
        return False
    changed = False
    for key in ("max_completion_tokens", "max_tokens", "max_output_tokens"):
        val = container.get(key)
        if isinstance(val, int) and val > threshold:
            container.pop(key, None)
            changed = True
    return changed


def _implicit_inject_cap() -> int:
    raw = os.getenv("TENCENT_MAAS_IMPLICIT_INJECT_CAP", "65536").strip()
    try:
        return max(0, int(raw))
    except ValueError:
        return 65536


def _context_window() -> int:
    try:
        return int(os.getenv("TENCENT_MAAS_CONTEXT_WINDOW", "1048576"))
    except ValueError:
        return 1_048_576


class _Headroom(NamedTuple):
    window: int
    budget: int
    preferred: int
    requested: int
    implicit: bool


def _resolve_headroom_params(
    container: Mapping[str, Any], *, allow_implicit: bool = False
) -> _Headroom | None:
    ctx_window = _context_window()
    if ctx_window <= 0:
        return None

    try:
        margin = int(os.getenv("TENCENT_MAAS_HEADROOM_MARGIN", "81920").strip())
    except ValueError:
        margin = 81920
    try:
        min_output = int(os.getenv("TENCENT_MAAS_MIN_OUTPUT_TOKENS", "4096").strip())
    except ValueError:
        min_output = 4096

    requested_keys = ("max_completion_tokens", "max_tokens", "max_output_tokens")
    max_requested = max(
        (val for k in requested_keys if isinstance((val := container.get(k)), int) and val > 0),
        default=0,
    )
    is_implicit = False
    if max_requested <= 0:
        if not allow_implicit:
            return None
        implicit = _implicit_max_output_tokens()
        if implicit <= 0:
            return None
        max_requested = implicit
        is_implicit = True

    return _Headroom(ctx_window, ctx_window - max(margin, 256), min_output, max_requested, is_implicit)


def _apply_headroom_limit(
    container: dict[str, Any],
    root_kwargs: Mapping[str, Any],
    params: _Headroom,
    est_input: int,
) -> bool:
    # The preferred output floor must never consume the last 256 tokens.
    remaining = params.window - est_input - 256
    available = min(remaining, max(params.preferred, params.budget - est_input))
    if params.requested <= available:
        return False
    if available < 2048:
        raise _make_context_length_exceeded_exception(
            f"Estimated input {est_input} tokens leaves {max(0, remaining)} tokens after the "
            f"256-token reserve in the {params.window}-token model window. "
            "Automatic shortening requires at least 2048 tokens. Please compact the conversation."
        )
    if not params.implicit:
        # When a client passes an explicit huge max_tokens (e.g. 384k) on a vision
        # request, cap the clamped ceiling so vision token underestimation cannot leave
        # a cliff-edge max_tokens like 324,983.
        if params.requested > 131_072 and any(True for _ in _image_fields(root_kwargs)):
            inject_cap = _implicit_inject_cap()
            if inject_cap > 0:
                available = min(available, inject_cap)
        return _clamp_token_limits(container, available)
    # Upstream Tencent MaaS defaults omitted max_tokens to 384,000; inject a safe
    # bounded output limit (capped at TENCENT_MAAS_IMPLICIT_INJECT_CAP, default 65536)
    # instead of cliff-edge `available` (~383k) so server-side chat-template/tool-framing
    # overhead (+5-9% above local BPE) cannot trip a false 400001 around 660k-670k tokens.
    target_key = (
        "max_output_tokens"
        if "input" in root_kwargs and "messages" not in root_kwargs
        else "max_tokens"
    )
    inject_cap = _implicit_inject_cap()
    container[target_key] = min(available, inject_cap) if inject_cap > 0 else available
    return True


def _clamp_dynamic_output_headroom(
    container: dict[str, Any],
    root_kwargs: Mapping[str, Any],
    *,
    precomputed_est_input: int | None = None,
    allow_implicit: bool = False,
) -> bool:
    params = _resolve_headroom_params(container, allow_implicit=allow_implicit)
    if params is None or _has_thinking(root_kwargs) or _has_thinking(container) or not _is_dynamic_headroom_enabled():
        return False
    est_input = precomputed_est_input
    if est_input is None:
        chars = _estimate_request_chars(root_kwargs)
        if ((chars * 3) // 4) + params.requested <= params.budget:
            return False
        est_input = _estimate_input_tokens(root_kwargs, chars)
    return _apply_headroom_limit(container, root_kwargs, params, est_input)


async def _async_clamp_dynamic_output_headroom(
    container: dict[str, Any],
    root_kwargs: Mapping[str, Any],
    *,
    precomputed_est_input: int | None = None,
    allow_implicit: bool = False,
) -> tuple[bool, int | None]:
    params = _resolve_headroom_params(container, allow_implicit=allow_implicit)
    if params is None or _has_thinking(root_kwargs) or _has_thinking(container) or not _is_dynamic_headroom_enabled():
        return False, precomputed_est_input
    est_input = precomputed_est_input
    if est_input is None:
        chars = _estimate_request_chars(root_kwargs)
        if ((chars * 3) // 4) + params.requested <= params.budget:
            return False, None
        est_input = _get_cached_token_est(root_kwargs, chars)
    if est_input is None:
        fast_reject = _fast_reject_chars()
        if fast_reject > 0 and chars > fast_reject:
            est_input = chars // 3
        else:
            # Safe headroom threshold: if conservatively well below (budget - max_requested),
            # no clamping is needed; if above, exact streaming BPE computes precise headroom.
            safe_headroom = max(0, params.budget - params.requested)
            est_input = await _run_in_tokenizer_executor(
                lambda: _estimate_input_tokens(root_kwargs, chars, safe_threshold=safe_headroom)
            )
            _set_cached_token_est(root_kwargs, chars, est_input)

    clamped = _apply_headroom_limit(container, root_kwargs, params, est_input)
    if clamped:
        _inc_patch_event("tencent_maas_adapter", "headroom_clamped")
    return clamped, est_input



def _estimate_value_chars(val: Any, depth: int = 0) -> int:
    if val is None or depth > 4:
        return 0
    if isinstance(val, str):
        return len(val)
    if isinstance(val, list):
        total = 0
        for item in val:
            total += _estimate_value_chars(item, depth + 1)
        return total
    if isinstance(val, dict):
        if val.get("type") in _IMAGE_BLOCK_TYPES:
            # Keep image text-char estimate fixed at _IMAGE_BLOCK_EST_CHARS so raw
            # Base64 bytes (e.g. 14–34 MB) never trip the 4.5M text-char DoS shield;
            # wire size is guarded separately by TENCENT_MAAS_MAX_BODY_BYTES (50 MB).
            return _IMAGE_BLOCK_EST_CHARS
        total = 0
        for key in (
            "text",
            "content",
            "output",
            "arguments",
            "thinking",
            "reasoning",
            "reasoning_content",
            "summary",
            "encrypted_content",
            "input_text",
            "output_text",
        ):
            v = val.get(key)
            if v is not None:
                total += _estimate_value_chars(v, depth + 1)
        inp = val.get("input")
        if inp is not None:
            total += _estimate_json_obj_chars(inp, depth=0)
        fn = val.get("function")
        if isinstance(fn, dict) and isinstance(fn.get("arguments"), str):
            total += len(fn["arguments"])
        tcs = val.get("tool_calls")
        if isinstance(tcs, list):
            total += _estimate_value_chars(tcs, depth + 1)
        return total
    return 0


def _estimate_messages_chars(messages: Any) -> int:
    if not isinstance(messages, list):
        return 0
    return _estimate_value_chars(messages, depth=0)


_400001_CONTEXT_RE = re.compile(
    r"Input\s+tokens\s*\(\s*(?P<input>\d+)\s*\)\s*"
    r"plus\s+max_tokens\s*\(\s*(?P<output>\d+)\s*\)\s*"
    r"total\s+(?P<total>\d+)\s*,?\s*which\s+exceeds\s+"
    r"the\s+model\s+context\s+limit\s+(?P<limit>\d+)",
    re.IGNORECASE,
)


def _parse_400001_context_error(error: Any) -> tuple[int, int, int, int] | None:
    """Extract Tencent's exact context arithmetic from exception/JSON/bytes wrappers."""
    raw = error if isinstance(error, str) else repr(error)
    if isinstance(error, (bytes, bytearray)):
        raw = bytes(error).decode("utf-8", "ignore")
    match = _400001_CONTEXT_RE.search(raw)
    if match is None:
        return None
    return tuple(int(match.group(name)) for name in ("input", "output", "total", "limit"))  # type: ignore[return-value]


def _has_thinking_anywhere(request: Mapping[str, Any]) -> bool:
    if _has_thinking(request):
        return True
    optional = request.get("optional_params")
    return isinstance(optional, Mapping) and _has_thinking(optional)


def _repair_400001_max_tokens(
    request: dict[str, Any], error: Any, *, already_repaired: bool = False
) -> int | None:
    """Rewrite one request in place for a single exact provider-headroom retry.

    Never injects private keys into ``request`` (the dict is serialized directly
    to Tencent MaaS).  The caller at the HTTP/dispatch boundary owns the
    at-most-once retry guard via ``already_repaired`` / single-catch control flow.
    """
    if already_repaired or _has_thinking_anywhere(request):
        return None
    parsed = _parse_400001_context_error(error)
    if parsed is None:
        return None
    input_tokens, _old_output, _total, limit = parsed
    available = limit - input_tokens - 256
    if available < 2048:
        return None
    changed = False
    for container in (request, request.get("optional_params")):
        if not isinstance(container, dict):
            continue
        for key in ("max_tokens", "max_completion_tokens", "max_output_tokens"):
            value = container.get(key)
            if isinstance(value, int) and value > available:
                container[key] = available
                changed = True
    if not changed:
        target = "max_output_tokens" if "input" in request and "messages" not in request else "max_tokens"
        request[target] = available
        changed = True
    return available if changed else None


def _repair_400001_json_payload(
    *,
    json_body: Any,
    data_body: Any,
    content_body: Any,
    error: Any,
) -> tuple[Any, Any, Any] | None:
    """Return a clean (json, data, content) tuple for a single Tencent 400001 retry."""
    if isinstance(json_body, dict):
        repaired = dict(json_body)
        if _repair_400001_max_tokens(repaired, error) is not None:
            return repaired, data_body, content_body
        return None
    for slot, raw in (("data", data_body), ("content", content_body)):
        if not isinstance(raw, (str, bytes, bytearray)):
            continue
        try:
            text = raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else raw
            parsed = json.loads(text)
        except Exception:
            continue
        if not isinstance(parsed, dict):
            continue
        if _repair_400001_max_tokens(parsed, error) is None:
            continue
        encoded = json.dumps(parsed, ensure_ascii=False)
        out: Any = encoded.encode("utf-8") if isinstance(raw, (bytes, bytearray)) else encoded
        if slot == "data":
            return json_body, out, content_body
        return json_body, data_body, out
    return None


def _make_context_length_exceeded_exception(message: str, *, input_limit: int | None = None) -> Any:
    """Build a ProxyException with HTTP 400 and OpenAI JSON error.code='context_length_exceeded'."""
    from litellm.proxy._types import ProxyException

    if input_limit is not None:
        message += f" Gateway input limit: {input_limit} tokens. Model total window: {_context_window()} tokens."

    class _ContextLengthExceededProxyException(ProxyException):
        def to_dict(self) -> dict:
            d = super().to_dict()
            d["code"] = "context_length_exceeded"
            return d

    return _ContextLengthExceededProxyException(
        message=message,
        type="invalid_request_error",
        param=None,
        code=400,
        openai_code="context_length_exceeded",
    )


def _image_fields(request: Mapping[str, Any], *, max_nodes: int | None = None) -> Iterator[tuple[dict, str]]:
    """Visit only media slots, never arbitrary tool arguments, schemas or prompt strings."""

    def walk(items: Any, depth: int) -> Iterator[tuple[dict, str]]:
        nonlocal max_nodes
        if depth > 3 or not isinstance(items, list):
            return
        for item in items:
            if max_nodes is not None:
                if max_nodes == 0:
                    return
                max_nodes -= 1
            if not isinstance(item, dict):
                continue
            kind = item.get("type")
            if kind in ("image_url", "input_image"):
                image = item.get("image_url")
                if isinstance(image, dict) and isinstance(image.get("url"), str):
                    yield image, "url"
                elif isinstance(image, str):
                    yield item, "image_url"
            elif kind == "image":
                source = item.get("source")
                if isinstance(source, dict) and source.get("type") == "base64" and isinstance(source.get("data"), str):
                    yield source, "data"
            else:
                yield from walk(item.get("content"), depth + 1)
                yield from walk(item.get("output"), depth + 1)

    for key in ("messages", "input"):
        yield from walk(request.get(key), 0)


def _correct_inline_images(request: Mapping[str, Any]) -> None:
    for field, key in islice(_image_fields(request, max_nodes=4096), 64):
        value = field[key]
        start = 0
        if value[:5].lower() == "data:":
            start = value.find(",", 5, 96) + 1
            if not start or not value[:start].lower().endswith(";base64,") or value[5:start].count(";") != 1:
                continue
        elif ":" in value[:32]:
            continue
        try:
            header = base64.b64decode(value[start:start + 16], validate=True)
        except (ValueError, binascii.Error):
            continue
        if header.startswith(b"\x89PNG\r\n\x1a\n"):
            mime = "image/png"
        elif header.startswith(b"\xff\xd8\xff"):
            mime = "image/jpeg"
        elif header.startswith((b"GIF87a", b"GIF89a")):
            mime = "image/gif"
        elif header.startswith(b"RIFF") and header[8:12] == b"WEBP":
            mime = "image/webp"
        else:
            continue
        if key == "data":
            if start:
                field[key] = value[start:]
            if field.get("media_type") != mime:
                field["media_type"] = mime
        else:
            prefix = f"data:{mime};base64,"
            if not value.startswith(prefix):
                field[key] = prefix + value[start:]


def _check_input_token_limit_fast(kwargs: Mapping[str, Any]) -> tuple[int, int] | None:
    """Run O(n) character-count guards before touching tokenizer.encode().

    Returns ``(chars, max_input)`` only when the payload falls in the boundary zone
    (2.4M <= chars <= fast_reject_chars) and needs exact BPE tokenization.
    Returns ``None`` when safely below the threshold; raises ProxyException on fast-reject.
    """
    env_raw = os.getenv("TENCENT_MAAS_MAX_INPUT_TOKENS", "1040000").strip()
    try:
        max_input = int(env_raw)
    except ValueError:
        max_input = 1040000
    # Keep the wire-size guard independent of tokenizer settings and image token weights.
    max_bytes_raw = os.getenv("TENCENT_MAAS_MAX_BODY_BYTES", "50000000").strip()
    try:
        max_body_bytes = int(max_bytes_raw)
    except ValueError:
        max_body_bytes = 50_000_000
    if max_body_bytes > 0:
        info = ingress_info.get()
        # Outside ASGI, inline Base64 lengths alone give a conservative byte lower bound.
        size = info.body_bytes if info else sum(len(field[key]) for field, key in _image_fields(kwargs))
        if size > max_body_bytes:
            raise _make_context_length_exceeded_exception(
                f"prompt is too long: request body too large (at least {size} bytes > {max_body_bytes} bytes). "
                "Please reduce attachment/input size or compact the conversation."
            )
    if max_input <= 0:
        return None
    chars = _estimate_request_chars(kwargs)
    # DoS shield: > 4.5M chars is mathematically > 1.125M tokens even at 4 chars/token;
    # fast-reject without running tokenizer.encode().
    fast_reject = _fast_reject_chars()
    if fast_reject > 0 and chars > fast_reject:
        est_toks = chars // 3
        raise _make_context_length_exceeded_exception(
            f"prompt is too long: estimated ~{est_toks} tokens from {chars} chars "
            f"(fast rejection threshold: {fast_reject} chars). Please compact the conversation.",
            input_limit=max_input,
        )
    # Fast path: < 2.4M chars rarely exceeds 1M tokens; skip tokenizer overhead
    if chars < 2_400_000:
        return None
    return chars, max_input


def _check_input_token_limit(kwargs: Mapping[str, Any]) -> int | None:
    """Fast-fail obvious >1Mi payloads with standard context_length_exceeded instead of 10s 400001."""
    boundary = _check_input_token_limit_fast(kwargs)
    if boundary is None:
        return None
    if not _is_tokenizer_enabled():
        # With local BPE disabled, retain only the O(n) body and 4.5M-char
        # guards.  Provider-reported arithmetic is the exact fallback.
        return None
    chars, max_input = boundary
    toks = _estimate_input_tokens(kwargs, chars)
    if toks > max_input:
        raise _make_context_length_exceeded_exception(
            f"prompt is too long: estimated {toks} input tokens. Please compact the conversation.",
            input_limit=max_input,
        )
    return toks


async def _async_check_input_token_limit(kwargs: Mapping[str, Any]) -> int | None:
    """Async variant that runs boundary-zone BPE tokenization on a dedicated 1-thread executor."""
    boundary = _check_input_token_limit_fast(kwargs)
    if boundary is None:
        return None
    if not _is_tokenizer_enabled():
        return None
    chars, max_input = boundary
    toks = _get_cached_token_est(kwargs, chars)
    if toks is None:
        safe_limit = max(0, max_input - 65_536)
        toks = await _run_in_tokenizer_executor(
            lambda: _estimate_input_tokens(kwargs, chars, safe_threshold=safe_limit)
        )
        _set_cached_token_est(kwargs, chars, toks)
    if toks > max_input:
        raise _make_context_length_exceeded_exception(
            f"prompt is too long: estimated {toks} input tokens. Please compact the conversation.",
            input_limit=max_input,
        )
    return toks

def _is_tencent_maas(kwargs: Mapping[str, Any]) -> bool:
    api_base = _extract_api_base(kwargs).lower()
    if not api_base:
        return False
    return any(host in api_base for host in _target_hosts())


def _is_domestic_non_openai(kwargs: Mapping[str, Any]) -> bool:
    api_base = _extract_api_base(kwargs).lower()
    model = str(kwargs.get("model") or "").lower()
    if any(h in api_base for h in ("tencentmaas.com", "deepseek.com", "bigmodel.cn", "dashscope", "volces.com")):
        return True
    return any(k in model for k in ("deepseek", "v4.1flash", "v4pro", "glm", "qwen"))


def _supports_anthropic_web_search(
    kwargs: Mapping[str, Any], call_type: CallTypes | None
) -> bool:
    """Allow native web_search passthrough on Tencent TokenHub CN for:
    - Anthropic Messages (/v1/messages)
    - Native Responses (/v1/responses) ONLY when deployment model_info.mode == 'responses'
    Never allows web_search on /v1/chat/completions (mode=chat) where Tencent returns 400002.
    """
    ct = str(call_type or "").lower()
    api_base = _extract_api_base(kwargs).lower()
    if not api_base or "tokenhub.tencentmaas.com" not in api_base or "tokenhub-intl" in api_base:
        return False
    if "anthropic_messages" in ct:
        return True
    if ct in ("aresponses", "responses", "calltypes.aresponses", "calltypes.responses"):
        lp = kwargs.get("litellm_params")
        mi = lp.get("model_info") if isinstance(lp, Mapping) else kwargs.get("model_info")
        if isinstance(mi, Mapping) and str(mi.get("mode") or "").lower() == "responses":
            return True
    return False


_DOMESTIC_UNSUPPORTED_PARAMS = ("context_management",)


def _extract_model_group(kwargs: Mapping[str, Any]) -> str:
    for container in (kwargs, kwargs.get("litellm_params")):
        if isinstance(container, Mapping):
            meta = container.get("metadata")
            if isinstance(meta, Mapping) and isinstance(meta.get("model_group"), str):
                return meta["model_group"]
    return ""


def _is_sol_or_basispoints(kwargs: Mapping[str, Any]) -> bool:
    api_base = _extract_api_base(kwargs).lower()
    if "basispoints" in api_base:
        return True
    model = str(kwargs.get("model") or "").lower()
    mg = _extract_model_group(kwargs).lower()
    return model.endswith("-sol") or mg.endswith("-sol")


def _strip_web_search_preview(container: dict[str, Any]) -> bool:
    tools = container.get("tools")
    if not isinstance(tools, list):
        return False
    kept = [
        t for t in tools
        if not (isinstance(t, dict) and str(t.get("type") or "").lower().startswith("web_search_preview"))
    ]
    if len(kept) == len(tools):
        return False
    if kept:
        container["tools"] = kept
    else:
        container.pop("tools", None)
        container.pop("tool_choice", None)
    return True


def _strip_unsupported_params(container: dict[str, Any], keys: tuple[str, ...]) -> bool:
    changed = False
    for k in keys:
        if k in container:
            container.pop(k, None)
            changed = True
    return changed


def _normalize_basispoints_tool_choice(container: dict[str, Any]) -> bool:
    tc = container.get("tool_choice")
    if tc is not None and tc not in ("auto", "none"):
        container["tool_choice"] = "auto"
        return True
    return False


def _sanitize_tools_in_container(
    container: dict[str, Any], *, keep_web_search: bool = False
) -> bool:
    if "tools" not in container or not isinstance(container["tools"], list):
        return False
    cleaned_tools = sanitize_tools(container["tools"], keep_web_search=keep_web_search)
    if cleaned_tools:
        container["tools"] = cleaned_tools
    else:
        container.pop("tools", None)
        container.pop("tool_choice", None)
    return True


def _normalize_anthropic_tool_references(messages: list[Any]) -> list[Any]:
    """Copy-on-write convert Anthropic `tool_reference` blocks into plain text hints.

    Claude Code returns `{"type": "tool_reference", "tool_name": "..."}` inside
    `ToolSearch` `tool_result` blocks.  Tencent MaaS does not understand
    `tool_reference` blocks, causing DeepSeek to treat the search result as empty
    and spin on `ToolSearch`.  Converting them to explicit text hints lets the
    model immediately invoke the newly-supplied tools.
    """
    mutated_msgs: list[Any] | None = None

    def _rewrite_blocks(blocks: list[Any]) -> list[Any]:
        out: list[Any] | None = None
        for idx, blk in enumerate(blocks):
            if isinstance(blk, Mapping) and blk.get("type") == "tool_reference":
                name = str(blk.get("tool_name") or blk.get("name") or "").strip()
                text = (
                    f"Loaded tool: {name}. You can now call {name} directly."
                    if name
                    else "Loaded requested tool."
                )
                if out is None:
                    out = list(blocks[:idx])
                out.append({"type": "text", "text": text})
            elif out is not None:
                out.append(blk)
        return out if out is not None else blocks

    for mi, msg in enumerate(messages):
        if not isinstance(msg, Mapping):
            if mutated_msgs is not None:
                mutated_msgs.append(msg)
            continue
        content = msg.get("content")
        if not isinstance(content, list):
            if mutated_msgs is not None:
                mutated_msgs.append(msg)
            continue
        new_content: list[Any] | None = None
        for bi, blk in enumerate(content):
            if isinstance(blk, Mapping):
                btype = blk.get("type")
                if btype == "tool_reference":
                    name = str(blk.get("tool_name") or blk.get("name") or "").strip()
                    text = (
                        f"Loaded tool: {name}. You can now call {name} directly."
                        if name
                        else "Loaded requested tool."
                    )
                    if new_content is None:
                        new_content = list(content[:bi])
                    new_content.append({"type": "text", "text": text})
                    continue
                if btype == "tool_result" and isinstance(blk.get("content"), list):
                    sub = blk["content"]
                    rewritten = _rewrite_blocks(sub)
                    if rewritten is not sub:
                        if new_content is None:
                            new_content = list(content[:bi])
                        new_blk = dict(blk)
                        new_blk["content"] = rewritten
                        new_content.append(new_blk)
                        continue
            if new_content is not None:
                new_content.append(blk)
        if new_content is not None:
            if mutated_msgs is None:
                mutated_msgs = list(messages[:mi])
            new_msg = dict(msg)
            new_msg["content"] = new_content
            mutated_msgs.append(new_msg)
        elif mutated_msgs is not None:
            mutated_msgs.append(msg)

    return mutated_msgs if mutated_msgs is not None else messages


def _sanitize_anthropic_params(container: dict[str, Any]) -> bool:
    """Remove Tencent-incompatible Anthropic fields without touching valid tools."""
    changed = False
    if "output_config" in container:
        container.pop("output_config", None)
        changed = True
    tools = container.get("tools")
    if isinstance(tools, list):
        kept: list[Any] = []
        tools_changed = False
        for tool in tools:
            if isinstance(tool, Mapping):
                if tool.get("type") in (None, "") and tool.get("name") in (None, ""):
                    tools_changed = True
                    continue
                if tool.get("name") == "DeferredToolPlaceholder":
                    tools_changed = True
                    continue
                if "defer_loading" in tool:
                    cleaned = dict(tool)
                    cleaned.pop("defer_loading", None)
                    kept.append(cleaned)
                    tools_changed = True
                    continue
            kept.append(tool)
        if tools_changed:
            if kept:
                container["tools"] = kept
            else:
                container.pop("tools", None)
                container.pop("tool_choice", None)
            changed = True
    return changed



def _rewrite_deepseek_default_search_alias(
    data: dict[str, Any], call_type: str, user_api_key_dict: Any = None
) -> None:
    """Map DeepSeek Harness UI hardcoded default 'deepseek-v4-flash' -> 'deepseek-v4-flash-anthropic'
    on /v1/messages ONLY when 'deepseek-v4-flash' is absent from router, target exists, and key has access.
    """
    if not str(call_type or "").lower().startswith("anthropic_messages"):
        return
    model = data.get("model")
    if not isinstance(model, str) or model != "deepseek-v4-flash":
        return
    candidate = "deepseek-v4-flash-anthropic"
    try:
        allowed = getattr(user_api_key_dict, "models", None)
        if isinstance(allowed, (list, tuple, set)) and len(allowed) > 0:
            if "all-proxy-models" not in allowed and candidate not in allowed:
                return
        from litellm.proxy import proxy_server
        router = getattr(proxy_server, "llm_router", None)
        model_names = getattr(router, "model_names", None) or ()
        if model not in model_names and candidate in model_names:
            data["model"] = candidate
            verbose_proxy_logger.debug(
                "[tencent_maas_adapter] rewrote anthropic_messages default search model %s -> %s",
                model,
                candidate,
            )
    except Exception:
        pass


_TENCENT_RESPONSES_ALLOWED_TOOL_TYPES = frozenset({"function", "web_search"})
_TENCENT_RESPONSES_UNSUPPORTED_INPUT_TYPES = frozenset(
    {
        "custom_tool_call",
        "custom_tool_call_output",
        "tool_search_call",
        "tool_search_output",
    }
)


def _has_unsupported_tencent_responses_features(data: Mapping[str, Any]) -> str | None:
    """Return the first unsupported field path, never its value."""
    tools = data.get("tools")
    if isinstance(tools, list):
        for index, tool in enumerate(tools):
            if not isinstance(tool, Mapping):
                continue
            t_type = str(tool.get("type") or "").lower()
            if t_type and t_type not in _TENCENT_RESPONSES_ALLOWED_TOOL_TYPES:
                return f"tools[{index}].type"
    inp = data.get("input")
    if isinstance(inp, list):
        for index, item in enumerate(inp):
            if not isinstance(item, Mapping):
                continue
            i_type = str(item.get("type") or "").lower()
            if i_type in _TENCENT_RESPONSES_UNSUPPORTED_INPUT_TYPES:
                return f"input[{index}].type"
            if isinstance(item.get("tools"), list) and item.get("tools"):
                return f"input[{index}].tools"
            if item.get("encrypted_content"):
                return f"input[{index}].encrypted_content"
    return None


def _is_deepseek_responses_call(data: Mapping[str, Any], call_type: str) -> bool:
    return (
        str(call_type).lower() in ("aresponses", "responses", "calltypes.aresponses", "calltypes.responses")
        and isinstance(data.get("model"), str)
        and "deepseek" in data["model"].lower()
    )


async def _route_responses(data: dict[str, Any], call_type: str, auth: Any) -> bool:
    """Return True when bridging an incompatible native request without rewriting its input."""
    if not _is_deepseek_responses_call(data, call_type):
        return False
    if not data["model"].lower().endswith("-responses"):
        _rewrite_responses_openai_alias(data, call_type, auth)
        return False
    field = _has_unsupported_tencent_responses_features(data)
    if not field:
        return False

    from litellm.proxy import proxy_server
    from litellm.proxy._types import ProxyException
    from litellm.proxy.auth.auth_checks import can_key_call_resolved_model

    info = ingress_info.get()
    target = "deepseek-v4-flash-openai"
    router = proxy_server.llm_router
    if (
        info and info.public_model == "deepseek-v4.1-flash"
        and data["model"] == "deepseek-v4-flash-responses"
        and os.getenv("TENCENT_MAAS_RESPONSES_AUTO_ROUTE", "true").strip().lower() not in ("0", "false", "no", "off")
        and router is not None and auth is not None
        and target in router.registry().names(kind="group_set")
    ):
        await can_key_call_resolved_model(
            model=target, llm_model_list=router.registry().all(), valid_token=auth, llm_router=router
        )
        data["model"] = target
        return True
    raise ProxyException(
        message=f"{field} is unsupported on the native Responses endpoint. Remove the field or select a compatible model from /v1/models.",
        type="invalid_request_error",
        param=field,
        code=400,
    )


def _rewrite_responses_openai_alias(
    data: dict[str, Any], call_type: str, user_api_key_dict: Any = None
) -> bool:
    if os.getenv("TENCENT_MAAS_RESPONSES_AUTO_ROUTE", "true").strip().lower() in ("0", "false", "no", "off"):
        return False
    if not _is_deepseek_responses_call(data, call_type):
        return False
    model = data["model"]
    if _has_unsupported_tencent_responses_features(data):
        return False
    if not model.lower().endswith("-openai"):
        return False

    shared_fallback = os.getenv("TENCENT_MAAS_DEEPSEEK_RESPONSES_MODEL", "deepseek-v4-flash-responses").strip()
    candidates = [model[:-7] + "-responses"]
    if shared_fallback and shared_fallback not in candidates:
        candidates.append(shared_fallback)

    try:
        from litellm.proxy import proxy_server

        router = getattr(proxy_server, "llm_router", None)
        model_names = getattr(router, "model_names", None) or ()
        allowed = getattr(user_api_key_dict, "models", None)
        restricted = isinstance(allowed, (list, tuple, set)) and len(allowed) > 0 and "all-proxy-models" not in allowed

        for candidate in candidates:
            if candidate not in model_names:
                continue
            if restricted and candidate not in allowed:
                continue
            data["model"] = candidate
            verbose_proxy_logger.debug(
                "[tencent_maas_adapter] rewrote responses model %s -> %s",
                model,
                candidate,
            )
            return True
    except Exception:
        pass
    return False


def _rewrite_anthropic_openai_alias(data: dict[str, Any], call_type: str) -> None:
    if not str(call_type or "").lower().startswith("anthropic_messages"):
        return
    model = data.get("model")
    if not isinstance(model, str) or not model.lower().endswith("-openai"):
        return
    candidate = model[:-7] + "-anthropic"
    try:
        from litellm.proxy import proxy_server
        router = getattr(proxy_server, "llm_router", None)
        model_names = getattr(router, "model_names", None) or ()
        if candidate in model_names:
            data["model"] = candidate
            verbose_proxy_logger.debug(
                "[tencent_maas_adapter] rewrote anthropic_messages model %s -> %s",
                model,
                candidate,
            )
    except Exception:
        pass


_UNSUPPORTED_NON_OPENAI_TOOL_PREFIXES = (
    "web_search",
    "file_search",
    "code_interpreter",
    "computer_use",
)


def _strip_schema_meta(obj: Any) -> Any:
    """Recursively strip JSON Schema meta keys (e.g. $schema) that non-OpenAI backends may reject."""
    if isinstance(obj, dict):
        return {
            k: _strip_schema_meta(v)
            for k, v in obj.items()
            if k not in ("$schema",)
        }
    if isinstance(obj, list):
        return [_strip_schema_meta(item) for item in obj]
    return obj


def sanitize_tools(tools: Any, *, keep_web_search: bool = False) -> Any:
    if not isinstance(tools, list):
        return tools
    prefixes = (
        tuple(p for p in _UNSUPPORTED_NON_OPENAI_TOOL_PREFIXES if p != "web_search")
        if keep_web_search
        else _UNSUPPORTED_NON_OPENAI_TOOL_PREFIXES
    )
    cleaned: list[Any] = []
    for tool in tools:
        if not isinstance(tool, dict):
            cleaned.append(tool)
            continue
        ttype = str(tool.get("type") or "").lower()
        if any(ttype == p or ttype.startswith(p) for p in prefixes):
            continue
        cleaned.append(tool)
    return cleaned


def _ensure_json_keyword_if_needed(data: dict[str, Any]) -> None:
    """Ensure 'json' appears in prompt when json_object format is requested."""
    rf = data.get("response_format")
    txt = data.get("text")
    fmt = txt.get("format") if isinstance(txt, Mapping) else None
    wants_json = (
        (isinstance(rf, Mapping) and rf.get("type") == "json_object")
        or (isinstance(fmt, Mapping) and fmt.get("type") == "json_object")
    )
    if not wants_json:
        return
    instr = data.get("instructions")
    if isinstance(instr, str) and "json" in instr.lower():
        return
    for key in ("messages", "input"):
        val = data.get(key)
        if isinstance(val, str) and "json" in val.lower():
            return
        if isinstance(val, list) and "json" in json.dumps(val, ensure_ascii=False).lower():
            return
    msgs = data.get("messages")
    if isinstance(msgs, list):
        for m in msgs:
            if isinstance(m, dict) and m.get("role") in ("system", "developer") and isinstance(m.get("content"), str):
                m["content"] = (m["content"] + "\nRespond in valid JSON.").strip()
                return
        msgs.insert(0, {"role": "system", "content": "Respond in valid JSON."})
        return
    inp = data.get("input")
    if isinstance(inp, list):
        inp.insert(0, {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": "Respond in valid JSON."}]})
    elif isinstance(inp, str):
        data["input"] = f"Respond in valid JSON.\n\n{inp}"


def _sanitize_tool_calls(tool_calls: Any) -> list[dict[str, Any]]:
    if not isinstance(tool_calls, list):
        return []
    out: list[dict[str, Any]] = []
    for tc in tool_calls:
        if not isinstance(tc, dict):
            continue
        fn = tc.get("function")
        clean_fn: dict[str, Any] = {}
        if isinstance(fn, dict):
            if "name" in fn:
                clean_fn["name"] = fn["name"]
            args = fn.get("arguments", "{}")
            if not isinstance(args, str):
                args = json.dumps(args, ensure_ascii=False)
            clean_fn["arguments"] = args
        item: dict[str, Any] = {
            "id": tc.get("id", ""),
            "type": tc.get("type", "function"),
            "function": clean_fn,
        }
        out.append(item)
    return out


def _sanitize_content_value(content: Any) -> Any:
    if content is None:
        return ""
    if not isinstance(content, list):
        return content
    dropped = False
    for block in content:
        if (
            isinstance(block, dict)
            and block.get("type") == "thinking"
            and not str(block.get("thinking") or "").strip()
            and not block.get("signature")
        ):
            dropped = True
            break
    if not dropped:
        return content
    kept: list[Any] = [
        block
        for block in content
        if not (
            isinstance(block, dict)
            and block.get("type") == "thinking"
            and not str(block.get("thinking") or "").strip()
            and not block.get("signature")
        )
    ]
    return kept if kept else ""


def sanitize_messages(messages: Any) -> Any:
    """Minimal copy-on-write message sanitizer for Tencent MaaS:
    - Hoist media from role='tool' messages into trailing user visual blocks so images are never stringified.
    - Drop empty unsigned thinking blocks.
    Returns the original list unchanged (zero allocation) when no message needs modification.
    """
    if not isinstance(messages, list):
        return messages

    orig_messages = messages
    try:
        from litellm.litellm_core_utils.prompt_templates.common_utils import (
            hoist_images_from_tool_messages,
        )
        messages = hoist_images_from_tool_messages(messages)
    except Exception:
        pass

    any_changed = messages is not orig_messages
    cleaned: list[dict[str, Any]] | None = None
    for idx, raw in enumerate(messages):
        if not isinstance(raw, dict):
            if cleaned is None:
                cleaned = list(messages[:idx])
                any_changed = True
            continue
        content = raw.get("content")
        if isinstance(content, list):
            new_content = _sanitize_content_value(content)
            if new_content is not content:
                if cleaned is None:
                    cleaned = list(messages[:idx])
                    any_changed = True
                msg = dict(raw)
                msg["content"] = new_content
                cleaned.append(msg)
                continue
        if cleaned is not None:
            cleaned.append(raw)
    if cleaned is not None:
        return cleaned
    return messages if any_changed else orig_messages


def _build_redacted_shape(kwargs: Mapping[str, Any], error_str: str) -> dict[str, Any]:
    messages = kwargs.get("messages")
    msg_shapes: list[dict[str, Any]] = []
    if isinstance(messages, list):
        for idx, m in enumerate(messages[:60]):
            if not isinstance(m, dict):
                msg_shapes.append({"idx": idx, "type": type(m).__name__})
                continue
            content = m.get("content")
            entry: dict[str, Any] = {
                "idx": idx,
                "role": m.get("role"),
                "keys": sorted(str(k) for k in m),
                "content_type": type(content).__name__,
                "content_len": len(content) if isinstance(content, (str, list)) else 0,
            }
            if isinstance(m.get("tool_calls"), list):
                entry["tool_calls_count"] = len(m["tool_calls"])
                if m["tool_calls"] and isinstance(m["tool_calls"][0], dict):
                    tc0 = m["tool_calls"][0]
                    entry["tc0_keys"] = sorted(str(k) for k in tc0)
                    if isinstance(tc0.get("function"), dict):
                        entry["tc0_fn_keys"] = sorted(str(k) for k in tc0["function"])
            msg_shapes.append(entry)

    inputs = kwargs.get("input")
    input_shapes = []
    input_types = _TENCENT_RESPONSES_UNSUPPORTED_INPUT_TYPES | {
        "message", "reasoning", "function_call", "function_call_output", "compaction", "input_image", "input_text"
    }
    if isinstance(inputs, list):
        for item in inputs[:60]:
            if not isinstance(item, dict):
                input_shapes.append({"type": type(item).__name__})
                continue
            kind, role = item.get("type"), item.get("role")
            content = item.get("content")
            nested = item.get("tools")
            input_shapes.append({
                "type": kind if isinstance(kind, str) and kind in input_types else "other",
                "role": role if role in ("developer", "system", "user", "assistant", "tool") else None,
                "content_type": type(content).__name__,
                "content_len": len(content) if isinstance(content, (str, list)) else 0,
                "tools_count": len(nested) if isinstance(nested, list) else 0,
                "has_encrypted_content": bool(item.get("encrypted_content")),
            })

    tools = kwargs.get("tools")
    tool_summary: list[dict[str, Any]] = []
    if isinstance(tools, list):
        for t in tools[:30]:
            if isinstance(t, dict):
                fn = t.get("function") if isinstance(t.get("function"), dict) else {}
                tool_summary.append(
                    {
                        "type": t.get("type"),
                        "name": fn.get("name"),
                        "fn_keys": sorted(str(k) for k in fn),
                    }
                )

    opt = kwargs.get("optional_params")
    opt_keys = sorted(str(k) for k in opt) if isinstance(opt, Mapping) else []

    return {
        "ts": datetime.now(_CST).isoformat(),
        "model": kwargs.get("model"),
        "call_type": str(kwargs.get("call_type", "")),
        "api_base": _extract_api_base(kwargs),
        "messages_count": len(messages) if isinstance(messages, list) else 0,
        "messages_shape": msg_shapes,
        "input_type": type(inputs).__name__,
        "input_count": len(inputs) if isinstance(inputs, list) else 0,
        "input_shape": input_shapes,
        "tools_count": len(tools) if isinstance(tools, list) else 0,
        "tools_summary": tool_summary,
        "optional_param_keys": opt_keys,
        "error": error_str[:600],
    }



def _rewrite_codex_compaction_input(data: dict[str, Any]) -> None:
    """Translate Codex remote compaction v2 items for non-OpenAI Responses backends."""
    inp = data.get("input")
    if not isinstance(inp, list):
        return
    model_name = str(data.get("model") or "").lower()
    if not any(k in model_name for k in ("deepseek", "v4.1flash", "v4pro", "glm", "qwen")):
        return

    has_trigger = False
    new_inp: list[Any] = []
    for item in inp:
        if isinstance(item, dict) and item.get("type") == "compaction":
            summary = str(item.get("encrypted_content") or "")
            new_inp.append(
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [
                        {
                            "type": "output_text",
                            "text": f"[Compacted conversation summary]\n{summary}",
                        }
                    ],
                }
            )
        elif isinstance(item, dict) and item.get("type") == "compaction_trigger":
            has_trigger = True
            new_inp.append(
                {
                    "type": "message",
                    "role": "user",
                    "content": [
                        {
                            "type": "input_text",
                            "text": (
                                "Summarize the conversation above concisely, preserving key facts, "
                                "file paths, decisions, errors, and next steps so work can continue seamlessly."
                            ),
                        }
                    ],
                }
            )
        else:
            new_inp.append(item)

    if new_inp != inp or has_trigger:
        data["input"] = new_inp
    if has_trigger:
        meta = data.get("metadata")
        if not isinstance(meta, dict):
            meta = {}
            data["metadata"] = meta
        meta["_codex_remote_compact"] = True
        data.pop("tools", None)
        data.pop("tool_choice", None)


def _extract_chunk_text_and_usage(chunk: Any) -> tuple[str, dict[str, Any] | None]:
    obj = chunk
    if hasattr(chunk, "model_dump"):
        try:
            obj = chunk.model_dump()
        except Exception:
            obj = chunk
    elif isinstance(chunk, (bytes, str)):
        s = chunk.decode("utf-8", "ignore") if isinstance(chunk, bytes) else chunk
        for line in s.splitlines():
            line = line.strip()
            if line.startswith("data:") and line[5:].strip() != "[DONE]":
                try:
                    obj = json.loads(line[5:].strip())
                    break
                except Exception:
                    pass
    if not isinstance(obj, dict):
        return "", None
    ev_type = obj.get("type")
    if ev_type == "response.output_text.delta":
        return str(obj.get("delta") or ""), None
    if ev_type == "response.completed":
        resp = obj.get("response") if isinstance(obj.get("response"), dict) else {}
        usage = resp.get("usage") if isinstance(resp.get("usage"), dict) else None
        return "", usage
    choices = obj.get("choices")
    if isinstance(choices, list) and choices:
        c0 = choices[0] if isinstance(choices[0], dict) else {}
        delta = c0.get("delta") if isinstance(c0.get("delta"), dict) else {}
        return str(delta.get("content") or ""), obj.get("usage") if isinstance(obj.get("usage"), dict) else None
    return "", None


class _BenignWarningNoiseFilter(logging.Filter):
    """Drop repetitive benign WARNING lines from DeepSeek/router logs; never suppresses ERROR+."""

    _SUPPRESS_SUBSTRINGS = (
        "DeepSeek thinking mode: assistant message is missing `reasoning_content`",
        "Dropping adaptive `thinking`/`output_config.effort` for model=",
        "is shadowed by an existing model_name or model_group_alias",
    )

    def filter(self, record: logging.LogRecord) -> bool:
        if record.levelno != logging.WARNING:
            return True
        try:
            msg = record.getMessage()
        except Exception:
            return True
        return not any(s in msg for s in self._SUPPRESS_SUBSTRINGS)


def _install_warning_noise_filter() -> None:
    if os.getenv("TENCENT_MAAS_QUIET_WARNINGS", "true").strip().lower() in ("0", "false", "no", "off"):
        return
    flt = _BenignWarningNoiseFilter()
    for logger_name in ("LiteLLM", "LiteLLM Router", "LiteLLM Proxy"):
        lg = logging.getLogger(logger_name)
        if not any(isinstance(f, _BenignWarningNoiseFilter) for f in lg.filters):
            lg.addFilter(flt)



_CODEX_BROWSER_COMPLETE_OVERRIDE = (
    "\n\n[Gateway Compatibility Override] This backend does not support multi-phase "
    "commentary messages. You MUST NOT output a standalone '::browser-complete{...}' "
    "message and stop. Directly output the complete final answer to the user in plain text."
)


def _extract_user_agent(data: Mapping[str, Any]) -> str:
    for key in ("litellm_metadata", "metadata"):
        meta = data.get(key)
        if isinstance(meta, Mapping):
            ua = meta.get("user_agent")
            if isinstance(ua, str) and ua:
                return ua
            headers = meta.get("headers")
            if isinstance(headers, Mapping):
                hua = headers.get("user-agent") or headers.get("User-Agent")
                if isinstance(hua, str) and hua:
                    return hua
    return ""


def _guard_codex_browser_complete(data: dict[str, Any], call_type: str) -> bool:
    # Prevent Codex Desktop + domestic Chat-backed models from stopping on standalone
    # `::browser-complete{...}` commentary directives without outputting final_answer.
    if str(call_type or "").lower() != "aresponses":
        return False
    if not _is_domestic_non_openai(data):
        return False

    ua = _extract_user_agent(data).lower()
    instr = data.get("instructions")
    has_marker = isinstance(instr, str) and "::browser-complete" in instr
    inp = data.get("input")
    target_sys_msg = None
    if isinstance(inp, list):
        for item in inp:
            if not isinstance(item, dict):
                continue
            role = str(item.get("role") or "").lower()
            if role in ("system", "developer"):
                content = item.get("content")
                if isinstance(content, str) and "::browser-complete" in content:
                    has_marker = True
                    target_sys_msg = item
    if not has_marker:
        return False
    if ua and "codex" not in ua:
        return False

    if isinstance(instr, str) and "::browser-complete" in instr:
        if "[Gateway Compatibility Override]" not in instr:
            data["instructions"] = instr + _CODEX_BROWSER_COMPLETE_OVERRIDE
            return True
        return False

    if target_sys_msg is not None:
        c = target_sys_msg.get("content") or ""
        if "[Gateway Compatibility Override]" not in c:
            target_sys_msg["content"] = c + _CODEX_BROWSER_COMPLETE_OVERRIDE
            return True
    return False


class TencentMaaSAdapter(CustomLogger):
    def __init__(self) -> None:
        super().__init__()
        _install_warning_noise_filter()

    async def async_filter_listed_models(
        self,
        user_api_key_dict: Any,
        model_names: Any,
    ) -> list[str]:
        names = list(model_names or ())
        if not _is_enabled():
            return names
        if os.getenv("TENCENT_MAAS_HIDE_INTERNAL_RESPONSES", "true").strip().lower() in ("0", "false", "no", "off"):
            return names
        try:
            from litellm.proxy._types import user_api_key_has_admin_view

            if user_api_key_dict is not None and user_api_key_has_admin_view(user_api_key_dict):
                return names
        except Exception:
            pass
        return [
            name
            for name in names
            if not (isinstance(name, str) and "deepseek" in name.lower() and name.lower().endswith("-responses"))
        ]
    async def async_pre_call_hook(
        self,
        user_api_key_dict: Any,
        cache: Any,
        data: dict,
        call_type: str,
    ) -> dict:
        if not _is_enabled():
            return data
        t0 = time.perf_counter()
        try:
            _rewrite_anthropic_openai_alias(data, call_type)
            bridged = await _route_responses(data, call_type, user_api_key_dict)
            _rewrite_deepseek_default_search_alias(data, call_type, user_api_key_dict)
            _ensure_json_keyword_if_needed(data)
            if not bridged:
                _rewrite_codex_compaction_input(data)
            _guard_codex_browser_complete(data, call_type)
            if _is_domestic_non_openai(data):
                _strip_unsupported_params(data, _DOMESTIC_UNSUPPORTED_PARAMS)
            if _is_sol_or_basispoints(data) and str(call_type or "").lower().startswith("anthropic_messages"):
                _sanitize_tools_in_container(data)
            model_name = str(data.get("model") or "").lower()
            if any(k in model_name for k in ("deepseek", "v4.1flash", "v4pro")) or _is_tencent_maas(data):
                await _async_check_input_token_limit(data)
                _correct_inline_images(data)
            return data
        finally:
            _observe_patch_duration("tencent_maas_adapter", "pre_call_hook", time.perf_counter() - t0)

    async def async_post_call_streaming_iterator_hook(
        self,
        user_api_key_dict: Any,
        response: Any,
        request_data: dict,
    ):
        meta = request_data.get("metadata") if isinstance(request_data, dict) else None
        is_compact = isinstance(meta, dict) and bool(meta.get("_codex_remote_compact"))
        if not is_compact:
            async for chunk in response:
                yield chunk
            return

        parts: list[str] = []
        usage: dict[str, Any] = {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}
        async for chunk in response:
            txt, u = _extract_chunk_text_and_usage(chunk)
            if txt:
                parts.append(txt)
            if isinstance(u, dict):
                usage = u

        summary = "".join(parts).strip() or "Conversation context compacted."
        resp_id = f"resp_cmp_{uuid.uuid4().hex[:16]}"
        cmp_item = {
            "id": f"cmp_{uuid.uuid4().hex[:16]}",
            "type": "compaction",
            "encrypted_content": summary,
        }
        events = [
            {
                "type": "response.created",
                "response": {"id": resp_id, "object": "response", "status": "in_progress", "output": []},
            },
            {"type": "response.output_item.done", "output_index": 0, "item": cmp_item},
            {
                "type": "response.completed",
                "response": {
                    "id": resp_id,
                    "object": "response",
                    "status": "completed",
                    "output": [cmp_item],
                    "usage": usage,
                },
            },
        ]
        for ev in events:
            yield f"event: {ev['type']}\ndata: {json.dumps(ev, ensure_ascii=False)}\n\n".encode()

    async def async_pre_call_deployment_hook(
        self, kwargs: dict[str, Any], call_type: CallTypes | None
    ) -> dict[str, Any] | None:
        if not _is_enabled():
            return None
        is_maas = _is_tencent_maas(kwargs)
        is_domestic = _is_domestic_non_openai(kwargs)
        is_sol = _is_sol_or_basispoints(kwargs)
        if not (is_maas or is_domestic or is_sol):
            return None

        t0 = time.perf_counter()
        try:
            return await self._run_pre_call_deployment_hook(
                kwargs, call_type, is_maas=is_maas, is_domestic=is_domestic, is_sol=is_sol
            )
        finally:
            _observe_patch_duration("tencent_maas_adapter", "deployment_hook", time.perf_counter() - t0)

    async def _run_pre_call_deployment_hook(
        self,
        kwargs: dict[str, Any],
        call_type: CallTypes | None,
        *,
        is_maas: bool,
        is_domestic: bool,
        is_sol: bool,
    ) -> dict[str, Any] | None:
        est_input: int | None = None
        if is_maas:
            est_input = await _async_check_input_token_limit(kwargs)

        modified = dict(kwargs)
        changed = False
        is_anthropic_call = "anthropic_messages" in str(call_type or "").lower()
        sanitize_outbound_tools = is_maas or is_domestic or (is_sol and is_anthropic_call)
        keep_web_search = _supports_anthropic_web_search(modified, call_type)

        adjust_limits = is_maas and not _has_thinking(modified)
        if adjust_limits:
            cap = _max_completion_tokens_cap(modified)
            if _clamp_token_limits(modified, cap):
                changed = True
            if _strip_oversized_openai_max_tokens(modified, is_anthropic_call=is_anthropic_call):
                changed = True
                _inc_patch_event("tencent_maas_adapter", "oversized_max_tokens_omitted")
            opt_existing = modified.get("optional_params")
            has_opt_limit = isinstance(opt_existing, Mapping) and any(
                isinstance(opt_existing.get(k), int) and opt_existing.get(k, 0) > 0
                for k in ("max_completion_tokens", "max_tokens", "max_output_tokens")
            )
            headroom_clamped, est_input = await _async_clamp_dynamic_output_headroom(
                modified,
                modified,
                precomputed_est_input=est_input,
                allow_implicit=not has_opt_limit,
            )
            if headroom_clamped:
                changed = True
        if is_maas:
            if "messages" in modified and isinstance(modified["messages"], list):
                orig_msgs = modified["messages"]
                sanitized_msgs = sanitize_messages(orig_msgs)
                if is_anthropic_call:
                    sanitized_msgs = _normalize_anthropic_tool_references(sanitized_msgs)
                if sanitized_msgs is not orig_msgs:
                    modified["messages"] = sanitized_msgs
                    changed = True
                    _inc_patch_event("tencent_maas_adapter", "sanitize_mutated")
                else:
                    _inc_patch_event("tencent_maas_adapter", "sanitize_cow_hit")

        if is_maas or is_domestic:
            if _strip_unsupported_params(modified, _DOMESTIC_UNSUPPORTED_PARAMS):
                changed = True

        if sanitize_outbound_tools and _sanitize_tools_in_container(modified, keep_web_search=keep_web_search):
            changed = True
        if is_maas and is_anthropic_call and _sanitize_anthropic_params(modified):
            changed = True

        if is_sol and _strip_web_search_preview(modified):
            changed = True
        if is_sol and _normalize_basispoints_tool_choice(modified):
            changed = True

        opt = modified.get("optional_params")
        if isinstance(opt, dict):
            opt_copy = dict(opt)
            opt_changed = False
            if (is_maas or is_domestic) and _strip_unsupported_params(opt_copy, _DOMESTIC_UNSUPPORTED_PARAMS):
                opt_changed = True
            if sanitize_outbound_tools and _sanitize_tools_in_container(opt_copy, keep_web_search=keep_web_search):
                opt_changed = True
            if is_maas and is_anthropic_call and _sanitize_anthropic_params(opt_copy):
                opt_changed = True
            if is_sol and _strip_web_search_preview(opt_copy):
                opt_changed = True
            if is_sol and _normalize_basispoints_tool_choice(opt_copy):
                opt_changed = True
            if adjust_limits and _clamp_token_limits(opt_copy, cap):
                opt_changed = True
            if adjust_limits and _strip_oversized_openai_max_tokens(opt_copy, is_anthropic_call=is_anthropic_call):
                opt_changed = True
            if adjust_limits:
                opt_headroom_clamped, est_input = await _async_clamp_dynamic_output_headroom(
                    opt_copy, modified, precomputed_est_input=est_input
                )
                if opt_headroom_clamped:
                    opt_changed = True
            if opt_changed:
                modified["optional_params"] = opt_copy
                changed = True

        if changed:
            verbose_proxy_logger.debug(
                "[tencent_maas_adapter] sanitized outbound request for model=%s call_type=%s",
                modified.get("model"),
                call_type,
            )
            return modified
        return None

    async def async_post_call_failure_hook(
        self,
        request_data: dict,
        original_exception: Exception,
        user_api_key_dict: Any,
        traceback_str: str | None = None,
    ) -> Any:
        if not _is_enabled():
            return None
        from litellm.proxy._types import ProxyException
        if isinstance(original_exception, ProxyException):
            return None
        err_code = str(getattr(original_exception, "code", "") or "")
        err_str = str(original_exception or "")
        err_lower = err_str.lower()
        is_maas_400001_large_ctx = (
            ("400001" in err_str or "400001" in err_code)
            and "internal maas component" in err_lower
            and isinstance(request_data, Mapping)
            and (_is_tencent_maas(request_data) or _is_domestic_non_openai(request_data))
            and _estimate_request_chars(request_data) >= _400001_fallback_min_chars()
        )
        has_ctx_phrase = (
            "exceed the model context limit" in err_lower
            or "exceeds the model context limit" in err_lower
            or "model context limit" in err_lower
            or "maximum context length" in err_lower
            or "context_length_exceeded" in err_lower
            or "超出模型上下文上限" in err_str
        )
        is_maas_ctx = (
            ("400001" in err_str or "400001" in err_code) and has_ctx_phrase
        ) or (
            "exceed the model context limit" in err_lower
            or "exceeds the model context limit" in err_lower
        ) or (
            "413001" in err_str
            or "413001" in err_code
            or "request body too large" in err_lower
        ) or is_maas_400001_large_ctx
        if not is_maas_ctx:
            return None
        return _make_context_length_exceeded_exception(
            f"prompt is too long: this model's maximum context length was exceeded ({err_str[:260]}). "
            "Please compact the conversation or shorten the input."
        )

    async def async_log_failure_event(
        self, kwargs: dict[str, Any], response_obj: Any, start_time: Any, end_time: Any
    ) -> None:
        if not _is_enabled():
            return
        exc = kwargs.get("exception")
        err_str = f"{exc or ''} {response_obj or ''}"
        if "400001" not in err_str and "internal MaaS component" not in err_str:
            return
        try:
            log_dir = Path(
                os.getenv("MAAS_DIAG_LOG_DIR")
                or os.getenv("ARIA_LOG_DIR")
                or "/app/aria_logs"
            )
            log_dir.mkdir(parents=True, exist_ok=True)
            log_file = log_dir / f"maas-400001-{datetime.now(_CST).strftime('%Y-%m-%d')}.jsonl"
            record = _build_redacted_shape(kwargs, err_str)
            with log_file.open("a", encoding="utf-8") as f:
                f.write(json.dumps(record, ensure_ascii=False) + "\n")
        except Exception as diag_err:
            verbose_proxy_logger.warning(
                "[tencent_maas_adapter] failed to write 400001 diag snapshot: %s",
                diag_err,
            )


tencent_maas_adapter = TencentMaaSAdapter()
