"""Otter 桌面 GUI v7 — pywebview + HTML 渲染(2026-09-22,用户批准的路线)。

取代 Tkinter(Tk 复刻 CSS 已到技术天花板,用户四轮反馈观感不足后的换道决策):
- 前端 otter/web/(index.html + style.css + app.js):样式参数为本项目自有设计规格,
  CSS/JS 代码自写;图标为 lucide 官方 SVG 内联(ISC 许可)。
- Python 侧:pywebview JsApi 桥(js→python)+ evaluate_js 回推(python→js);
  流式 delta 经 120ms 时间窗节流合并,避免高频跨桥调用。
- 多会话/滚动压缩/事件流逻辑沿用 v5/v6;线程模型:pywebview 主线程 +
  asyncio 后台线程(与 Tk 版一致)。
- 依赖:+pywebview(说明书 M-GUI 依赖红线已同步修订为"Pillow + pywebview 两个轻依赖")。
"""

from __future__ import annotations

import asyncio
import json
import os  # 2026-09-24 会话页工作区切换:chdir 真切换用
import re
import sqlite3
import sys
import threading
import time
from pathlib import Path

import webview

from otter import __version__
from otter.config import Config
from otter.loop import MODE_NORMAL, MODE_PLAN, AgentLoop, SummaryState
from otter.models.types import Message
from otter.store import Store
from otter.tools.builtin import builtin_registry

WEB_DIR = Path(__file__).parent / "web"
# 2026-09-23 深夜教训:WKWebView 对 file:// 的 **index.html 本体**也缓存——子资源的
# ?v= 再怎么 bump,入口页不变就整套旧资源照常服务(用户看到"界面没变")。修法:
# 窗口 URL 自带构建戳,每次改 web/ 时与 index.html 内 ?v= 一起同步 bump 这里。
WEB_BUILD = "evaltoggle1"  # 2026-12-22:设置页新增外部评测写入桌面版开关(同步 bump 防 WKWebView 缓存旧前端)


def _eval_prefs_path() -> Path:
    """2026-12-22 新增:外部评测偏好持久化文件路径(~/.otter/eval_prefs.json)。"""
    return Path.home() / ".otter" / "eval_prefs.json"


def _read_eval_prefs() -> dict:
    """2026-12-22 新增:读取外部评测记录开关(坏文件/缺失时安全回退默认关闭)。"""
    p = _eval_prefs_path()
    if not p.is_file():
        return {"record_eval_to_gui": False}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return {"record_eval_to_gui": bool(data.get("record_eval_to_gui", False))}
    except (OSError, json.JSONDecodeError, TypeError):
        return {"record_eval_to_gui": False}


def _write_eval_prefs(record_eval_to_gui: bool) -> dict:
    """2026-12-22 新增:将设置页开关状态持久化到 ~/.otter/eval_prefs.json。"""
    p = _eval_prefs_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    payload = {"record_eval_to_gui": bool(record_eval_to_gui)}
    p.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return payload


class DiffGateSession:
    """2026-09-24 用户要求(R7):文件修改确认不再逐次弹窗——同目录(同层级)的修改
    允许一次,本会话内该目录后续修改直接放行;bash 写文件为会话级一次允许。
    纯逻辑独立成类:可离线测试,不依赖窗口。"""

    def __init__(self) -> None:
        self.ok_dirs: set[str] = set()   # 已放行的目录(绝对路径)
        self.bash_ok = False             # bash 写文件:会话内已放行
        self.last = ("", "")             # 最近一次 DIFF_PREVIEW 的 (name, path)

    def record(self, name: str, path: str) -> None:
        """loop 在调 gate 前必发 DIFF_PREVIEW 事件(带 name/path),经 on_event 记录。"""
        self.last = (str(name or ""), str(path or ""))

    def _key_dir(self, path: str) -> str:
        return str(Path(path).expanduser().resolve().parent)

    def allowed(self) -> bool:
        name, path = self.last
        if name == "bash":
            return self.bash_ok
        return self._key_dir(path) in self.ok_dirs

    def mark_allowed(self) -> None:
        name, path = self.last
        if name == "bash":
            self.bash_ok = True
        else:
            self.ok_dirs.add(self._key_dir(path))
DELTA_FLUSH_MS = 0.12  # 流式跨桥节流窗口


class OtterWebGui:
    def __init__(self, config: Config) -> None:
        self.config = config
        self.db_path = Path.cwd() / ".otter" / "otter.db"
        # 2026-09-24 最近工作区(用户要求):查看根——历史/记忆/交付物三个只读页
        # 从这里取数据,切换只影响"查看",对话与写入仍绑启动目录(不做 chdir)
        self.view_root = Path.cwd()
        # 2026-09-24 会话页工作区切换(用户要求"开不同的工作区"):当前工作区根——
        # switch_workspace 真切换(chdir+Store 重开)后更新;默认=启动目录
        self.workspace_root = Path.cwd()

        self.current_cid: int | None = None
        self.history: list[Message] = []
        self.summary_state: SummaryState | None = None
        # 2026-09-23 常驻 Plan/Act 开关(用户要求):会话级模式,与 REPL 裸 /plan 语义一致;
        # 不随会话切换重置;下一次 submit 生效,运行中切换不影响当前 run
        self.mode = MODE_NORMAL
        self.memory_bundle: tuple | None = None  # M3:记忆包(会话级复用)
        self._activated: set | None = None       # M3:tool_search 激活名单(会话级)
        self.session_cache: dict[int, tuple[list[Message], SummaryState]] = {}

        self.loop = asyncio.new_event_loop()
        self.loop_thread = threading.Thread(target=self._run_loop, daemon=True)
        self.adapter = None  # 2026-09-24 起:具体类型由 build_adapter 工厂决定(原生/兼容层)
        self.store: Store | None = None
        self.window: webview.Window | None = None

        self._delta_buf: list[str] = []
        self._delta_next_flush = 0.0
        self._current_future = None  # 2026-09-22:运行中任务的句柄(停止键用)
        self._diffwin = None          # 2026-09-23:独立 diff 确认窗(懒创建)
        # 2026-09-24 运行中取消:当前 Run 的 AgentLoop 引用与取消事件(stop_task 两段式用)
        self._agent_loop = None
        self._cancel_event = None
        # 2026-09-24 R7:写确认的会话级放行记忆(同目录一次允许,本会话不再逐次弹窗)
        self.gate_session = DiffGateSession()

        self.loop_thread.start()

    # ════════════════════════ 基础设施 ════════════════════════

    def _run_loop(self) -> None:
        asyncio.set_event_loop(self.loop)
        self.loop.run_forever()

    def _js(self, method: str, arg) -> None:
        """安全回推:JSON 序赛化参数后调前端 otterUI.<method>;窗口未就绪则丢弃。
        注意(2026-09-23 #44 教训):pywebview 会把 JS 异常包成返回值静默吞掉,
        跨桥契约改动必须走 --gui-artifact-probe 的 DOM 断言验证,不能只看无异常。"""
        if self.window is None:
            return
        try:
            self.window.evaluate_js(f"otterUI.{method}({json.dumps(arg, ensure_ascii=False)})")
        except Exception:
            pass

    def _js_await(self, method: str, arg, timeout_s: float = 180.0) -> bool:
        """带回结果的回推。修正(2026-09-23):pywebview 的 evaluate_js **不会等待 Promise**
        (直接返回 None)——此前 diff 卡片的采纳 Promise 永远读不到,GUI 里每次写盘都被
        误判为"拒绝"(真机暴露:用户报告无法修改文件)。改为:JS 侧把 Promise 结果写进
        window.__pending,Python 轮询直到 done 或超时(fail-closed)。"""
        if self.window is None:
            return False
        import time as _time

        payload = json.dumps(arg, ensure_ascii=False)
        try:
            self.window.evaluate_js(
                f"(function(){{ window.__pending = {{done:false, val:null}};"
                f" Promise.resolve(otterUI.{method}({payload}))"
                f"  .then(function(v){{ window.__pending = {{done:true, val: v === true || v === 'true'}}; }})"
                f"  .catch(function(){{ window.__pending = {{done:true, val:false}}; }}); }})();"
            )
            deadline = _time.monotonic() + timeout_s
            while _time.monotonic() < deadline:
                got = self.window.evaluate_js(
                    "window.__pending ? (window.__pending.done ? String(window.__pending.val) : 'pending') : 'none'"
                )
                if got == "true":
                    self.window.evaluate_js("window.__pending = null")
                    return True
                if got == "false":
                    self.window.evaluate_js("window.__pending = null")
                    return False
                _time.sleep(0.15)
            self.window.evaluate_js("window.__pending = null")
            return False  # 超时=fail-closed(用户未点击)
        except Exception:
            return False

    def _on_delta(self, s: str) -> None:
        """流式增量:时间窗合并后跨桥(高频 evaluate_js 会卡渲染)。"""
        self._delta_buf.append(s)
        now = time.monotonic()
        if now >= self._delta_next_flush:
            self._delta_next_flush = now + DELTA_FLUSH_MS
            self._js("onDelta", "".join(self._delta_buf))
            self._delta_buf.clear()

    # ════════════════════════ 后台(asyncio 线程)════════════════════════

    async def _init_backend(self) -> None:
        self.store = Store()
        await self.store.open()
        # 2026-09-24 起 adapter 经工厂装配(Anthropic 原生 / OpenAI 兼容二选一)
        from otter.models import build_adapter

        self.adapter = build_adapter(self.config.base_url, self.config.api_key, self.config.model,
                                     provider=self.config.provider, max_tokens=self.config.max_tokens,
                                     temperature=self.config.temperature, top_p=self.config.top_p)  # 2026-10-13 采样透传
        # v0.3(2026-09-24):反思走便宜模型角色(OTTER_SUMMARY_MODEL;空=复用主模型)
        self.reflection_adapter = (
            self.adapter if not self.config.summary_model
            else build_adapter(self.config.base_url, self.config.api_key, self.config.summary_model,
                               provider=self.config.provider, max_tokens=self.config.max_tokens,
                               temperature=self.config.temperature, top_p=self.config.top_p)
        )
        convs = await self._conv_payload()
        self._js("onBackendReady", {"model": self.config.model, "conversations": convs})

    async def _conv_payload(self) -> list[dict]:
        # 2026-11-04 limit 50→200:GAIA 全量评测导入 127 条会话后,默认 50 会把
        # 列表截断(含原有日常会话被挤出),侧栏需要看到全部会话
        convs = await self.store.list_conversations(limit=200)
        # 2026-09-23 历史排版要求:副行 =「9月23日 19:35 · 3 轮对话」
        out = []
        for c in convs:
            label = time.strftime("%m月%d日 %H:%M", time.localtime(c["updated_at"])).lstrip("0")
            rounds = f"{c['rounds']} 轮对话" if c.get("rounds") else None
            out.append({"id": c["id"], "title": c["title"], "active": c["id"] == self.current_cid,
                        "pinned": c.get("pinned", False),  # 2026-09-28 置顶标记(前端📌)
                        "sub": " · ".join(x for x in (label, rounds) if x)})
        return out

    async def _run_task(self, prompt: str) -> None:
        assert self.adapter and self.store
        if self.summary_state is None:
            self.summary_state = SummaryState()
        if self.current_cid is None:
            self.current_cid = await self.store.new_conversation()
            await self.store.touch_conversation(self.current_cid, title=prompt[:20])
        cid = self.current_cid
        run_id = await self.store.new_run()
        self._pending_compact = None  # 2026-11-03 压缩卡防丢:本 run 的补发载荷(见收尾)

        async def on_event(type_: str, payload: dict) -> None:
            # R7:loop 调 gate 前必发 DIFF_PREVIEW(name/path)——记录用于同目录放行判定
            if type_ == "DIFF_PREVIEW":
                self.gate_session.record(payload.get("name", ""), payload.get("path", ""))
            # 2026-11-03 压缩卡防丢:CONTEXT_COMPACTED 在 run 极早期(首次调模型前)跨桥,
            # E2E 复现偶发与前端 submit 状态机竞争丢卡(事件已落库而上屏失败)——
            # 先暂存,run 收尾补发一次,前端按 run_id 去重(最多一张卡)
            if type_ == "CONTEXT_COMPACTED":
                self._pending_compact = {"type": "CONTEXT_COMPACTED", **payload}
            self._js("onEvent", {"type": type_, **payload})

        async def diff_preview_gate(diff_text: str) -> bool:
            # 2026-09-23 用户点名:diff 确认走**独立弹窗**(diffwin.html,采纳才写盘;
            # 超时/窗口被关=fail-closed 拒绝)。此前主窗卡片链路多次断裂,独立窗口链路最短。
            # 2026-09-24 R7(用户要求):不再逐次弹窗——同目录允许一次,本会话内直接放行;
            # bash 写文件为会话级一次允许。
            if self.gate_session.allowed():
                return True
            ok = await asyncio.to_thread(self._diffwin_ask, diff_text)
            if ok:
                self.gate_session.mark_allowed()
            return ok

        try:
            # M2+M3(2026-09-22):审批/沙箱/Evidence + 记忆包 + repo map + deferred 工具
            from otter.assembly import build_full, build_gate, make_sandbox

            if self._activated is None:
                self._activated = set()  # tool_search 激活名单(会话级,与 loop 共享)
            registry, memory_bundle = build_full(self.store, activated=self._activated,
                                                 adapter=self.adapter)
            # 2026-09-23:给 artifact_publish 注入预览回调(loop 发事件时调用)
            _art = registry.get("artifact_publish")
            if _art is not None:
                _art.preview_fn = self._artifact_preview
            # 2026-09-29 L2:给 dispatch 可写子代理注入主审批通道——子代理写盘
            # 弹同款 diff 卡片,批/拒不落地与主代理同语义(与 preview_fn 同注入模式)
            # 2026-09-29 L3:orchestrate 编排的 worker 写入同走此通道
            # 2026-09-29 过程可视化:event_sink=主 on_event 闭包——子代理/各角色
            # 的事件(via 标记)实时进主界面;DIFF_PREVIEW 经此进 gate_session,
            # 子代理写盘同样享受"同目录一次放行"会话记忆
            _disp = registry.get("dispatch")
            if _disp is not None:
                _disp.set_gates(preview_gate=diff_preview_gate,
                                approval_gate=build_gate(window=self.window),
                                event_sink=on_event)
            _orch = registry.get("orchestrate")
            if _orch is not None:
                _orch.set_gates(preview_gate=diff_preview_gate,
                                approval_gate=build_gate(window=self.window),
                                event_sink=on_event)
            # 2026-10-25 explore 可视化补强:此前只有 dispatch/orchestrate 注入,
            # explore 内部事件只落库不上报——主界面最长 300 秒黑盒,现在同款注入
            _exp = registry.get("explore")
            if _exp is not None:
                _exp.set_gates(event_sink=on_event)
            if self.memory_bundle is None:
                self.memory_bundle = memory_bundle
            # 2026-09-24 运行中取消:保留 AgentLoop 实例引用 + 每 Run 新建 cancel event
            # (stop_task 先优雅 request_cancel,检查点生效;0.6s 未退再硬 cancel 兜底)
            self._cancel_event = asyncio.Event()
            # 2026-09-29 修复:GUI 漏传 instructions——AGENTS.md 分层指令此前只在
            # CLI/库形态生效,GUI 用户级规则从未注入(装配盲点,与 engine 同源)
            from otter.agents_md import load_instructions
            from otter.context.summarizer import RollingSummarizer

            agent = AgentLoop(
                self.adapter, registry, self.store,
                instructions=load_instructions(),
                approval_gate=build_gate(window=self.window),
                preview_gate=diff_preview_gate,
                sandbox=make_sandbox(self.config.sandbox),
                memory_bundle=self.memory_bundle,
                activated_tools=self._activated,  # 修正:与 ToolSearchTool 同一对象
                run_budget=self.config.run_budget,
                # 2026-11-03 修复:GUI 漏传压缩四件套——AgentLoop 默认 summarizer=None,
                # 压缩机制在 GUI 会话整体旁路(实测 GUI 四轮长对话零压缩;与 2026-09-29
                # "GUI 漏传 instructions" 同款装配盲点);补齐后与 CLI/engine 同源,
                # OTTER_COMPRESS=0 关闭语义保持一致,摘要模型复用 reflection_adapter
                summarizer=RollingSummarizer(self.reflection_adapter) if self.config.compress else None,
                context_budget=self.config.context_budget,
                trigger_ratio=self.config.trigger_ratio,
                keep_recent=self.config.keep_recent,
                # v0.3:反思走便宜模型角色(与 CLI 同配置)
                reflection_adapter=getattr(self, "reflection_adapter", None),
            )
            self._agent_loop = agent
            result = await agent.run(
                self.history, Message(role="user", content=prompt), run_id, self.config.max_steps,
                on_text_delta=self._on_delta,
                on_event=on_event, summary_state=self.summary_state, conversation_id=cid,
                mode=self.mode,  # 2026-09-23 常驻 Plan/Act 开关:PLAN=只读白名单+计划存盘(loop 既有机制)
                cancel_event=self._cancel_event,  # 2026-09-24:协作取消(GUI 停止键)
            )
            if self._delta_buf:  # 收尾前冲干净残留 buffer
                self._js("onDelta", "".join(self._delta_buf))
                self._delta_buf.clear()
            self.history.append(Message(role="user", content=prompt))
            self.history.append(Message(role="assistant", content=result.final_text))
            await self.store.touch_conversation(cid)
            self._js("onConversations", await self._conv_payload())
            # 2026-09-22 用户要求:GUI 屏蔽流式裸文本只显示"思考中"——
            # 最终全文随 onDone 一次性下发,前端统一做 markdown 渲染
            # 2026-10-15 新增:onDone 携带本轮真实 token 用量(前端在助手气泡尾部
            # 显示);沿用 ModelUsage"未知即 None"口径——厂商未返回的字段原样传 None,不伪装成 0
            self._js("onDone", {"summary": result.summary(), "final_text": result.final_text,
                                "usage_in": result.usage.input_tokens,
                                "usage_out": result.usage.output_tokens})
            # 2026-11-03 压缩卡防丢兜底:onDone 后补发本 run 压缩事件(前端 run_id 去重;
            # 正常时序事件已即时上屏,此处补发被去重吞掉;仅竞争丢失时兜底上屏)
            if getattr(self, "_pending_compact", None):
                self._js("onEvent", self._pending_compact)
                self._pending_compact = None
            # 2026-11-03 熔断留痕 GUI 闭环:预算硬停的 Run 当场自动归档事故包并
            # 推送 RUN_BUDGET_ARCHIVED,前端弹"熔断+归档路径+现场摘要"卡。归档
            # 从此不依赖用户记得跑 --patrol;失败静默不影响主结果
            if result.stop_reason == "run_budget_exceeded":
                try:
                    payload = await archive_budget_incident(
                        self.store, run_id, result, Path.cwd())
                    if payload:
                        self._js("onEvent", payload)
                except Exception:
                    pass
            # 2026-10-26 A2 补缺:GUI 接技能簇挖掘入口——CLI(repl)早有,GUI 是主入口
            # 却没接,提炼闭环在 GUI 断头(技能只进不出)。与 repl 同款:凑满一批
            # Completed Task 触发,反思级模型挖掘,失败静默不影响主结果
            if result.ok and agent.adapter is not None:
                try:
                    from otter.skill_learning import maybe_run_mining

                    task_store = getattr(agent.registry, "task_store", None)
                    if task_store is not None:
                        note = await maybe_run_mining(
                            getattr(agent, "reflection_adapter", None) or agent.adapter,
                            task_store, self.store)
                        if note:
                            # 2026-11-03 人审前移:推送附结构化候选清单(含 id),前端
                            # 渲染"是否形成 skill?"提示卡并就地审阅。此前只推纯文本
                            # note 且前端无 SKILL_DISTILLED 分支——提示静默丢失,用户须
                            # 主动 /skill cand 才知道有候选,反馈环断在最后一米
                            from otter.skill_learning import (SkillCandidateStatus,
                                                              SkillCandidateStore)
                            cands = [{
                                "id": c.id, "name": c.proposed_name,
                                "action": c.action.value, "description": c.description,
                                "source_count": len(c.source_task_ids),
                            } for c in SkillCandidateStore().list(
                                status=SkillCandidateStatus.PENDING)]
                            self._js("onEvent", {"type": "SKILL_DISTILLED",
                                                 "note": note, "candidates": cands})
                except Exception:
                    pass
        except asyncio.CancelledError:
            # 2026-09-22 用户要求:思考中的停止键——取消运行中的任务,诚实落终态
            # 2026-09-24:终态 interrupted → cancelled(协作取消/硬取消/REPL Ctrl+C 三路统一)
            await self.store.finish_run(run_id, "cancelled", "stopped")
            self._js("onStopped", "")
        except Exception as exc:
            await self.store.finish_run(run_id, "failed", "error")
            self._js("onError", f"{type(exc).__name__}: {exc}")

    # ════════════════════════ JsApi(js → python)════════════════════════

    def _api(self):
        gui = self

        class Api:
            def ready(self):  # 前端握手:触发后端初始化与首推
                asyncio.run_coroutine_threadsafe(gui._init_backend(), gui.loop)

            def submit(self, prompt: str):
                # 修复(2026-09-23,六轮 E2E 定位):开窗即提交时 ready() 可能尚未完成后端
                # 初始化,_run_task 的 assert 静默崩溃(future 无人 await 异常蒸发)→ UI 卡死。
                # 改为:等后端就绪(兜底自初始化),异常显式回传 onError,句柄可停止。
                async def _safe_start():
                    try:
                        # 2026-11-02 chat 内斜杠命令拦截:/skill batch <N> 热切换
                        # 挖掘门槛——GUI 无 REPL 命令层,不拦截会直发模型当普通消息。
                        # 复用 skill_learning 同一函数(与 CLI /skill batch 同路径),
                        # 回执走 onDone 即时收口(前端 submit 已 setBusy,onDone 负责复位)
                        if prompt.startswith("/skill batch"):
                            from otter.skill_learning import _batch_size, set_batch_size
                            parts = prompt.split()
                            if len(parts) >= 3 and parts[2].isdigit() and int(parts[2]) >= 2:
                                msg = set_batch_size(int(parts[2]))
                            else:
                                msg = (f"当前挖掘门槛:{_batch_size()}"
                                       f"(/skill batch <N> 切换,N≥2)")
                            gui._js("onDone", msg)
                            return
                        for _ in range(60):  # 最多等 30s 后端就绪
                            if gui.adapter is not None and gui.store is not None:
                                break
                            await asyncio.sleep(0.5)
                        if gui.adapter is None or gui.store is None:
                            await gui._init_backend()  # 兜底:ready() 丢失时自初始化
                        await gui._run_task(prompt)
                    except asyncio.CancelledError:
                        pass  # 停止键路径,onStopped 由 _run_task 内部处理或此处静默
                    except Exception as exc:
                        gui._js("onError", f"{type(exc).__name__}: {exc}")

                fut = asyncio.run_coroutine_threadsafe(_safe_start(), gui.loop)
                gui._current_future = fut  # 停止键可取消的句柄

            def stop_task(self):
                """2026-09-22:思考中停止;2026-09-24 升级为两段式:
                ①优雅——经事件循环线程 set 取消 event,下一个检查点(Step 开头/工具前)
                优雅收尾,在途工具不被硬切;②0.6s 未退再 fut.cancel() 硬停兜底
                (检查点之间的长流式调用/长 bash 只能硬切,Checkpoint 仍保留可 --resume)"""
                agent = getattr(gui, "_agent_loop", None)
                if agent is not None and gui.loop is not None:
                    asyncio.run_coroutine_threadsafe(agent.request_cancel(), gui.loop)
                fut = getattr(gui, "_current_future", None)

                def _hard():
                    if fut is not None and not fut.done():
                        fut.cancel()

                import threading
                threading.Timer(0.6, _hard).start()  # 延迟硬停:给优雅检查点让路

            def toggle_mode(self):
                """2026-09-23 常驻 Plan/Act 开关:翻转会话级模式并回推前端同步
                (单一事实源在 Python;运行中切换不影响当前 run)"""
                gui.mode = MODE_PLAN if gui.mode != MODE_PLAN else MODE_NORMAL
                gui._js("onMode", {"mode": gui.mode})

            def new_conversation(self):
                if gui.current_cid is not None:
                    gui.session_cache[gui.current_cid] = (gui.history, gui.summary_state)
                gui.current_cid = None
                gui.history = []
                gui.summary_state = None

            def switch_conversation(self, cid: int):
                # 调试探针(2026-09-22):排查"1→2 后切不回 1"——记录每次进入的 cid/当前值/路径
                print(f"[switch] enter cid={cid} current={gui.current_cid} "
                      f"cache_keys={sorted(gui.session_cache)}", flush=True)
                if cid == gui.current_cid or not gui.store:
                    print(f"[switch] early-return (same={cid == gui.current_cid}, "
                          f"no_store={gui.store is None})", flush=True)
                    return
                if gui.current_cid is not None:
                    gui.session_cache[gui.current_cid] = (gui.history, gui.summary_state)
                gui.current_cid = cid
                if cid in gui.session_cache:
                    # 修复(2026-09-22):cache 只恢复会话上下文(history/摘要状态);
                    # 界面渲染此前在 cache 路径漏发 onHistory,导致"切得走切不回"
                    gui.history, gui.summary_state = gui.session_cache[cid]
                    path = "cache"
                else:
                    gui.history, gui.summary_state = [], SummaryState()
                    path = "fresh"
                # 完整消息(含 ⚡ 工具过程行)统一从库取,保证任何路径的回看格式一致
                fut = asyncio.run_coroutine_threadsafe(
                    gui.store.load_conversation_messages(cid, include_tools=True), gui.loop
                )
                full = fut.result(timeout=5)
                if path == "fresh":
                    gui.history = [m for m in full if m.role in ("user", "assistant")]
                # 2026-10-15 新增:回放同样显示每轮真实 token 用量——从事件库按 Run
                # 汇总后挂到各轮最后一条 assistant 消息上(与实时 onDone 同一显示);
                # 无用量数据的旧消息不带 usage 键,前端不显示该行
                usage_rows = _conv_replay_usage(gui.db_path, cid, len(full))
                # 2026-11-03 回放补压缩卡:CONTEXT_COMPACTED 只在 events 表,消息回放
                # 此前不含它(用户切回旧会话看不到压缩痕迹,截图反馈定位);按 run 归属
                # 插到该轮消息末尾,前端 role=compact 分支渲染(与实时同款,run_id 去重)
                _compact_at: dict[int, dict] = {}  # full 索引 → 压缩载荷
                try:
                    # switch 在 JsApi 线程(store 是 async,须 run_coroutine_threadsafe 调度)
                    _fut_idx = asyncio.run_coroutine_threadsafe(
                        gui.store.conversation_message_index(cid), gui.loop)
                    _idx = _fut_idx.result(timeout=5)
                    _fut_comp = asyncio.run_coroutine_threadsafe(
                        gui.store.load_conversation_compactions(cid), gui.loop)
                    _by_run = _fut_comp.result(timeout=5)
                    _last_pos: dict[int, int] = {}
                    for _i, (_mid, _mrun) in enumerate(_idx):
                        if _mrun is not None and _i < len(full):
                            _last_pos[_mrun] = _i
                    for _rid, _pl in _by_run.items():
                        if _rid in _last_pos:
                            _compact_at[_last_pos[_rid]] = _pl
                except Exception:
                    _compact_at = {}  # 增强路径,失败不阻断回放
                _items = []
                for i, m in enumerate(full):
                    _items.append({"role": m.role, "content": m.content, "name": m.name,
                                   "usage_in": usage_rows[i]["in"] if usage_rows[i] else None,
                                   "usage_out": usage_rows[i]["out"] if usage_rows[i] else None})
                    if i in _compact_at:
                        _p = _compact_at[i]
                        _items.append({"role": "compact", "run_id": _p.get("run_id"),
                                       "covered": _p.get("covered"), "compressions": _p.get("compressions"),
                                       "summary": _p.get("summary")})
                gui._js("onHistory", _items)
                # 2026-09-29 用户要求(界面能打开文件):回放后补发本会话的文件变更
                # 链接行——链接行此前只在实时事件渲染,重启/切会话回放时不重建,
                # 界面上没有文件入口,想看文件只能去 Finder(真机反馈"文件打不开")
                fut = asyncio.run_coroutine_threadsafe(
                    gui.store.load_conversation_file_changes(cid), gui.loop
                )
                try:
                    files = fut.result(timeout=5)
                except Exception:
                    files = []  # 取失败不阻断回放(链接行是增强,不是主路径)
                if files:
                    gui._js("onHistoryFiles", files)
                print(f"[switch] switched to {cid} via {path}, history={len(gui.history)}", flush=True)
                fut = asyncio.run_coroutine_threadsafe(gui._conv_payload(), gui.loop)
                gui._js("onConversations", fut.result(timeout=5))

            def pin_conversation(self, cid: int, pinned: bool):
                """置顶/取消置顶(2026-09-28 会话⋯菜单):落库+回推列表(排序服务端定)。"""
                async def _do():
                    if gui.store is None:
                        return False
                    ok = await gui.store.pin_conversation(cid, bool(pinned))
                    gui._js("onConversations", await gui._conv_payload())
                    return ok

                fut = asyncio.run_coroutine_threadsafe(_do(), gui.loop)
                try:
                    return fut.result(timeout=5)
                except Exception:
                    return False

            def rename_conversation(self, cid: int, title: str):
                """重命名(2026-09-28 会话⋯菜单·内联编辑提交):复用 touch 的标题
                更新;回推列表让所有端看到新名字。"""
                async def _do():
                    if gui.store is None:
                        return False
                    title = (title or "").strip()[:80]
                    if not title:
                        return False
                    await gui.store.touch_conversation(cid, title=title)
                    gui._js("onConversations", await gui._conv_payload())
                    return True

                fut = asyncio.run_coroutine_threadsafe(_do(), gui.loop)
                try:
                    return fut.result(timeout=5)
                except Exception:
                    return False

            def delete_conversation(self, cid: int):
                """删除单个会话(2026-09-28 用户要求):删库+清缓存;删的是当前
                会话时现场一并复位(等价于"新建"),并回推会话列表。"""
                async def _do_delete():
                    if gui.store is None:
                        return
                    deleted = await gui.store.delete_conversation(cid)
                    gui.session_cache.pop(cid, None)
                    if gui.current_cid == cid:
                        # 删的是正在看的会话:清空对话区,回到待机态
                        gui.current_cid = None
                        gui.history = []
                        gui.summary_state = None
                        gui._js("onHistory", [])
                        gui._js("onConversations", await gui._conv_payload())
                        gui._js("onMode", {"mode": gui.mode})
                        gui._js("onDone", {"summary": "会话已删除", "final_text": ""})
                    elif deleted:
                        gui._js("onConversations", await gui._conv_payload())
                    return deleted

                fut = asyncio.run_coroutine_threadsafe(_do_delete(), gui.loop)
                try:
                    return fut.result(timeout=5)
                except Exception:
                    return False

            def get_runs(self):
                # 2026-09-24 最近工作区:历史页按查看根(view_root)读,默认=启动目录
                return _runs_rows(gui, db_path=gui.view_root / ".otter" / "otter.db")

            def get_workspaces(self):
                """2026-09-24 最近工作区(用户要求):列出 ~/.otter 登记的最近工作区。
                current=当前工作区(2026-09-24 会话页可真切换,标记跟 workspace_root 走),
                viewing=历史页的查看根——前端据此渲染两个下拉。"""
                from otter.workspaces import list_workspaces

                items = list_workspaces()
                home = str(Path.home())
                for it in items:
                    it["current"] = it["path"] == str(gui.workspace_root)
                    it["viewing"] = it["path"] == str(gui.view_root)
                    # 路径展示缩写:家目录前缀替换为 ~,下拉里省宽度(纯显示用)
                    it["display"] = "~" + it["path"][len(home):] if it["path"].startswith(home) else it["path"]
                return items

            def switch_workspace(self, path: str):
                """2026-09-24 会话页工作区切换(用户要求:像历史页一样,会话列表正上方
                放下拉;切过去=在那个工作区干活——新会话/发消息/写文件都属新根)。
                真切换:chdir + Store 重开 + 会话级状态清空;运行中任务未结束拒绝切换。
                同步等切换完成再返回(前端拿到 ok 时新根已生效,随后拉数据无时序竞争)。"""
                p = Path(path).expanduser()
                if not p.is_dir():
                    return {"ok": False, "reason": "目录不存在"}
                fut = getattr(gui, "_current_future", None)
                if fut is not None and not fut.done():
                    return {"ok": False, "reason": "任务运行中,结束后再切换"}

                async def _switch():
                    if gui.store is not None:
                        await gui.store.close()
                    os.chdir(p.resolve())
                    gui.workspace_root = Path.cwd()
                    gui.db_path = gui.workspace_root / ".otter" / "otter.db"
                    gui.view_root = gui.workspace_root  # 查看根跟随(历史/记忆/交付物同区)
                    gui.store = Store()
                    await gui.store.open()
                    # 会话级状态全部清空(换区不能串):当前会话/上下文缓存/记忆包/
                    # 写盘放行记忆/工具激活名单
                    gui.current_cid = None
                    gui.history = []
                    gui.summary_state = None
                    gui.session_cache.clear()
                    gui.memory_bundle = None
                    gui.gate_session = DiffGateSession()
                    gui._activated = None
                    # 新区进最近清单(与启动登记同一函数)
                    from otter.workspaces import register_workspace
                    register_workspace(gui.workspace_root)
                    convs = await gui._conv_payload()
                    gui._js("onBackendReady", {"model": gui.config.model, "conversations": convs})
                    gui._js("onMode", {"mode": gui.mode})

                asyncio.run_coroutine_threadsafe(_switch(), gui.loop).result(timeout=8)
                return {"ok": True, "path": str(gui.workspace_root)}

            def pick_workspace(self):
                """2026-09-24 新建/打开工作区(用户要求:下拉里没有的目标目录也能进)。
                弹系统目录选择框(FOLDER_DIALOG,框内可新建文件夹)→ 选完走真切换;
                取消/失败返回 ok=False 不动现状。
                修正:pywebview 6.x 的 create_file_dialog 是**窗口实例方法**(非模块函数)。"""
                if gui.window is None:
                    return {"ok": False, "reason": "窗口未就绪"}
                try:
                    dirs = gui.window.create_file_dialog(webview.FOLDER_DIALOG, allow_multiple=False)
                except Exception as exc:
                    return {"ok": False, "reason": f"目录选择框异常:{exc}"}
                if not dirs:
                    return {"ok": False, "reason": "已取消"}
                return self.switch_workspace(str(dirs[0]))

            def set_view_workspace(self, path: str):
                """切换查看工作区(只影响历史/记忆/交付物三个只读页)。
                目录不存在或没有 .otter 库则拒绝(ok=False,前端保持原选中)。"""
                p = Path(path).expanduser()
                if not p.is_dir() or not (p / ".otter" / "otter.db").is_file():
                    return {"ok": False, "path": str(gui.view_root)}
                gui.view_root = p.resolve()
                return {"ok": True, "path": str(gui.view_root)}

            def get_memory(self):
                """2026-09-24 长期记忆页:纯读快照(双层记忆 Core/Ordinary 的 GUI 入口);
                2026-09-24 最近工作区:按查看根读取"""
                return _memory_payload(gui.view_root / ".otter" / "memory")

            def get_artifacts(self):
                """2026-09-24 交付物页:index.jsonl 纯读倒序(最新在前);
                2026-09-24 最近工作区:按查看根读取"""
                return _artifacts_payload(root=gui.view_root / ".otter" / "artifacts")

            def get_skills(self):
                """2026-10-26 技能页:转正+候选两区快照,按查看根读取(与其他只读页同口径)"""
                return _skills_payload(root=gui.view_root / ".otter" / "skills")

            def review_skill_candidate(self, cand_id: str, accept: bool):
                """2026-11-03 GUI 人审闭环(用户需求:挖掘提示卡/技能页按钮就地转正,
                不再绕 CLI):直调 skill_learning.review 同一 Human Gate——候选校验、
                写 SKILL.md、落状态全复用,GUI 只做入口不做第二套审批逻辑"""
                from otter.skill_learning import review

                return review(str(cand_id).strip().lower(), bool(accept))

            def get_run_detail(self, run_id: int):
                return _run_detail(gui, run_id,
                                   db_path=gui.view_root / ".otter" / "otter.db")

            def open_artifact(self, name: str, how: str = "open"):
                """GUI 产物卡片三通道:open(OS 默认)/ finder / vscode"""
                from otter.artifact import open_artifact as _open

                return _open(name, how)

            def preview_file(self, path: str):
                """2026-09-24 R5:文件链接点击的按需预览——FILE_CHANGED 事件 payload
                缺预览字段时(如 CLI 场景生成的旧事件),前端点击时经此补拉"""
                return gui._artifact_preview(path)

            def get_eval_prefs(self):
                """2026-12-22 新增:返回外部评测记录开关状态(供设置页初始化)。"""
                return _read_eval_prefs()

            def set_eval_record_gui(self, enabled: bool):
                """2026-12-22 新增:设置页切换外部评测写入桌面版开关并持久化到磁盘。"""
                return _write_eval_prefs(bool(enabled))

            def get_settings(self):
                eval_on = _read_eval_prefs().get("record_eval_to_gui", False)
                return (
                    f"otter v{__version__} — GUI v7(HTML 渲染)\n"
                    f"{'─' * 46}\n"
                    f"模型端点   {gui.config.base_url}\n"
                    f"模型       {gui.config.model}\n"
                    f"最大步数   {gui.config.max_steps}\n"
                    f"工作区     {Path.cwd()}\n"
                    f"查看       {gui.view_root}\n"  # 2026-09-24 最近工作区:当前查看根(≠工作区=跨区查看历史)
                    f"事件库     {gui.db_path}\n"
                    f"评测入库   {'已开启（写独立工作区，关长期记忆）' if eval_on else '已关闭（临时目录隔离不留痕）'}\n\n"
                    f"v7(2026-09-22):pywebview + 自写 HTML/CSS;\n"
                    f"图标 lucide(ISC)内联。实现代码全部自写。"
                )

        return Api()

    def _set_dock_icon(self) -> None:
        """2026-09-23 用户要求:macOS Dock/状态栏图标从默认 Python 火箭换成水獭 🦦。
        图标源=otter/web/otter_icon.png(PIL 从 Apple Color Emoji 位图 160px 渲染后
        放大 512,离线生成);经 pyobjc(pywebview 6 macOS 既有依赖)设给 NSApplication。
        仅 darwin 生效;失败打 stderr 不再纯静默(2026-09-24 真机暴露:此前
        imageWithContentsOfFile_ 类方法根本不存在,AttributeError 被 pass 吞掉,
        图标从未设置成功——Dock 一直显示白色占位,白色彩排了两轮才定位到这)。"""
        if sys.platform != "darwin":
            return
        try:
            import AppKit

            icon = WEB_DIR / "otter_icon.png"
            if not icon.is_file():
                print("[otter] dock icon: 文件缺失", file=sys.stderr)
                return
            # 修正(2026-09-24):NSImage 无 +imageWithContentsOfFile: 类方法,
            # 正确写法是 alloc().initWithContentsOfFile_()
            img = AppKit.NSImage.alloc().initWithContentsOfFile_(str(icon.resolve()))
            if img is None:
                print("[otter] dock icon: NSImage 加载失败", file=sys.stderr)
                return
            AppKit.NSApplication.sharedApplication().setApplicationIconImage_(img)
        except Exception as exc:
            print(f"[otter] dock icon: 设置失败 {type(exc).__name__}: {exc}", file=sys.stderr)

    def run(self) -> None:
        # 2026-09-24 反转再确认:用户要水獭图标——恢复调用(此前一次"恢复默认"反而
        # 使 Dock 变成白色占位,pywebview 无 bundle 图标时 Dock 即显示空白)
        self._set_dock_icon()  # 水獭图标(otter/web/otter_icon.png)
        self.window = webview.create_window(
            # 2026-09-24 回滚:?b= 查询串会让 WKWebView 拒载 file:// 入口页(窗口全白,
            # 真机暴露)——入口页缓存改用 no-cache meta(见 index.html),URL 保持素 file://
            "otter", url=str(WEB_DIR / "index.html"), js_api=self._api(),
            width=1160, height=780, min_size=(920, 620),
        )
        # 2026-09-23 定版:独立 diff 确认窗**懒创建**(仅当模型要写文件时弹出);
        # 常驻秒表已按用户要求移回 chat 内"正在思考中(已思考 Xs)"行(纯前端 setInterval)
        webview.start()

    # ── 2026-09-23 Chat 内嵌文件预览(类 Codex Desktop)──
    IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}
    CODE_EXTS = {".py": "python", ".js": "javascript", ".ts": "typescript", ".go": "go",
                 ".rs": "rust", ".java": "java", ".c": "c", ".cpp": "cpp", ".h": "c",
                 ".sh": "bash", ".rb": "ruby", ".sql": "sql"}
    TEXT_EXTS = {".txt", ".md", ".csv", ".json", ".yml", ".yaml", ".toml",
                 ".html", ".css", ".xml", ".ini", ".cfg", ".conf", ".log"}

    def _artifact_preview(self, path: str) -> dict:
        """按扩展名生成预览 payload(纯 Python,无 evaluate_js)。"""
        p = Path(path)
        if not p.is_file():
            return {"preview_type": "binary", "name": p.name, "size": 0}
        ext = p.suffix.lower()
        size = p.stat().st_size

        if ext in self.IMAGE_EXTS:
            try:
                import base64
                import io

                from PIL import Image as PILImage

                img = PILImage.open(p)
                img.thumbnail((600, 600))
                buf = io.BytesIO()
                img.convert("RGB").save(buf, "JPEG", quality=80)
                b64 = base64.b64encode(buf.getvalue()).decode()
                return {"preview_type": "image", "name": p.name, "size": size,
                        "mime": "image/jpeg", "data": b64}
            except Exception:
                pass  # PIL 失败降级为 binary

        if ext == ".pdf":
            return {"preview_type": "pdf", "name": p.name, "size": size,
                    "file_url": f"file://{p.resolve()}"}

        lang = self.CODE_EXTS.get(ext)
        if lang or ext in self.TEXT_EXTS:
            try:
                text = p.read_text(encoding="utf-8", errors="replace")[:4000]
                lines = text.split("\n")[:40]
                return {"preview_type": "code" if lang else "text",
                        "name": p.name, "size": size,
                        "lang": lang or "", "content": "\n".join(lines)}
            except Exception:
                pass

        return {"preview_type": "binary", "name": p.name, "size": size,
                "ext": ext or "file"}

    def _diffwin_ask(self, diff_text: str, timeout_s: float = 300.0) -> bool:
        """独立弹窗确认(2026-09-23 第六版,用户要求):简洁提问式确认,不展示 diff 细节。
        "otter 需要修改您计算机上的文件,请问可以执行吗?" + [允许] [拒绝]。"""
        import tempfile

        doc = """<!doctype html><html><head><meta charset="utf-8"><title>确认</title>
<style>
*{margin:0;padding:0;box-sizing:border-box}
body{background:#f3f5f9;color:#182233;font-family:-apple-system,"PingFang SC",sans-serif;
     display:flex;flex-direction:column;align-items:center;justify-content:center;height:100vh;padding:20px}
.icon{font-size:32px;margin-bottom:12px}
.q{font-size:14px;font-weight:600;color:#182233;text-align:center;margin-bottom:20px;line-height:1.5}
.btns{display:flex;gap:12px}
button{border:none;border-radius:8px;padding:10px 28px;font:600 13px inherit;cursor:pointer;transition:opacity .1s}
button:hover{opacity:.85}
.ok{background:#4f73d9;color:#fff} .no{background:#c95555;color:#fff}
</style></head><body>
<div class="icon">🦦</div>
<div class="q">otter 需要修改您计算机上的文件<br>请问可以执行吗？<br><span style="font-size:11px;color:#8490a1;font-weight:400">允许后,本次会话同目录的修改将不再询问</span></div>
<div class="btns">
<button class="ok" onclick="pywebview.api.verdict('ok')">允许</button>
<button class="no" onclick="pywebview.api.verdict('no')">拒绝</button>
</div>
</body></html>"""
        tmp = tempfile.NamedTemporaryFile(suffix=".html", delete=False, mode="w", encoding="utf-8")
        tmp.write(doc)
        tmp.close()

        result = {"v": None}

        class DiffApi:
            def verdict(self, v):
                # 2026-09-24 修复(0.2.0 验收轮真机暴露"点窗无响应"):verdict 只记
                # 结果,窗口销毁统一由 _diffwin_ask 收尾时对自己创建的窗执行——
                # 旧版在此 destroy gui._diffwin,重入时它可能已指向新一轮窗口:
                # 误杀新窗,而用户点的本窗失去关闭者,点击后无任何反应
                result["v"] = v

        # 2026-09-24 修复:重入保护(代际计数)。上一轮弹窗未被处理时(用户未点/
        # 探针先超时),新调用会销毁旧窗并顶替引用,但旧调用的等待循环仍挂满
        # 300s 且与新调用结果串线。旧循环发现自己被顶替即刻返回 False,由新窗接管。
        self._diffwin_gen = getattr(self, "_diffwin_gen", 0) + 1
        gen = self._diffwin_gen

        def _close(w) -> None:
            try:
                w.destroy()
            except Exception:
                pass

        try:
            if self._diffwin is not None:
                _close(self._diffwin)
                self._diffwin = None
            w = webview.create_window(
                # 2026-09-24 R7 后续:加了"同目录不再询问"提示行后内容变高,180 窗高
                # 裁掉按钮——加高到 230 并稍加宽,保证两键完整可见
                "otter 确认", url=f"file://{tmp.name}", width=320, height=230,
                js_api=DiffApi())
            self._diffwin = w
        except Exception:
            return False

        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if gen != getattr(self, "_diffwin_gen", gen):
                _close(w)  # 已被更新一轮弹窗顶替:本窗作废,干净退出
                return False
            if result["v"] == "ok":
                _close(w)
                return True
            if result["v"] == "no":
                _close(w)
                return False
            time.sleep(0.3)
        _close(w)
        return False


async def archive_budget_incident(store, run_id: int, result, workspace: Path) -> dict | None:
    """2026-11-03 预算硬停自动归档:此前事故包只能 CLI --patrol 手动留存,GUI 是
    主入口却熔断了不留痕,.otter/incidents/ 始终为空——"留痕可回查"断在主路径。
    此处复用 incident.archive_incident 当场归档(自带去重:同 Run 目录已存在跳过),
    返回推送用 payload(带 README 摘要);失败返回 None,调用方静默——留痕动作
    绝不反过来打断主流程(与 patrol"失败静默"同语义)。"""
    from otter.incident import archive_incident

    run_row = next((r for r in await store.recent_runs(1.0) if r["id"] == run_id), None)
    if run_row is None:  # recent_runs 时间窗捞不到时兜底(字段对齐 store 行结构)
        run_row = {"id": run_id, "status": "failed",
                   "stop_reason": "run_budget_exceeded",
                   "started_at": None, "finished_at": None, "parent_run_id": None}
    path = await archive_incident(store, run_row, [
        {"kind": "failed", "severity": "high",
         "detail": f"Run #{run_id} 失败(status=failed, stop=run_budget_exceeded)"},
        {"kind": "budget", "severity": "medium",
         "detail": f"Run #{run_id} 触发费用预算硬停(OTTER_RUN_BUDGET)"}], workspace)
    if path is None:
        return None
    readme = (path / "README.md").read_text(encoding="utf-8")[:4000]  # 截断防超长推送
    usage = getattr(result, "usage", None)
    return {"type": "RUN_BUDGET_ARCHIVED", "run_id": run_id,
            "path": str(path), "readme": readme,
            "usage_in": getattr(usage, "input_tokens", None),
            "usage_out": getattr(usage, "output_tokens", None)}


def _db_ro(path: Path) -> sqlite3.Connection | None:
    if not path.is_file():
        return None
    try:
        return sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=0.3)
    except sqlite3.Error:
        return None


def _conv_replay_usage(db_path: Path, cid: int, expect: int) -> list[dict | None]:
    """2026-10-15 新增:回放路径的每轮 token 用量(onHistory 用量行的数据源)。

    从事件库按 Run 汇总真实用量,挂到各轮 Run 的最后一条 assistant 消息上——
    与实时 onDone 的 AgentResult.usage 同口径:主模型调用(MODEL_COMPLETED)+
    上下文压缩(CONTEXT_COMPACTED);反思与子代理记在各自的 Run 下,天然不混入。
    返回与 load_conversation_messages(include_tools=True) 同序(ORDER BY id)的列表:
    挂点消息为 {"in": x, "out": y},其余为 None;厂商未返回的字段保持 None(未知即
    未知,不伪装 0——SQL 的 SUM 会静默丢 NULL,故在 Python 侧逐事件累计)。
    行数对不齐(写入竞态/旧库)时整份放弃全 None:用量是增强显示,不阻断回放。"""
    from otter.models.types import ModelUsage

    out: list[dict | None] = [None] * expect
    db = _db_ro(db_path)
    if db is None or expect <= 0:
        return out
    try:
        rows = db.execute(
            "SELECT id, role, run_id FROM messages WHERE conversation_id=? ORDER BY id", (cid,)
        ).fetchall()
        if len(rows) != expect:
            return out  # 与 load_conversation_messages 的行序对不上:放弃标注
        idx_by_id: dict[int, int] = {}        # message_id → 在 full 中的下标
        last_asst: dict[int, int] = {}        # run_id → 该 Run 最后一条 assistant 消息 id
        for i, (mid, role, run_id) in enumerate(rows):
            idx_by_id[mid] = i
            if role == "assistant" and run_id is not None:
                last_asst[run_id] = mid  # ORDER BY id:后见覆盖前见即"最后一条"
        if not last_asst:
            return out
        runs = tuple(last_asst)
        ph = ",".join("?" * len(runs))
        acc = {rid: ModelUsage(0, 0) for rid in runs}
        seen: set[int] = set()  # 实际发生过模型调用/压缩的 Run(无事件的 Run 不显示)
        # 用量在 payload_json 里(事件表无独立列);坏行跳过不阻断(与 _artifacts_payload 同容错)
        for rid, payload_json in db.execute(
            f"SELECT run_id, payload_json FROM events WHERE run_id IN ({ph}) "
            "AND type IN ('MODEL_COMPLETED','CONTEXT_COMPACTED') ORDER BY id", runs
        ):
            try:
                p = json.loads(payload_json or "{}")
            except json.JSONDecodeError:
                continue
            acc[rid].add(ModelUsage(p.get("usage_in"), p.get("usage_out")))
            seen.add(rid)
        for rid, mid in last_asst.items():
            if rid in seen:
                u = acc[rid]
                out[idx_by_id[mid]] = {"in": u.input_tokens, "out": u.output_tokens}
        return out
    except sqlite3.Error:
        return out
    finally:
        db.close()


def _memory_payload(root: Path | None = None) -> dict:
    """长期记忆页数据快照(2026-09-24 新增 GUI 页,第一版只读+搜索)。
    纯读:Core 经 CoreMemory.load;Ordinary 直接 glob+解析 front matter,
    刻意**不**实例化 FileMemoryStore——其构造带 mkdir/建 FTS 索引的写副作用,
    查看页不应触发任何写。archived 条目只在 archive/ 子目录,天然不进本快照。"""
    from otter.memory import CoreMemory

    root = root or (Path.cwd() / ".otter" / "memory")
    core: list[dict] = []
    if (root / "CORE.md").is_file():
        core = CoreMemory(root).load()
    entries: list[dict] = []
    active_dir = root / "active"
    if active_dir.is_dir():
        for p in sorted(active_dir.glob("M*.md")):
            try:
                text = p.read_text(encoding="utf-8")
            except OSError:
                continue  # 单文件损坏不阻断整页
            m = re.match(r"^---\n(.*?)\n---\n(.*)$", text, re.DOTALL)
            if not m:
                continue
            meta = dict(re.findall(r"^(\w+):\s*(.*)$", m.group(1), re.M))
            if meta.get("status", "active") != "active":
                continue  # 与 FileMemoryStore.list_active 同口径:非 active 不展示
            entries.append({
                "mid": meta.get("id", p.stem), "title": meta.get("title", ""),
                "summary": meta.get("summary", ""), "content": m.group(2).strip(),
                "revision": int(meta.get("revision", 1) or 1),
                "access_count": int(meta.get("access_count", 0) or 0),
                "mtime": time.strftime("%m月%d日 %H:%M", time.localtime(p.stat().st_mtime)),
            })
    return {"root": str(root), "core": core, "entries": entries}


def _skills_payload(root: Path | None = None) -> dict:
    """技能页数据快照(2026-10-26 新增 GUI 页)。两区:
    - confirmed:root/.otter/skills/*/SKILL.md(front matter 解析 + 正文全文,技能文件
      本身 KB 级,整篇直带免二次拉取;坏文件跳过不阻断,与 _artifacts_payload 同容错)
    - candidates:root 的兄弟目录 .otter/skill-learning/candidates/*.json(挖掘出的
      簇候选)。2026-11-03 修路径 bug:此前误读 root/candidates/(v0.4 簇挖掘上线
      起候选实际落在 skill-learning/,旧路径恒空——空对空无人发现,真机蒸馏出
      首个候选才暴露);字段同步对齐 SkillCandidate(id/proposed_name/procedure 数组)。
    刻意不经 skills._skills_root():其带 mkdir 写副作用,查看页不应触发写。
    2026-10-26 最近工作区:root 参数=工作区 .otter/skills 根(默认当前工作区)。"""
    import re as _re

    base = root or (Path.cwd() / ".otter" / "skills")
    confirmed: list[dict] = []
    if base.is_dir():
        for p in sorted(base.glob("*/SKILL.md")):
            try:
                text = p.read_text(encoding="utf-8")
            except OSError:
                continue
            m = _re.match(r"^---\n(.*?)\n---\n", text, _re.DOTALL)
            if not m:
                continue
            meta = dict(_re.findall(r"^(\w+):\s*(.*)$", m.group(1), _re.M))
            confirmed.append({
                "name": meta.get("name", p.parent.name),
                "description": meta.get("description", ""),
                "created_from": meta.get("created_from", ""),
                "created": meta.get("created", ""),
                "body": text[m.end():].strip(),
            })
    candidates: list[dict] = []
    # 2026-11-03 修 bug:候选在 .otter/skill-learning/candidates/(base 的兄弟目录),
    # 非此前误读的 base/candidates/;id 必带(前端审阅按钮定位候选要用)
    cand_dir = base.parent / "skill-learning" / "candidates"
    if cand_dir.is_dir():
        for p in sorted(cand_dir.glob("*.json")):
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                continue
            proc = data.get("procedure") or []
            candidates.append({
                "id": p.stem,  # 文件名即候选 id(12 位 hex)
                "name": data.get("proposed_name", ""),
                "action": data.get("action", ""),
                "status": data.get("status", ""),
                "description": data.get("description", ""),
                "procedure": "\n".join(proc) if isinstance(proc, list) else str(proc),
                "created": data.get("created", ""),
            })
    return {"confirmed": confirmed, "candidates": candidates}


def _artifacts_payload(limit: int = 50, root: Path | None = None) -> list[dict]:
    """交付物页数据快照(2026-09-24 新增 GUI 页)。纯读 index.jsonl 倒序(最新在前);
    刻意**不**经 artifact.list_artifacts——其 _artifacts_root() 带 mkdir 写副作用,
    查看页不应触发写。坏行跳过(与 list_artifacts 同容错)。
    2026-09-24 最近工作区:root 参数=artifacts 根目录(默认当前工作区的 .otter/artifacts)。"""
    p = (root or (Path.cwd() / ".otter" / "artifacts")) / "index.jsonl"
    if not p.is_file():
        return []
    out: list[dict] = []
    for line in reversed(p.read_text(encoding="utf-8").strip().splitlines()):
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out[:limit]


def _runs_rows(gui: "OtterWebGui", db_path: Path | None = None) -> list[dict]:
    """历史记录行(2026-09-24 R8 用户要求:一整个 chat 会话整理成一条历史记录,
    不再每句话/每个 run 一条)。按会话分组聚合:
    - 摘要 = 会话标题(conversations.title,空则取首条用户消息)
    - 已完成 = 该会话全部 run 完成;否则如实标 中断/失败/进行中(按严重度取其一)
    - 模式 = 最近一次 run 的模式;时间 = 最近活动;ids 列带「会话 #id · N 次运行」
    - 无会话归属的旧 run 保留单条(点行展开 Trace 兜底)
    2026-09-24 最近工作区:db_path 参数=查看工作区的事件库(默认启动目录,兼容旧行为)"""
    db = _db_ro(db_path or gui.db_path)
    if db is None:
        return []
    try:
        runs = db.execute(
            "SELECT id, status, stop_reason, started_at, finished_at, parent_run_id "
            "FROM runs ORDER BY id"
        ).fetchall()
        titles = dict(db.execute("SELECT id, title FROM conversations").fetchall())
        groups: dict = {}   # key=会话id 或 ("run", rid) → 聚合
        for rid, status, stop, started, finished, parent_rid in runs:
            msg = db.execute(
                "SELECT conversation_id, content FROM messages "
                "WHERE run_id=? AND role='user' ORDER BY sequence LIMIT 1", (rid,)
            ).fetchone()
            ev = db.execute(
                "SELECT payload_json FROM events WHERE run_id=? AND type='MODEL_STARTED' "
                "ORDER BY id LIMIT 1", (rid,)
            ).fetchone()
            try:
                mode = "计划" if ev and json.loads(ev[0] or "{}").get("mode") == "plan" else "普通"
            except json.JSONDecodeError:
                mode = "普通"
            cid = msg[0] if msg else None
            key = cid if cid is not None else ("run", rid)
            g = groups.setdefault(key, {"statuses": [], "stops": [], "last_ts": 0.0,
                                        "last_mode": "普通", "first_user": "", "count": 0})
            g["statuses"].append(status)
            g["stops"].append(stop or "")
            g["count"] += 1
            if not g["first_user"]:
                g["first_user"] = " ".join(((msg[1] if msg else "") or "").split())[:80]
            # 2026-10-25 子代理归属:本 run 自身是子代理 run 时记父归属
            # (parent_run_id 已落库但此前从未展示;🦦 前缀行让用户一眼确认派过子代理)
            if parent_rid is not None:
                g["sub_of"] = parent_rid
            ts = finished or started
            if ts > g["last_ts"]:
                g["last_ts"], g["last_mode"] = ts, mode
        out = []
        for key, g in groups.items():
            st = g["statuses"]
            # 会话级状态(按严重度):进行中 > 失败 > 取消/中断 > 全完成
            # 2026-09-24:新增 cancelled 归组(协作取消统一终态;interrupted 仅存于旧库记录)
            if any(s == "running" for s in st):
                label, kind, done = "进行中", "run", False
            elif any(s == "failed" for s in st):
                label, kind, done = "失败", "err", False
            elif any(s in ("cancelled", "interrupted") for s in st):
                label, kind, done = "取消", "warn", False
            else:
                label, kind, done = "完成", "ok", True
            cid = key if not isinstance(key, tuple) else None
            summary = (titles.get(cid) or g["first_user"] or
                       (f"Run #{key[1]}" if isinstance(key, tuple) else f"会话 #{cid}"))
            # 2026-10-25 子代理 run 单独行加 🦦 前缀与父归属,用户可一眼确认
            # "当时确实派了子代理"(parent_rid 记在组内首个 run 上)
            sub_of = g.get("sub_of")
            if sub_of is not None:
                summary = f"🦦 子代理(属 Run #{sub_of})· {summary}"
            out.append({
                "id": cid if cid is not None else key[1],
                "conv": cid,
                "summary": summary, "mode": g["last_mode"],
                "label": label, "kind": kind, "done": done,
                "count": g["count"],
                "time": time.strftime("%m月%d日 %H:%M", time.localtime(g["last_ts"])).lstrip("0"),
                "_ts": g["last_ts"],  # 2026-11-04 新增:数值时间戳,专供下行排序使用
            })
        # 2026-11-04 修排序 bug:原以格式化时间字符串作排序键,而字符串经 lstrip("0")
        # 美化后("09月29日"→"9月29日")字典序 "9月29日" > "11月04日",倒序时 9 月的
        # 旧记录全部浮到 11 月之前;改为按数值时间戳倒序,保证越晚的排越前
        out.sort(key=lambda r: r["_ts"], reverse=True)
        return out[:200]
    except sqlite3.Error:
        return []
    finally:
        db.close()


def _run_detail(gui: "OtterWebGui", run_id: int, db_path: Path | None = None) -> str:
    # 2026-09-24 最近工作区:db_path 参数=查看工作区的事件库(默认启动目录,兼容旧行为)
    db = _db_ro(db_path or gui.db_path)
    if db is None:
        return "(无事件库)"
    lines = [f"Run #{run_id} — Trace", "=" * 46]
    try:
        events = db.execute(
            "SELECT type, payload_json, created_at FROM events WHERE run_id=? ORDER BY id", (run_id,)
        ).fetchall()
        tokens_in = tokens_out = 0
        tools: dict[str, int] = {}
        for type_, payload_json, ts in events:
            p = json.loads(payload_json or "{}")
            hhmmss = time.strftime("%H:%M:%S", time.localtime(ts))
            if type_ == "MODEL_STARTED":
                lines.append(f"{hhmmss}  ▶ step {p.get('step')} 模型调用")
            elif type_ == "MODEL_COMPLETED":
                tokens_in += p.get("usage_in") or 0
                tokens_out += p.get("usage_out") or 0
                t = p.get("tool_calls") or []
                lines.append(f"{hhmmss}  ✔ step {p.get('step')} 完成 · 输出 {p.get('content_chars', 0)} 字符"
                             + (f" · 调用 {', '.join(t)}" if t else ""))
            elif type_ == "TOOL_STARTED":
                args = str(p.get("arguments", {}))
                lines.append(f"{hhmmss}  ⚡ {p.get('name')} {args[:90]}")
            elif type_ == "TOOL_COMPLETED":
                n = p.get("name", "?")
                tools[n] = tools.get(n, 0) + 1
            elif type_ == "MODEL_ERROR":
                lines.append(f"{hhmmss}  ✘ {p.get('error', '')}")
            elif type_ == "RUN_FINALIZING":
                lines.append(f"{hhmmss}  ! 收尾专用步(零工具)")
            # 2026-10-25 子代理边界事件:Trace 里直接呈现派出/收回与结论摘要
            # (父事件流已由 _announce 落库;子 run 也在 runs 表挂了 parent_run_id)
            elif type_ == "SUBAGENT_STARTED":
                via = p.get("via", "?")
                lines.append(f"{hhmmss}  🦦 派出子代理 {via}(Run #{p.get('run_id', '?')}):"
                             f" {str(p.get('task', ''))[:80]}")
            elif type_ == "SUBAGENT_COMPLETED":
                via = p.get("via", "?")
                lines.append(f"{hhmmss}  🦦 子代理 {via} 完成 · {p.get('steps', '?')} 步 · "
                             f"{p.get('duration', '?')}s · 结论:{str(p.get('result', ''))[:80]}")
        # 2026-10-25 派出清单:该 run 名下的全部子 run(含 orchestrate 各角色),
        # 用户点开 Trace 即可核实"确实派了子代理"
        subs = db.execute(
            "SELECT id, status FROM runs WHERE parent_run_id=? ORDER BY id", (run_id,)
        ).fetchall()
        if subs:
            lines += ["", "── 派出子代理 ──"] + [
                f"Run #{sid} · {status}" for sid, status in subs]
        lines += ["", f"tokens: {tokens_in} in / {tokens_out} out",
                  "工具统计: " + (" · ".join(f"{k}×{v}" for k, v in tools.items()) or "无")]
        # v0.3(2026-09-24):Trace 分账——主模型/压缩/反思各行其责
        # (Run Detail 同口径;旧库事件无 usage 键的行记 0)
        from otter.trace import summarize_run_usage

        ledger = summarize_run_usage(
            [{"type": t, "payload": json.loads(pj or "{}")} for t, pj, _ in events])
        lines += ["", "── 分账 ──",
                  f"主模型    {ledger['main_agent']['input']}in/{ledger['main_agent']['output']}out"
                  f"({ledger['main_agent']['calls']} 次)",
                  f"上下文压缩 {ledger['context_summary']['input']}in/{ledger['context_summary']['output']}out"
                  f"({ledger['context_summary']['calls']} 次)",
                  f"记忆反思  {ledger['memory_reflection']['input']}in/{ledger['memory_reflection']['output']}out"
                  f"({ledger['memory_reflection']['calls']} 次)"]
    except sqlite3.Error as exc:
        lines.append(f"读取失败:{exc}")
    finally:
        db.close()
    return "\n".join(lines)


def _probe_coroutine(gui: "OtterWebGui") -> None:
    """诊断模式(--gui-probe):在真实 GUI 的窗口/线程模型里跑 evaluate_js 真值探针。"""
    import time as _t

    async def run():
        # 2026-09-24 修复(0.2.0 验收轮暴露):窗口创建是异步的,冷启动可超过固定
        # sleep——原版只取一次 gui.window,窗口慢时 w 恒 None,全部 DOM 断言假死
        # (evaluate_js 抛 NoneType)。改为轮询等窗口(≤30s),再等前端就绪。
        w = None
        for _ in range(60):
            w = gui.window
            if w is not None:
                break
            await asyncio.sleep(0.5)
        if w is None:
            print("[probe] 窗口 30s 未就绪,放弃(探针环境异常)", flush=True)
            return []
        await asyncio.sleep(1.0)  # 窗口在,再等前端
        rows = []

        def probe(name, js):
            try:
                val = w.evaluate_js(js)
            except Exception as exc:
                val = f"<EXC {type(exc).__name__}: {exc}>"
            rows.append((name, val))
            print(f"[{name}] → {val!r}", flush=True)

        print("\n===== evaluate_js 地面真值(真实 GUI 窗口)=====", flush=True)
        probe("A1 同步表达式 1+1", "1+1")
        probe("A2 Promise.resolve(5)", "Promise.resolve(5)")
        probe("A3 otterUI", "typeof otterUI")
        probe("A3b onDiffPreview", "typeof (otterUI && otterUI.onDiffPreview)")
        probe("A3c esc", "typeof esc")
        probe("A3d showDiffCard", "typeof showDiffCard")
        probe("A3e marked", "typeof marked")
        probe("A5 注入错误捕获", "window.__errLog=[]; window.onerror=function(m){window.__errLog.push(String(m)); return false}; 'ok'")
        probe("A4 onDiffPreview 调用", "otterUI.onDiffPreview({name:'probe', path:'x.py', diff:'@@ -1 +1 @@'})")
        await asyncio.sleep(0.6)
        probe("A4b diff卡片数", "document.querySelectorAll('.diff-card').length")
        probe("A4c 前端错误日志", "JSON.stringify(window.__errLog)")
        probe("A6 __pending", "window.__pending ? JSON.stringify(window.__pending) : 'none'")
        print("===== 判定 =====", flush=True)
        print(f"A1={rows[0][1]!r} A2={rows[1][1]!r} esc={rows[4][1]!r}", flush=True)
        w.destroy()

    asyncio.run_coroutine_threadsafe(run(), gui.loop)


def _e2e_coroutine(gui: "OtterWebGui") -> None:
    """端到端测试(--gui-e2e):真实提交任务 → 轮询 diff 卡片 → 脚本点采纳/拒绝 → 验磁盘。
    2026-09-23 教训落地:GUI 验收必须走 DOM 断言,不靠人眼。"""

    async def run():
        import time as _t
        from pathlib import Path as _P

        # 2026-09-24 修复(0.2.0 验收轮暴露):窗口创建是异步的,冷启动可超过固定
        # sleep——原版只取一次 gui.window,窗口慢时 w 恒 None,全部 DOM 断言假死
        # (evaluate_js 抛 NoneType)。改为轮询等窗口(≤30s),再等前端就绪。
        w = None
        for _ in range(60):
            w = gui.window
            if w is not None:
                break
            await asyncio.sleep(0.5)
        if w is None:
            print("[probe] 窗口 30s 未就绪,放弃(探针环境异常)", flush=True)
            return
        await asyncio.sleep(2.5)  # 窗口在,再等前端(原时序保留)
        target = _P.cwd() / "gui_e2e.txt"
        verdict = []

        def js(expr):
            try:
                return w.evaluate_js(expr)
            except Exception as exc:
                return f"<EXC {exc}>"

        def step(name, ok, detail=""):
            verdict.append((name, ok))
            print(f"[{'PASS' if ok else 'FAIL'}] {name} {detail}", flush=True)

        await asyncio.sleep(2.5)
        # E2E 前置:错误捕获双通道(onerror 抓同步,unhandledrejection 抓 async——
        # 2026-09-23 E2E 暴露:async 内异常 onerror 抓不到,导致断点一直隐身)
        js("window.__errLog=[]; window.onerror=function(m){window.__errLog.push('onerror:'+m); return false};"
           "window.addEventListener('unhandledrejection', function(e){window.__errLog.push('rejection:'+(e.reason&&e.reason.stack||e.reason))}); 'ok'")
        # 修正(2026-09-23 E2E 时序):必须等 window.pywebview 就绪再提交——
        # 首版提交早于 pywebviewready,任务根本没到 Python(上一轮 0/2 的根因)
        api_ready = False
        for _ in range(40):
            if str(js("typeof window.pywebview")) == "object":
                api_ready = True
                break
            await asyncio.sleep(0.5)
        step("pywebview api 就绪", api_ready)
        if not api_ready:
            w.destroy()
            return

        async def submit_and_wait_diffwin(task, timeout_s=150, want=""):
            """直连 api.submit + 轮询独立窗 diff 内容非空 + 秒表在走。
            want=目标文件名(判卡用,2026-09-29):确认窗文案不含文件名,探针此前
            "见卡就点"——模型先跑 bash 探路时把 bash 确认卡当目标卡点掉,真正的
            edit_file 卡无人点被代际顶替拒绝(连续两轮 5/8 假失败同模式)。改判
            gate_session.last:探路 bash 卡点允许消掉继续等,目标写卡才返回。"""
            import json as _json

            payload = _json.dumps(task, ensure_ascii=False)
            js(f"(function(){{ var d=document.createElement('div'); d.className='msg-user';"
               f"var b=document.createElement('div'); b.className='bubble'; b.textContent={payload};"
               f"d.appendChild(b); document.querySelector('#thread').appendChild(d); }})()")
            js(f"window.pywebview.api.submit({payload})")
            clock_ticked = False
            for _ in range(timeout_s * 2):
                await asyncio.sleep(0.5)
                # 秒表(chat 内"正在思考中"行,主窗 DOM)运行中应非 0s
                if not clock_ticked:
                    t = js("document.querySelector('.thinking') ? document.querySelector('.thinking').textContent : ''")
                    if t and ("1s" in str(t) or "s(" in str(t) or "s ·" in str(t) or ("已思考" in str(t) and "0s" not in str(t))):
                        clock_ticked = True
                win = getattr(gui, "_diffwin", None)
                if win is None:
                    continue
                try:
                    # 2026-09-24 修复(0.2.0 验收轮):R7 把确认窗改为简洁提问式(无 #diff
                    # 元素、按钮为 class 非 id)——旧断言永远 FAIL,且探针不点击导致弹窗
                    # 挂满 300s(用户看到的"测试卡住")。改为判定两颗按钮就绪。
                    btns = win.evaluate_js("document.querySelectorAll('.btns button').length")
                    if btns and int(btns) >= 2:
                        # 2026-09-29 修复(e2e 假失败根因,档案五·八"见卡就点"债):
                        # 按卡内容分流——bash 探路卡点允许消掉(bash 会话放行,不影响
                        # 后续),继续等真正的目标写卡;目标卡(edit_file/write_file 且
                        # 路径含 want)才返回交由调用方点击
                        gname, gpath = getattr(gui.gate_session, "last", ("", ""))
                        if gname == "bash":
                            diffwin_click(ok=True)
                            await asyncio.sleep(0.6)  # 等窗口销毁、模型继续
                            continue
                        if gname in ("edit_file", "write_file") and (not want or want in str(gpath)):
                            return True, clock_ticked
                except Exception:
                    pass
            print("  调试:独立 diff 窗口无内容(任务未跑或未触发写盘)", flush=True)
            return None, clock_ticked

        def diffwin_click(ok: bool):
            try:
                # 2026-09-24 修复:R7 确认窗按钮为 class(.ok/.no),旧版按 id 点击无效
                gui._diffwin.evaluate_js(
                    f"document.querySelector('.{'ok' if ok else 'no'}').click()")
            except Exception as exc:
                print(f"  diff 窗口点击异常:{exc}", flush=True)

        print("\n===== E2E:采纳路径(独立 diff 窗口)=====", flush=True)
        target.write_text("alpha", encoding="utf-8")
        card, clock1 = await submit_and_wait_diffwin(
            "用 edit_file 工具把 gui_e2e.txt 里的 alpha 改成 beta。禁止用 bash 写文件。",
            want="gui_e2e.txt")
        step("独立 diff 窗口有内容", bool(card))
        step("秒表在走(运行中非 00:00)", clock1)
        if card:
            diffwin_click(ok=True)  # 模拟点采纳写入
            written = False
            for _ in range(40):
                await asyncio.sleep(0.25)
                if target.exists() and "beta" in target.read_text(encoding="utf-8"):
                    written = True
                    break
            step("采纳后文件已写入 beta", written)

        print("===== E2E:R7 同目录会话放行(不再弹窗)=====", flush=True)
        # 2026-09-24 R7(用户要求):同目录一次允许后,本会话该目录写盘不再弹确认窗——
        # 轮询窗口"没有再弹"(超时无窗)且文件被直接写入
        card1b, _ = await submit_and_wait_diffwin(
            "用 edit_file 工具把 gui_e2e.txt 里的 beta 改成 beta2。禁止用 bash 写文件。",
            timeout_s=45, want="gui_e2e.txt")  # 2026-09-24:25s 短于模型实际耗时,断言时文件尚未写完
        step("同目录第二次写:不再弹确认窗", card1b is None)
        step("同目录第二次写:文件直接写入 beta2",
             target.exists() and "beta2" in target.read_text(encoding="utf-8"))

        print("===== E2E:拒绝路径(换目录,绕开 R7 会话放行)=====", flush=True)
        # R7:同目录已放行,拒绝路径必须换目录(同层级不同)才会再弹窗
        sub = _P.cwd() / "gui_e2e_sub"
        sub.mkdir(exist_ok=True)
        target2 = sub / "t.txt"
        card2, _ = await submit_and_wait_diffwin(
            "用 write_file 工具在 gui_e2e_sub/t.txt 写入 gamma。禁止用 bash 写文件。",
            want="t.txt")
        step("换目录后 diff 窗口再次有内容", bool(card2))
        if card2:
            diffwin_click(ok=False)
            await asyncio.sleep(3)
            step("拒绝后文件未创建(无 gamma)",
                 not target2.exists() or "gamma" not in target2.read_text(encoding="utf-8"))

        print(f"\n===== 汇总:{sum(1 for _, ok in verdict if ok)}/{len(verdict)} PASS =====", flush=True)
        for name, ok in verdict:
            print(f"  {'✓' if ok else '✗'} {name}", flush=True)
        w.destroy()

    asyncio.run_coroutine_threadsafe(run(), gui.loop)


def _artifact_probe_coroutine(gui: "OtterWebGui") -> None:
    """诊断模式(--gui-artifact-probe):定位交接遗留的『产物卡片偶发缺失(meta 可见而
    完整卡片时有时无)』。真实 WKWebView 窗口 + 真实 _js 跨桥路径,按真实时序注入
    onDelta/onEvent/onDone/onHistory(含悬空 thinkingEl 场景),每轮 DOM 断言
    .artifact-preview-card 数量与 __errLog——GUI 验收走 DOM 断言,不靠人眼(2026-09-23)。"""

    async def run():
        # 保险丝(2026-09-23 僵死窗口事故):任何异常路径都必须 destroy 窗口——
        # 此前探针经 |head 管道被 SIGPIPE 打断,coroutine 死于中途,窗口永久僵死在桌面
        try:
            await _run_inner()
        except BaseException as exc:
            print(f"[probe] 异常终止:{type(exc).__name__}: {exc}", flush=True)
        finally:
            try:
                w.destroy()
            except Exception:
                pass

    async def _run_inner():
        import tempfile as _tf
        from pathlib import Path as _P

        # 2026-09-24 修复(0.2.0 验收轮暴露):窗口创建是异步的,冷启动可超过固定
        # sleep——原版只取一次 gui.window,窗口慢时 w 恒 None,全部 DOM 断言假死
        # (evaluate_js 抛 NoneType)。改为轮询等窗口(≤30s),再等前端就绪。
        w = None
        for _ in range(60):
            w = gui.window
            if w is not None:
                break
            await asyncio.sleep(0.5)
        if w is None:
            print("[probe] 窗口 30s 未就绪,放弃(探针环境异常)", flush=True)
            return
        await asyncio.sleep(2.5)  # 窗口在,再等前端就绪

        # 产物样本:噪声图(大 base64)/纯色图/代码/二进制,预览 payload 走真实 _artifact_preview
        tmpdir = _P(_tf.mkdtemp(prefix="otter_artprobe_"))
        samples = {}
        try:
            import random as _random

            from PIL import Image as PILImage

            noisy = tmpdir / "noisy.png"
            PILImage.new("RGB", (600, 600)) .putpixel((0, 0), (0, 0, 0))
            img = PILImage.new("RGB", (600, 600))
            img.putdata([(_random.randrange(256), _random.randrange(256), _random.randrange(256))
                         for _ in range(600 * 600)])
            img.save(noisy)
            samples["noisy"] = noisy
            flat = tmpdir / "flat.png"
            PILImage.new("RGB", (480, 480), (61, 115, 217)).save(flat)
            samples["flat"] = flat
        except Exception:
            pass  # 无 PIL 时只测文本/二进制样本
        code = tmpdir / "sample.py"
        code.write_text("\n".join(f"print({i})" for i in range(60)), encoding="utf-8")
        samples["code"] = code
        blob = tmpdir / "sample.bin"
        blob.write_bytes(bytes(range(256)) * 8)
        samples["bin"] = blob

        def js(expr):
            try:
                return w.evaluate_js(expr)
            except Exception as exc:
                return f"<EXC {exc}>"

        # 基线指纹(2026-09-23 #44 定位过程留存):新 app.js 是否真被加载 + 事件是否可达
        # (#44 教训:pywebview 吞 JS 异常,无报错≠执行成功,必须看 DOM 变化)
        # 2026-09-23 深夜追加:入口页缓存排查——convSearch/seg-btn 在=新 index.html 生效
        appjs = js("(function(){var s=document.querySelector('script[src*=app]');return s?s.src:'none'})()")
        print(f"[probe] otterUI={js('typeof otterUI')} readyState={js('document.readyState')} "
              f"mountAboveThinking={js('typeof mountAboveThinking')} "
              f"convSearch={js('document.getElementById(\"convSearch\") !== null')} "
              f"segBtns={js('document.querySelectorAll(\".seg-btn\").length')} "
              f"appjsSrc={str(appjs)[:100]}", flush=True)

        verdict = []

        def step(name, ok, detail=""):
            verdict.append((name, ok))
            print(f"[{'PASS' if ok else 'FAIL'}] {name} {detail}", flush=True)

        # 错误捕获双通道(教训:async 异常要 unhandledrejection 才抓得到)
        js("window.__errLog=[];"
           "window.onerror=function(m){window.__errLog.push('onerror:'+m); return false};"
           "window.addEventListener('unhandledrejection',function(e){window.__errLog.push('rejection:'+(e.reason&&e.reason.stack||e.reason))});"
           "'ok'")

        def bad_errors():
            """只把真错误(onerror/rejection/error 字样)当失败——#44 修后调试面包屑已清除。"""
            raw = str(js("JSON.stringify(window.__errLog)"))
            return "" if raw in ("[]", "None", "") and "error" not in raw.lower() else raw[:300]

        def emit_event(type_, payload):
            gui._js("onEvent", {"type": type_, **payload})  # 与真实链路同函数同线程

        def emit_artifact(path, note):
            pl = gui._artifact_preview(str(path))
            emit_event("ARTIFACT", {"path": str(path), "name": path.name, "note": note, **pl})

        async def round_card(tag, path, mode):
            """mode: stream=流式中途 / started=MODEL_STARTED 后立即 / idle=onDone 后"""
            if mode != "idle":
                emit_event("MODEL_STARTED", {"step": 1, "mode": "normal"})
            if mode == "stream":
                for chunk in ["先分析", "一下需求", ",然后生成文件"]:
                    gui._js("onDelta", chunk)
                    await asyncio.sleep(0.03)
            emit_artifact(path, tag)
            if mode == "stream":
                for chunk in ["收尾说明一", "收尾说明二"]:
                    gui._js("onDelta", chunk)
                    await asyncio.sleep(0.03)
                gui._js("onDone", {"summary": f"done({tag})", "final_text": ""})
            elif mode == "started":
                gui._js("onDelta", "模型开始输出")
                gui._js("onDone", {"summary": f"done({tag})", "final_text": ""})
            await asyncio.sleep(0.4)  # 等防抖(120ms)渲染与 DOM 稳定
            n = js("document.querySelectorAll('.artifact-preview-card').length")
            errs = str(js("JSON.stringify(window.__errLog)"))
            return int(n or 0), errs

        base = int(js("document.querySelectorAll('.artifact-preview-card').length") or 0)

        # A. 三种时序 × 样本类型逐一验证(卡片数应每轮 +1)
        for mode in ("stream", "started", "idle"):
            for tag in ("noisy", "flat", "code", "bin"):
                if tag not in samples:
                    continue
                n0 = int(js("document.querySelectorAll('.artifact-preview-card').length") or 0)
                await round_card(f"{tag}-{mode}", samples[tag], mode)
                n = int(js("document.querySelectorAll('.artifact-preview-card').length") or 0)
                step(f"卡片[{tag}/{mode}] +1", n == n0 + 1, f"({n0}→{n})")
                errs = bad_errors()
                if errs:
                    step(f"  __errLog[{tag}/{mode}] 干净", False, errs)

        # B. 大 payload(noisy 图,base64 数百 KB)流式中连发 3 张——验竞态/丢帧
        if "noisy" in samples:
            n0 = int(js("document.querySelectorAll('.artifact-preview-card').length") or 0)
            emit_event("MODEL_STARTED", {"step": 1, "mode": "normal"})
            for i in range(3):
                gui._js("onDelta", f"批量生成第 {i} 份 ")
                emit_artifact(samples["noisy"], f"rapid{i}")
            gui._js("onDone", {"summary": "done(rapid)", "final_text": ""})
            await asyncio.sleep(0.6)
            n = int(js("document.querySelectorAll('.artifact-preview-card').length") or 0)
            step("连发 3 张大图卡 +3", n == n0 + 3, f"({n0}→{n})")
            errs = bad_errors()
            if errs:
                step("  __errLog[rapid] 干净", False, errs)

        # C. 悬空 thinkingEl 场景(#43 根因复现):onHistory 清屏后立即开新一轮——
        #    修复前 thinkingEl 悬空 → insertBefore 抛 NotFoundError → 事件整批丢失
        gui._js("onHistory", [])
        await asyncio.sleep(0.2)
        emit_event("MODEL_STARTED", {"step": 1, "mode": "normal"})  # 运行中查思考行(onDone 后被移除属正常)
        await asyncio.sleep(0.2)
        think = js("document.querySelector('.thinking') !== null")
        step("onHistory 后思考行能复活(#43 自愈)", str(think) in ("true", "True"))
        n0 = int(js("document.querySelectorAll('.artifact-preview-card').length") or 0)
        n, _ = await round_card("after-history", samples["code"], "stream")
        step("onHistory 清屏后卡片照常 +1(#43)", n == n0 + 1, f"({n0}→{n})")
        errs = bad_errors()
        if errs:
            step("  __errLog[after-history] 干净(#43)", False, errs)

        # D. 文件统一收尾输出(2026-09-29 用户终版):FILE_CHANGED 过程行中不再插
        #    链接行——攒进 runFiles,任务收口(onDone)统一输出「产出文件」卡;
        #    单击行在右侧预览栏查看(真实跨桥 preview_file + 真实读盘)
        emit_event("FILE_CHANGED", {"path": str(samples["code"]), "name": samples["code"].name,
                                    "action": "已修改", "plus": 3, "minus": 1})
        await asyncio.sleep(0.3)
        step("FILE_CHANGED 不再插链接行",
             str(js("document.querySelectorAll('.file-changed').length")) in ("0",))
        step("收口前不出文件卡",
             str(js("document.querySelectorAll('.fc-card').length")) in ("0",))
        gui._js("onDone", {"summary": "done(files)", "final_text": "完成"})
        await asyncio.sleep(0.3)
        step("onDone 统一输出产出文件卡",
             str(js("document.querySelectorAll('.fc-card').length")) in ("1",))
        js("document.querySelector('.fc-row').onclick()")
        await asyncio.sleep(0.5)
        step("单击文件行右侧预览栏展开(现拉磁盘)",
             str(js("!document.getElementById('previewPane').classList.contains('hidden')")) in ("true", "True")
             and str(js("document.querySelectorAll('#previewPane .artifact-preview-card').length")) in ("1",))
        errs = bad_errors()
        if errs:
            step("  __errLog[FILE_CHANGED] 干净", False, errs)

        # D2. 真实 WKWebView 权威断言(2026-09-29 终版两件):
        #     ①过程线唯一:procLogEnsure 守卫原用 ._parent(桩私有属性,真实 DOM 恒
        #       undefined)→真机每条过程行各建一块;改 parentNode 后全会话一条线。
        #     ②一次回复一个头像:单个 Run 内两段正文(工具轮间隔,两次 MODEL_STARTED
        #       之间无 onDone)必须落进同一个 assistant 块——旧逻辑每段各起一块,
        #       用户看到"问一次冒 n 个头像"。清屏后单 Run 两段验证。
        gui._js("onHistory", [])
        await asyncio.sleep(0.2)
        for i in (1, 2):
            emit_event("MODEL_STARTED", {"step": i, "mode": "normal"})
            gui._js("onDelta", f"第{i}段正文 ")
            await asyncio.sleep(0.2)
        gui._js("onDone", {"summary": "done(单Run两段)", "final_text": ""})
        await asyncio.sleep(0.2)
        step("过程折叠线全会话唯一(真机守卫修复)",
             str(js("document.querySelectorAll('.proc-log').length")) in ("1",))
        step("单Run两段正文同一头像块(一次回复一个头像)",
             str(js("document.querySelectorAll('#thread > .msg-assistant').length")) in ("1",)
             and str(js("document.querySelectorAll('#thread .md-chunk').length")) in ("2",),
             f"blocks={js("document.querySelectorAll('#thread > .msg-assistant').length")} "
             f"chunks={js("document.querySelectorAll('#thread .md-chunk').length")}")

        # E. 压缩摘要卡(2026-09-29 用户要求仿 codex;同日真机反馈改版:默认一行收起,
        #    点击展开):CONTEXT_COMPACTED 带 summary → 收起卡;点 head 展开;
        #    旧形态(无 summary)退回提示行不建卡。
        #    #44 教训:跨桥契约改动必须真实 WKWebView DOM 断言,node 桩不替代。
        emit_event("CONTEXT_COMPACTED", {
            "covered": 14, "compressions": 2, "usage_in": 900, "usage_out": 200,
            "summary": {"current_objective": "探针目标:验证压缩摘要卡渲染",
                        "user_constraints": [], "key_decisions": ["改用分组 bullet 卡"],
                        "completed_work": ["已定位压缩事件链路"],
                        "pending_work": ["等待人工验收"], "important_facts": []}})
        await asyncio.sleep(0.3)
        step("CONTEXT_COMPACTED 渲染压缩卡",
             str(js("document.querySelector('.compact-card') !== null")) in ("true", "True"))
        # 2026-11-03 断言翻转:用户要求压缩卡默认展开(收起灰一行易被长回复刷屏
        # 错过)——默认态由"无 open"改为"open",点击交互改为"展开→收起"方向验证
        step("默认展开(open)",
             str(js("document.querySelector('.compact-card')?.classList.contains('open')")) in ("true", "True"))
        step("默认展开即含当前目标与条目",
             "探针目标:验证压缩摘要卡渲染" in str(js("document.querySelector('.compact-card')?.textContent || ''"))
             and "已定位压缩事件链路" in str(js("document.querySelector('.compact-card')?.textContent || ''")))
        js("document.querySelector('.compact-card .compact-head').onclick()")
        await asyncio.sleep(0.2)
        step("点击一行收起(无 open)",
             str(js("document.querySelector('.compact-card')?.classList.contains('open')")) in ("false", "False"))
        emit_event("CONTEXT_COMPACTED", {"covered": 3, "compressions": 1, "usage_in": 5, "usage_out": 5})
        await asyncio.sleep(0.3)
        step("旧形态(无 summary)不建第二张卡",
             str(js("document.querySelectorAll('.compact-card').length")) in ("1",))
        errs = bad_errors()
        if errs:
            step("  __errLog[COMPACTED] 干净", False, errs)

        # F. 回放文件(2026-09-29 终版):onHistory 后补发 onHistoryFiles——同样以
        #    「产出文件」卡收尾(不再链接行);单击行右侧预览(真实读盘)
        gui._js("onHistory", [])
        await asyncio.sleep(0.2)
        gui._js("onHistoryFiles", [{"path": str(samples["code"]), "name": samples["code"].name,
                                    "action": "已修改", "plus": 3, "minus": 1}])
        await asyncio.sleep(0.3)
        step("回放统一输出文件卡(不再链接行)",
             str(js("document.querySelectorAll('.fc-card').length")) in ("1",)
             and str(js("document.querySelectorAll('.file-changed').length")) in ("0",))
        js("document.querySelector('.fc-row').onclick()")
        await asyncio.sleep(0.5)
        step("回放行单击右侧预览(现拉磁盘)",
             str(js("document.querySelectorAll('#previewPane .artifact-preview-card').length")) in ("1",))
        errs = bad_errors()
        if errs:
            step("  __errLog[onHistoryFiles] 干净", False, errs)

        # G. 会话产物胶囊(2026-09-29 用户要求仿 codex「N artifacts」):回放重灌后
        #    胶囊在聊天流顶部;点开=文件面板(名称+预览/打开);预览按钮现拉磁盘
        step("产物胶囊渲染",
             str(js("document.querySelector('.art-bar .art-pill') !== null")) in ("true", "True"))
        step("胶囊计数正确",
             "1 个产物" in str(js("document.querySelector('.art-bar .art-pill')?.textContent || ''")))
        js("document.querySelector('.art-bar .art-pill').onclick()")
        await asyncio.sleep(0.2)
        step("胶囊点开面板含文件行",
             str(js("document.querySelectorAll('.art-panel .art-row').length")) in ("1",))
        n0g = int(js("document.querySelectorAll('#previewPane .artifact-preview-card').length") or 0)
        js("document.querySelector('.art-panel .art-btn').onclick()")  # 预览按钮 → 右侧栏
        await asyncio.sleep(0.5)
        n1g = int(js("document.querySelectorAll('#previewPane .artifact-preview-card').length") or 0)
        step("面板预览按钮右侧栏现拉磁盘", n1g == 1 and n1g >= n0g)
        errs = bad_errors()
        if errs:
            step("  __errLog[art-bar] 干净", False, errs)

        total = len(verdict)
        passed = sum(1 for _, ok in verdict if ok)
        print(f"\n===== 产物卡片探针汇总:{passed}/{total} PASS =====", flush=True)
        w.destroy()

    asyncio.run_coroutine_threadsafe(run(), gui.loop)


def launch_gui(probe: bool = False, e2e: bool = False, artifact_probe: bool = False) -> int:
    config = Config.load()
    if not config.api_key:
        print("错误:未配置 OTTER_API_KEY(复制 .env.example 为 .env,或设置环境变量)", flush=True)
        return 2
    gui = OtterWebGui(config)
    if probe:
        _probe_coroutine(gui)
    if e2e:
        _e2e_coroutine(gui)
    if artifact_probe:
        _artifact_probe_coroutine(gui)  # 2026-09-23 #43:产物卡片偶发缺失定位与回归
    gui.run()
    return 0
