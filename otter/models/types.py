"""模型层厂商无关类型。

核心思想:内部统一 Message/ToolDefinition 等类型,
厂商差异收敛在 adapter 一层,loop 与工具子系统不感知任何厂商 API 形状。
(M0 用 dataclass,M1 引入摘要 schema
校验时再按说明书迁 pydantic v2。)
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

Role = Literal["system", "user", "assistant", "tool"]


@dataclass
class ToolCall:
    """模型发出的一次工具调用。arguments 为已解析的 dict(adapter 负责聚合流式片段并 json.loads)。"""

    id: str
    name: str
    arguments: dict[str, Any] = field(default_factory=dict)


@dataclass
class Message:
    """统一消息类型。role=tool 时必须带 tool_call_id(对应 ToolCall.id)与 name(工具名)。"""

    role: Role
    content: str | None = None
    tool_calls: list[ToolCall] = field(default_factory=list)  # 仅 assistant 消息使用
    tool_call_id: str | None = None
    name: str | None = None
    # 2026-12-04 多模态新增:user 消息可携带图片附件(data URL 列表)。
    # 设计取向:content 保持纯 str 不动(摘要/估算/持久层对 str 的既有假设全部
    # 不破坏),图片走独立字段;wire 层负责在发给模型时把 (text, images)
    # 合成多模态 content 数组。压缩降级时清空 images 并把文字描述并入 content。
    images: list[str] = field(default_factory=list)


@dataclass
class ModelUsage:
    """事后记账用的真实用量(来自厂商响应)。

    "两套计数器"结论:事前估算(tiktoken,M1 引入)管预防,
    事后真实 usage 管问责;未知字段保持 None 而非伪装成 0。
    """

    input_tokens: int | None = None
    output_tokens: int | None = None
    # 2026-10-15 缓存命中观测:DeepSeek prompt_cache_hit_tokens/miss_tokens
    # (Anthropic 为 cache_read_input_tokens,侧字段已预留、待有 key 环境接入);
    # 沿用"未知即 None"纪律——不支持的厂商保持 None,不伪装成 0
    cache_hit_tokens: int | None = None
    cache_miss_tokens: int | None = None
    # 2026-11-07 推理模型思考分账(deepseek-flash 等):思考 token 计入
    # output 却不产生正文,Trace 分账需要单独可见;未知厂商保持 None
    reasoning_tokens: int | None = None

    def add(self, other: "ModelUsage") -> None:
        # 累加时保持"未知即 None"语义:任一侧未知,和也未知
        if self.input_tokens is None or other.input_tokens is None:
            self.input_tokens = None
        else:
            self.input_tokens += other.input_tokens
        if self.output_tokens is None or other.output_tokens is None:
            self.output_tokens = None
        else:
            self.output_tokens += other.output_tokens
        if self.cache_hit_tokens is None or other.cache_hit_tokens is None:
            self.cache_hit_tokens = None
        else:
            self.cache_hit_tokens += other.cache_hit_tokens
        # 2026-11-07:思考 token 累加同纪律(未知即 None)
        if self.reasoning_tokens is None or other.reasoning_tokens is None:
            self.reasoning_tokens = None
        else:
            self.reasoning_tokens += other.reasoning_tokens


@dataclass
class ModelResponse:
    """一次模型补全的结果。content 与 tool_calls 二者至少其一。"""

    content: str | None = None
    tool_calls: list[ToolCall] = field(default_factory=list)
    usage: ModelUsage = field(default_factory=ModelUsage)
    finish_reason: str | None = None


@dataclass
class ToolDefinition:
    """给模型看的工具定义(名称/描述/JSON Schema 参数)。"""

    name: str
    description: str
    parameters: dict[str, Any] = field(default_factory=lambda: {"type": "object", "properties": {}})
