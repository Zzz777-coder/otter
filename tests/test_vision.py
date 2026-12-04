"""2026-12-04 多模态(vision)离线单元测试:全部 fake/本地文件,不发真实请求。

覆盖:消息协议 wire 化(两个 adapter)、图片加载与缩图、data URL 解析、
token 估算口径、摘要渲染的图片标记、压缩降级(保留最近 N 张 + 转述替换)、
vision 关闭入口提示、持久化 round-trip(store / 长线任务位点)。
"""

from __future__ import annotations

import asyncio
import json

import pytest

from otter.context.estimator import estimate_messages_tokens
from otter.context.summarizer import RollingSummarizer
from otter.loop import AgentLoop, SummaryState
from otter.longtask import _dump_messages, _load_messages
from otter.models.anthropic import to_wire_messages as anth_wire
from otter.models.openai_compat import _to_wire_messages as oai_wire
from otter.models.types import Message, ModelResponse
from otter.tools.base import ToolRegistry
from otter.vision import load_image_data_url, parse_data_url

_PNG_1PX = ("data:image/png;base64,"
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")

from tests.test_loop import FakeStore


class VisionFakeAdapter:
    """按脚本回放并捕获完整请求(含 images 字段)的假 adapter。"""

    def __init__(self, script: list[ModelResponse]) -> None:
        self.script = list(script)
        self.requests: list[list[Message]] = []

    async def complete_stream(self, messages, tools=None, on_text_delta=None):
        self.requests.append(list(messages))
        resp = self.script.pop(0) if self.script else ModelResponse(content="ok")
        if on_text_delta and resp.content:
            on_text_delta(resp.content)
        return resp


# ── wire 层:消息协议多模态化 ────────────────────────────────────────


def test_wire_user_images_become_parts():
    """user 带图 → OpenAI 兼容 content 部件数组;纯文本消息保持字符串不变。"""
    m = Message(role="user", content="这张图是什么", images=[_PNG_1PX])
    wire = oai_wire([m])
    assert wire[0]["role"] == "user"
    parts = wire[0]["content"]
    assert isinstance(parts, list) and parts[0] == {"type": "text", "text": "这张图是什么"}
    assert parts[1] == {"type": "image_url", "image_url": {"url": _PNG_1PX}}
    # 纯文本消息:逐字节保持旧形态(不破坏前缀缓存与既有请求)
    plain = oai_wire([Message(role="user", content="你好"), Message(role="assistant", content="在")])
    assert plain[0]["content"] == "你好" and plain[1]["content"] == "在"


def test_wire_anthropic_image_blocks():
    """user 带图 → Anthropic [text, image(base64 source)] 块;非法 data URL 被跳过。"""
    m = Message(role="user", content="看图", images=[_PNG_1PX, "https://example.com/x.png"])
    system, wire = anth_wire([m])
    assert system == ""
    blocks = wire[0]["content"]
    assert blocks[0] == {"type": "text", "text": "看图"}
    assert blocks[1]["type"] == "image"
    assert blocks[1]["source"]["type"] == "base64"
    assert blocks[1]["source"]["media_type"] == "image/png"
    assert len(blocks) == 2  # 非法 URL(非 data:)不产生块,也不阻断请求


def test_parse_data_url():
    media, payload = parse_data_url(_PNG_1PX)
    assert media == "image/png" and payload.startswith("iVBOR")
    assert parse_data_url("data:image/png;base64,!!!不合法!!!") is None
    assert parse_data_url("https://x/y.png") is None


# ── 图片加载与缩图 ──────────────────────────────────────────────────


def test_load_image_resizes_oversize():
    """超过长边上限的图等比缩到 1568 并转 JPEG;小图原样直发不重编码。"""
    from PIL import Image

    big = Image.new("RGB", (3000, 1500), color=(10, 200, 30))
    small = Image.new("RGB", (400, 300), color=(10, 200, 30))
    import tempfile
    from pathlib import Path

    with tempfile.TemporaryDirectory() as td:
        p_big, p_small = Path(td) / "big.png", Path(td) / "small.png"
        big.save(p_big)
        small.save(p_small)
        url, note = load_image_data_url(p_big)
        assert url.startswith("data:image/jpeg;base64,") and "已缩图 3000x1500" in note
        with Image.open(__import__("io").BytesIO(__import__("base64").b64decode(
                url.split(",", 1)[1]))) as im:
            assert max(im.size) == 1568 and im.size[1] == 784  # 等比:3000:1500 = 1568:784
        url2, note2 = load_image_data_url(p_small)
        assert url2.startswith("data:image/png;base64,") and "原样发送(400x300)" in note2


def test_load_image_rejects_bad_inputs():
    with pytest.raises(FileNotFoundError):
        load_image_data_url("/nonexistent/xx.png")
    with pytest.raises(ValueError):
        load_image_data_url("tests/eval_data/../../pyproject.toml")  # 非图片扩展名


# ── 估算与摘要渲染口径 ──────────────────────────────────────────────


def test_estimator_counts_images():
    """图片按 800 token/张计入估算——挂图会话必须能触发滚动压缩。"""
    with_img = estimate_messages_tokens([Message(role="user", content="看图", images=[_PNG_1PX] * 3)])
    without = estimate_messages_tokens([Message(role="user", content="看图")])
    assert with_img - without == 3 * 800


def test_summarizer_renders_image_marker():
    """带图消息进摘要请求时带 [图片×N] 标记(摘要只收文本,不静默丢图)。"""
    adapter = VisionFakeAdapter([ModelResponse(content=json.dumps({
        "current_objective": "看图任务", "important_facts": ["图已处理"]}, ensure_ascii=False))])
    s = RollingSummarizer(adapter)
    # 待压缩文本足够长,过"摘要必须比原文短"硬校验(过短会放弃压缩返回 None)
    long_text = "用户正在分析一组测试截图并逐张提问。" * 30
    msgs = [Message(role="user", content=long_text, images=[_PNG_1PX, _PNG_1PX])]
    summary, _ = asyncio.run(s.summarize(msgs, None))
    assert summary is not None
    sent_text = adapter.requests[0][0].content
    assert "[图片×2]" in sent_text


# ── 压缩降级:老图转文字,最近 N 张保留 ─────────────────────────────


def _downgrade_loop(script, keep_images=2):
    adapter = VisionFakeAdapter(script)
    return AgentLoop(adapter, ToolRegistry(), FakeStore(),
                     keep_images=keep_images), adapter


def test_downgrade_replaces_old_images_with_description():
    """3 条带图消息、keep=2 → 最老 1 张被转述替换(content 带 [图片:…],images 清空),
    最近 2 张原图保留;转述请求携带原图。"""
    resp = ModelResponse(content="一个绿色像素的测试图")
    loop, adapter = _downgrade_loop([resp])
    msgs = [Message(role="user", content=f"问题{i}", images=[_PNG_1PX]) for i in range(3)]
    usage = asyncio.run(loop._downgrade_old_images(msgs, SummaryState()))
    assert msgs[0].images == [] and "[图片:一个绿色像素的测试图]" in msgs[0].content
    assert msgs[1].images == [_PNG_1PX] and msgs[2].images == [_PNG_1PX]  # 最近两张不动
    assert "[图片" not in (msgs[1].content or "")
    # 转述请求:DESCRIBE_PROMPT + 单图附件
    req = adapter.requests[0][-1]
    assert req.images == [_PNG_1PX] and "描述" in (req.content or "")
    assert usage is None  # fake usage 全 None:按"无可记账"返回,不污染压缩账本


def test_downgrade_noop_when_within_quota():
    """图片总数 ≤ 保留额度:不降级、不调模型。"""
    loop, adapter = _downgrade_loop([])
    msgs = [Message(role="user", content="问", images=[_PNG_1PX]) for _ in range(2)]
    usage = asyncio.run(loop._downgrade_old_images(msgs, SummaryState()))
    assert usage is None and adapter.requests == []
    assert all(m.images == [_PNG_1PX] for m in msgs)


def test_downgrade_failure_leaves_placeholder():
    """转述抛异常:以省略占位符兜底降级(控制 token 优先,不阻断压缩)。"""
    class BoomAdapter(VisionFakeAdapter):
        async def complete_stream(self, messages, tools=None, on_text_delta=None):
            self.requests.append(list(messages))
            raise RuntimeError("厂商 500")

    adapter = BoomAdapter([])
    loop = AgentLoop(adapter, ToolRegistry(), FakeStore(), keep_images=1)
    msgs = [Message(role="user", content="问", images=[_PNG_1PX]) for _ in range(2)]
    asyncio.run(loop._downgrade_old_images(msgs, SummaryState()))
    assert msgs[0].images == [] and "[图片:(转述失败,原图已省略)]" in msgs[0].content
    assert msgs[1].images == [_PNG_1PX]


def test_downgrade_respects_covered_waterline():
    """已被摘要覆盖(covered 之前)的消息不再降级——它们本就不进请求视图。"""
    loop, adapter = _downgrade_loop([])
    msgs = [Message(role="user", content="旧", images=[_PNG_1PX]),
            Message(role="user", content="新", images=[_PNG_1PX])]
    state = SummaryState(covered=1)
    asyncio.run(loop._downgrade_old_images(msgs, state))
    assert msgs[0].images == [_PNG_1PX] and adapter.requests == []


# ── vision 关闭的入口降级提示 ───────────────────────────────────────


def test_run_vision_disabled_returns_tip_not_error():
    """OTTER_VISION=0 且带图:入口直接返回明确提示,不发出任何模型请求。"""
    from tests.test_loop import EchoTool

    adapter = VisionFakeAdapter([ModelResponse(content="不应被调用")])
    store = FakeStore()
    registry = ToolRegistry()
    registry.register(EchoTool())
    loop = AgentLoop(adapter, registry, store, vision_enabled=False)
    result = asyncio.run(loop.run([], Message(role="user", content="看图", images=[_PNG_1PX]), 1))
    assert result.ok is False and "OTTER_VISION=0" in result.final_text
    assert adapter.requests == []  # 未发请求:提示而非报错


# ── 持久化 round-trip ───────────────────────────────────────────────


def test_store_images_roundtrip(tmp_path):
    """messages 表 images 列:写入→按 run/按会话读取均还原;无图消息为空列表。"""
    from otter.store import Store

    async def main():
        store = Store(db_path=tmp_path / "t.db")
        await store.open()
        await store.new_conversation("c")
        await store.append_message(
            Message(role="user", content="带图", images=[_PNG_1PX]), 1, 1, conversation_id=1)
        await store.append_message(Message(role="assistant", content="好的"), 2, 1, conversation_id=1)
        by_run = await store.load_run_messages(1)
        by_conv = await store.load_conversation_messages(1)
        assert by_run[0].images == [_PNG_1PX] and by_run[1].images == []
        assert by_conv[0].images == [_PNG_1PX]
        await store.close()

    asyncio.run(main())


def test_longtask_dump_load_images_roundtrip():
    """长线任务位点:带图消息 dump→load 不丢图;无图消息无 images 键(旧位点兼容)。"""
    msgs = [Message(role="user", content="看图", images=[_PNG_1PX]),
            Message(role="assistant", content="完成")]
    rows = _dump_messages(msgs)
    assert rows[0]["images"] == [_PNG_1PX] and "images" not in rows[1]
    back = _load_messages(json.loads(json.dumps(rows)))
    assert back[0].images == [_PNG_1PX] and back[1].images == []


def test_openai_wire_bad_request_translation():
    """厂商对图片输入返回 400 时,adapter 转译为可操作提示(而非裸抛原始报文)。"""
    import openai

    from otter.models.openai_compat import OpenAICompatAdapter

    adapter = OpenAICompatAdapter("https://api.example.com/v1", "k", "m1")
    original = openai.BadRequestError(
        message="Error code: 400 - model does not support image input",
        response=__import__("httpx").Response(400, request=__import__("httpx").Request("POST", "https://api.example.com/v1/chat/completions")),
        body=None,
    )

    async def boom(**kwargs):
        raise original

    adapter._client.chat.completions.create = boom
    with pytest.raises(RuntimeError) as exc_info:
        asyncio.run(adapter.complete_stream([Message(role="user", content="看", images=[_PNG_1PX])]))
    assert "不支持图片输入" in str(exc_info.value)
