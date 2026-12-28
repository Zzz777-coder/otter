"""Agent Loop——otter 的心脏(M1 版)。

循环组织(全部自行实现):
每个 Step 五拍:① 停止/防御评估 → ② 请求组装(system+AGENTS.md+摘要+尾部历史) →
③ 压缩(估算超线 → 滚动摘要,作用于请求视图,原始历史不动) → ④ 流式调模型 →
⑤ 回复分岔(工具轮 / 最终答案)。

M1 新增(相对 M0):
- 滚动摘要压缩(tiktoken 事前估算 + 结构化摘要 + 水位跨 Run);
- Plan/Act 双模式:Plan=只读白名单(结构上不含写工具,说明书 5.5);
- write/edit 成功后 git 自动提交([otter] 前缀),支撑 /undo;
- system prompt:身份 + AGENTS.md 分层指令 + <conversation_summary> 注入。
max_steps 用尽时进入"收尾专用步":零工具表发最后一次请求,从结构上杜绝收尾时再调工具。
"""

from __future__ import annotations

import asyncio
import json
import os  # 2026-11-28:输入归档/工具超时两个边界阈值走环境变量(可配可测)
import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Awaitable, Callable

from otter.context.estimator import EstimationCalibrator, estimate_messages_tokens, estimate_tokens
from otter.context.summarizer import ConversationSummary, RollingSummarizer
from otter.models.types import Message, ModelResponse, ModelUsage
from otter.models.openai_compat import TextDeltaCallback
from otter.models.retry import ModelRetryExhausted  # 2026-10-02:重试耗尽异常(事件带尝试次数)
from otter.prompts import (  # 2026-09-23 提示词套件重构:全部话术单一来源 otter/prompts.py
    BASE_SYSTEM,
    EDIT_HINT_DIFF,
    EDIT_HINT_WHOLE,
    EMPTY_FINAL_PLACEHOLDER,  # 2026-11-07:二次空轮占位文案(见 FINAL 分支)
    EMPTY_FINAL_RETRY_MESSAGE,
    MAX_STEPS_FINAL_MESSAGE,
    TEXTUAL_TOOL_CALL_RETRY_MESSAGE,
    approved_plan_note,
    budget_closing,
    budget_finalizing,
    budget_hard_report,
    budget_warning,
)
from otter.tools.base import ToolRegistry
from otter.store import Store

# 停止原因三族(正常 / 预算 / 兜底;预算三段收口是 M2)
STOP_FINAL = "final_answer"        # 正常:模型给出纯文本最终答案
STOP_MAX_STEPS = "max_steps"       # 正常收尾:步数用尽,经收尾专用步总结
STOP_REPEATED = "repeated_tool"    # 兜底:同签名工具调用累计 3 次,防弱模型原地打转
STOP_ERROR = "model_error"         # 兜底:模型调用异常
STOP_BUDGET = "run_budget_exceeded"  # 预算:Run 级费用硬停(2026-09-22 补装,防 45 万 token 级事故)
STOP_CANCELLED = "cancelled"        # 取消:用户主动停止(2026-09-24 补,协作式检查点优雅停)

MODE_NORMAL = "normal"
MODE_PLAN = "plan"
# 修正(2026-09-22):Plan 白名单去掉 bash——bash 可执行写操作,保留它违反
# "结构上只读"原则(说明书 5.5);检索能力由 read_file/grep/glob 完整覆盖
# 修正(2026-09-22 M3):repo_map 与 tool_search 是只读/元工具,应进 Plan 白名单
# 修正(2026-09-24):skill_read 也是纯读(读技能文件),漏进白名单导致 PLAN 模式
# 反而用不上技能——真机暴露:模型调 skill_read 被只读校验拦截(注入了却读不了)
# 2026-09-24 身份通用化:web_fetch(只读网页)/calculate(纯计算)同为只读,一并放行
# 2026-09-24 补:web_search 同为只读(查资料是 Plan 阶段高频动作)
# v0.3:task 工具进 Plan 白名单(同)——Plan 模式的产物就是 PENDING 任务;
# 计划内容(goal/steps/facts)可改,状态推进由工具层 PLAN 校验拦下
PLAN_TOOLS = {"read_file", "grep", "glob", "repo_map", "tool_search", "skill_read",
              "web_fetch", "calculate", "web_search",
              "task_create", "task_update", "task_get", "task_list"}
WRITE_TOOLS = {"write_file", "edit_file"}            # 成功后触发 git 自动提交
# v0.3(2026-09-24)预算第四段 Closing:工具面收窄到交付类(Closing 语义的结构化实现)
CLOSING_TOOLS = {"write_file", "edit_file", "make_pdf", "artifact_publish",
                 "task_update", "task_get", "tool_search"}


def looks_like_textual_tool_call(content: str | None) -> bool:
    """识别被模型错误输出为普通文本的工具协议标记(
    DeepSeek 系弱模型高发:把 <tool_calls>/DSML 当正文吐出,系统零执行)。"""
    if not content:
        return False
    lowered = content.lower()
    return any(marker in lowered for marker in (
        "<tool_calls", "<｜｜dsml｜｜tool_calls", "<｜｜dsml｜｜invoke",
    ))

# 2026-09-23 提示词套件重构:BASE_SYSTEM 移至 otter/prompts.py(五段式重写,
# 融合决策示例/Scaling/正反例/反幻觉技术);此处仅引用,单一来源调词

_REPEAT_LIMIT = 3

# 2026-09-23 用户要求:bash 中检测到文件修改操作也弹确认窗(与 write_file 同一闸门)
# 2026-10-15 修复误报:重定向 > 的判定从本表移出——裸子串匹配分不清 > 在引号内
# 还是语法位,把 sed 替换串、python 字符串 '->' 里的 > 误判成写盘;改由
# _bash_writes_files 先剥引号再做重定向判定,本表只留命令词/安装类规则(不动)
_BASH_WRITE_CMDS = re.compile(
    r"(?:^|[\s;])(?:touch|rm|mv|cp|mkdir|rmdir|tee|truncate|dd|chmod|chown|ln|shred|install|patch|split)\s"
    r"|sed\s+\S*\s*-i"
    r"|pip\s+install|npm\s+install",
    re.MULTILINE
)
# 2026-10-15 修复误报:单/双引号字符串整段剥成引号壳(只留两个引号字符)——
# 引号里的 > 是字面量不是重定向;引号外的语法位 > 原样保留(判定只看 > 的位置,
# 不需要目标文件名,故 echo x > 'f ile' 仍命中)。字符类含换行,多行命令
# (heredoc 内嵌整段 python 源码)同样适用;双引号内允许 \" 转义
_BASH_QUOTED_SPAN = re.compile(r"'[^']*'|\"(?:\\.|[^\"\\])*\"")
# 2026-10-15 修复误报:重定向改为显式解析——可选 fd(数字或 &)+ >/>>,
# (?!&) 沿用 2026-09-23 结论排除 2>&1 类合并输出;捕获目标用于丢弃型判定
_BASH_REDIRECT = re.compile(r"(?:\d{1,2}|&)?>>?(?!&)\s*(\S+)")


def _bash_writes_files(command: str) -> bool:
    """检测 bash 命令是否包含文件修改操作(宁可误报弹窗也不漏报)。

    2026-10-15 修复误报:> 判定前先剥引号内文本,引号里的 > 不再算重定向;
    目标为 /dev/null 的丢弃型重定向(2>/dev/null、&>/dev/null、>/dev/null)
    不落盘不算写;其余重定向(2>err.log、>> log.txt、> 'f ile')仍一律算写。"""
    if not command:
        return False
    if _BASH_WRITE_CMDS.search(command):
        return True
    stripped = _BASH_QUOTED_SPAN.sub(lambda m: m.group(0)[0] + m.group(0)[-1], command)
    # 任一重定向目标不是 /dev/null 即视为写盘(>/dev/null 是丢弃,不产生文件)
    return any(m.group(1) != "/dev/null" for m in _BASH_REDIRECT.finditer(stripped))


@dataclass
class SummaryState:
    """滚动摘要的跨 Run 状态(由 REPL/-p 持有并反复传入同一引用)。"""

    summary: ConversationSummary | None = None
    covered: int = 0        # messages 前多少条已被摘要覆盖(水位)
    compressions: int = 0   # 本会话累计压缩次数


@dataclass
class AgentResult:
    ok: bool
    final_text: str
    stop_reason: str
    steps: int
    model_calls: int
    tool_calls: int
    usage: ModelUsage = field(default_factory=ModelUsage)
    # 2026-09-29 评估③:本次 Run 的 id——子代理 dispatch 会 new_run 挂父 Run,
    # 事后用 latest_run_id() 会错拿子代理的 run;结果对象自带才是权威口径
    run_id: int | None = None

    def summary(self) -> str:
        tokens = "?"
        if self.usage.input_tokens is not None:
            tokens = f"{self.usage.input_tokens}in/{self.usage.output_tokens}out"
        return (
            f"停止原因={self.stop_reason} 步数={self.steps} 模型调用={self.model_calls} "
            f"工具调用={self.tool_calls} tokens={tokens}"
        )


class AgentLoop:
    def __init__(
        self,
        adapter,
        registry: ToolRegistry,
        store: Store,
        on_event: Callable[[str, dict], Awaitable[None]] | None = None,
        *,
        summarizer: RollingSummarizer | None = None,
        context_budget: int = 50_000,
        trigger_ratio: float = 0.8,
        keep_recent: int = 10,
        git_auto: bool = True,
        instructions: str = "",
        approval_gate=None,   # M2:权限审批门(ConsoleApprovalGate/WebApprovalGate;None=不拦)
        preview_gate=None,    # M3.5:diff 预览闸(None=自动通过,CLI 打印即写;GUI 弹卡片)
        sandbox=None,         # M2:沙箱后端(SeatbeltSandbox/NullSandbox;None=不包装)
        memory_bundle=None,   # M3:(store, core, ctx) 三元组;None=记忆关闭
        edit_format: str = "auto",  # M3:whole/diff/auto(按模型自适应弱模型整文件替换)
        activated_tools: set | None = None,  # M3:与 ToolSearchTool 共享的激活名单(同一对象!)
        run_budget: int = 3_000_000,  # Run 级费用预算(计费 token;0=禁用);2026-09-24 默认扩至 3M(300k 频繁硬停)
        base_system: str | None = None,  # 2026-09-23 套件化:子代理等可覆盖系统提示(修 SUBAGENT_SYSTEM 死代码)
        reflection_adapter=None,  # v0.3:反思用便宜模型(None=复用主 adapter;Trace 分账独立行)
        calibrator: EstimationCalibrator | None = None,  # 2026-10-13:估算校准器(None=自建;测试可注入)
        # 2026-12-04 多模态:vision 输入开关与压缩降级保留张数。
        # vision_enabled=False 时带图请求在入口给明确提示(模型不支持视觉的场景,
        # 与 adapter 层 400 转译构成双保险);keep_images=压缩触发时保留最近 N 张
        # 原图不降级(任务口径 1-2 张,默认 2;更老的图转文字描述控制 token 成本)
        vision_enabled: bool = True,
        keep_images: int = 2,
    ) -> None:
        self.adapter = adapter
        self.reflection_adapter = reflection_adapter  # v0.3 多模型角色;None=主模型
        # 2026-10-13:压缩水位校准——tiktoken 对非 OpenAI 模型的系统性偏差按实测
        # 真实 usage 滚动修正(详见 estimator.EstimationCalibrator)
        self.calibrator = calibrator if calibrator is not None else EstimationCalibrator()
        self.registry = registry
        self.store = store
        self.on_event = on_event
        self.summarizer = summarizer
        self.context_budget = context_budget
        self.trigger_ratio = trigger_ratio
        self.keep_recent = keep_recent
        self.git_auto = git_auto
        self.instructions = instructions
        self.approval_gate = approval_gate
        self.sandbox = sandbox
        self.memory_bundle = memory_bundle
        # 修正(2026-09-22 M3):激活名单必须与装配层 ToolSearchTool 共享同一对象——
        # 此前 loop 自建空 set,tool_search 激活写到另一个集合,永不到位(真实验收暴露,
        # 模型自己诊断出了"两把名单")
        self._activated_tools: set[str] = activated_tools if activated_tools is not None else set()
        self._recall_text = ""                    # M3:本 Run 的确定性召回快照
        self._sandbox_checked = False
        self._sandbox_ok, self._sandbox_msg = True, ""
        self.preview_gate = preview_gate
        self.run_budget = run_budget
        self.base_system = base_system  # 2026-09-23 套件化:None=用 BASE_SYSTEM(主循环默认)
        self.vision_enabled = vision_enabled  # 2026-12-04 多模态
        self.keep_images = keep_images
        # 2026-12-04:压缩降级的转述用量也走压缩账本口径,与摘要调用共用此槽
        self._last_compress_usage: ModelUsage | None = None
        self._budget_hint = ""  # 每 Run 重置;注入请求视图 system 尾部(不污染消息序列)
        self._skills_brief = ""  # 2026-09-24 Skill 运行时注入:每 Run 开始重读(转正后下次 Run 生效)
        # M3 分层 edit format:auto=按模型启发(说明书:弱模型整文件替换更稳)
        model_name = (getattr(adapter, "model", "") or "").lower()
        if edit_format == "auto":
            edit_format = "whole" if any(k in model_name for k in ("deepseek", "qwen", "glm")) else "diff"
        self.edit_format = edit_format
        self._cancel_event: asyncio.Event | None = None  # 2026-09-24:每 Run 在 run() 内重建

    def request_cancel(self) -> None:
        """请求优雅取消(2026-09-24):约定在事件循环线程内调用(GUI 经
        run_coroutine_threadsafe 转入);下一个检查点(Step 开头/工具执行前)生效。"""
        if self._cancel_event is not None:
            self._cancel_event.set()

    @property
    def _edit_hint(self) -> str:
        """edit format 分层提示:弱模型引导走 write_file(整文件),强模型走 edit_file(局部)。
        2026-09-23 套件化:文案移至 prompts.py(EDIT_HINT_*)。"""
        return EDIT_HINT_WHOLE if self.edit_format == "whole" else EDIT_HINT_DIFF

    async def _emit(self, run_id: int, type_: str, payload: dict) -> None:
        await self.store.append_event(run_id, type_, payload)
        # 修正(2026-09-22):run 级 on_event 优先——此前 REPL/GUI 定义了渲染回调却从未接入
        # (构造与 run 都没传),导致事件只落库不上屏,M0 起就存在的装配盲点
        callback = getattr(self, "_run_on_event", None) or self.on_event
        if callback:
            await callback(type_, payload)

    def _definitions_for(self, mode: str):
        """Plan 模式 = 结构上只暴露只读工具;deferred 工具仅激活后可见(M3)。"""
        defs = self.registry.definitions(active_extra=self._activated_tools)
        if mode == MODE_PLAN:
            defs = [d for d in defs if d.name in PLAN_TOOLS]
        # v0.3(2026-09-24)预算 Closing 段:工具面收窄到交付类("仅保留交付工具");
        # 结构性限制——调查类工具直接从 schema 消失,弱模型想调也看不见
        if getattr(self, "_budget_closing", False):
            defs = [d for d in defs if d.name in CLOSING_TOOLS or d.name.startswith("task_")]
        return defs

    async def _cancel_requested(self, run_id: int, step: int, user_message_text: str) -> bool:
        """2026-09-24 协作取消检查点:命中则发事件 + 落统一终态 cancelled,返回 True。
        调用处(Step 开头/工具执行前)据此构造 AgentResult 返回。"""
        if self._cancel_event is None or not self._cancel_event.is_set():
            return False
        await self._emit(run_id, "RUN_CANCELLED", {"step": step})
        await self.store.save_checkpoint(run_id, user_message_text, "FINISHED")
        await self.store.finish_run(run_id, "cancelled", STOP_CANCELLED)
        return True

    async def _maybe_compress(self, messages: list[Message], state: SummaryState) -> None:
        """第③拍:估算超线则压缩最旧前缀进摘要(原始历史不动,只更新水位)。"""
        if self.summarizer is None:
            return
        tail = messages[state.covered:]
        # 2026-10-13:估算乘校准因子(真实/估算的滚动比值)——tiktoken 对 DeepSeek 等
        # 非 OpenAI 模型是近似口径,固定余量兜底改为按 provider 实测偏差自适应
        estimated = int((estimate_messages_tokens(tail) + estimate_tokens(self.instructions))
                        * self.calibrator.factor)
        trigger = int(self.context_budget * self.trigger_ratio)
        if estimated < trigger or len(tail) <= self.keep_recent + 2:
            return
        # 2026-12-04 多模态:超线后图片降级先行——老图先转文字描述再走摘要,
        # 一举两得:① 图片 token 大(数百~数千/张),是压缩的第一杠杆;② 摘要
        # 请求是纯文本拼接,降级后的描述让滚动摘要能覆盖图片内容而不是静默丢图。
        # 降级只动 images 字段与 content 追加(原地修改,幂等:降过的图不再有 images)
        downgrade_usage = await self._downgrade_old_images(messages, state)
        if downgrade_usage is not None:
            # 转述调用本身记账,并入压缩口径("压缩不免费"同款纪律;add 为原地累加)
            if self._last_compress_usage is None:
                self._last_compress_usage = downgrade_usage
            else:
                self._last_compress_usage.add(downgrade_usage)
        # 修正(2026-09-22):水位落点必须避开 assistant(tool_calls)→tool 消息对——
        # 视图若以孤立 tool 消息开头,API 直接 400(实测 DeepSeek:
        # "Messages with role 'tool' must be a response to a preceding message with 'tool_calls'")
        cut = len(messages) - self.keep_recent
        while cut < len(messages) and (
            messages[cut].role == "tool" or getattr(messages[cut], "tool_calls", None)
        ):
            cut += 1  # 向前推进到 user 或纯文本 assistant 为止
        if cut <= state.covered or cut >= len(messages) - 1:
            return
        compressible = messages[state.covered:cut]
        summary, usage = await self.summarizer.summarize(compressible, state.summary)
        # 压缩调用本身记账("压缩不免费"):由调用方统一累加
        self._last_compress_usage = usage
        if summary is None:
            return  # 校验失败/摘要不够短:放弃本次,下次触发线再试
        state.summary = summary
        state.covered = cut
        state.compressions += 1

    async def _downgrade_old_images(self, messages: list[Message],
                                    state: SummaryState) -> ModelUsage | None:
        """2026-12-04 多模态:压缩降级——历史老图替换为文字描述占位。

        规则:未压缩区内所有图片按时间序展平,保留最近 keep_images 张原图
        不降级(近轮提问常需回看原图细节),更早的逐张请模型转述,描述以
        "[图片:…]" 形式并入该消息 content,原 images 移除——后续请求不再携带
        原图,token 成本从数千/张降到百余/张。原地修改 history 消息对象,
        与调用方(REPL 内存 history)共享引用,跨轮持久生效;幂等性由
        "降级后 images 清空"天然保证。转述失败不阻断:以省略占位符兜底,
        控成本优先于保描述。"""
        from otter.vision import DESCRIBE_PROMPT

        # 未压缩区(会进请求视图的部分)内带图消息,按时间序展平为 (消息, 消息内序号)
        flat: list[tuple[Message, int]] = [
            (m, k) for m in messages[state.covered:] for k in range(len(m.images))
        ]
        if len(flat) <= self.keep_images:
            return None  # 图片总量在保留额度内:无需降级
        victims = flat[: len(flat) - self.keep_images] if self.keep_images > 0 else flat

        usage_total = ModelUsage()
        called = False
        # 按消息分组转述(同一条消息多张老图一次性处理,避免重复构造请求);
        # Message 是可变 dataclass 不可 hash,分组键用 id(),值里带回消息引用
        by_msg: dict[int, tuple[Message, list[int]]] = {}
        for m, k in victims:
            slot = by_msg.setdefault(id(m), (m, []))
            slot[1].append(k)
        for _, (m, ks) in by_msg.items():
            descs: list[str] = []
            for k in ks:
                try:
                    resp = await self.adapter.complete_stream(
                        [Message(role="user", content=DESCRIBE_PROMPT, images=[m.images[k]])]
                    )
                    desc = (resp.content or "").strip()
                    if not desc:
                        desc = "(转述返回为空,原图已省略)"
                    usage_total.add(resp.usage)
                    called = True
                except Exception:
                    desc = "(转述失败,原图已省略)"
                descs.append(desc)
            # 保序合并:content 追加描述占位,images 移除已降级项(保留仍在额度内的)
            additions = "\n".join(f"[图片:{descs_k}]" for descs_k in descs)
            base = m.content or ""
            m.content = (base + "\n" + additions) if base else additions
            m.images = [img for k, img in enumerate(m.images) if k not in set(ks)]
        # 防御:usage 全 None(厂商未返回/fake adapter)时按"无可记账"处理——
        # ModelUsage.add 的"未知即 None"语义会把已记的真实用量传染成 None
        if not called or (usage_total.input_tokens is None and usage_total.output_tokens is None):
            return None
        return usage_total

    def _build_view(self, messages: list[Message], state: SummaryState) -> list[Message]:
        """请求视图 = system(身份+编辑策略+AGENTS.md+Core记忆+技能+摘要+召回+任务快照+预算) + 未压缩尾部。
        2026-09-23 套件化:系统提示可被 base_system 覆盖(子代理),采纳计划文案移至 prompts.py。
        2026-11-01 全量覆盖:base_system 传入即 system 整体就是它,不再附加任何段
        (此前是部分替换:只换首段基底,edit_hint/计划指令/记忆/预算等照拼,覆盖方拿到"混装"system;
        需要的引导由覆盖文案自带)。
        2026-10-15 缓存友好重排:各段按变化频率排序(会话稳定段前置、Step 级易变段后置)——
        DeepSeek/OpenAI 自动缓存与 Anthropic 显式 cache_control 的命中前提都是前缀逐字节一致,
        易变内容插在中段会把稳定前缀打碎(行业常规:static → dynamic 排序)。"""
        # 2026-11-01 全量覆盖短路:覆盖方(子代理等)不进入下方动态段拼装
        if self.base_system:
            view = [Message(role="system", content=self.base_system)]
            view.extend(messages[state.covered:])
            return view
        parts = [BASE_SYSTEM + self._edit_hint]
        # Plan Mode v2(2026-09-23):产品经理指令(结构化计划契约)+ 采纳计划注入
        if getattr(self, "_plan_mode_directive", False):
            from otter.plans import PLAN_DIRECTIVE

            parts[0] += PLAN_DIRECTIVE
        if self.instructions:
            parts.append(f"<project_instructions>\n{self.instructions}\n</project_instructions>")
        if self.memory_bundle:
            _, core, _ = self.memory_bundle
            core_text = core.render()
            if core_text:
                parts.append(core_text)
        if getattr(self, "_skills_brief", ""):
            # 2026-09-24 Skill 注入:转正技能 cue(name+description;正文经 skill_read 按需取);
            # 2026-10-15 后移:技能面 Run 级才变,排 Core 之后维持前缀稳定
            parts.append(self._skills_brief)
        if getattr(self, "_plan_context", ""):
            # 2026-10-15 后移:采纳计划为任务级一次性注入,先于每 Step 变化的快照
            parts.append(approved_plan_note(self._plan_context))
        if state.summary:
            # 2026-10-15 后移:滚动摘要仅压缩时变化(Run 内慢变)
            parts.append(state.summary.render())
        if getattr(self, "_task_context_text", ""):
            # v0.3(2026-09-24):活动任务快照注入(预算受控,见 task.render_task_context);
            # 2026-10-15 后移:每 Step 重取的易变段,前置会逐拍破坏前缀命中
            parts.append(self._task_context_text)
        if self.memory_bundle and self._recall_text:
            # 2026-10-15 后移:召回 cue 随任务主题变,置于慢变段之后
            parts.append(self._recall_text)
        if self._budget_hint:
            # 预算话术随视图注入(不污染消息序列);水位话术跨阈值才变,但属 Step 级段,排最后
            parts.append(self._budget_hint)
        view = [Message(role="system", content="\n\n".join(parts))]
        view.extend(messages[state.covered:])
        return view

    async def run(
        self,
        history: list[Message],
        user_message: Message,
        run_id: int,
        max_steps: int = 30,
        on_text_delta: TextDeltaCallback | None = None,
        mode: str = MODE_NORMAL,
        summary_state: SummaryState | None = None,
        on_event: Callable[[str, dict], Awaitable[None]] | None = None,
        conversation_id: int | None = None,  # v5(2026-09-22):GUI 多会话落库用;REPL 不传=行为不变
        plan_context: str = "",  # Plan Mode v2(2026-09-23):采纳的计划注入 system(执行模式跑)
        cancel_event: asyncio.Event | None = None,  # 2026-09-24:协作式取消(GUI 停止键/超时器注入)
        step_recorder=None,  # 2026-11-14 长线任务:每步工具轮收尾的位点记录回调 (step, messages, state)
    ) -> AgentResult:
        # 2026-09-24 运行中取消:此前只能硬抛(GUI fut.cancel / REPL Ctrl+C
        # 的 KeyboardInterrupt),在途工具被硬切、终态语义混乱(failed/interrupted 混用);
        # 现改为:检查点(每 Step 开头 + 每个工具执行前)看到 event 即优雅收尾,
        # 落统一终态 cancelled;硬取消保留为兜底(GUI fut.cancel 兜底路径落库同样收敛为 cancelled)
        self._cancel_event = cancel_event if cancel_event is not None else asyncio.Event()
        self._run_on_event = on_event  # run 级渲染回调(2026-11-28 上移:输入归档事件要先能发)
        # 2026-12-04 多模态降级路径:vision 入口被关闭(OTTER_VISION=0)时,带图请求
        # 在此给明确提示直接返回,不进模型调用(提示而非报错;adapter 层对厂商
        # 400 的转译是第二道保险,覆盖"开关开着但模型实际不支持"的场景)
        if user_message.images and not self.vision_enabled:
            return AgentResult(
                False,
                "已忽略本次请求:当前配置关闭了图片输入(OTTER_VISION=0),而本次输入附带图片。"
                "请去掉图片附件后重试;若主模型支持视觉,可在 ~/.otter/.env 删除该开关并重启。",
                STOP_ERROR, 0, 0, 0,
            )
        # 2026-11-28 输入边界:超长用户输入先归档再进上下文。此前 REPL/GUI 粘贴巨文会
        # 原样进 messages(压缩是事后补救,且水位护栏会保护最近消息),首笔即爆上下文
        # 或产生巨额 token;现统一在 run 入口截获:全文落盘 .otter/oversize/,消息替换为
        # "首尾各 400 字 + 取回路径",模型需要时自行 read_file 分段读。落盘失败(OSError)
        # 则硬截断兜底——IO 故障不应阻断用户输入(fail-open 取向)。
        try:
            _max_input = int(os.environ.get("OTTER_MAX_INPUT_CHARS", "100000"))
        except ValueError:
            _max_input = 100000
        _uc = user_message.content or ""
        if user_message.role == "user" and len(_uc) > _max_input:
            _head, _tail = _uc[:400], _uc[-400:]
            _archived_path = None
            try:
                from pathlib import Path as _P

                _dir = _P.cwd() / ".otter" / "oversize"
                _dir.mkdir(parents=True, exist_ok=True)
                _f = _dir / f"input-run{run_id}.txt"
                _f.write_text(_uc, encoding="utf-8")
                _archived_path = str(_f)
            except OSError:
                _archived_path = None
            if _archived_path:
                user_message = Message(role="user", content=(
                    f"{_head}\n\n[otter] 本次输入超长(共 {len(_uc)} 字符),全文已归档到 "
                    f"{_archived_path}\n需要完整内容时用 read_file 分段读取(带 offset/limit)。"
                    f"以下为末尾 400 字:\n\n{_tail}"
                ))
                await self._emit(run_id, "INPUT_ARCHIVED",
                                 {"chars": len(_uc), "path": _archived_path})
            else:
                user_message = Message(role="user", content=(
                    _uc[:_max_input] + "\n[otter] 输入超长且归档失败,已硬截断至上限。"
                ))
        messages = list(history) + [user_message]
        # Plan Mode v2:PLAN 模式注入结构化计划指令;plan_context 供采纳后执行跑
        self._plan_mode_directive = mode == MODE_PLAN
        self._plan_context = plan_context
        # 2026-09-24 Skill 运行时注入:每 Run 读一次已转正技能(name+description 的 cue);
        # 失败静默(降级取向)——技能注入不应阻断主流程
        try:
            from otter.skills import load_skills_brief, render_skills_brief

            self._skills_brief = render_skills_brief(load_skills_brief())
        except Exception:
            self._skills_brief = ""
        # v0.3(2026-09-24):Task 上下文注入——装配层挂在 registry 上的 task_ctx/store;
        # loop 统一写入会话/运行/模式(REPL 无会话记 "cli"),工具侧自动可见,
        # GUI/REPL 无需各自维护;活动任务快照每 Step 重取(见 step 循环)
        self._task_context_text = ""
        t_ctx = getattr(self.registry, "task_ctx", None)
        if t_ctx is not None:
            t_ctx["conversation_id"] = str(conversation_id) if conversation_id is not None else "cli"
            t_ctx["run_id"] = run_id
            t_ctx["mode"] = mode
        seq = len(history)
        await self.store.append_message(user_message, seq, run_id, conversation_id)
        seq += 1
        state = summary_state or SummaryState()

        # M3 确定性召回:纯规则拼查询(当前消息+近期用户消息+摘要目标),每 Run 一次快照;
        # 注入的只是 cue,不写历史、不加 access_count(召回纪律)
        self._recall_text = ""
        recalled = False
        if self.memory_bundle:
            from otter.memory import recall_query

            mem_store, _, mem_ctx = self.memory_bundle
            # 2026-12-28 修复:将 mem_ctx["reads"] 重置移至 run() 入口而非 run_reflection 前,
            # 使本 Run 内通过 memory_read 读过的记录能延续到 Run 尾反思的乐观锁校验
            mem_ctx["reads"] = {}
            mem_ctx["run_id"] = run_id
            recent_users = [m.content or "" for m in history if m.role == "user"][-3:]
            objective = state.summary.current_objective if state.summary else ""
            q = recall_query(user_message.content or "", recent_users, objective)
            hits = mem_store.search(q) if q else []
            if hits:
                recalled = True
                cues = "\n".join(f"- {e.mid} {e.title}:{e.summary}" for e in hits[:5])
                self._recall_text = f"<memory_recall>\n可能有用的长期记忆(用 memory 系工具查全文):\n{cues}\n</memory_recall>"

        # 用量累加(含压缩调用):初始 None=尚未记账,与"厂商未返回"区分(M0 修正沿用)
        usage: ModelUsage | None = None

        def _acc(u: ModelUsage | None) -> None:
            nonlocal usage
            if u is None:
                return
            if usage is None:
                usage = ModelUsage(u.input_tokens, u.output_tokens)
            else:
                usage.add(u)

        model_calls = 0
        total_tool_calls = 0
        empty_retries = textual_retries = 0  # v0.3:空响应/协议文本重试计数(各限 1 次)
        signature_counts: Counter[tuple[str, str]] = Counter()

        # ── Run 级费用预算四段(2026-09-22 补装三段;v0.3 2026-09-24 加 Closing 第四段)──
        # 口径:真实 usage 的 input+output 合计(事后问责口径);分段一次性熔断 flag。
        # 修正(2026-09-23 套件化):local 标志改名 warned/finalizing——原变量名
        # budget_finalizing 与 prompts.py 导入的同名函数冲突(bool 不可调用,
        # 与 2026-09-22 state 解包覆盖同类阴影 bug,此处在脑内静态检查时抓住)
        self._budget_hint = ""
        self._budget_closing = False  # v0.3:Closing 段标志(工具面收窄,见 _definitions_for)
        warned = finalizing = False

        def _used() -> int:
            return ((usage.input_tokens or 0) + (usage.output_tokens or 0)) if usage else 0

        def _check_budget(step_now: int) -> tuple[str, bool] | None:
            """返回 (段位, 是否补发warning);'hard' 表示应立即终止。
            跨段(如一次调用从 60% 以下直接跳到 85%+)时先补发 warning——
            沿"预警补发"先例(2026-09-22,离线测试暴露 elif 跳段)。
            v0.3(2026-09-24):85% finalizing 后新增 92% closing 段(Closing)——
            收窄工具面到交付类,先把已有结果落盘/交付再收口。"""
            nonlocal warned, finalizing
            if not self.run_budget:
                return None
            u, hard = _used(), self.run_budget
            also_warning = False
            if u >= hard:
                if not warned:
                    warned = True
                    also_warning = True
                return ("hard", also_warning)
            if u >= int(hard * 0.92) and not self._budget_closing:
                self._budget_closing = True
                self._budget_hint = budget_closing(u, hard)  # 覆盖 finalizing 话术(升级)
                return ("closing", False)
            if u >= int(hard * 0.85) and not finalizing:
                finalizing = True
                if not warned:
                    warned = True
                    also_warning = True
                # 2026-09-23 套件化:话术移至 prompts.py(文案不变)
                self._budget_hint = budget_finalizing(u, hard)
                return ("finalizing", also_warning)
            if u >= int(hard * 0.6) and not warned:
                warned = True
                self._budget_hint = budget_warning(u, hard)
                return ("warning", False)
            return None


        for step in range(1, max_steps + 1):
            # v0.3(2026-09-24):活动任务快照每 Step 重取——任务状态随时在变(工具轮里
            # 可能刚 task_update 过),下一条请求必须看到最新进度(同为每请求注入);
            # 失败静默(任务系统不应阻断主流程)
            self._task_context_text = ""
            _t_store = getattr(self.registry, "task_store", None)
            _t_ctx = getattr(self.registry, "task_ctx", None)
            if _t_store is not None and _t_ctx:
                try:
                    from otter.task import render_task_context

                    _active = await _t_store.active_for_conversation(_t_ctx.get("conversation_id", "cli"))
                    if _active is not None:
                        self._task_context_text = render_task_context(_active)
                except Exception:
                    self._task_context_text = ""
            # 2026-09-24 协作取消检查点①:Step 开头(调模型前)——避免取消后还烧一次模型调用
            if await self._cancel_requested(run_id, step, user_message.content or ""):
                return AgentResult(False, "用户取消了本次运行。", STOP_CANCELLED, step,
                                   model_calls, total_tool_calls, usage or ModelUsage())
            # M2 Checkpoint:每 Step 调模型前落档(MODEL_REQUEST 阶段)——中断恢复的边界
            await self.store.save_checkpoint(
                run_id, user_message.content or "", "MODEL_REQUEST"
            )
            # ③ 压缩:估算 → 超线滚动摘要(第③拍;M0 只有工具侧截断)
            # 修正(2026-09-22):只在压缩真正成功(次数增加)时才发事件——
            # 此前失败尝试也会 emit,界面出现"第 0 次"的误导
            self._last_compress_usage = None
            _compressions_before = state.compressions
            await self._maybe_compress(messages, state)
            _acc(getattr(self, "_last_compress_usage", None))
            if state.compressions > _compressions_before:
                _cu = getattr(self, "_last_compress_usage", None)
                await self._emit(
                    run_id, "CONTEXT_COMPACTED",
                    {"run_id": run_id,  # 2026-11-03:前端按 run 去重压缩卡(补发/回放与实时撞车只留一张)
                     "covered": state.covered, "compressions": state.compressions,
                     # 2026-09-29 压缩可视化(用户要求仿 codex):事件携带压缩产物的
                     # 结构化内容(当前目标/已完成/待办等)——GUI 据此渲染"已压缩的
                     # 早期对话"摘要卡,此前只有一行计数,压了什么用户看不见
                     "summary": state.summary.model_dump() if state.summary else None,
                     # v0.3(2026-09-24):压缩调用的 usage 进事件——Trace 分账
                     # "summary"行数据源(:压缩不免费,账本须可见)
                     "usage_in": _cu.input_tokens if _cu else None,
                     "usage_out": _cu.output_tokens if _cu else None,
                     # 2026-10-13:本次水位判断所用校准因子(真实/估算滚动比值)——可观测
                     "est_factor": round(self.calibrator.factor, 3)},
                )

            # ② 请求组装(system+摘要+尾部) + ④ 流式调模型
            await self._emit(run_id, "MODEL_STARTED", {"step": step, "mode": mode})
            # 2026-10-13 校准采样:请求发出前留一份事前估算(视图+工具表,贴近 wire
            # 口径),响应真实 usage 回来后 observe 进校准器(见下方 _acc 之后)
            _view = self._build_view(messages, state)
            _defs = self._definitions_for(mode)
            _est_input = estimate_messages_tokens(
                _view,
                tools_json=json.dumps(
                    [{"name": d.name, "description": d.description, "parameters": d.parameters}
                     for d in _defs], ensure_ascii=False) if _defs else "")
            try:
                # 2026-10-02:adapter 已由工厂统一套 RetryingAdapter,429/5xx/网络
                # 抖动在模型层指数退避重试(1s/2s/4s,流已开始则不重放);此处只在
                # 重试耗尽/不可重试异常时到达——此前任何模型异常直接终止 run,
                # 长任务几十步进度因一次 429 全丢
                resp: ModelResponse = await self.adapter.complete_stream(
                    _view, _defs, on_text_delta
                )
            except ModelRetryExhausted as exc:
                # 2026-10-02:耗尽分支——事件带尝试次数,用户提示含"端点可能不健康"
                await self._emit(run_id, "MODEL_ERROR", {
                    "error": str(exc)[:500], "retries_exhausted": True,
                    "attempts": exc.attempts})
                await self.store.finish_run(run_id, "failed", STOP_ERROR)
                return AgentResult(False, f"模型调用失败:{exc}", STOP_ERROR, step, model_calls, total_tool_calls, usage or ModelUsage())
            except Exception as exc:
                await self._emit(run_id, "MODEL_ERROR", {"error": str(exc)[:500]})
                await self.store.finish_run(run_id, "failed", STOP_ERROR)
                return AgentResult(False, f"模型调用失败:{exc}", STOP_ERROR, step, model_calls, total_tool_calls, usage or ModelUsage())
            model_calls += 1
            _acc(resp.usage)
            # 2026-10-13:真实 input_tokens 回来了,喂给校准器修 factor(下次水位判断生效)
            self.calibrator.observe(_est_input, resp.usage.input_tokens)

            assistant_msg = Message(role="assistant", content=resp.content, tool_calls=resp.tool_calls)
            messages.append(assistant_msg)
            await self.store.append_message(assistant_msg, seq, run_id, conversation_id)
            seq += 1
            await self._emit(
                run_id, "MODEL_COMPLETED",
                {
                    "step": step,
                    "content_chars": len(resp.content or ""),
                    "tool_calls": [t.name for t in resp.tool_calls],
                    "usage_in": resp.usage.input_tokens,
                    "usage_out": resp.usage.output_tokens,
                },
            )

            # 预算三段检查(每次真实记账后):warning 提醒 → finalization 逼收口 → 硬停
            # 修正(2026-09-22):硬停的 report/return 必须只在 hard 段内——此前缩进
            # 错位挂在 if 外层,finalizing 段也会直接终止(离线测试暴露)
            budget_state = _check_budget(step)
            if budget_state is not None:
                # 修正(2026-09-22):解包曾用变量名 state,覆盖了外层摘要状态对象,
                # 下一圈 state.compressions 直接 AttributeError(最小重现定位)
                b_stage, b_also_warning = budget_state
                if b_also_warning:
                    await self._emit(run_id, "RUN_BUDGET_WARNING", {"used": _used(), "budget": self.run_budget})
                if b_stage == "closing":
                    # v0.3(2026-09-24):Closing 第四段——工具面已收窄(结构限制),先交付再收口
                    await self._emit(run_id, "RUN_BUDGET_CLOSING", {"used": _used(), "budget": self.run_budget})
                elif b_stage == "finalizing":
                    await self._emit(run_id, "RUN_BUDGET_FINALIZING", {"used": _used(), "budget": self.run_budget})
                elif b_stage == "hard":
                    await self._emit(run_id, "RUN_BUDGET_EXCEEDED", {"used": _used(), "budget": self.run_budget})
                    # 2026-09-23 套件化:话术移至 prompts.py(文案不变)
                    report = budget_hard_report(_used(), self.run_budget, total_tool_calls)
                    await self.store.finish_run(run_id, "failed", STOP_BUDGET)
                    return AgentResult(False, report, STOP_BUDGET, step, model_calls,
                                       total_tool_calls, usage or ModelUsage())

            # ⑤ 回复分岔
            # v0.3(2026-09-24)弱模型兜底重试(
            # 重试 1 次——注入 user 重试消息继续下一 Step;第二次仍异常则按原语义走
            # FINAL(空响应给出占位文本),不死循环
            if not resp.tool_calls:
                _content = (resp.content or "").strip()
                if not _content and empty_retries < 1:
                    empty_retries += 1
                    retry_msg = Message(role="user", content=EMPTY_FINAL_RETRY_MESSAGE)
                    messages.append(retry_msg)
                    await self.store.append_message(retry_msg, seq, run_id, conversation_id)
                    seq += 1
                    await self._emit(run_id, "MODEL_EMPTY_RETRY", {"step": step})
                    continue
                if looks_like_textual_tool_call(resp.content) and textual_retries < 1:
                    textual_retries += 1
                    retry_msg = Message(role="user", content=TEXTUAL_TOOL_CALL_RETRY_MESSAGE)
                    messages.append(retry_msg)
                    await self.store.append_message(retry_msg, seq, run_id, conversation_id)
                    seq += 1
                    await self._emit(run_id, "MODEL_TEXTUAL_RETRY", {"step": step})
                    continue
                # Plan Mode v2:计划产物轻校验 + 落盘(不改写终稿)
                # v0.3(2026-09-24)升级:优先 Task 契约——会话存在有效 PENDING 任务即计划
                # 成立(标准语义:goal+steps 非空且无伪造进度);无 Task 时退回 md 计划
                # 校验(兼容弱模型不调工具直接输出文本计划的老路径)
                if mode == MODE_PLAN:
                    from otter.plans import plan_is_valid, save_plan

                    valid = False
                    plan_path = None
                    pending_id = ""
                    _t_store = getattr(self.registry, "task_store", None)
                    _t_ctx = getattr(self.registry, "task_ctx", None)
                    if _t_store is not None and _t_ctx:
                        try:
                            from otter.task import pending_plan_is_valid

                            pending = await _t_store.latest_pending_for_conversation(
                                _t_ctx.get("conversation_id", "cli"))
                            if pending is not None and await pending_plan_is_valid(
                                _t_store, _t_ctx.get("conversation_id", "cli"), pending.id
                            ):
                                valid = True
                                pending_id = pending.id
                        except Exception:
                            pass
                    if not valid and plan_is_valid(resp.content or ""):
                        valid = True
                    if valid and not pending_id:
                        plan_path = save_plan(user_message.content or "", resp.content or "")
                    await self._emit(run_id, "PLAN_RESULT", {
                        "valid": valid,
                        "plan_file": str(plan_path) if plan_path else "",
                        "task_id": pending_id,
                    })
                # M3 Run 后反思:确定性门控先过滤,单动作+乐观锁,失败完全隔离
                reflect_note = ""
                if self.memory_bundle:
                    from otter.memory import reflection_should_run
                    from otter.memory_runtime import run_reflection

                    mem_store, core, mem_ctx = self.memory_bundle
                    # 2026-12-28:mem_ctx["reads"]/run_id 已在 run() 入口按 Run 重置,此处不再清空,
                    # 保留本 Run 内 memory_read 形成的乐观锁前置读取记录
                    if reflection_should_run(user_message.content or "", recalled):
                        # v0.3(2026-09-24):反思返回 (note, usage)——usage 进事件供分账;
                        # 反思走 reflection_adapter(便宜模型角色,None=主模型)
                        reflect_note, reflect_usage = await run_reflection(
                            self.reflection_adapter or self.adapter,
                            user_message.content or "", resp.content or "",
                            mem_store, core, mem_ctx,
                        )
                        await self._emit(run_id, "MEMORY_REFLECTION", {
                            "result": reflect_note,
                            "usage_in": reflect_usage[0] if reflect_usage else None,
                            "usage_out": reflect_usage[1] if reflect_usage else None,
                        })
                await self.store.save_checkpoint(run_id, user_message.content or "", "FINISHED")
                await self.store.finish_run(run_id, "completed", STOP_FINAL)
                final = resp.content or ""
                # 2026-11-07 二次空轮占位:重问(EMPTY_FINAL_RETRY)一次后仍无正文,
                # 此前 final=空串无声收尾,GUI 表现为空白回复。改为落占位 assistant
                # 消息(历史回放与实时显示一致);根因多为推理模型思考耗尽输出预算
                if not final.strip():
                    final = EMPTY_FINAL_PLACEHOLDER
                    _ph = Message(role="assistant", content=final)
                    messages.append(_ph)
                    await self.store.append_message(_ph, seq, run_id, conversation_id)
                    seq += 1
                if reflect_note:
                    final += f"\n{reflect_note}"
                return AgentResult(True, final, STOP_FINAL, step, model_calls, total_tool_calls, usage or ModelUsage())

            # M2 Checkpoint:工具轮开始前落档(TOOL_EXECUTION 阶段,pending=本批调用)
            await self.store.save_checkpoint(
                run_id, user_message.content or "", "TOOL_EXECUTION",
                pending_tools=[
                    {"id": t.id, "name": t.name, "arguments": t.arguments} for t in resp.tool_calls
                ],
            )
            for tc in resp.tool_calls:
                # 2026-09-24 协作取消检查点②:每个工具执行前——长 bash/写盘前响应停止,
                # 已完成的工具结果保留在历史里(下一条消息序列合法,可正常续跑)
                if await self._cancel_requested(run_id, step, user_message.content or ""):
                    return AgentResult(False, "用户取消了本次运行。", STOP_CANCELLED, step,
                                       model_calls, total_tool_calls, usage or ModelUsage())
                total_tool_calls += 1
                await self._emit(run_id, "TOOL_STARTED", {"step": step, "name": tc.name, "arguments": tc.arguments})
                tool = self.registry.get(tc.name)
                # 2026-09-24 R5:写盘成功标志——工具结果文本都以 "[otter]" 开头(成功也是
                # "[otter] 已写入…"),前缀区分不了成败,改在真实执行点显式置位
                write_ok = False
                cur_diff = None  # R6:本迭代的文本 diff(make_pdf 无 diff,保持 None)
                if mode == MODE_PLAN and tc.name not in PLAN_TOOLS:
                    # Plan 只读硬校验(白名单外调用在执行层拦截)
                    result_text = f"[otter] PLAN 模式为只读,禁止调用 {tc.name};请仅检索与分析,输出计划。"
                elif tool is not None and tool.deferred and tc.name not in self._activated_tools:
                    # M3 deferred 硬校验:未激活即调用 → 拒绝并引导(执行层拦截)
                    result_text = (f"[otter] 工具 {tc.name} 未激活。请先调用 tool_search 搜索并激活它,"
                                   f"下一步即可使用。")
                elif tool is None:
                    result_text = f"[otter] 错误:不存在名为 {tc.name} 的工具,可用工具:{[t.name for t in self._definitions_for(mode)]}"
                elif self.approval_gate is not None and not await self.approval_gate.resolve(
                    tc.name, tc.arguments
                ):
                    # M2 权限第一层:审批拒绝(含规则 DENY 与未识别输入,fail-closed)
                    await self._emit(run_id, "TOOL_DENIED", {"step": step, "name": tc.name})
                    result_text = f"[otter] 用户未授权执行 {tc.name},本次调用已拒绝。请换一种不越权的方式,或向用户说明为何需要它。"
                else:
                    args = dict(tc.arguments)
                    # M3.5 diff 预览:写类工具落盘前生成 unified diff 并广播——
                    # REPL 打印、GUI 弹卡片采纳后写(说明书 M3.5;写盘由 preview_gate 决定)
                    if tc.name in WRITE_TOOLS:
                        from otter.diffpreview import preview_edit, preview_write

                        if tc.name == "write_file":
                            diff_text = preview_write(str(args.get("path", "")), str(args.get("content", "")))
                        else:
                            diff_text = preview_edit(str(args.get("path", "")),
                                                     str(args.get("old_str", "")), str(args.get("new_str", "")))
                        cur_diff = diff_text  # R6:记录本迭代 diff(FILE_CHANGED 的 diffstat 用)
                        await self._emit(run_id, "DIFF_PREVIEW", {
                            "step": step, "name": tc.name, "path": str(args.get("path", "")),
                            "diff": diff_text[:8000],
                        })
                        if self.preview_gate is not None and not await self.preview_gate(diff_text):
                            await self._emit(run_id, "TOOL_DENIED", {"step": step, "name": tc.name})
                            result_text = "[otter] 用户查看了 diff 并拒绝本次写入,文件未改动。"
                            tool = None  # 跳过执行
                    # 2026-09-23 用户要求:bash 里检测到文件修改操作也要弹确认窗
                    if tc.name == "bash" and tool is not None and self.preview_gate is not None:
                        cmd = str(args.get("command", ""))
                        if _bash_writes_files(cmd):
                            await self._emit(run_id, "DIFF_PREVIEW", {
                                "step": step, "name": "bash", "path": cmd[:100],
                                "diff": f"bash: {cmd[:500]}",
                            })
                            if not await self.preview_gate(f"bash: {cmd[:500]}"):
                                await self._emit(run_id, "TOOL_DENIED", {"step": step, "name": tc.name})
                                result_text = "[otter] 用户拒绝了此 bash 命令(涉及文件修改),未执行。"
                                tool = None
                    # M2 沙箱第三层:bash 经沙箱包装;平台无法强制即拒绝(fail-closed)
                    if tc.name == "bash" and self.sandbox is not None and tool is not None:
                        if not self._sandbox_checked:
                            self._sandbox_ok, self._sandbox_msg = self.sandbox.available()
                            self._sandbox_checked = True
                        if not self._sandbox_ok:
                            result_text = f"[otter] 沙箱不可用,按 fail-closed 拒绝执行:{self._sandbox_msg}"
                            tool = None
                        else:
                            args["command"] = self.sandbox.wrap(str(args.get("command", "")))
                    # 修正(2026-09-23):预览拒绝/沙箱不可用会把 tool 置 None——此前 try 块
                    # 仍然执行 tool.run(None.run)→ AttributeError 覆盖掉拒绝文案(真机暴露);
                    # 改为 tool 非 None 才执行,Evidence/git 只包真实执行
                    if tool is not None:
                        # 2026-11-28 资源边界:loop 级保底超时。bash(30s)/web_fetch(20s)/
                        # MCP(30s) 各自有更短的工具内超时,此上界只兜两类残余风险:新工具
                        # 忘自律、本地 IO 卡死(FIFO/网络挂载盘)。超时转错误文本回喂模型
                        # 自纠;CancelledError 不是 Exception 子类,用户取消语义不受影响。
                        try:
                            _tool_timeout = float(os.environ.get("OTTER_TOOL_TIMEOUT", "120"))
                            result_text = await asyncio.wait_for(tool.run(args), timeout=_tool_timeout)
                            write_ok = True  # 2026-09-24 R5:真实执行且无异常(FILE_CHANGED 用)
                        except asyncio.TimeoutError:
                            result_text = (f"[otter] 错误:工具执行超过 {_tool_timeout:.0f}s "
                                           f"保底上限(OTTER_TOOL_TIMEOUT 可调),已放弃等待;"
                                           f"请缩小范围或分步执行")
                        except Exception as exc:
                            result_text = f"[otter] 错误:工具执行异常 {type(exc).__name__}: {exc}"
                        # M2 Evidence:长结果归档原文,截断文本附取回提示(压缩可逆)
                        from otter.evidence import maybe_archive

                        result_text = await maybe_archive(
                            self.store, run_id, tc.id, tc.name, result_text
                        )
                        # git 自动提交:写类工具成功后(仓库内)——支撑 /undo
                        if (
                            self.git_auto and tc.name in WRITE_TOOLS
                            and not result_text.startswith("[otter] 错误")
                        ):
                            from otter.gitops import auto_commit

                            commit_note = await auto_commit(
                                [str(tc.arguments.get("path", ""))], f"{tc.name}"
                            )
                            if commit_note:
                                result_text += f"\n{commit_note}"
                tool_msg = Message(role="tool", content=result_text, tool_call_id=tc.id, name=tc.name)
                messages.append(tool_msg)
                await self.store.append_message(tool_msg, seq, run_id, conversation_id)
                seq += 1
                # 2026-09-29 巡逻:补 ok 字段——工具级失败此前被吞进 result 文本,
                # events 表无法判成败;判据与 git 自动提交处同款([otter] 错误前缀)。
                # 注:围栏/审批/参数校验等设计性拒绝同样 ok=False,归因在巡逻层做。
                await self._emit(
                    run_id, "TOOL_COMPLETED",
                    {"step": step, "name": tc.name, "result_chars": len(result_text),
                     "ok": not result_text.startswith("[otter] 错误")},
                )
                # 2026-09-23 artifact_publish → 广播含预览数据的产物事件
                if tc.name == "artifact_publish":
                    from pathlib import Path as _P

                    file_path = str(tc.arguments.get("path", ""))
                    name = _P(file_path).name
                    note = str(tc.arguments.get("note", ""))[:100]
                    # 尝试从注册的工具获取 preview 生成器(loop 无 gui 引用,
                    # 通过 artifact 工具实例上的回调注入;失败仅发基本字段)
                    preview = {}
                    art_tool = self.registry.get("artifact_publish")
                    if hasattr(art_tool, "preview_fn") and art_tool.preview_fn:
                        try:
                            preview = art_tool.preview_fn(file_path)
                        except Exception:
                            pass
                    await self._emit(run_id, "ARTIFACT", {
                        "path": file_path, "name": name, "note": note, **preview,
                    })
                # 2026-09-24 R5(用户要求):写类工具成功落盘 → 广播文件变更事件。前端渲染
                # 「📎 已修改 product.py (+2/-1)」链接行(文件名超链接,点击在 chat 内预览)。
                # 成功判定=write_ok(真实执行且无异常;预览拒绝/沙箱拒绝时 tool 为 None 不会置位);
                # diffstat 用本迭代 diff;R6 起 make_pdf 也纳入(二进制无文本 diff → plus/minus 置 None)
                if (tc.name in WRITE_TOOLS or tc.name == "make_pdf") and write_ok:
                    from pathlib import Path as _P

                    file_path = str(tc.arguments.get("path", ""))
                    if cur_diff is not None:
                        plus = sum(1 for ln in cur_diff.splitlines()
                                   if ln.startswith("+") and not ln.startswith("+++"))
                        minus = sum(1 for ln in cur_diff.splitlines()
                                    if ln.startswith("-") and not ln.startswith("---"))
                    else:
                        plus = minus = None  # make_pdf 等二进制产物:不带 diffstat
                    file_preview = {}
                    _art = self.registry.get("artifact_publish")
                    if hasattr(_art, "preview_fn") and _art.preview_fn:
                        try:
                            file_preview = _art.preview_fn(file_path)
                        except Exception:
                            pass  # 预览生成失败仅发基本字段,前端点击时可按需补拉
                    await self._emit(run_id, "FILE_CHANGED", {
                        "path": file_path, "name": _P(file_path).name,
                        "action": "已创建" if tc.name in ("write_file", "make_pdf") else "已修改",
                        "plus": plus, "minus": minus, **file_preview,
                    })

                signature = (tc.name, json.dumps(tc.arguments, ensure_ascii=False, sort_keys=True))
                signature_counts[signature] += 1
                if signature_counts[signature] >= _REPEAT_LIMIT:
                    await self._emit(run_id, "RUN_STOPPED", {"reason": STOP_REPEATED, "signature": signature[0]})
                    await self.store.save_checkpoint(run_id, user_message.content or "", "FINISHED")
                    await self.store.finish_run(run_id, "completed", STOP_REPEATED)
                    return AgentResult(
                        False,
                        f"检测到同一工具调用({tc.name})以相同参数连续执行 {_REPEAT_LIMIT} 次,已终止以防止循环。",
                        STOP_REPEATED, step, model_calls, total_tool_calls, usage or ModelUsage(),
                    )
            # 2026-11-14 长线任务步级位点:工具轮全部收尾=步边界,消息序列此刻协议
            # 合法(尾部为 tool 结果),回调外部位点记录器落盘;异常静默隔离——
            # 位点写失败只损失可恢复性,不得反噬正在执行的任务主流程
            if step_recorder is not None:
                try:
                    await step_recorder(step, messages, state)
                except Exception:
                    pass

        # 收尾专用步:零工具表,从结构上杜绝再调工具(+1 收尾步)
        # 2026-09-23 套件化:文案移至 prompts.py(文案不变)
        await self._emit(run_id, "RUN_FINALIZING", {"step": max_steps})
        messages.append(Message(role="user", content=MAX_STEPS_FINAL_MESSAGE))
        try:
            resp = await self.adapter.complete_stream(self._build_view(messages, state), tools=None, on_text_delta=on_text_delta)
        except ModelRetryExhausted as exc:
            # 2026-10-02:与主循环同款耗尽分支(收尾步同样受 RetryingAdapter 保护)
            await self._emit(run_id, "MODEL_ERROR", {
                "error": str(exc)[:500], "retries_exhausted": True, "attempts": exc.attempts})
            await self.store.finish_run(run_id, "failed", STOP_ERROR)
            return AgentResult(False, f"收尾调用失败:{exc}", STOP_ERROR, max_steps, model_calls, total_tool_calls, usage or ModelUsage())
        except Exception as exc:
            await self.store.finish_run(run_id, "failed", STOP_ERROR)
            return AgentResult(False, f"收尾调用失败:{exc}", STOP_ERROR, max_steps, model_calls, total_tool_calls, usage or ModelUsage())
        model_calls += 1
        _acc(resp.usage)
        # v0.3(2026-09-24):收尾步也发 MODEL_COMPLETED 事件(带 finalizing 标记)——
        # 此前收尾调用零事件,Trace 分账漏记最后一次模型调用
        await self._emit(run_id, "MODEL_COMPLETED", {
            "step": max_steps, "finalizing": True,
            "content_chars": len(resp.content or ""), "tool_calls": [],
            "usage_in": resp.usage.input_tokens, "usage_out": resp.usage.output_tokens,
        })
        final_msg = Message(role="assistant", content=resp.content or "")
        messages.append(final_msg)
        await self.store.append_message(final_msg, seq, run_id, conversation_id)
        await self.store.save_checkpoint(run_id, user_message.content or "", "FINISHED")
        await self.store.finish_run(run_id, "completed", STOP_MAX_STEPS)
        return AgentResult(True, resp.content or "(收尾步无输出)", STOP_MAX_STEPS, max_steps, model_calls, total_tool_calls, usage or ModelUsage())
