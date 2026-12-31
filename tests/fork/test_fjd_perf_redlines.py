# FJD Enterprise Patch Performance, Memory, Thread & Static Redline Gate.
#
# Prevents enterprise adaptations (tencent_maas_adapter, fjd_model_router, etc.)
# from silently introducing O(N) hot-path allocations, giant single-string BPE
# RSS spikes (+482 MB), Rayon thread explosions, or pinned streaming buffers.
#
# Uses stdlib unittest so it runs both under pytest (GitHub Actions CI) and
# directly inside the slim Chainguard runtime image / pre-cutover-gate.sh.

import ast
import gc
import inspect
import json
import os
import sys
import threading
import time
import tracemalloc
import unittest
from pathlib import Path
from unittest.mock import patch


def _linux_vm_rss_mb() -> float | None:
    status_path = Path("/proc/self/status")
    if not status_path.is_file():
        return None
    for line in status_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        if line.startswith("VmRSS:"):
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                return int(parts[1]) / 1024.0
    return None


def _os_thread_count() -> int:
    """Read real OS thread count from /proc/self/status (catches Rust Rayon & C threads too)."""
    status_path = Path("/proc/self/status")
    if status_path.is_file():
        for line in status_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            if line.startswith("Threads:"):
                parts = line.split()
                if len(parts) >= 2 and parts[1].isdigit():
                    return int(parts[1])
    return threading.active_count()


def _build_large_messages(target_bytes: int = 3_200_000) -> list[dict]:
    """Build a realistic multi-turn mixed Chinese + Python code conversation (~3.2 MB)."""
    msgs: list[dict] = []
    block_code = (
        "def process_batch(items, limit=1024):\n"
        "    # 处理批量请求并核对网关延迟与内存水位\n"
        "    out = [x for x in items if x.get('status') == 'ok']\n"
        "    return out[:limit]\n"
    )
    chunk_unit = block_code * 120  # ~20 KB per message
    total = 0
    idx = 0
    while total < target_bytes:
        role = "user" if idx % 2 == 0 else "assistant"
        content = f"[turn-{idx:03d}] {chunk_unit}"
        msgs.append({"role": role, "content": content})
        total += len(content.encode("utf-8"))
        idx += 1
    return msgs


def _build_large_tools(target_bytes: int = 80_000) -> list[dict]:
    tools: list[dict] = []
    desc = "Execute a structured enterprise gateway inspection tool with safe parameters. " * 20
    for i in range(max(1, target_bytes // max(1, len(desc)))):
        tools.append(
            {
                "type": "function",
                "function": {
                    "name": f"tool_op_{i}",
                    "description": f"[{i}] {desc}",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string"},
                            "limit": {"type": "integer"},
                        },
                        "required": ["path"],
                    },
                },
            }
        )
    return tools


class TestFJDEnterprisePerfRedlines(unittest.IsolatedAsyncioTestCase):
    # 1. Static AST hot-path redlines: block known regression patterns at PR/image time
    def test_static_hot_path_redlines(self) -> None:
        from litellm.proxy import fjd_model_router as fmr
        from litellm.proxy.hooks import tencent_maas_adapter as tma

        tma_src = Path(inspect.getfile(tma)).read_text(encoding="utf-8")
        tma_tree = ast.parse(tma_src)

        # Redline A: copy.deepcopy must never creep back into tencent_maas_adapter
        for node in ast.walk(tma_tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if node.func.attr == "deepcopy":
                    self.fail("Hot-path redline violated: copy.deepcopy() found in tencent_maas_adapter.py")

        # Redline B: giant single-string tok.encode("\n".join(...)) must never return
        self.assertNotIn(
            'tok.encode("\\n".join(',
            tma_src,
            "Hot-path redline violated: giant single-string tok.encode('\\n'.join(...)) found",
        )

        # Redline C: _estimate_extra_overhead_chars must not allocate via json.dumps(tools)
        for node in tma_tree.body:
            if isinstance(node, ast.FunctionDef) and node.name == "_estimate_extra_overhead_chars":
                for sub in ast.walk(node):
                    if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Attribute) and sub.func.attr == "dumps":
                        self.fail("Hot-path redline violated: json.dumps() found in _estimate_extra_overhead_chars")

        # Redline D: FJDModelRouterMiddleware must keep fast byte scanner and isolated body-read frame
        fmr_src = Path(inspect.getfile(fmr)).read_text(encoding="utf-8")
        self.assertIn("_try_fast_rewrite_top_level_model", fmr_src)
        self.assertIn("_read_and_rewrite_body", fmr_src)
        fmr_tree = ast.parse(fmr_src)
        for node in fmr_tree.body:
            if isinstance(node, ast.ClassDef) and node.name == "FJDModelRouterMiddleware":
                for item in node.body:
                    if isinstance(item, ast.AsyncFunctionDef) and item.name == "__call__":
                        for sub in ast.walk(item):
                            if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Attribute) and sub.func.attr == "loads":
                                self.fail(
                                    "Hot-path redline violated: json.loads() directly inside FJDModelRouterMiddleware.__call__"
                                )

    # 2. 4 MB router latency, peak allocation & zero-pinned-buffer redline
    async def test_4mb_router_latency_memory_and_zero_pin_redline(self) -> None:
        from litellm.proxy import fjd_model_router as fmr

        msgs = _build_large_messages(target_bytes=3_800_000)
        routed_body = json.dumps(
            {"stream": True, "model": "deepseek-v4.1-flash", "messages": msgs},
            ensure_ascii=False,
        ).encode("utf-8")
        other_body = json.dumps(
            {"stream": True, "model": "gpt-6.3-astra", "messages": msgs + [{"role": "user", "content": "deepseek-v4.1-flash"}]},
            ensure_ascii=False,
        ).encode("utf-8")
        self.assertGreaterEqual(len(routed_body), 3_800_000)

        released_in_stream = False
        captured_len = 0

        async def _inner(scope, receive, send):
            nonlocal released_in_stream, captured_len
            req = await receive()
            captured_len = len(req.get("body", b""))
            if receive.__closure__:
                for cell in receive.__closure__:
                    val = cell.cell_contents
                    if isinstance(val, list) and len(val) == 1 and val[0] is None:
                        released_in_stream = True
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"ok", "more_body": False})

        mw = fmr.FJDModelRouterMiddleware(app=_inner)

        async def _call_mw(body: bytes) -> float:
            nonlocal released_in_stream
            released_in_stream = False
            sent = False

            async def _recv():
                nonlocal sent
                if not sent:
                    sent = True
                    return {"type": "http.request", "body": body, "more_body": False}
                return {"type": "http.disconnect"}

            async def _send(_m):
                pass

            scope = {
                "type": "http",
                "method": "POST",
                "path": "/v1/messages",
                "headers": [(b"content-length", str(len(body)).encode("ascii"))],
            }
            t0 = time.perf_counter()
            await mw(scope, _recv, _send)
            return (time.perf_counter() - t0) * 1000.0

        with patch.object(fmr.json, "loads", side_effect=AssertionError("4MB fast path must NOT call json.loads")):
            tracemalloc.start()
            try:
                ms_routed = await _call_mw(routed_body)
                _, peak_routed = tracemalloc.get_traced_memory()
            finally:
                tracemalloc.stop()
            self.assertTrue(released_in_stream, "Middleware pinned request buffer during stream!")
            self.assertGreater(captured_len, len(routed_body))
            # Redline: < 50ms latency (vs ~120ms json.loads+dumps) and < 15MB peak Python alloc (vs ~45MB)
            self.assertLess(ms_routed, 50.0, f"4MB routed fast-path too slow: {ms_routed:.2f}ms")
            self.assertLess(peak_routed / (1024 * 1024), 15.0, f"4MB routed peak alloc too high: {peak_routed/1e6:.1f}MB")

            tracemalloc.start()
            try:
                ms_other = await _call_mw(other_body)
                _, peak_other = tracemalloc.get_traced_memory()
            finally:
                tracemalloc.stop()
            self.assertTrue(released_in_stream)
            self.assertEqual(captured_len, len(other_body))
            self.assertLess(ms_other, 50.0, f"4MB passthrough too slow: {ms_other:.2f}ms")
            self.assertLess(peak_other / (1024 * 1024), 5.0, f"4MB passthrough peak alloc too high: {peak_other/1e6:.1f}MB")

    # 3. 3.2 MB Tencent MaaS adapter memory, latency, thread & kill-switch redline
    async def test_3mb_tencent_maas_adapter_memory_latency_and_killswitches(self) -> None:
        from litellm.proxy.hooks import tencent_maas_adapter as tma

        tma._CHUNK_TOKEN_CACHE.clear()
        tma._RECENT_TOKEN_ESTS.clear()

        msgs = _build_large_messages(target_bytes=3_200_000)
        tools = _build_large_tools(target_bytes=80_000)
        req = {
            "model": "deepseek-v4-flash-anthropic",
            "system": "You are a concise production assistant.",
            "tools": tools,
            "messages": msgs,
            "max_tokens": 64000,
        }

        # Redline A: _estimate_request_chars with 80KB tools must be fast & near-zero allocation
        tracemalloc.start()
        t0 = time.perf_counter()
        chars = tma._estimate_request_chars(req)
        chars_ms = (time.perf_counter() - t0) * 1000.0
        _, chars_peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        self.assertGreater(chars, 2_400_000)
        self.assertLess(chars_ms, 50.0, f"_estimate_request_chars too slow: {chars_ms:.2f}ms")
        self.assertLess(chars_peak / (1024 * 1024), 2.0, f"_estimate_request_chars alloc too high: {chars_peak/1e6:.2f}MB")

        # Redline B: copy-on-write sanitize_messages on 160 clean messages -> 0 copies & < 20ms
        t0 = time.perf_counter()
        san_msgs = tma.sanitize_messages(msgs)
        san_ms = (time.perf_counter() - t0) * 1000.0
        self.assertIs(san_msgs, msgs)
        self.assertLess(san_ms, 20.0, f"sanitize_messages COW too slow: {san_ms:.2f}ms")

        # Redline C: Independent env kill-switches work immediately without touching BPE
        with patch.dict(os.environ, {"TENCENT_MAAS_TOKENIZER_ENABLED": "false"}):
            t0 = time.perf_counter()
            est_off = tma._estimate_input_tokens(req, chars)
            off_ms = (time.perf_counter() - t0) * 1000.0
            self.assertEqual(est_off, chars // 3)
            self.assertLess(off_ms, 20.0, f"Kill-switch fallback too slow: {off_ms:.2f}ms")

        with patch.dict(os.environ, {"TENCENT_MAAS_DYNAMIC_HEADROOM_ENABLED": "false"}):
            clamped, _ = await tma._async_clamp_dynamic_output_headroom(dict(req), req)
            self.assertFalse(clamped)

        # Redline D: Real DeepSeek BPE tokenizer (runs in GitHub Actions CI & prod runtime container when opt-in)
        with patch.dict(os.environ, {"TOKENIZERS_PARALLELISM": "false", "TENCENT_MAAS_USE_LOCAL_TOKENIZER": "true"}):
            tok = tma._get_deepseek_tokenizer()
            if tok is None:
                self.skipTest("tokenizers package or deepseek_tokenizer.json unavailable in minimal env")

            gc.collect()
            threads_before = _os_thread_count()
            rss_before = _linux_vm_rss_mb()

            # D1. Cold giant pre-screen (safe_threshold well above actual ~700k-900k tokens)
            t0 = time.perf_counter()
            est_pre = tma._estimate_input_tokens(req, chars, safe_threshold=1_800_000)
            pre_ms = (time.perf_counter() - t0) * 1000.0
            rss_after_pre = _linux_vm_rss_mb()
            self.assertGreater(est_pre, 300_000)
            self.assertLess(pre_ms, 800.0, f"Cold pre-screen too slow: {pre_ms:.1f}ms (redline 800ms)")
            if rss_before is not None and rss_after_pre is not None:
                self.assertLess(
                    rss_after_pre - rss_before,
                    45.0,
                    f"Cold pre-screen RSS spike too high: +{rss_after_pre - rss_before:.1f}MB",
                )

            # D2. Turn 1 exact streaming micro-batches -> populates chunk LRU with minimal RSS delta
            est_t1 = tma._estimate_input_tokens(req, chars, safe_threshold=None)
            gc.collect()
            rss_after_t1 = _linux_vm_rss_mb()
            self.assertGreater(est_t1, 300_000)
            self.assertGreater(len(tma._CHUNK_TOKEN_CACHE), 50)
            self.assertLessEqual(len(tma._CHUNK_TOKEN_CACHE), tma._chunk_cache_max_entries())
            if rss_before is not None and rss_after_t1 is not None:
                # Old ws4 spiked +482 MB and permanently leaked +264 MB! Redline: < 80 MB.
                self.assertLess(
                    rss_after_t1 - rss_before,
                    80.0,
                    f"Turn1 streaming RSS delta too high: +{rss_after_t1 - rss_before:.1f}MB (redline 80MB)",
                )

            # D3. Turn 2 multi-turn warm (+1 new message) -> must hit LRU cache (< 250ms, < 15MB RSS)
            req2 = dict(req, messages=msgs + [{"role": "user", "content": "请总结并给出最终结论"}])
            chars2 = tma._estimate_request_chars(req2)
            t0 = time.perf_counter()
            est_t2 = tma._estimate_input_tokens(req2, chars2, safe_threshold=None)
            t2_ms = (time.perf_counter() - t0) * 1000.0
            gc.collect()
            rss_after_t2 = _linux_vm_rss_mb()
            self.assertGreater(est_t2, est_t1)
            self.assertLess(t2_ms, 250.0, f"Turn2 warm LRU too slow: {t2_ms:.2f}ms (old ws4 was 3567ms)")
            if rss_after_t1 is not None and rss_after_t2 is not None:
                self.assertLess(
                    rss_after_t2 - rss_after_t1,
                    15.0,
                    f"Turn2 warm RSS growth too high: +{rss_after_t2 - rss_after_t1:.1f}MB",
                )

            # D4. No unbounded OS thread spawning (catches accidental Rust Rayon thread explosion)
            threads_after = _os_thread_count()
            self.assertLessEqual(
                threads_after - threads_before,
                2,
                f"Unexpected OS thread spike: {threads_before} -> {threads_after}",
            )

    # 4. Prometheus observability metrics verification (low-cardinality + valid exposition text)
    def test_fjd_patch_prometheus_metrics_exposed_and_low_cardinality(self) -> None:
        try:
            from prometheus_client import generate_latest
        except ImportError:
            self.skipTest("prometheus_client not installed in minimal env")

        from litellm.proxy import fjd_patch_metrics as fpm

        fpm.observe_patch_duration("fjd_model_router", "rewrite_fast", 0.0012)
        fpm.inc_patch_event("fjd_model_router", "fast_rewrite")
        fpm.observe_patch_duration("tencent_maas_adapter", "tokenizer_exact", 0.018)
        fpm.inc_patch_event("tencent_maas_adapter", "tok_cache_hit", 10)
        fpm.set_tokenizer_cache_entries(42)
        fpm.set_iolog_queue_pending(0)

        text = generate_latest().decode("utf-8", errors="replace")
        self.assertIn("fjd_patch_duration_seconds_bucket", text)
        self.assertIn('patch="fjd_model_router"', text)
        self.assertIn('stage="rewrite_fast"', text)
        self.assertIn("fjd_patch_events_total", text)
        self.assertIn('event="tok_cache_hit"', text)
        self.assertIn("fjd_tokenizer_cache_entries 42.0", text)
        self.assertIn("fjd_iolog_queue_pending 0.0", text)

        # Guardrail: metrics must never leak high-cardinality labels
        for forbidden_label in ("user_id=", "request_id=", "api_key=", "model_id="):
            for line in text.splitlines():
                if line.startswith("fjd_"):
                    self.assertNotIn(forbidden_label, line)


if __name__ == "__main__":
    unittest.main()
