"""OpenAI 兼容 adapter(DeepSeek / OpenAI / Qwen / Ollama 同一协议)。

adapter 设计思想:
内部类型 ↔ 厂商 wire 格式的转换全部收敛在此层;loop 只见 complete_stream。
流式工具调用的增量聚合(fragment 按 index 拼接 arguments JSON)是本层的关键细节。
"""

from __future__ import annotations

import json
from typing import Any, Awaitable, Callable

from openai import AsyncOpenAI

from otter.models.types import Message, ModelResponse, ModelUsage, ToolCall, ToolDefinition

# 流式回调:每个文本增量片段回调一次(REPL 直接打屏)
TextDeltaCallback = Callable[[str], None]


def _to_wire_messages(messages: list[Message]) -> list[dict[str, Any]]:
    """内部 Message 列表 → OpenAI chat.completions 的 messages 参数。"""
    wire: list[dict[str, Any]] = []
    for m in messages:
        if m.role == "assistant":
            item: dict[str, Any] = {"role": "assistant", "content": m.content or ""}
            if m.tool_calls:
                item["tool_calls"] = [
                    {
                        "id": t.id,
                        "type": "function",
                        "function": {
                            "name": t.name,
                            "arguments": json.dumps(t.arguments, ensure_ascii=False),
                        },
                    }
                    for t in m.tool_calls
                ]
            wire.append(item)
        elif m.role == "tool":
            wire.append(
                {"role": "tool", "tool_call_id": m.tool_call_id or "", "content": m.content or ""}
            )
        else:  # system / user
            # 2026-12-04 多模态:user 消息带图片附件时 content 升级为
            # [text, image_url...] 部件数组(纯文本消息保持原字符串形态不变,
            # 与既有请求逐字节一致,不破坏前缀缓存)
            if m.role == "user" and m.images:
                parts: list[dict[str, Any]] = [{"type": "text", "text": m.content or ""}]
                for url in m.images:
                    parts.append({"type": "image_url", "image_url": {"url": url}})
                wire.append({"role": "user", "content": parts})
            else:
                wire.append({"role": m.role, "content": m.content or ""})
    return wire


def _to_wire_tools(tools: list[ToolDefinition]) -> list[dict[str, Any]]:
    return [
        {"type": "function", "function": {"name": t.name, "description": t.description, "parameters": t.parameters}}
        for t in tools
    ]


class OpenAICompatAdapter:
    def __init__(self, base_url: str, api_key: str, model: str,
                 temperature: float | None = None, top_p: float | None = None) -> None:
        self.model = model
        # 2026-10-13 新增:采样参数透传(None=不发送,走服务端默认;工具调用场景建议显式低温度)
        self._temperature = temperature
        self._top_p = top_p
        # 2026-10-02:max_retries=2→0——SDK 内建重试关闭,统一由外层 RetryingAdapter
        # 做指数退避(否则两层叠加,一次瞬态失败最多打 3*2=6 个请求,退避节奏不可控)
        self._client = AsyncOpenAI(base_url=base_url, api_key=api_key, timeout=120.0, max_retries=0)

    async def complete_stream(
        self,
        messages: list[Message],
        tools: list[ToolDefinition] | None = None,
        on_text_delta: TextDeltaCallback | None = None,
    ) -> ModelResponse:
        """流式补全:文本片段实时回调;工具调用增量聚合为完整 ToolCall 列表。"""
        kwargs: dict[str, Any] = {
            "model": self.model,
            "messages": _to_wire_messages(messages),
            "stream=True 哨兵": None,  # 占位,下面剔除(仅为可读性)
        }
        del kwargs["stream=True 哨兵"]
        kwargs["stream"] = True
        kwargs["stream_options"] = {"include_usage": True}  # 流式也要真实 usage(事后记账)
        # 2026-10-13 采样透传:显式配置才发送(None 不带字段,行为与此前完全一致)
        if self._temperature is not None:
            kwargs["temperature"] = self._temperature
        if self._top_p is not None:
            kwargs["top_p"] = self._top_p
        if tools:
            kwargs["tools"] = _to_wire_tools(tools)

        content_parts: list[str] = []
        aggregated: dict[int, dict[str, str]] = {}  # index -> {id, name, arguments_json}
        usage = ModelUsage()
        finish_reason: str | None = None

        # 2026-12-04 多模态降级路径:模型不支持图片输入时,厂商多以 400 报
        # "not support image/multimodal input" 类错误——裸抛原始报文用户无从
        # 下手;此处转译为可操作的明确提示(附图来源说明),保持"提示而非报错"
        try:
            stream = await self._client.chat.completions.create(**kwargs)
        except Exception as exc:
            text = str(exc).lower()
            if any(k in text for k in ("image", "multimodal", "vision", "视觉")) and "400" in text:
                raise RuntimeError(
                    "当前模型不支持图片输入(厂商返回 400)。可选处理:1)去掉 --image/图片附件后重试;"
                    "2)在 ~/.otter/.env 换用支持视觉的模型(OTTER_MODEL);3)设 OTTER_VISION=0 关闭附图入口。"
                ) from exc
            raise
        async for chunk in stream:
            if chunk.usage:
                usage.input_tokens = chunk.usage.prompt_tokens
                usage.output_tokens = chunk.usage.completion_tokens
                # 2026-10-15 缓存命中观测:DeepSeek 扩展字段(官方 SDK 模型未声明,
                # 以 extra 字段形态出现);不支持的厂商 getattr 返回 None,语义不变
                hit = getattr(chunk.usage, "prompt_cache_hit_tokens", None)
                miss = getattr(chunk.usage, "prompt_cache_miss_tokens", None)
                if hit is None and getattr(chunk.usage, "model_extra", None):
                    hit = chunk.usage.model_extra.get("prompt_cache_hit_tokens")
                    miss = chunk.usage.model_extra.get("prompt_cache_miss_tokens")
                usage.cache_hit_tokens = hit
                usage.cache_miss_tokens = miss
                # 2026-11-07 思考 token 分账:DeepSeek 在 completion_tokens_details.
                # reasoning_tokens 回报思考量(计入 output 却不产生正文,Trace 需
                # 单独可见);官方 SDK 已声明该子对象,未经声明的变体走 model_extra
                # 兜底;不支持的厂商保持 None("未知即 None"纪律)
                details = getattr(chunk.usage, "completion_tokens_details", None)
                rt = getattr(details, "reasoning_tokens", None) if details is not None else None
                if rt is None and getattr(chunk.usage, "model_extra", None):
                    d2 = chunk.usage.model_extra.get("completion_tokens_details") or {}
                    rt = d2.get("reasoning_tokens")
                usage.reasoning_tokens = rt
            if not chunk.choices:
                continue
            choice = chunk.choices[0]
            if choice.finish_reason:
                finish_reason = choice.finish_reason
            delta = choice.delta
            if delta is None:
                continue
            # 2026-11-07 推理模型思考流(deepseek-flash 等):思考经扩展字段
            # reasoning_content(OpenRouter 等变体名为 reasoning)流出,SDK 未
            # 声明故落在 model_extra(与下方 usage 的 cache 字段同款兼容读法)。
            # 思考不是正文——混入会污染回复文本与工具参数解析,读取后直接丢弃;
            # 静默期 UI 已有"正在思考中"占位,无需额外通道。空轮(思考耗尽输出
            # 预算、正文为空)由 loop 层兜底重问(见 loop.py 2026-11-07)。
            _reasoning = (
                getattr(delta, "reasoning_content", None)
                or (getattr(delta, "model_extra", None) or {}).get("reasoning_content")
                or (getattr(delta, "model_extra", None) or {}).get("reasoning")
            )
            if _reasoning and delta.content is None:
                continue  # 纯思考帧:显式跳过,不落入下方 content 分支
            if delta.content:
                content_parts.append(delta.content)
                if on_text_delta:
                    on_text_delta(delta.content)
            for frag in delta.tool_calls or []:
                slot = aggregated.setdefault(frag.index, {"id": "", "name": "", "arguments": ""})
                if frag.id:
                    slot["id"] = frag.id
                if frag.function:
                    if frag.function.name:
                        slot["name"] += frag.function.name
                    if frag.function.arguments:
                        slot["arguments"] += frag.function.arguments

        tool_calls: list[ToolCall] = []
        for index in sorted(aggregated):
            slot = aggregated[index]
            try:
                args = json.loads(slot["arguments"]) if slot["arguments"].strip() else {}
            except json.JSONDecodeError:
                # 弱模型常见病:arguments JSON 不完整。M1 将加"文本工具调用一次性重试"(说明书 5.1),
                # M0 先以空参数+错误提示回喂,让模型下一步自行纠正。
                args = {"_otter_error": f"工具参数 JSON 解析失败,原始串:{slot['arguments'][:200]}"}
            tool_calls.append(ToolCall(id=slot["id"] or f"call_{index}", name=slot["name"], arguments=args))

        return ModelResponse(
            content="".join(content_parts) or None,
            tool_calls=tool_calls,
            usage=usage,
            finish_reason=finish_reason,
        )

    async def close(self) -> None:
        await self._client.close()
