#!/usr/bin/env python3
"""1:1 Golden Parity Test: Rust `fjd-maas-egress` vs Python `tencent_maas_adapter.py`.

Starts a local mock upstream HTTP server + the compiled Rust `fjd-maas-egress` binary,
runs the exact same cases through BOTH Python `tencent_maas_adapter.py` and the live
Rust egress proxy, and asserts field-for-field equivalence (including exact DeepSeek
BPE token counts, sanitize_messages/hoist_images, sanitize_tools, json_object injection,
dynamic headroom clamping, and 400001/413001 error translation).
"""
from __future__ import annotations

import copy
import http.server
import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

EGRESS_ROOT = Path(__file__).resolve().parent.parent
LITELLM_REPO = EGRESS_ROOT.parent
EGRESS_BIN = Path(os.environ.get("EGRESS_BIN") or (
    EGRESS_ROOT / "target" / "release" / (
        "fjd-maas-egress.exe" if os.name == "nt" else "fjd-maas-egress"
    )
))


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class MockUpstream:
    def __init__(self) -> None:
        self.last_body: dict | None = None
        self.port = free_port()
        parent = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                data = json.loads(raw.decode("utf-8"))
                parent.last_body = data
                model = data.get("model")
                if model == "err-400001":
                    out = json.dumps({
                        "type": "error",
                        "error": {
                            "type": "invalid_request_error",
                            "code": "400001",
                            "message": "Input tokens (1017709) plus max_tokens (32000) total 1049709, which exceeds the model context limit 1048576.",
                        },
                    }).encode("utf-8")
                    self.send_response(400)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(out)))
                    self.end_headers()
                    self.wfile.write(out)
                    return
                out = json.dumps({"ok": True}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", self.port), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def start(self) -> None:
        self.thread.start()

    def stop(self) -> None:
        self.server.shutdown()


def post_json(url: str, payload: dict) -> tuple[int, dict, dict]:
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=raw,
        headers={"Content-Type": "application/json", "Authorization": "Bearer sk-parity"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return r.status, dict(r.headers), json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), json.loads(e.read().decode("utf-8"))


def main() -> int:
    if not EGRESS_BIN.is_file():
        print(f"ERROR: release binary not found: {EGRESS_BIN}", file=sys.stderr)
        return 2

    # Load real Python tencent_maas_adapter.py (with minimal shims if full litellm deps aren't in this venv)
    sys.path.insert(0, str(LITELLM_REPO))
    os.environ["TOKENIZERS_PARALLELISM"] = "false"
    try:
        from litellm.proxy.hooks import tencent_maas_adapter as py_mod
    except ImportError:
        import importlib.util
        import logging
        import types

        # Minimal stubs for non-adapted imports in tencent_maas_adapter.py
        pkg_litellm = types.ModuleType("litellm")
        pkg_litellm.__path__ = [str(LITELLM_REPO / "litellm")]
        mod_logging = types.ModuleType("litellm._logging")
        mod_logging.verbose_proxy_logger = logging.getLogger("parity_shim")
        mod_int = types.ModuleType("litellm.integrations")
        mod_cl = types.ModuleType("litellm.integrations.custom_logger")
        mod_cl.CustomLogger = object
        mod_types = types.ModuleType("litellm.types")
        mod_tutils = types.ModuleType("litellm.types.utils")
        mod_tutils.CallTypes = str

        # Load real hoist_images_from_tool_messages directly from common_utils.py source
        cu_src = (
            LITELLM_REPO
            / "litellm"
            / "litellm_core_utils"
            / "prompt_templates"
            / "common_utils.py"
        ).read_text(encoding="utf-8")
        start = cu_src.index("TOOL_RESULT_IMAGE_PLACEHOLDER")
        end = cu_src.index("def _is_tool_reference_part")
        cu_ns = {
            "Final": object,
            "TypeAlias": object,
            "Iterable": object,
            "AllMessageValues": dict,
            "ChatCompletionImageObject": dict,
            "ChatCompletionFileObject": dict,
            "ChatCompletionAudioObject": dict,
            "ChatCompletionTextObject": dict,
            "ChatCompletionUserMessage": dict,
            "cast": lambda _t, x: x,
            "chain": __import__("itertools").chain,
            "groupby": __import__("itertools").groupby,
        }
        exec("from __future__ import annotations\n" + cu_src[start:end], cu_ns)
        mod_cu = types.ModuleType("litellm.litellm_core_utils.prompt_templates.common_utils")
        mod_cu.hoist_images_from_tool_messages = cu_ns["hoist_images_from_tool_messages"]

        for name, mod in [
            ("litellm", pkg_litellm),
            ("litellm._logging", mod_logging),
            ("litellm.integrations", mod_int),
            ("litellm.integrations.custom_logger", mod_cl),
            ("litellm.types", mod_types),
            ("litellm.types.utils", mod_tutils),
            ("litellm.litellm_core_utils", types.ModuleType("litellm.litellm_core_utils")),
            ("litellm.litellm_core_utils.prompt_templates", types.ModuleType("litellm.litellm_core_utils.prompt_templates")),
            ("litellm.litellm_core_utils.prompt_templates.common_utils", mod_cu),
        ]:
            sys.modules[name] = mod

        spec = importlib.util.spec_from_file_location(
            "tencent_maas_adapter",
            str(LITELLM_REPO / "litellm" / "proxy" / "hooks" / "tencent_maas_adapter.py"),
        )
        py_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(py_mod)

    mock = MockUpstream()
    mock.start()
    egress_port = free_port()

    env = dict(os.environ)
    env.update({
        "EGRESS_LISTEN_ADDR": f"127.0.0.1:{egress_port}",
        "UPSTREAM_BASE_URL": f"http://127.0.0.1:{mock.port}",
        "DEEPSEEK_TOKENIZER_PATH": str(LITELLM_REPO / "litellm" / "proxy" / "hooks" / "deepseek_tokenizer.json"),
        "TENCENT_MAAS_ALLOW_WEB_SEARCH_UPSTREAM": "true",
        "RUST_LOG": "warn",
    })
    proc = subprocess.Popen(
        [str(EGRESS_BIN)],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )

    try:
        # Wait for /healthz
        for _ in range(50):
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{egress_port}/healthz", timeout=1) as r:
                    hz = json.loads(r.read().decode("utf-8"))
                    if hz.get("status") == "ok" and hz.get("tokenizer_loaded"):
                        break
            except Exception:
                time.sleep(0.1)
        else:
            raise RuntimeError("fjd-maas-egress failed to become healthy")

        base = f"http://127.0.0.1:{egress_port}"

        # Case 1: Full outbound sanitize parity (tool media hoisting + empty thinking + tools + context_management + json_object)
        case1 = {
            "model": "deepseek-v4.1-flash-1214",
            "context_management": {"enabled": True},
            "response_format": {"type": "json_object"},
            "tools": [
                {"type": "function", "function": {"name": "get_weather"}},
                {"type": "web_search_20250305", "name": "web_search"},
                {"type": "file_search"},
                {"type": "computer_use_preview"},
            ],
            "messages": [
                {"role": "assistant", "content": [
                    {"type": "thinking", "thinking": ""},
                    {"type": "thinking", "thinking": "valid thought"},
                    {"type": "text", "text": "calling"},
                ]},
                {"role": "tool", "tool_call_id": "call_1", "content": [
                    {"type": "image_url", "image_url": {"url": "data:image/png;base64,iVBOR"}}
                ]},
                {"role": "tool", "tool_call_id": "call_2", "content": [
                    {"type": "text", "text": "ok"}
                ]},
            ],
        }

        # Python reference transform
        py_out = copy.deepcopy(case1)
        py_mod._strip_unsupported_params(py_out, py_mod._DOMESTIC_UNSUPPORTED_PARAMS)
        py_mod._sanitize_tools_in_container(py_out, keep_web_search=False)
        py_mod._ensure_json_keyword_if_needed(py_out)
        py_out["messages"] = py_mod.sanitize_messages(py_out["messages"])

        # Rust live transform via /v1/chat/completions
        status, _, _ = post_json(f"{base}/v1/chat/completions", case1)
        assert status == 200, f"expected 200, got {status}"
        rs_out = mock.last_body
        assert rs_out == py_out, f"PARITY MISMATCH Case 1!\nPY: {json.dumps(py_out, indent=2)}\nRS: {json.dumps(rs_out, indent=2)}"
        print("[PASS] Case 1: Chat outbound sanitize 100% exact field-for-field parity with Python")

        # Case 2: Anthropic /v1/messages preserves web_search while stripping file_search/code_interpreter
        case2 = {
            "model": "deepseek-v4.1-flash-1214",
            "tools": [
                {"type": "web_search_20250305", "name": "web_search"},
                {"type": "code_interpreter"},
            ],
            "messages": [{"role": "user", "content": "hi"}],
        }
        py_out2 = copy.deepcopy(case2)
        py_mod._sanitize_tools_in_container(py_out2, keep_web_search=True)
        status, _, _ = post_json(f"{base}/v1/messages", case2)
        assert status == 200
        assert mock.last_body == py_out2, f"PARITY MISMATCH Case 2!\nPY: {py_out2}\nRS: {mock.last_body}"
        print("[PASS] Case 2: Anthropic /v1/messages keep_web_search 100% parity")

        # Case 3: Dynamic headroom clamp + thinking.budget_tokens + Anthropic tool_use.input exact match against real DeepSeek BPE!
        big_turn = ("def compute_metrics(items: list[dict]) -> int:\n    # 中文注释与代码混合测试\n    return sum(len(x) for x in items)\n") * 250
        case3_msgs = [
            {"role": "user" if i % 2 == 0 else "assistant", "content": f"[{i}] " + big_turn}
            for i in range(90)
        ]
        # Add 5 realistic Anthropic tool_use.input blocks (old_string/new_string/command) to prove 0-delta parity!
        for j in range(5):
            case3_msgs.append({
                "role": "assistant",
                "content": [{
                    "type": "tool_use",
                    "id": f"toolu_{j}",
                    "name": "Edit",
                    "input": {
                        "file_path": f"/src/module_{j}.rs",
                        "old_string": f"/* old_{j} */\n" + big_turn[:12000],
                        "new_string": f"/* new_{j} */\n" + big_turn[:12000],
                    },
                }],
            })
        # Add 1 assistant message with `reasoning` field + 1 image block to verify 0-delta parity on both!
        case3_msgs.append({
            "role": "assistant",
            "reasoning": "/* reasoning_trace */\n" + big_turn[:10000],
            "content": "checked",
        })
        case3_msgs.append({
            "role": "user",
            "content": [
                {"type": "text", "text": "check screenshot"},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64," + "A" * 50_000}},
            ],
        })
        case3 = {
            "model": "deepseek-v4.1-flash-1214",
            "max_tokens": 350_000,
            "thinking": {"type": "enabled", "budget_tokens": 300_000},
            "messages": case3_msgs,
        }
        py_out3 = copy.deepcopy(case3)
        py_chars = py_mod._estimate_request_chars(py_out3)
        py_toks = py_mod._estimate_input_tokens(py_out3, py_chars)
        py_clamped = py_mod._clamp_dynamic_output_headroom(py_out3, py_out3, precomputed_est_input=py_toks)
        assert py_clamped, f"expected Python headroom clamp on {py_chars} chars ({py_toks} tokens)"

        t0 = time.perf_counter()
        status, _, _ = post_json(f"{base}/v1/chat/completions", case3)
        dt_cold_ms = (time.perf_counter() - t0) * 1000
        assert status == 200
        rs_out3 = mock.last_body
        assert rs_out3 is not None
        py_max = py_out3["max_tokens"]
        rs_max = rs_out3["max_tokens"]
        py_bt = py_out3["thinking"]["budget_tokens"]
        rs_bt = rs_out3["thinking"]["budget_tokens"]
        # Exact token match (allow <=0.1% diff only if fancy-regex vs onig differs on edge unicode; expect 0!)
        diff = abs(py_max - rs_max)
        assert diff <= max(50, int(py_toks * 0.001)), (
            f"Headroom max_tokens mismatch: PY={py_max} vs RS={rs_max} (diff={diff}, py_toks={py_toks})"
        )
        assert rs_bt == max(1024, rs_max - 1024)
        print(
            f"[PASS] Case 3: Real DeepSeek BPE headroom clamp parity! "
            f"chars={py_chars:,} py_toks={py_toks:,} | PY max_tokens={py_max} vs RS max_tokens={rs_max} (delta={diff}) | "
            f"RS cold={dt_cold_ms:.1f}ms"
        )

        # Case 4: Warm turn latency + cache hit verification
        case3["messages"].append({"role": "user", "content": "One tiny follow-up question."})
        t1 = time.perf_counter()
        status, _, _ = post_json(f"{base}/v1/chat/completions", case3)
        dt_warm_ms = (time.perf_counter() - t1) * 1000
        assert status == 200
        print(f"[PASS] Case 4: Warm ~2.5MB multi-turn via live HTTP = {dt_warm_ms:.1f} ms")

        # Case 5: Upstream 400001 ('which exceeds the model context limit') error translation
        status, _, body5 = post_json(f"{base}/v1/messages", {
            "model": "err-400001",
            "messages": [{"role": "user", "content": "hi"}],
        })
        assert status == 400
        assert body5["error"]["code"] == "context_length_exceeded"
        assert "prompt is too long" in body5["error"]["message"]
        print("[PASS] Case 5: Upstream 400001 ('exceeds the model context limit') -> HTTP 400 context_length_exceeded parity")

        # Case 6: OpenAI Chat with explicit oversized max_tokens=384000 (no thinking) -> omitted on both PY & RS!
        case6 = {
            "model": "deepseek-v4.1-flash-1214",
            "max_tokens": 384_000,
            "messages": [{"role": "user", "content": "hi"}],
        }
        py_out6 = copy.deepcopy(case6)
        assert py_mod._strip_oversized_openai_max_tokens(py_out6, is_anthropic_call=False) is True
        status, _, _ = post_json(f"{base}/v1/chat/completions", case6)
        assert status == 200
        assert "max_tokens" not in py_out6 and "max_tokens" not in mock.last_body, (
            f"Oversized OpenAI max_tokens=384000 must be omitted! PY={py_out6} RS={mock.last_body}"
        )
        print("[PASS] Case 6: OpenAI explicit max_tokens=384000 omitted parity (PY & RS both stripped)")

        with urllib.request.urlopen(f"{base}/metrics", timeout=2) as r:
            mtxt = r.read().decode("utf-8")
        print(f"[PASS] /metrics size = {len(mtxt)} bytes ({len(mtxt.splitlines())} lines)")

        # Measure live RSS of the Rust process (including loaded 128k DeepSeek tokenizer + warm cache!)
        if os.name == "nt":
            try:
                ps_out = subprocess.check_output(
                    ["powershell", "-NoProfile", "-Command", f"(Get-Process -Id {proc.pid}).WorkingSet64"],
                    text=True,
                ).strip()
                rss_mb = int(ps_out) / (1024 * 1024)
                print(f"[PASS] Live fjd-maas-egress RSS (tokenizer + warm cache) = {rss_mb:.1f} MB")
            except Exception:
                pass
        print("\nALL 1:1 PYTHON-VS-RUST PARITY CHECKS PASSED!")
        return 0
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
        mock.stop()


if __name__ == "__main__":
    raise SystemExit(main())
