"""REPL 与渲染(M1 版):流式打屏 + 工具调用实时展示 + 斜杠命令。

设计取向(说明书第 6 章):CLI 不需要进程间 RPC(刻意不做 Desktop/WS 层),
事件流直接经回调进终端渲染。
M1 新增命令:/init 生成 AGENTS.md · /undo 回滚 git · /plan /act 只读/执行模式 ·
/context 查看压缩与预算状态。
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from rich.console import Console

from otter.agents_md import init_agents_md, load_instructions
from otter.context.estimator import estimate_messages_tokens
from otter.loop import MODE_NORMAL, MODE_PLAN, AgentLoop, AgentResult, SummaryState
from otter.models.types import Message

console = Console()

BANNER = """[bold cyan]otter[/] — 轻量 CLI 编码 Agent (M1)
命令:/init 生成 AGENTS.md · /undo 回滚上组修改 · /plan /act 切只读/执行 · /context 看压缩状态 · /permissions 管理权限规则 · /task 查看任务 · /reset 清空 · exit 退出"""


def _render_event(type_: str, payload: dict) -> None:
    """工具/模型事件的轻量渲染:让用户看得见 agent 在干什么。"""
    if type_ == "TOOL_STARTED":
        args_preview = str(payload.get("arguments", {}))
        if len(args_preview) > 160:
            args_preview = args_preview[:160] + "…"
        mode = " [magenta](PLAN)[/]" if payload.get("mode") == MODE_PLAN else ""
        via = f"[blue]🦦{payload.get('via')}[/] " if payload.get("via") else ""  # 2026-10-25 子代理来源标记
        console.print(f"\n[dim]⚡ step{payload.get('step')}{mode} [/]{via}[bold yellow]{payload.get('name')}[/][dim] {args_preview}[/]")
    elif type_ == "TOOL_COMPLETED":
        via = f"[blue]🦦{payload.get('via')}[/] " if payload.get("via") else ""
        console.print(f"[dim]   ↳ {via}结果 {payload.get('result_chars', 0)} 字符[/]")
    elif type_ == "MODEL_STARTED":
        console.print(f"[dim]—— step {payload.get('step')} 思考中 ——[/]")
    elif type_ == "RUN_FINALIZING":
        console.print("[bold red]! 达到最大步数,进入收尾总结[/]")
    elif type_ == "RUN_CANCELLED":
        # 2026-09-24:协作取消事件的终端提示(GUI 优雅停止/检查点命中)
        console.print(f"[bold red]⏹ 已取消(第 {payload.get('step')} 步检查点)[/]")
    elif type_ == "PLAN_RESULT":
        # Plan Mode v2:计划校验结果提示;v0.3 起优先 Task 契约(有 task_id=结构化计划)
        if payload.get("valid"):
            if payload.get("task_id"):
                console.print(f"[bold cyan]📋 计划任务已创建:{str(payload['task_id'])[:8]}"
                              "(采纳后生效,可用 /task acc <前缀>)[/]")
            else:
                console.print(f"[bold cyan]📋 计划已存盘:{payload.get('plan_file','')}[/]")
        else:
            console.print("[yellow]⚠ 计划缺少'## 步骤'小节且未创建计划任务(格式不完整)[/]")
    elif type_ == "DIFF_PREVIEW":
        # M3.5:写操作落盘前的变更预览(CLI 信任 git+/undo,自动写;先给人看)
        console.print(f"\n[bold blue]📝 变更预览 {payload.get('name')} → {payload.get('path')}[/]")
        for dl in str(payload.get("diff", "")).splitlines()[:60]:
            if dl.startswith("+") and not dl.startswith("+++"):
                console.print(f"[green]{dl}[/]")
            elif dl.startswith("-") and not dl.startswith("---"):
                console.print(f"[red]{dl}[/]")
            elif dl.startswith("@@"):
                console.print(f"[cyan]{dl}[/]")
            else:
                console.print(f"[dim]{dl}[/]")
    elif type_ == "RUN_BUDGET_WARNING":
        console.print(f"[yellow]💰 预算提醒:{payload.get('used')}/{payload.get('budget')} 计费 token[/]")
    elif type_ == "RUN_BUDGET_FINALIZING":
        console.print("[bold yellow]💰 预算收口:即将耗尽,已注入收口指令[/]")
    elif type_ == "RUN_BUDGET_EXCEEDED":
        console.print(f"[bold red]💰 预算硬停:{payload.get('used')}/{payload.get('budget')}[/]")
    elif type_ == "CONTEXT_COMPACTED":
        console.print(
            f"[bold blue]⇩ 上下文已压缩(第 {payload.get('compressions')} 次,已覆盖 {payload.get('covered')} 条历史进摘要)[/]"
        )
    elif type_ == "SUBAGENT_STARTED":
        # 2026-10-25 子代理边界事件:终端同款可见"派了谁去干什么"
        console.print(f"\n[bold blue]🦦 派出子代理 {payload.get('via')}(Run #{payload.get('run_id')}):{str(payload.get('task', ''))[:80]}[/]")
    elif type_ == "SUBAGENT_COMPLETED":
        # 2026-10-25 结论摘要带回终端(完整结论仍由主 agent 汇总后输出)
        console.print(f"[bold blue]🦦 子代理 {payload.get('via')} 完成 · {payload.get('steps')} 步 · "
                      f"{payload.get('duration')}s · 结论:{str(payload.get('result', ''))[:120]}[/]")


class StreamJsonEmitter:
    """headless stream-json 输出器(2026-09-24 新增):loop 事件 → NDJSON 逐行 flush stdout。

    供 CI/脚本消费(otter -p "..." --output-format stream-json --yes):
    每行一个 JSON 对象;事件名小写直通 loop 事件流(model_started/tool_started/…),
    文本增量单独 text_delta 行;终态 final 行字段与 -p json 模式一致,退出码即成败。
    终端 rich 渲染在此模式下整体抑制——stdout 必须是纯 NDJSON(混入即坏流)。"""

    def __init__(self, file=None) -> None:
        import json as _json
        import sys as _sys

        self._json = _json
        self._file = file or _sys.stdout

    def _emit(self, obj: dict) -> None:
        print(self._json.dumps(obj, ensure_ascii=False), file=self._file, flush=True)

    def init(self, **meta) -> None:
        self._emit({"type": "init", **meta})

    def event(self, type_: str, payload: dict) -> None:
        self._emit({"type": type_.lower(), **payload})

    def delta(self, s: str) -> None:
        if s:
            self._emit({"type": "text_delta", "text": s})

    def final(self, result) -> None:
        self._emit({
            "type": "final",
            "ok": bool(result and result.ok),
            "stop_reason": result.stop_reason if result else "interrupted",
            "final_text": result.final_text if result else "",
            "steps": result.steps if result else 0,
            "tool_calls": result.tool_calls if result else 0,
            "usage": {"input": result.usage.input_tokens, "output": result.usage.output_tokens}
            if result else None,
        })

    def error(self, message: str) -> None:
        self._emit({"type": "error", "message": message})


async def _dispatch(loop: AgentLoop, store, history: list[Message], state: SummaryState,
                    prompt: str, max_steps: int, mode: str, plan_context: str = "",
                    emitter: StreamJsonEmitter | None = None,
                    images: list[str] | None = None) -> AgentResult | None:
    """一次用户任务的公共执行路径(单发/REPL 共用)。
    emitter 非 None 时走 headless stream-json:抑制终端渲染,事件/增量转 NDJSON。
    images:2026-12-04 多模态——本条消息附带的图片(data URL 列表,可选)。"""
    run_id = await store.new_run()

    async def on_event(type_: str, payload: dict) -> None:
        if emitter is None:
            _render_event(type_, payload)
        else:
            emitter.event(type_, payload)

    # 2026-10-25 CLI 子代理可视化:三个子代理工具注入事件转发(此前只有 GUI 注入,
    # CLI 端子代理全程静默);审批门不注入——CLI 信任 git+/undo,与主循环同口径
    for _name in ("explore", "dispatch", "orchestrate"):
        _t = loop.registry.get(_name) if hasattr(loop, "registry") else None
        if _t is not None and hasattr(_t, "set_gates"):
            _t.set_gates(event_sink=on_event)

    try:
        result = await loop.run(
            history, Message(role="user", content=prompt, images=images or []), run_id, max_steps,
            on_text_delta=(lambda s: print(s, end="", flush=True)) if emitter is None else emitter.delta,
            mode=mode, summary_state=state,
            on_event=on_event,  # 修正(2026-09-22):接入渲染回调(M0 起漏接)
            plan_context=plan_context,  # Plan Mode v2:采纳计划注入
        )
        # v0.4(2026-09-24):Skill Learning 升级为簇挖掘批处理(skill_learning )——
        # 每 Run 即时蒸馏(maybe_distill)退役;Completed Task 凑满一批
        # (OTTER_SKILL_BATCH,默认 3)才触发挖掘,走反思级便宜模型角色;
        # 失败静默不影响主结果(隔离取向)
        if result is not None and result.ok and loop.adapter is not None:
            try:
                from otter.skill_learning import maybe_run_mining

                task_store = getattr(loop.registry, "task_store", None)
                if task_store is not None:
                    note = await maybe_run_mining(
                        getattr(loop, "reflection_adapter", None) or loop.adapter,
                        task_store, store)
                    if note:
                        if emitter is None:
                            console.print(f"[magenta]{note}[/]")
                        else:
                            emitter.event("SKILL_DISTILLED", {"note": note})
            except Exception:
                pass
        # 2026-09-29 评估③:结果对象回填 run_id——子代理 dispatch 会 new_run 挂父
        # Run,调用方事后用 latest_run_id() 会错拿子代理 run,自带口径才可靠
        if result is not None:
            result.run_id = run_id
        return result
    except KeyboardInterrupt:
        # 2026-09-24:Ctrl+C 终态从 failed 收敛为 cancelled(与 GUI 停止键/协作取消同语义;
        # 此前"用户主动停"被记成失败,历史页状态误导)
        if emitter is None:
            console.print("\n[bold red]已取消(Checkpoint 保留,可 --resume 继续)[/]")
        else:
            emitter.error("cancelled")
        await store.finish_run(run_id, "cancelled", "interrupted")
        return None
    finally:
        if emitter is None:
            print()


async def run_single(loop: AgentLoop, store, prompt: str, max_steps: int, mode: str = MODE_NORMAL,
                     json_output: bool = False, images: list[str] | None = None) -> int:
    """单任务模式(-p):跑完一个任务,打印结果与统计,返回退出码。json_output=M2 headless。
    images:2026-12-04 多模态——--image/--screenshot 附图。"""
    console.print(f"[dim]workspace={Path.cwd()} · mode={mode}[/]\n")
    result = await _dispatch(loop, store, [], SummaryState(), prompt, max_steps, mode,
                             images=images)
    if json_output:
        import json as _json

        # M2 headless:结构化输出供 CI 消费(退出码即成败)
        print(_json.dumps({
            "ok": bool(result and result.ok),
            "stop_reason": result.stop_reason if result else "interrupted",
            "final_text": result.final_text if result else "",
            "steps": result.steps if result else 0,
            "tool_calls": result.tool_calls if result else 0,
            "usage": {"input": result.usage.input_tokens, "output": result.usage.output_tokens}
            if result else None,
        }, ensure_ascii=False))
    else:
        console.print(f"[bold]── 结果[/] {result.summary() if result else '未完成'}")
    return 0 if (result and result.ok) else 1


async def run_single_stream(loop: AgentLoop, store, prompt: str, max_steps: int,
                            mode: str = MODE_NORMAL, images: list[str] | None = None) -> int:
    """headless stream-json(2026-09-24):NDJSON 流式输出到 stdout,退出码即成败。
    与 -p json 的区别:运行中逐事件输出(init/事件名小写/text_delta/final),
    供 `otter -p ... --output-format stream-json --yes | jq ...` 或 tail -f 消费。
    images:2026-12-04 多模态附图(NDJSON 首行 init 会带上张数)。"""
    emitter = StreamJsonEmitter()
    emitter.init(model=getattr(loop.adapter, "model", "") or "", mode=mode, max_steps=max_steps)
    result = await _dispatch(loop, store, [], SummaryState(), prompt, max_steps, mode,
                             emitter=emitter, images=images)
    emitter.final(result)
    return 0 if (result and result.ok) else 1


async def run_resume(loop: AgentLoop, store, max_steps: int) -> int:
    """M2 --resume:以 Checkpoint 为边界恢复最近一次中断的 Run(新 Run 承接,不复活旧 Run)。"""
    cp = await store.latest_unrecovered_checkpoint()
    if not cp:
        console.print("[yellow]没有可恢复的中断 Run(全部已完成或已恢复)[/]")
        return 1
    old_run = cp["run_id"]
    messages = await store.load_run_messages(old_run)
    # M2 修正(2026-09-22):中断点多落在 TOOL_EXECUTION——载入历史的尾部常是
    # assistant(tool_calls) 而其 tool 结果缺失;直接追加恢复通知(user)违反
    # OpenAI 协议"tool_calls 后必须紧跟 tool 结果"→ 400(实测暴露)。
    # 为每个未应答的 tool_call 合成"状态未知"结果:把 Checkpoint 的
    # "pending 禁止盲目重试"语义翻译成协议合法形态。
    if messages and messages[-1].role == "assistant" and messages[-1].tool_calls:
        for tc in messages[-1].tool_calls:
            messages.append(Message(
                role="tool",
                content="[otter 恢复] 此调用在进程中断时执行状态未知;禁止盲目重试,请先用读类工具核实现状再决定继续或跳过。",
                tool_call_id=tc.id, name=tc.name,
            ))
    await store.mark_checkpoint_recovered(old_run)
    console.print(
        f"[bold blue]恢复 Run #{old_run}(中断于 {cp['phase']},原始任务:{(cp['user_message'] or '')[:40]}…)[/]\n"
        f"[dim]已载入 {len(messages)} 条历史;pending 工具按'不确定是否已执行'处理,模型将先核实现状[/]\n"
    )
    if cp["phase"] == "TOOL_EXECUTION" and cp.get("pending_tools"):
        import json as _json

        notice = (
            "[otter 恢复] 上一 Run 在工具执行中中断。以下调用不确定是否已执行,"
            "禁止盲目重试——先用读类工具核实现状,再决定继续或跳过:\n"
            + _json.dumps(cp["pending_tools"], ensure_ascii=False)[:1500]
        )
    else:
        notice = f"[otter 恢复] 上一 Run 中断。原始任务:{cp['user_message'] or '(无记录)'}。请核实现状后继续完成它。"
    result = await _dispatch(loop, store, messages, SummaryState(), notice, max_steps, MODE_NORMAL)
    console.print(f"[bold]── 恢复结果[/] {result.summary() if result else '再次中断(可再次 --resume)'}")
    return 0 if result else 1


async def run_repl(loop: AgentLoop, store, max_steps: int,
                   initial_images: list[str] | None = None) -> None:
    """交互 REPL:多轮对话;history 全量在内存,请求视图由 loop 按水位重建(M1)。
    initial_images:2026-12-04 多模态——启动参数带入的附图(--image),挂起等首条输入。"""
    console.print(BANNER)
    history: list[Message] = []
    state = SummaryState()
    mode = MODE_NORMAL
    # 2026-12-04 多模态:挂起附件区。/image、/shot(无正文时)把图放这里,
    # 下一条非命令输入自动携带发送;发送后清空(一次性,不跨轮残留)
    pending_images: list[str] = list(initial_images or [])
    if pending_images:
        console.print(f"[dim]已附 {len(pending_images)} 张图片,直接输入问题即可(图片随首条消息发送)[/]")
    while True:
        try:
            prompt = console.input(f"\n[bold cyan]otter{'(plan)' if mode == MODE_PLAN else ''}>[/] ").strip()
        except (EOFError, KeyboardInterrupt):
            console.print("\n再见 👋")
            return
        if not prompt:
            continue
        if prompt in ("exit", "quit", "/quit"):
            console.print("再见 👋")
            return

        # ── 斜杠命令(M1) ──
        if prompt == "/help":
            console.print(BANNER.split("\n", 1)[1])
            continue
        # 2026-12-04 多模态:附图命令——/image <路径...> 加载图片挂附件区
        if prompt.startswith("/image"):
            if not loop.vision_enabled:
                console.print("[yellow]图片输入已关闭(OTTER_VISION=0),请删除该开关后重启[/]")
                continue
            from otter.vision import load_image_data_url

            parts_ = prompt.split()[1:]
            if not parts_:
                console.print(f"[dim]当前挂起 {len(pending_images)} 张图。用法:/image <图片路径...>(可多张;"
                              f"空格分隔,支持 ~)· /shot 截图 · 发送消息时自动附上[/]")
                continue
            for p in parts_:
                try:
                    data_url, note = load_image_data_url(p)
                except (OSError, ValueError, RuntimeError) as exc:
                    console.print(f"[yellow]跳过 {p}:{exc}[/]")
                    continue
                pending_images.append(data_url)
                console.print(f"[green]已附图:{p}({note})[/]")
            continue
        # 2026-12-04 多模态:截图命令——/shot [问题] 交互选区截图;
        # 带正文则截图后立即发送,不带则挂附件区等下一条输入
        if prompt == "/shot" or prompt.startswith("/shot "):
            if not loop.vision_enabled:
                console.print("[yellow]图片输入已关闭(OTTER_VISION=0),请删除该开关后重启[/]")
                continue
            import platform

            if platform.system() != "Darwin":
                console.print("[yellow]/shot 仅支持 macOS(screencapture)[/]")
                continue
            from otter.vision import capture_screenshot, load_image_data_url

            console.print("[dim]请框选截图区域(空格=窗口,Esc=取消)…[/]")
            shot = capture_screenshot(interactive=True)
            if shot is None:
                console.print("[yellow]截图已取消,未附图[/]")
                continue
            try:
                data_url, note = load_image_data_url(shot)
            except (OSError, ValueError, RuntimeError) as exc:
                console.print(f"[yellow]截图加载失败:{exc}[/]")
                continue
            pending_images.append(data_url)
            console.print(f"[green]已截图附上({note})[/]")
            question = prompt[5:].strip()
            if not question:
                console.print("[dim]输入问题即可随截图发送[/]")
                continue
            # 带正文:立即发送(走下方公共 dispatch,与普通输入同路径)
            prompt = question
        if prompt == "/reset":
            history.clear()
            state = SummaryState()
            console.print("[dim]会话与压缩状态已清空[/]")
            continue
        if prompt == "/init":
            from otter.agents_md import init_agents_md

            path = init_agents_md()
            console.print(f"[green]已生成 {path}[/]" if path else "[yellow]AGENTS.md 已存在,拒绝覆盖(保护手写内容)[/]")
            loop.instructions = load_instructions()  # 立即生效
            continue
        if prompt == "/undo":
            from otter.gitops import undo_last

            console.print(await undo_last())
            continue
        if prompt == "/resume":
            result = await run_resume(loop, store, max_steps)
            history.clear()  # 恢复语义:历史已被恢复流程管理,重置现场避免双份
            state = SummaryState()
            continue
        if prompt.startswith("/skill"):
            # M4:skill list / skill accept runN(人工确认才转正)
            # v0.4(2026-09-24):簇挖掘候选形态——/skill cand 列候选、accept/reject <候选id>
            # (旧 runN 形态兼容保留)
            from otter.skill_learning import list_candidates, review
            from otter.skills import accept_candidate, list_skills

            parts = prompt.split()
            if len(parts) >= 2 and parts[1] == "cand":
                console.print(list_candidates())
            elif len(parts) >= 2 and parts[1] == "batch":
                # 2026-11-02 热切换挖掘门槛(用户:20 太重,同类 3 次即问归档);
                # 语义见 skill_learning.set_batch_size:运行时生效不落盘
                from otter.skill_learning import _batch_size, set_batch_size
                if len(parts) >= 3 and parts[2].isdigit() and int(parts[2]) >= 2:
                    console.print(set_batch_size(int(parts[2])))
                else:
                    console.print(f"当前挖掘门槛:{_batch_size()}"
                                  f"(/skill batch <N> 切换,N≥2)")
            elif len(parts) >= 3 and parts[1] == "accept":
                console.print(accept_candidate(int(parts[2][3:]))
                              if parts[2].startswith("run") else review(parts[2], accept=True))
            elif len(parts) >= 3 and parts[1] == "reject":
                console.print(review(parts[2], accept=False))
            else:
                console.print(list_skills())
            continue
        if prompt.startswith("/artifact"):
            from otter.artifact import list_artifacts, open_artifact

            parts = prompt.split()
            arts = list_artifacts()
            if not arts:
                console.print("[dim](无产物)[/]")
            elif len(parts) >= 3:  # /artifact open|finder|vscode <id|name>
                console.print(open_artifact(parts[2], parts[1]))
            else:
                for a in arts:
                    console.print(f"[dim]#{a['id']} · {a['name']} · {a['size']}B · {a['note'] or ''}[/]")
            continue
        if prompt in ("/plan", "/act"):
            mode = MODE_PLAN if prompt == "/plan" else MODE_NORMAL
            console.print(f"[magenta]PLAN 只读模式(检索与分析,不写文件)[/]" if mode == MODE_PLAN else "[green]ACT 执行模式(可写文件)[/]")
            continue
        if prompt.startswith("/plan "):
            # Plan Mode v2(2026-09-23):产品经理模式——调查→结构化计划→采纳即执行
            task = prompt[6:].strip()
            if not task:
                console.print("[yellow]用法:/plan <任务描述>[/]")
                continue
            result = await _dispatch(loop, store, history, state, task, max_steps, MODE_PLAN)
            if result is None:
                continue
            console.print(f"\n[dim]{result.summary()}[/]")
            if result.ok:
                from otter.plans import plan_is_valid

                # v0.3(2026-09-24):优先 Task 契约采纳——查会话最新 PENDING 任务,
                # 采纳=plan_accept(PENDING→ACTIVE;执行 Run 的 system 自动注入活动任务快照);
                # 无 PENDING 任务时退回 md 计划流程(兼容弱模型不调工具的老路径)
                task_store = getattr(loop.registry, "task_store", None)
                pending = (await task_store.latest_pending_for_conversation("cli")
                           if task_store is not None else None)
                if pending is not None:
                    console.print(f"[bold cyan]📋 计划任务:{pending.title}({len(pending.steps)} 步)[/]")
                elif not plan_is_valid(result.final_text):
                    console.print("[yellow]⚠ 计划未包含'## 步骤'小节,格式不完整;仍可执行[/]")
                console.print("[bold cyan]采纳此计划并执行? [Y/n][/] ", end="")
                try:
                    answer = (await asyncio.to_thread(input, "")).strip().lower()
                except EOFError:
                    # 修正(2026-09-23):管道输入下 stdin 被 REPL 主循环读尽,内层 input 抛
                    # EOF——按 [Y/n] 的回车默认语义处理为采纳(真终端不会走到这)
                    answer = ""
                if answer in ("", "y", "yes"):
                    console.print("[green]→ 按计划执行[/]\n")
                    if pending is not None and task_store is not None:
                        await task_store.plan_accept(pending.id)  # v0.3:PENDING→ACTIVE
                    exec_result = await _dispatch(loop, store, history, state, task, max_steps,
                                                  MODE_NORMAL,
                                                  plan_context="" if pending is not None else result.final_text)
                    if exec_result:
                        console.print(f"\n[dim]{exec_result.summary()}[/]")
                        history.append(Message(role="user", content=task))
                        history.append(Message(role="assistant", content=exec_result.final_text))
                else:
                    if pending is not None and task_store is not None:
                        await task_store.plan_reject(pending.id)  # v0.3:拒绝=PENDING→CANCELLED
                        console.print("[dim]计划任务已取消;可用 /task 查看[/]")
                    else:
                        console.print("[dim]计划已存盘(.otter/plans/),仅保留不执行;可用 /plans 查看[/]")
            continue
        if prompt == "/plans":
            from otter.plans import list_plans

            rows = list_plans()
            if not rows:
                console.print("[dim](无计划)[/]")
            for r in rows:
                console.print(f"[dim]{r['file']} · {r['task'][:50]}[/]")
            continue
        if prompt.startswith("/task"):
            # v0.3(2026-09-24):任务管理面——/task 列表(全部会话)、/task acc <前缀> 采纳
            # PENDING 计划(ACTIVE 后模型自动看到)、/task rej <前缀> 拒绝
            task_store = getattr(loop.registry, "task_store", None)
            if task_store is None:
                console.print("[yellow]任务系统未装配[/]")
                continue
            parts = prompt.split()
            if len(parts) >= 3 and parts[1] in ("acc", "rej"):
                try:
                    t = await task_store.resolve(parts[2])
                except ValueError as exc:
                    console.print(f"[yellow]{exc}[/]")
                    continue
                if t is None:
                    console.print("[yellow]任务不存在(可用前缀)[/]")
                    continue
                try:
                    t = await (task_store.plan_accept(t.id) if parts[1] == "acc"
                               else task_store.plan_reject(t.id))
                    console.print(f"[green]{t.progress_summary}[/]")
                except ValueError as exc:
                    console.print(f"[yellow]{exc}[/]")
                continue
            tasks = await task_store.list(limit=20)
            if not tasks:
                console.print("[dim](无任务;PLAN 模式产计划或让模型 task_create)[/]")
            for t in tasks:
                console.print(f"[dim]{t.id[:8]} · {t.progress_summary} · "
                              f"{len(t.run_ids)} 次运行[/]")
            continue
        if prompt.startswith("/permissions"):
            # 2026-09-24 补齐:权限规则管理面——查看/删除固化规则;
            # 此前拒绝规则只能经审批"[3]总是拒绝"写入,写错了只能手编 ~/.otter/permissions.json
            # 用 loop 上挂的同一 engine 对象:删除对当前会话立即生效
            # (若 --yes 模式无审批门,则临时构造仅读同一规则文件)
            engine = loop.approval_gate.engine if loop.approval_gate is not None else None
            if engine is None:
                from otter.assembly import build_gate

                engine = build_gate().engine
            parts = prompt.split()
            if len(parts) >= 3 and parts[1] == "del":
                removed = engine.remove(int(parts[2]) - 1)
                console.print(f"[green]已删除:{removed.tool} {removed.pattern or ''} {removed.verdict}[/]"
                              if removed else "[yellow]编号越界[/]")
            else:
                rules = engine.list_rules()
                if not rules:
                    console.print("[dim](无固化规则;审批时选[3]/[4]可写入)[/]")
                for i, r in enumerate(rules, 1):
                    console.print(f"[dim]{i}. {r.tool} {r.pattern or ''} → {r.verdict}[/]")
            continue
        if prompt == "/mcp":
            # v0.5(2026-09-24):MCP 状态面——运行中经 manager 快照,未连接则按配置列
            from otter.mcp_client import _active_manager, MCPConfigurationStore

            servers = MCPConfigurationStore().load().servers
            if not servers:
                console.print("[dim](无 MCP 配置;~/.otter/mcp.json 或 /ext 导入)[/]")
                continue
            states = {s.name: s for s in (_active_manager.statuses()
                                          if _active_manager else [])}
            for s in servers:
                st = states.get(s.name)
                state = st.state if st else ("禁用" if not s.enabled else "未连接(重启后生效)")
                tools = f" · {len(st.tool_names)} 工具" if st and st.tool_names else ""
                err = f" · ⚠️ {st.error[:60]}" if st and st.error else ""
                console.print(f"[dim]{s.name} · {state}{tools}{err}[/]")
            continue
        if prompt.startswith("/ext"):
            # v0.5(2026-09-24):扩展两阶段导入——preview 纯解析不触网;apply 确认执行
            # (GitHub owner/repo | 本地路径 | MCP JSON;/ext apply 同参数)
            from otter.extensions import ExtensionImportError, apply_import_plan, parse_import_plan

            parts = prompt.split(maxsplit=2)
            if len(parts) < 3 or parts[1] not in ("preview", "apply"):
                console.print("[yellow]用法:/ext preview <github owner/repo|本地路径|MCP JSON> · /ext apply <同参数> · /mcp 看状态[/]")
                continue
            try:
                plan = parse_import_plan(parts[2])
            except ExtensionImportError as exc:
                console.print(f"[yellow]{exc}[/]")
                continue
            info = plan.public_dict()
            if parts[1] == "preview":
                for item in info["items"]:
                    console.print(f"[cyan]· [{item['kind']}] {item.get('name', '')} {item['source'] if 'source' in item else ''}[/]")
                    console.print(f"[dim]   {item['summary']}[/]")
                for w in info["warnings"]:
                    console.print(f"[yellow]⚠ {w}[/]")
                if info["requires_download"]:
                    console.print("[dim]apply 时才会联网下载/读盘;不会执行仓库中的代码[/]")
                continue
            try:
                result = asyncio.run(apply_import_plan(plan))
            except ExtensionImportError as exc:
                console.print(f"[yellow]导入失败:{exc}[/]")
                continue
            for s in result["skills"]:
                console.print(f"[green]已装技能 {s['name']}({s['source']})[/]")
            for n in result["mcp_servers"]:
                console.print(f"[green]已写入 MCP {n}(重启后生效)[/]")
            continue
        if prompt.startswith("/usage"):
            # v0.3(2026-09-24):Run 账本——主模型/压缩/反思分账(Trace 同口径);
            # /usage 缺省=最近一次 Run,/usage <id> 指定
            from otter.trace import render_ledger, run_usage_ledger

            parts = prompt.split()
            try:
                rid = int(parts[1]) if len(parts) > 1 else (await store.latest_run_id())
            except (ValueError, TypeError):
                console.print("[yellow]用法:/usage [run_id][/]")
                continue
            if rid is None:
                console.print("[dim](还没有 Run)[/]")
                continue
            console.print(f"[dim]Run #{rid}[/]\n" + render_ledger(await run_usage_ledger(store, rid)))
            continue
        if prompt == "/context":
            tail_est = estimate_messages_tokens(history[state.covered:]) if history else 0
            console.print(
                f"[dim]历史 {len(history)} 条(未压缩尾部估算 ~{tail_est} tokens)· "
                f"预算 {loop.context_budget}(触发线 {int(loop.context_budget * loop.trigger_ratio)}) · "
                f"已压缩 {state.compressions} 次 · 摘要:{'有' if state.summary else '无'}[/]"
            )
            continue

        # 2026-12-04 多模态:消费挂起附件(一次性);history 里的 user 消息
        # 保真携带 images——后续轮次每步请求都会带上,直到压缩降级把老图
        # 替换为文字描述(loop._downgrade_old_images 原地改写的就是这里的对象)
        attach_images: list[str] = list(pending_images)
        pending_images.clear()
        result = await _dispatch(loop, store, history, state, prompt, max_steps, mode,
                                 images=attach_images)
        if result:
            console.print(f"\n[dim]{result.summary()}[/]")
            history.append(Message(role="user", content=prompt, images=attach_images))
            history.append(Message(role="assistant", content=result.final_text))
        else:
            # 2026-12-04:本轮未完成时附件归还挂起区——截图成本高,别让一次中断弄丢
            pending_images.extend(attach_images)
            console.print("[bold red]本轮未完成(中断/异常),历史未追加(附件已保留,可直接重试)[/]")
