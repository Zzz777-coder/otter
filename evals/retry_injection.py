"""模型网关故障注入验证(2026-11-28 新增):真实网络栈 + 真实 SDK 的端到端重试验证。

背景:tests/test_model_retry.py 用脚本化假 adapter 离线验证重试逻辑正确;本脚本再
往前一步——起一个本地 OpenAI 兼容故障端点(标准库线程 HTTP 服务,按脚本序列返回
429/500/200-SSE),让 RetryingAdapter + OpenAICompatAdapter + AsyncOpenAI SDK 走
完整真实网络路径,验证瞬态故障注入下的自动恢复与耗尽语义,产出可引用的验证数字
(与长线任务 kill -9 注入验证同一纪律:逻辑测试之外要有真机级证据)。

场景:
  S1 持续抖动恢复:每次调用前 2 次 429,第 3 次 200 —— 验证任务照常完成
  S2 端点宕机耗尽:连续 4 次 500 —— 验证 ModelRetryExhausted(attempts=4)语义
  S3 混合瞬态恢复:429 → 500 → 200 —— 验证两类瞬态错误叠加后一次成功

用法:.venv/bin/python evals/retry_injection.py
报告:evals/retry-injection-report.md
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from otter.models import build_adapter  # noqa: E402
from otter.models.retry import ModelRetryExhausted  # noqa: E402
from otter.models.types import Message  # noqa: E402


# ---------------- 故障端点(标准库线程 HTTP 服务,SSE 一次性带 Content-Length) ----------------

class FaultScript:
    """全局故障脚本:按调用次序弹出一个动作("429"/"500"/"ok"),线程安全。"""

    def __init__(self) -> None:
        self.queue: list[str] = []
        self.lock = threading.Lock()
        self.fired = {"429": 0, "500": 0, "ok": 0}

    def load(self, actions: list[str]) -> None:
        with self.lock:
            self.queue = list(actions)

    def next(self) -> str:
        with self.lock:
            action = self.queue.pop(0) if self.queue else "ok"
            self.fired[action] += 1
            return action


SCRIPT = FaultScript()


def _sse_body(text: str) -> bytes:
    """拼一条完整 chat.completions 流式响应(几个 delta + usage 帧 + [DONE])。"""
    def frame(obj: dict) -> bytes:
        return f"data: {json.dumps(obj, ensure_ascii=False)}\n\n".encode()

    parts = []
    for piece in (text[:2], text[2:]):
        parts.append(frame({
            "id": "chatcmpl-fault", "object": "chat.completion.chunk",
            "created": 0, "model": "fault-model",
            "choices": [{"index": 0, "delta": {"content": piece}, "finish_reason": None}],
        }))
    parts.append(frame({
        "id": "chatcmpl-fault", "object": "chat.completion.chunk",
        "created": 0, "model": "fault-model", "choices": [],
        "usage": {"prompt_tokens": 12, "completion_tokens": 5},
    }))
    parts.append(b"data: [DONE]\n\n")
    return b"".join(parts)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"  # keep-alive:SDK 的 httpx 连接池会复用连接

    def log_message(self, *args):  # 静默访问日志,输出交给脚本自己汇总
        pass

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(length)  # 消费请求体,保证 keep-alive 下一请求解析正确
        action = SCRIPT.next()
        if action == "ok":
            body = _sse_body("故障注入下的正常回复")
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
        else:
            code = int(action)
            body = json.dumps({"error": {"message": f"injected {action}",
                                         "type": "server_error", "code": code}}).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def start_fault_endpoint() -> tuple[ThreadingHTTPServer, threading.Thread]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


# ---------------- 场景执行 ----------------

async def run_scenario(name: str, actions: list[str]):
    """装填故障脚本 → 用工厂 adapter 真打本地端点 → 收集结果与 retry_stats。"""
    SCRIPT.load(actions)
    adapter = build_adapter("http://127.0.0.1:{}/v1".format(PORT), "sk-inject", "fault-model")
    t0 = time.monotonic()
    outcome = {}
    try:
        resp = await adapter.complete_stream([Message(role="user", content="ping")])
        outcome["result"] = f"成功恢复,回复:{resp.content}(usage 已回报)"
    except ModelRetryExhausted as exc:
        outcome["result"] = f"按预期耗尽:attempts={exc.attempts},原因:{str(exc.last_error)[:60]}"
    finally:
        outcome["elapsed_s"] = round(time.monotonic() - t0, 1)
        outcome["retry_stats"] = dict(adapter.retry_stats)
        await adapter.close()
    return name, actions, outcome


async def main() -> None:
    scenarios = [
        ("S1 持续抖动恢复", ["429", "429", "ok"]),
        ("S2 端点宕机耗尽", ["500", "500", "500", "500"]),
        ("S3 混合瞬态恢复", ["429", "500", "ok"]),
    ]
    results = [await run_scenario(n, a) for n, a in scenarios]

    print("=" * 62)
    for name, actions, o in results:
        print(f"{name} 注入序列:{'→'.join(actions)}")
        print(f"  结果:{o['result']}")
        print(f"  重试计数:{o['retry_stats'].get('total_retries')},"
              f"最近错误:{str(o['retry_stats'].get('last_error'))[:70]}")
        print(f"  耗时:{o['elapsed_s']}s(含真实退避等待)")
        print("-" * 62)
    fired = SCRIPT.fired
    print(f"端点累计注入:429×{fired['429']} 500×{fired['500']} 正常×{fired['ok']}")


if __name__ == "__main__":
    _server, _thread = start_fault_endpoint()
    PORT = _server.server_address[1]
    try:
        asyncio.run(main())
    finally:
        _server.shutdown()
